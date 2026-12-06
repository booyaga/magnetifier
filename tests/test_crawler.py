import asyncio
import hashlib
import math
import socket
import sys
import time
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import crawler as cr  # noqa: E402
from bencode import bdecode_prefix, bencode  # noqa: E402
from crawler import PIECE, Crawler, LRUSet, Node, decode_nodes, decode_peers, distance, encode_nodes, fetch_metadata  # noqa: E402


class HelperTests(unittest.TestCase):
    def test_nodes_roundtrip_and_filters(self):
        nodes = [Node(b"\x01" * 20, "1.2.3.4", 6881), Node(b"\x02" * 20, "5.6.7.8", 51413)]
        raw = encode_nodes(nodes)
        self.assertEqual(len(raw), 52)
        self.assertEqual(decode_nodes(raw), nodes)
        self.assertEqual(decode_nodes(raw[:30]), [nodes[0]], "a partial trailing entry is ignored")
        self.assertEqual(decode_nodes(encode_nodes([Node(b"\x03" * 20, "127.0.0.1", 1), Node(b"\x04" * 20, "9.9.9.9", 0)])), [])
        self.assertEqual(decode_nodes(None), [])

    def test_peers(self):
        good = socket.inet_aton("1.2.3.4") + (6881).to_bytes(2, "big")
        self.assertEqual(decode_peers([good, b"short", socket.inet_aton("127.0.0.1") + b"\x1a\xe1"]), [("1.2.3.4", 6881)])
        self.assertEqual(decode_peers(b"x"), [])

    def test_lru_set(self):
        s = LRUSet(2)
        self.assertTrue(s.add("a"))
        self.assertFalse(s.add("a"))
        s.add("b")
        s.add("c")
        self.assertNotIn("a", s)
        self.assertIn("b", s)
        self.assertEqual(len(s), 2)

    def test_distance(self):
        self.assertEqual(distance(b"\0" * 20, b"\0" * 19 + b"\x01"), 1)
        self.assertEqual(distance(b"\xff" * 20, b"\xff" * 20), 0)


class OfflineCrawlerTests(unittest.TestCase):
    """KRPC handling without a socket: _send() is a no-op when sock is None."""

    def setUp(self):
        self.emitted = []
        self.settings = {"max_rps": 10, "fetch_attempts": 2, "max_fetch_queue": 3}
        self.c = Crawler(lambda: self.settings, known=lambda h: h.startswith("ff"), emit=lambda *a: self.emitted.append(a))
        self.c.fetch_q = asyncio.PriorityQueue(maxsize=3)
        self.addr = ("1.2.3.4", 6881)

    def test_sample_response_queues_unknown_hashes(self):
        tid = self.c._query(self.addr, "sample_infohashes", {b"target": b"\0" * 20}, "sample")
        self.assertEqual(self.c.stats["queries"], 1)
        self.assertIn(tid, self.c.pending)
        h1, h2, hff = b"\x11" * 20, b"\x22" * 20, b"\xff" * 20
        node = Node(b"\x05" * 20, "9.9.9.9", 1234)
        self.c._on_datagram(bencode({b"t": tid, b"y": b"r", b"r": {b"id": b"\x07" * 20, b"samples": h1 + h2 + hff + h1,
                                                                   b"nodes": encode_nodes([node]), b"num": 4,
                                                                   b"interval": 60}}), self.addr)
        s = self.c.stats
        self.assertEqual((s["responses"], s["samples"], s["known"], s["new"]), (1, 4, 1, 2))
        self.assertEqual(self.c.fetch_q.qsize(), 2)
        self.assertEqual(self.c.pending, {})
        items = [self.c.fetch_q.get_nowait() for _ in range(2)]
        self.assertEqual([i[2] for i in items], [h1.hex(), h2.hex()])
        self.assertEqual(items[0][0], 1, "sampled hashes have the lower priority")
        self.assertEqual(items[0][3], [Node(b"\x07" * 20, "1.2.3.4", 6881)], "the sampling node is the first peer source")
        self.assertIn(node, self.c.nodes)

    def test_unknown_or_bad_messages_are_ignored(self):
        for data in (bencode({b"t": b"zz", b"y": b"r", b"r": {}}), bencode({b"t": [1], b"y": b"r", b"r": {}}),
                     bencode({b"t": b"zz", b"y": b"e", b"e": [201, b"x"]}), b"not bencode", bencode([1, 2]),
                     bencode({b"y": b"q", b"q": b"ping", b"a": {}})):
            self.c._on_datagram(data, self.addr)
        self.assertEqual((self.c.stats["responses"], self.c.stats["errors"], self.c.stats["incoming"]), (0, 0, 0))

    def test_error_to_a_sample_query_asks_for_nodes_instead(self):
        tid = self.c._query(self.addr, "sample_infohashes", {b"target": b"\0" * 20}, "sample")
        self.c._on_datagram(bencode({b"t": tid, b"y": b"e", b"e": [204, b"Method Unknown"]}), self.addr)
        self.assertEqual((self.c.stats["errors"], self.c.stats["queries"]), (1, 2))
        self.assertNotIn(tid, self.c.pending)
        self.assertEqual([v[0] for v in self.c.pending.values()], ["find"])

    def test_announce_is_fetched_first(self):
        addr = ("8.8.4.4", 40000)
        base = {b"t": b"aa", b"y": b"q", b"q": b"announce_peer"}
        self.c._on_datagram(bencode({**base, b"a": {b"id": b"\x09" * 20, b"info_hash": b"\x33" * 20, b"port": 51413,
                                                    b"token": b"tk"}}), addr)
        self.assertEqual((self.c.stats["incoming"], self.c.stats["announces"]), (1, 1))
        prio, _, hexh, nodes, peers = self.c.fetch_q.get_nowait()
        self.assertEqual((prio, hexh, nodes, peers), (0, "33" * 20, [], [("8.8.4.4", 51413)]))
        self.c._on_datagram(bencode({**base, b"a": {b"id": b"\x09" * 20, b"info_hash": b"\x44" * 20, b"port": 1,
                                                    b"implied_port": 1, b"token": b"tk"}}), addr)
        self.assertEqual(self.c.fetch_q.get_nowait()[4], [("8.8.4.4", 40000)])
        self.c._on_datagram(bencode({**base, b"a": {b"id": b"\x09" * 20, b"info_hash": b"\xff" * 20, b"port": 2,
                                                    b"token": b"tk"}}), addr)
        self.assertEqual(self.c.fetch_q.qsize(), 0, "a known hash is not fetched again")
        self.assertIn(Node(b"\x09" * 20, "8.8.4.4", 40000), self.c.nodes)

    def test_queue_full_drops(self):
        node = Node(b"\x05" * 20, "9.9.9.9", 1234)
        self.c._on_samples(b"".join(bytes([i]) * 20 for i in range(1, 6)), node)
        self.assertEqual((self.c.fetch_q.qsize(), self.c.stats["dropped"], self.c.stats["new"]), (3, 2, 3))
        self.c._on_samples(bytes([1]) * 20, node)
        self.assertEqual(self.c.stats["samples"], 6)
        self.assertEqual(self.c.stats["dropped"], 2, "a hash seen a moment ago is skipped, not dropped")

    def test_other_queries_do_not_crash_without_a_socket(self):
        for q in (b"ping", b"find_node", b"get_peers", b"sample_infohashes", b"vote"):
            self.c._on_datagram(bencode({b"t": b"q1", b"y": b"q", b"q": q, b"a": {b"id": b"\x0a" * 20, b"target": b"\0" * 20,
                                                                                   b"info_hash": b"\0" * 20}}), self.addr)
        self.assertEqual(self.c.stats["incoming"], 5)
        self.assertEqual(self.c._token(self.addr), self.c._token(self.addr))
        self.assertNotEqual(self.c._token(self.addr), self.c._token(("4.3.2.1", 6881)))

    def test_housekeeping_expires_queries(self):
        async def go():
            loop = asyncio.get_running_loop()
            fut = loop.create_future()
            tid = self.c._query(self.addr, "get_peers", {b"info_hash": b"\0" * 20}, "getpeers", fut)
            kind, addr, f, _ = self.c.pending[tid]
            self.c.pending[tid] = (kind, addr, f, time.monotonic() - 1)
            task = asyncio.create_task(self.c._housekeeping())
            try:
                result = await asyncio.wait_for(fut, 3)
            finally:
                task.cancel()
            return result, tid in self.c.pending

        result, still = asyncio.run(go())
        self.assertIsNone(result)
        self.assertFalse(still)
        self.assertEqual(self.c.stats["pending"], 0)

    def test_snapshot(self):
        snap = self.c.snapshot()
        self.assertEqual((snap["running"], snap["port"], snap["uptime"], snap["error"]), (False, 0, 0, ""))
        self.assertIn("samples", snap)
        with self.assertRaises(RuntimeError):
            self.c.fetch_now("00" * 20)


class MetadataFetchTests(unittest.TestCase):
    """BEP 10 + BEP 9 against a fake peer on localhost."""

    INFO = bencode({b"name": b"Big", b"piece length": 16384, b"pieces": b"\x01" * 40000, b"length": 999})

    def fetch(self, *, infohash=None, reject=False, corrupt=False, extension=True, timeout=5.0):
        info = self.INFO
        real_hash = hashlib.sha1(info).digest()

        async def peer(reader, writer):
            try:
                hs = await reader.readexactly(68)
                assert hs[:20] == b"\x13BitTorrent protocol"
                reserved = bytearray(8)
                if extension:
                    reserved[5] |= 0x10
                writer.write(b"\x13BitTorrent protocol" + bytes(reserved) + (infohash or real_hash) + b"-FK0000-" + b"y" * 12)
                await writer.drain()
                if not extension:
                    await asyncio.sleep(0.2)
                    return
                ln = int.from_bytes(await reader.readexactly(4), "big")
                payload = await reader.readexactly(ln)
                d, _, _ = bdecode_prefix(payload, 2)
                their = d[b"m"][b"ut_metadata"]
                writer.write(cr._frame(bytes([20, 0]) + bencode({b"m": {b"ut_metadata": 3}, b"metadata_size": len(info)})))
                await writer.drain()
                for _ in range(math.ceil(len(info) / PIECE)):
                    ln = int.from_bytes(await reader.readexactly(4), "big")
                    payload = await reader.readexactly(ln)
                    req, _, _ = bdecode_prefix(payload, 2)
                    i = req[b"piece"]
                    if reject:
                        writer.write(cr._frame(bytes([20, their]) + bencode({b"msg_type": 2, b"piece": i})))
                        continue
                    chunk = info[i * PIECE:(i + 1) * PIECE]
                    if corrupt and i == 0:
                        chunk = bytes([chunk[0] ^ 1]) + chunk[1:]
                    writer.write(cr._frame(bytes([20, their]) + bencode({b"msg_type": 1, b"piece": i, b"total_size": len(info)}) + chunk))
                await writer.drain()
                try:
                    await asyncio.wait_for(reader.read(1), 2)
                except (asyncio.TimeoutError, OSError):
                    pass
            except (asyncio.IncompleteReadError, ConnectionError, OSError):
                pass
            finally:
                writer.close()

        async def go():
            server = await asyncio.start_server(peer, "127.0.0.1", 0)
            port = server.sockets[0].getsockname()[1]
            try:
                return await fetch_metadata("127.0.0.1", port, real_hash, b"-MG0100-" + b"x" * 12, timeout)
            finally:
                server.close()
                await server.wait_closed()

        return asyncio.run(go())

    def test_fetches_and_verifies(self):
        self.assertEqual(self.fetch(), self.INFO)

    def test_rejection(self):
        self.assertIsNone(self.fetch(reject=True))

    def test_corrupt_piece_fails_the_hash(self):
        self.assertIsNone(self.fetch(corrupt=True))

    def test_wrong_infohash_in_handshake(self):
        self.assertIsNone(self.fetch(infohash=b"\0" * 20))

    def test_peer_without_the_extension_protocol(self):
        self.assertIsNone(self.fetch(extension=False))

    def test_closed_port(self):
        s = socket.socket()
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
        s.close()
        self.assertIsNone(asyncio.run(fetch_metadata("127.0.0.1", port, b"\0" * 20, b"-MG0100-" + b"x" * 12, 2.0)))


if __name__ == "__main__":
    unittest.main()
