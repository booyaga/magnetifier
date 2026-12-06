"""magnetifier's own DHT crawler and metadata fetcher. Standard library only.

How it finds torrents: it walks the BitTorrent DHT (BEP 5) with find_node and
asks every node it meets for a sample of the infohashes it stores
(sample_infohashes, BEP 51), which works from behind a home router. Nodes
that announce to us directly are used too when the UDP port is reachable.
For each new infohash it asks the node (and a few nodes close to the hash)
for peers (get_peers), connects to those peers and fetches the info dict
with the extension protocol (BEP 10) and ut_metadata (BEP 9). The hash of
the fetched dict is checked against the infohash, so the file list is exact
and a .torrent can be built from it.

It runs in its own thread with an asyncio loop. UDP goes through a plain
socket read by a helper thread (asyncio's datagram transport dies on
Windows when a port-unreachable ICMP arrives); TCP uses asyncio.

    python crawler.py --minutes 2 --rps 30      # watch it work, prints what it finds
"""
from __future__ import annotations

import argparse
import asyncio
import concurrent.futures
import hashlib
import math
import os
import socket
import sys
import threading
import time
from collections import OrderedDict, deque
from typing import Callable, NamedTuple

from bencode import BencodeError, bdecode_prefix, bencode, metainfo_from_info, torrent_from_info

DEFAULT_BOOTSTRAP = ["router.bittorrent.com:6881", "dht.transmissionbt.com:6881",
                     "router.utorrent.com:6881", "dht.libtorrent.org:25401", "dht.aelitis.com:6881"]
PEER_ID_PREFIX = b"-MG0100-"
PIECE = 16384
MAX_METADATA = 20 * 1024 * 1024
QUERY_TTL = 5.0            # seconds a DHT query may wait for its answer
GET_PEERS_WAIT = 3.0


class Node(NamedTuple):
    id: bytes
    ip: str
    port: int


def random_id() -> bytes:
    return os.urandom(20)


def distance(a: bytes, b: bytes) -> int:
    return int.from_bytes(a, "big") ^ int.from_bytes(b, "big")


def decode_nodes(data) -> list[Node]:
    out = []
    if not isinstance(data, bytes):
        return out
    for i in range(0, len(data) - 25, 26):
        nid = data[i:i + 20]
        ip = socket.inet_ntoa(data[i + 20:i + 24])
        port = int.from_bytes(data[i + 24:i + 26], "big")
        if port and not ip.startswith(("0.", "127.")):
            out.append(Node(nid, ip, port))
    return out


def encode_nodes(nodes) -> bytes:
    return b"".join(n.id + socket.inet_aton(n.ip) + n.port.to_bytes(2, "big") for n in nodes)


def decode_peers(values) -> list[tuple[str, int]]:
    out = []
    if not isinstance(values, list):
        return out
    for v in values:
        if isinstance(v, bytes) and len(v) == 6:
            ip = socket.inet_ntoa(v[:4])
            port = int.from_bytes(v[4:6], "big")
            if port and not ip.startswith(("0.", "127.")):
                out.append((ip, port))
    return out


class LRUSet:
    """A set that forgets its oldest members past a size."""

    def __init__(self, maxlen: int):
        self.maxlen = maxlen
        self.d: OrderedDict = OrderedDict()

    def add(self, key) -> bool:
        """True when the key was new."""
        if key in self.d:
            self.d.move_to_end(key)
            return False
        self.d[key] = None
        if len(self.d) > self.maxlen:
            self.d.popitem(last=False)
        return True

    def __contains__(self, key) -> bool:
        return key in self.d

    def __len__(self) -> int:
        return len(self.d)


# --------------------------------------------------------------------------
# Metadata over the wire (BEP 10 + BEP 9)
# --------------------------------------------------------------------------

def _frame(payload: bytes) -> bytes:
    return len(payload).to_bytes(4, "big") + payload


async def fetch_metadata(ip: str, port: int, infohash: bytes, peer_id: bytes, timeout: float) -> bytes | None:
    """Connects to one peer and returns the raw info dict, verified against the
    infohash, or None."""
    try:
        return await asyncio.wait_for(_fetch_metadata(ip, port, infohash, peer_id), timeout)
    except (asyncio.TimeoutError, OSError, BencodeError, ValueError, KeyError, IndexError,
            asyncio.IncompleteReadError):
        return None


async def _fetch_metadata(ip: str, port: int, infohash: bytes, peer_id: bytes) -> bytes | None:
    reader, writer = await asyncio.open_connection(ip, port)
    try:
        reserved = bytearray(8)
        reserved[5] |= 0x10                      # extension protocol
        writer.write(b"\x13BitTorrent protocol" + bytes(reserved) + infohash + peer_id)
        writer.write(_frame(bytes([20, 0]) + bencode({b"m": {b"ut_metadata": 1}, b"v": b"magnetifier"})))
        await writer.drain()
        hs = await reader.readexactly(68)
        if hs[:20] != b"\x13BitTorrent protocol" or not (hs[25] & 0x10) or hs[28:48] != infohash:
            return None
        ut_id = None
        npieces = None
        pieces: dict[int, bytes] = {}
        while True:
            ln = int.from_bytes(await reader.readexactly(4), "big")
            if ln == 0:
                continue
            if ln > PIECE + 1024 * 64:            # nothing we want is that big
                if ln > 32 * 1024 * 1024:
                    return None
                await reader.readexactly(ln)
                continue
            payload = await reader.readexactly(ln)
            if payload[0] != 20:
                continue
            ext = payload[1]
            if ext == 0:
                d, _, _ = bdecode_prefix(payload, 2)
                if not isinstance(d, dict):
                    return None
                m = d.get(b"m") or {}
                ut_id = m.get(b"ut_metadata") if isinstance(m, dict) else None
                size = d.get(b"metadata_size")
                if not ut_id or not isinstance(size, int) or size <= 0 or size > MAX_METADATA:
                    return None
                npieces = math.ceil(size / PIECE)
                for i in range(npieces):
                    writer.write(_frame(bytes([20, ut_id]) + bencode({b"msg_type": 0, b"piece": i})))
                await writer.drain()
            elif ext == 1:
                d, end, _ = bdecode_prefix(payload, 2)
                if not isinstance(d, dict):
                    return None
                mt = d.get(b"msg_type")
                if mt == 2:
                    return None                   # rejected
                if mt == 1 and isinstance(d.get(b"piece"), int):
                    pieces[d[b"piece"]] = payload[end:]
                if npieces is not None and len(pieces) >= npieces:
                    info = b"".join(pieces[i] for i in range(npieces))
                    if hashlib.sha1(info).digest() == infohash:
                        return info
                    return None
    finally:
        writer.close()
        try:
            await writer.wait_closed()
        except OSError:
            pass


# --------------------------------------------------------------------------
# The crawler
# --------------------------------------------------------------------------

class Crawler:
    def __init__(self, settings_get: Callable[[], dict], known: Callable[[str], bool],
                 emit: Callable[..., None], log: Callable[..., None] | None = None):
        self.settings_get = settings_get      # the live [crawler] settings
        self.known = known                    # hex infohash -> True when it should not be fetched
        self.emit = emit                      # emit("torrent", Torrent, metainfo) / emit("attempt", hex, ok)
        self.log = log
        self.node_id = random_id()
        self.peer_id = PEER_ID_PREFIX + os.urandom(12)
        self.secret = os.urandom(16)
        self.stats: dict[str, int | float] = {k: 0 for k in (
            "queries", "responses", "errors", "incoming", "announces", "samples", "new", "known", "dropped",
            "fetching", "fetched", "failed", "nopeers", "bootstraps", "nodes", "visited", "queue", "pending")}
        self.nodes: deque[Node] = deque(maxlen=50000)
        self.visited = LRUSet(100000)
        self.recent = LRUSet(300000)
        self.pending: dict[bytes, tuple[str, tuple[str, int], asyncio.Future | None, float]] = {}
        self.seq = 0
        self.loop: asyncio.AbstractEventLoop | None = None
        self.sock: socket.socket | None = None
        self.thread: threading.Thread | None = None
        self.reader: threading.Thread | None = None
        self.running = False
        self.started_at = 0.0
        self.last_bootstrap = 0.0
        self.port = 0
        self.error = ""
        self._stop: asyncio.Event | None = None
        self.fetch_q: asyncio.PriorityQueue | None = None

    # -- lifecycle ----------------------------------------------------------

    def start(self) -> None:
        if self.thread:
            return
        self.running = True
        self.thread = threading.Thread(target=self._thread_main, name="crawler", daemon=True)
        self.thread.start()

    def stop(self, timeout: float = 5.0) -> None:
        self.running = False
        if self.loop and self._stop:
            try:
                self.loop.call_soon_threadsafe(self._stop.set)
            except RuntimeError:
                pass
        if self.thread:
            self.thread.join(timeout)
            self.thread = None

    def _thread_main(self) -> None:
        try:
            asyncio.run(self._main())
        except Exception as e:  # noqa: BLE001
            self.error = f"{type(e).__name__}: {e}"
            self._log("crawler-error", error=self.error)
        finally:
            self.running = False

    def _log(self, ev: str, **kw) -> None:
        if self.log:
            self.log(ev, **kw)

    @staticmethod
    def _loop_exception(loop, context) -> None:
        # Windows: closing a TCP socket the peer already reset raises inside
        # asyncio's own close callback. Nothing of ours is affected.
        exc = context.get("exception")
        if isinstance(exc, (ConnectionResetError, ConnectionAbortedError, BrokenPipeError)):
            return
        loop.default_exception_handler(context)

    async def _main(self) -> None:
        self.loop = asyncio.get_running_loop()
        self.loop.set_exception_handler(self._loop_exception)
        self._stop = asyncio.Event()
        s = self.settings_get()
        self.fetch_q = asyncio.PriorityQueue(maxsize=int(s.get("max_fetch_queue", 1000)))
        self.sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self.sock.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 4 * 1024 * 1024)
        self.sock.bind(("0.0.0.0", int(s.get("port", 0))))
        self.sock.settimeout(0.5)
        self.port = self.sock.getsockname()[1]
        self.started_at = time.time()
        self.reader = threading.Thread(target=self._read_loop, name="crawler-udp", daemon=True)
        self.reader.start()
        self._log("crawler-start", port=self.port)
        workers = max(1, int(s.get("fetch_concurrency", 20)))
        tasks = [asyncio.create_task(self._crawl_loop()), asyncio.create_task(self._housekeeping())]
        tasks += [asyncio.create_task(self._fetch_worker()) for _ in range(workers)]
        try:
            await self._stop.wait()
        finally:
            for t in tasks:
                t.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            sock, self.sock = self.sock, None
            sock.close()
            self._log("crawler-stop", **self.snapshot())

    # -- UDP ------------------------------------------------------------------

    def _read_loop(self) -> None:
        while self.running and self.sock is not None:
            try:
                data, addr = self.sock.recvfrom(65535)
            except socket.timeout:
                continue
            except OSError:
                if not self.running or self.sock is None:
                    break
                continue                      # Windows: ICMP port unreachable surfaces here
            if self.loop:
                try:
                    self.loop.call_soon_threadsafe(self._on_datagram, data, addr[:2])
                except RuntimeError:
                    break

    def _send(self, addr: tuple[str, int], msg: dict) -> None:
        if self.sock is None:
            return
        try:
            self.sock.sendto(bencode(msg), addr)
        except OSError:
            pass

    def _query(self, addr: tuple[str, int], q: str, args: dict, kind: str,
               fut: asyncio.Future | None = None) -> bytes:
        tid = os.urandom(2)
        while tid in self.pending:
            tid = os.urandom(2)
        self.pending[tid] = (kind, addr, fut, time.monotonic() + QUERY_TTL)
        self._send(addr, {b"t": tid, b"y": b"q", b"q": q.encode(), b"a": {b"id": self.node_id, **args},
                          b"v": b"MG01"})
        self.stats["queries"] += 1
        return tid

    def _on_datagram(self, data: bytes, addr: tuple[str, int]) -> None:
        try:
            msg, _, _ = bdecode_prefix(data)
        except BencodeError:
            return
        if not isinstance(msg, dict):
            return
        y = msg.get(b"y")
        if y == b"r":
            self._on_response(msg, addr)
        elif y == b"q":
            self._on_query(msg, addr)
        elif y == b"e":
            self._on_error(msg, addr)

    def _on_response(self, msg: dict, addr: tuple[str, int]) -> None:
        tid = msg.get(b"t")
        entry = self.pending.pop(tid, None) if isinstance(tid, bytes) else None
        if entry is None:
            return
        kind, _, fut, _ = entry
        r = msg.get(b"r")
        if not isinstance(r, dict):
            return
        self.stats["responses"] += 1
        self._add_nodes(decode_nodes(r.get(b"nodes")))
        if kind == "sample":
            samples = r.get(b"samples")
            nid = r.get(b"id")
            if isinstance(samples, bytes) and isinstance(nid, bytes) and len(nid) == 20:
                self._on_samples(samples, Node(nid, addr[0], addr[1]))
        if fut is not None and not fut.done():
            fut.set_result(r)

    def _on_error(self, msg: dict, addr: tuple[str, int]) -> None:
        tid = msg.get(b"t")
        entry = self.pending.pop(tid, None) if isinstance(tid, bytes) else None
        if entry is None:
            return
        kind, _, fut, _ = entry
        self.stats["errors"] += 1
        if kind == "sample":
            # no BEP 51 there: still harvest its neighbours
            self._query(addr, "find_node", {b"target": random_id()}, "find")
        if fut is not None and not fut.done():
            fut.set_result(None)

    def _on_query(self, msg: dict, addr: tuple[str, int]) -> None:
        q = msg.get(b"q")
        a = msg.get(b"a") or {}
        tid = msg.get(b"t")
        if not isinstance(a, dict) or not isinstance(tid, bytes):
            return
        self.stats["incoming"] += 1
        nid = a.get(b"id")
        if isinstance(nid, bytes) and len(nid) == 20:
            self._add_nodes([Node(nid, addr[0], addr[1])])
        if q == b"ping":
            r = {b"id": self.node_id}
        elif q == b"find_node":
            r = {b"id": self.node_id, b"nodes": encode_nodes(self._some_nodes(8))}
        elif q == b"get_peers":
            r = {b"id": self.node_id, b"token": self._token(addr), b"nodes": encode_nodes(self._some_nodes(8))}
        elif q == b"announce_peer":
            r = {b"id": self.node_id}
            h = a.get(b"info_hash")
            port = addr[1] if a.get(b"implied_port") else a.get(b"port")
            if isinstance(h, bytes) and len(h) == 20 and isinstance(port, int) and 0 < port < 65536:
                self.stats["announces"] += 1
                hexh = h.hex()
                if self.recent.add(hexh) and not self.known(hexh):
                    self._queue_fetch(hexh, peers=[(addr[0], port)], prio=0)
        elif q == b"sample_infohashes":
            r = {b"id": self.node_id, b"interval": 3600, b"num": 0, b"samples": b"",
                 b"nodes": encode_nodes(self._some_nodes(8))}
        else:
            self._send(addr, {b"t": tid, b"y": b"e", b"e": [204, b"Method Unknown"]})
            return
        self._send(addr, {b"t": tid, b"y": b"r", b"r": r})

    def _token(self, addr: tuple[str, int]) -> bytes:
        return hashlib.sha1(addr[0].encode() + self.secret).digest()[:4]

    def _some_nodes(self, k: int) -> list[Node]:
        out = []
        for n in self.nodes:
            out.append(n)
            if len(out) >= k:
                break
        return out

    def _add_nodes(self, nodes: list[Node]) -> None:
        for n in nodes:
            if (n.ip, n.port) not in self.visited:
                self.nodes.append(n)

    def _on_samples(self, samples: bytes, node: Node) -> None:
        for i in range(0, len(samples) - 19, 20):
            hexh = samples[i:i + 20].hex()
            self.stats["samples"] += 1
            if not self.recent.add(hexh):
                continue
            if self.known(hexh):
                self.stats["known"] += 1
                continue
            self._queue_fetch(hexh, nodes=[node], prio=1)

    def _queue_fetch(self, hexh: str, nodes: list[Node] | None = None, peers: list[tuple[str, int]] | None = None,
                     prio: int = 1) -> None:
        self.seq += 1
        try:
            self.fetch_q.put_nowait((prio, self.seq, hexh, list(nodes or []), list(peers or [])))
            self.stats["new"] += 1
        except asyncio.QueueFull:
            self.stats["dropped"] += 1

    # -- loops ----------------------------------------------------------------

    async def _crawl_loop(self) -> None:
        while True:
            s = self.settings_get()
            rps = max(1, int(s.get("max_rps", 60)))
            if len(self.nodes) < 30:
                await self._bootstrap(s)
            budget = max(1, rps // 10)
            n = 0
            while n < budget and self.nodes:
                node = self.nodes.popleft()
                if not self.visited.add((node.ip, node.port)):
                    continue
                self._query((node.ip, node.port), "sample_infohashes", {b"target": random_id()}, "sample")
                n += 1
            await asyncio.sleep(0.1)

    async def _bootstrap(self, s: dict) -> None:
        now = time.monotonic()
        if now - self.last_bootstrap < 10:
            return
        self.last_bootstrap = now
        self.stats["bootstraps"] += 1
        loop = asyncio.get_running_loop()
        for hp in (s.get("bootstrap") or DEFAULT_BOOTSTRAP):
            host, _, port = str(hp).rpartition(":")
            try:
                infos = await loop.getaddrinfo(host, int(port), family=socket.AF_INET, type=socket.SOCK_DGRAM)
            except (OSError, ValueError):
                continue
            for info in infos[:2]:
                addr = (info[4][0], info[4][1])
                self._query(addr, "find_node", {b"target": random_id()}, "find")
                self._query(addr, "find_node", {b"target": self.node_id}, "find")

    async def _housekeeping(self) -> None:
        while True:
            await asyncio.sleep(1.0)
            now = time.monotonic()
            dead = [tid for tid, (_, _, _, deadline) in self.pending.items() if deadline < now]
            for tid in dead:
                _, _, fut, _ = self.pending.pop(tid)
                if fut is not None and not fut.done():
                    fut.set_result(None)
            self.stats["nodes"] = len(self.nodes)
            self.stats["visited"] = len(self.visited)
            self.stats["pending"] = len(self.pending)
            self.stats["queue"] = self.fetch_q.qsize() if self.fetch_q else 0

    async def _fetch_worker(self) -> None:
        while True:
            _, _, hexh, nodes, peers = await self.fetch_q.get()
            self.stats["fetching"] += 1
            ok = False
            try:
                ok = await self._fetch_one(hexh, nodes, peers)
            except asyncio.CancelledError:
                raise
            except Exception as e:  # noqa: BLE001
                self._log("crawler-error", hash=hexh, error=f"{type(e).__name__}: {e}")
            finally:
                self.stats["fetching"] -= 1
                self.stats["fetched" if ok else "failed"] += 1
                self.emit("attempt", hexh, ok)

    async def _fetch_one(self, hexh: str, nodes: list[Node], peers: list[tuple[str, int]]) -> bool:
        s = self.settings_get()
        infohash = bytes.fromhex(hexh)
        want = max(1, int(s.get("fetch_peers", 6)))
        peers = list(dict.fromkeys(peers))
        if len(peers) < want:
            peers += [p for p in await self._find_peers(infohash, nodes, want - len(peers), max_queries=12)
                      if p not in peers]
        if not peers:
            self.stats["nopeers"] += 1
            return False
        info = await self._fetch_from_peers(infohash, peers[:want], float(s.get("fetch_timeout", 20)), parallel=4)
        if info is None:
            return False
        t = torrent_from_info(info)
        self.emit("torrent", t, metainfo_from_info(info))
        return True

    def _closest_known(self, infohash: bytes, k: int) -> list[Node]:
        sample = []
        for n in self.nodes:
            sample.append(n)
            if len(sample) >= 2000:
                break
        sample.sort(key=lambda n: distance(n.id, infohash))
        return sample[:k]

    async def _get_peers(self, node: Node, infohash: bytes) -> dict | None:
        fut = asyncio.get_running_loop().create_future()
        tid = self._query((node.ip, node.port), "get_peers", {b"info_hash": infohash}, "getpeers", fut)
        try:
            return await asyncio.wait_for(fut, GET_PEERS_WAIT)
        except asyncio.TimeoutError:
            self.pending.pop(tid, None)
            return None

    async def _find_peers(self, infohash: bytes, nodes: list[Node], want: int,
                          max_queries: int) -> list[tuple[str, int]]:
        peers: list[tuple[str, int]] = []
        seen: set[tuple[str, int]] = set()
        asked: set[tuple[str, int]] = set()
        candidates = list(nodes) + self._closest_known(infohash, 8)
        queries = 0
        while candidates and len(peers) < want and queries < max_queries:
            batch = []
            while candidates and len(batch) < 4:
                n = candidates.pop(0)
                if (n.ip, n.port) in asked:
                    continue
                asked.add((n.ip, n.port))
                batch.append(n)
            if not batch:
                break
            results = await asyncio.gather(*(self._get_peers(n, infohash) for n in batch))
            queries += len(batch)
            closer: list[Node] = []
            for r in results:
                if not r:
                    continue
                for p in decode_peers(r.get(b"values")):
                    if p not in seen:
                        seen.add(p)
                        peers.append(p)
                closer += decode_nodes(r.get(b"nodes"))
            closer.sort(key=lambda n: distance(n.id, infohash))
            candidates = closer[:8] + candidates
        return peers

    async def _fetch_from_peers(self, infohash: bytes, peers: list[tuple[str, int]], timeout: float,
                                parallel: int) -> bytes | None:
        peers = list(peers)
        while peers:
            batch, peers = peers[:parallel], peers[parallel:]
            tasks = [asyncio.create_task(fetch_metadata(ip, port, infohash, self.peer_id, timeout))
                     for ip, port in batch]
            try:
                while tasks:
                    done, rest = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
                    tasks = list(rest)
                    for t in done:
                        info = t.result() if not t.cancelled() and t.exception() is None else None
                        if info:
                            return info
            finally:
                for t in tasks:
                    t.cancel()
        return None

    # -- on demand, for the page ------------------------------------------------

    def fetch_now(self, hexh: str, timeout: float = 45.0) -> concurrent.futures.Future:
        """Looks a hash up in the DHT and fetches its metadata; the future
        resolves to (Torrent, metainfo) or raises LookupError."""
        if not self.loop or not self.running:
            raise RuntimeError("the crawler is not running")
        return asyncio.run_coroutine_threadsafe(self._fetch_now(hexh, timeout), self.loop)

    async def _fetch_now(self, hexh: str, timeout: float):
        infohash = bytes.fromhex(hexh)

        async def go():
            peers = await self._find_peers(infohash, [], want=12, max_queries=40)
            if not peers:
                raise LookupError("no peers found in the DHT")
            info = await self._fetch_from_peers(infohash, peers, timeout=min(20.0, timeout), parallel=4)
            if info is None:
                raise LookupError("no peer gave the metadata")
            return torrent_from_info(info), metainfo_from_info(info)

        try:
            return await asyncio.wait_for(go(), timeout)
        except asyncio.TimeoutError:
            raise LookupError("timed out looking for the metadata") from None

    def snapshot(self) -> dict:
        out = dict(self.stats)
        out["running"] = self.running
        out["port"] = self.port
        out["uptime"] = int(time.time() - self.started_at) if self.started_at else 0
        out["error"] = self.error
        return out


# --------------------------------------------------------------------------

def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="run the crawler on its own and print what it finds")
    ap.add_argument("--minutes", type=float, default=2.0)
    ap.add_argument("--rps", type=int, default=30)
    ap.add_argument("--port", type=int, default=0)
    ap.add_argument("--concurrency", type=int, default=20)
    ap.add_argument("--names", action="store_true", help="print the names too (anything can come by)")
    args = ap.parse_args(argv)
    settings = {"max_rps": args.rps, "port": args.port, "fetch_concurrency": args.concurrency}
    found = []

    def emit(kind, *a):
        if kind == "torrent":
            t = a[0]
            found.append(t)
            print(f"{t.infohash}  {len(t.files):4d} files  {sum(s for _, s in t.files):>14,d}"
                  f"  {t.name if args.names else ''}", flush=True)

    c = Crawler(lambda: settings, lambda h: False, emit, lambda ev, **kw: print(f"[{ev}] {kw}", file=sys.stderr))
    c.start()
    end = time.time() + args.minutes * 60
    try:
        while time.time() < end and c.running:
            time.sleep(10)
            print(f"[stats] {c.snapshot()}", file=sys.stderr, flush=True)
    except KeyboardInterrupt:
        pass
    finally:
        c.stop()
    print(f"found {len(found)} torrents", file=sys.stderr)
    return 0


if __name__ == "__main__":
    sys.exit(main())
