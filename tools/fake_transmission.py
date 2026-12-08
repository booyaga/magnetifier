#!/usr/bin/env python3
"""A stand-in for Transmission's RPC, enough to exercise magnetifier without
a real daemon: the 409 session-id handshake, torrent-add (magnet or
metainfo, with torrent-duplicate), torrent-get, torrent-set
(files-unwanted / files-wanted / labels), torrent-start, torrent-stop,
torrent-remove (with delete-local-data) and session-get. Magnets "receive"
their metadata --metadata-delay seconds after being added; the file list
comes from the fixture file when the hash or the name is in it, else it is
one file named after dn. A download "takes" --download-seconds.

With --staging DIR the fake also writes the files to disk when a download
completes (a real zip for .zip names, a few bytes for the rest, a .part
stub for unwanted files), so post-processing has something to move.

    python tools/fake_transmission.py --port 9091 --fixture fixtures/sample.jsonl --staging .tmp/staging

It also stands in for the daemon of magnetifier's own Transmission
(own_transmission.py): with --config-dir it takes its port and download
folder from settings.json there, as transmission-daemon does, and reports
the folder in session-get; --version answers like the daemon; session-close
makes it quit. --ignore-close, --die-after and --fake-version are for tests
of what goes wrong.

GET /state returns everything it holds, for checks.
"""
import argparse
import json
import os
import shutil
import sys
import threading
import time
import urllib.parse
import zipfile
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import bencode as bc  # noqa: E402

SESSION_ID = "fake-session-id-1"
STATE = {"next_id": 1, "torrents": {}, "by_hash": {}, "fixture": {}, "fixture_by_name": {}, "metadata_delay": 2.0,
         "download_seconds": 40.0, "staging": None, "removed": [], "config_dir": None, "version": "fake 0.2",
         "ignore_close": False, "server": None}


def add_torrent(args: dict) -> dict:
    now = time.time()
    if args.get("metainfo"):
        import base64
        t = bc.torrent_from_bytes(base64.b64decode(args["metainfo"]))
        files = t.files
        meta_at = now
    else:
        t = bc.torrent_from_magnet(args["filename"])
        fx = STATE["fixture"].get(t.infohash) or STATE["fixture_by_name"].get(t.name)
        files = fx["files"] if fx else [(t.name or t.infohash, 0)]
        if fx and not t.name:
            t.name = fx["name"]
        meta_at = now + STATE["metadata_delay"]
    if t.infohash in STATE["by_hash"]:
        tid = STATE["by_hash"][t.infohash]
        return {"torrent-duplicate": {"id": tid, "name": STATE["torrents"][tid]["name"], "hashString": t.infohash}}
    tid = STATE["next_id"]
    STATE["next_id"] += 1
    name = t.name
    files_full = [((f"{name}/{p}" if len(files) > 1 or p != name else p), s) for p, s in files]
    STATE["torrents"][tid] = {
        "id": tid, "hashString": t.infohash, "name": name, "files": files_full,
        "wanted": [True] * len(files_full), "meta_at": meta_at, "added_at": now,
        "paused": bool(args.get("paused", False)), "labels": list(args.get("labels", [])),
        "downloadDir": args.get("download-dir") or STATE["staging"] or "/downloads", "written": False,
        "paused_at": None,
    }
    STATE["by_hash"][t.infohash] = tid
    return {"torrent-added": {"id": tid, "name": name, "hashString": t.infohash}}


def progress(t: dict) -> float:
    now = time.time()
    if now < t["meta_at"]:
        return 0.0
    if t["paused"]:
        return t.get("frozen", 0.0)
    return min(1.0, (now - t["meta_at"]) / STATE["download_seconds"])


def write_files(t: dict) -> None:
    """Puts the torrent's files on disk once it is complete."""
    if t["written"] or not STATE["staging"]:
        return
    t["written"] = True
    root = Path(t["downloadDir"])
    for (name, size), wanted in zip(t["files"], t["wanted"]):
        p = root / name
        p.parent.mkdir(parents=True, exist_ok=True)
        if not wanted:
            p.with_name(p.name + ".part").write_bytes(b"leftover")
            continue
        if name.lower().endswith(".zip"):
            with zipfile.ZipFile(p, "w") as z:
                z.writestr(Path(name).stem + ".txt", f"contents of {name}\n")
        else:
            p.write_bytes(f"fake content for {name}\n".encode("utf-8") * 32)


def delete_files(t: dict) -> None:
    if not STATE["staging"]:
        return
    root = Path(t["downloadDir"])
    for name, _ in t["files"]:
        for p in (root / name, (root / name).with_name(Path(name).name + ".part")):
            if p.is_file():
                p.unlink()
    top = root / t["files"][0][0].split("/", 1)[0]
    if top.is_dir():
        # Transmission removes the folders it emptied
        for d in sorted((Path(dp) for dp, _, _ in __import__("os").walk(top)), key=lambda x: -len(str(x))):
            try:
                d.rmdir()
            except OSError:
                pass


def view(t: dict, fields: list[str]) -> dict:
    now = time.time()
    has_meta = now >= t["meta_at"]
    frac = progress(t)
    if frac >= 1.0:
        write_files(t)
    size = sum(s for (n, s), w in zip(t["files"], t["wanted"]) if w) if has_meta else 0
    left = int(size * (1 - frac))
    rate = 2_500_000 if (has_meta and not t["paused"] and frac < 1) else 0
    status = 0 if t["paused"] else (6 if frac >= 1 else 4)
    full = {
        "id": t["id"], "hashString": t["hashString"], "name": t["name"],
        "metadataPercentComplete": 1.0 if has_meta else 0.0,
        "files": [{"name": n, "length": s, "bytesCompleted": int(s * frac)} for n, s in t["files"]] if has_meta else [],
        "wanted": t["wanted"] if has_meta else [],
        "labels": t["labels"], "status": status, "isFinished": False,
        "percentDone": frac, "sizeWhenDone": size, "leftUntilDone": left,
        "rateDownload": rate, "rateUpload": 0, "eta": int(left / rate) if rate else -1, "errorString": "", "error": 0,
        "downloadDir": t["downloadDir"], "addedDate": int(t["added_at"]),
        "doneDate": int(t["meta_at"] + STATE["download_seconds"]) if frac >= 1 else 0, "uploadRatio": 0.0,
    }
    return {k: full[k] for k in fields if k in full} if fields else full


def ids_of(args: dict) -> list[int]:
    ids = args.get("ids")
    if ids is None:
        return list(STATE["torrents"])
    if isinstance(ids, int):
        ids = [ids]
    out = []
    for i in ids:
        if isinstance(i, int) and i in STATE["torrents"]:
            out.append(i)
        elif isinstance(i, str) and i in STATE["by_hash"]:
            out.append(STATE["by_hash"][i])
    return out


def dispatch(method: str, args: dict) -> dict:
    if method == "session-get":
        out = {"version": STATE["version"], "rpc-version": 17, "rpc-version-minimum": 1,
               "download-dir": STATE["staging"] or "/downloads"}
        if STATE["config_dir"]:
            out["config-dir"] = STATE["config_dir"]
        return out
    if method == "session-close":
        if not STATE["ignore_close"]:     # answer first, then quit, as the daemon does
            threading.Timer(0.2, STATE["server"].shutdown).start()
        return {}
    if method == "torrent-add":
        return add_torrent(args)
    if method == "torrent-get":
        return {"torrents": [view(STATE["torrents"][i], args.get("fields", [])) for i in ids_of(args)]}
    if method == "torrent-set":
        for i in ids_of(args):
            t = STATE["torrents"][i]
            for idx in args.get("files-unwanted", []):
                if 0 <= idx < len(t["wanted"]):
                    t["wanted"][idx] = False
            for idx in args.get("files-wanted", []):
                if 0 <= idx < len(t["wanted"]):
                    t["wanted"][idx] = True
            if "labels" in args:
                t["labels"] = list(args["labels"])
        return {}
    if method in ("torrent-start", "torrent-start-now"):
        for i in ids_of(args):
            t = STATE["torrents"][i]
            if t["paused"]:
                t["paused"] = False
                # resume where it stopped
                t["meta_at"] = time.time() - t.get("frozen", 0.0) * STATE["download_seconds"]
        return {}
    if method == "torrent-stop":
        for i in ids_of(args):
            t = STATE["torrents"][i]
            t["frozen"] = progress(t)
            t["paused"] = True
        return {}
    if method == "torrent-remove":
        for i in ids_of(args):
            t = STATE["torrents"].pop(i)
            STATE["by_hash"].pop(t["hashString"], None)
            STATE["removed"].append({"id": i, "hashString": t["hashString"], "delete": bool(args.get("delete-local-data"))})
            if args.get("delete-local-data"):
                delete_files(t)
        return {}
    raise ValueError(f"method not supported: {method}")


class Handler(BaseHTTPRequestHandler):
    def log_message(self, fmt, *a):  # quiet
        pass

    def _send(self, code: int, body: bytes, headers: dict | None = None) -> None:
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        for k, v in (headers or {}).items():
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        if urllib.parse.urlsplit(self.path).path == "/state":
            snapshot = {"torrents": [view(t, []) for t in STATE["torrents"].values()], "removed": STATE["removed"]}
            self._send(200, json.dumps(snapshot, ensure_ascii=False).encode("utf-8"))
        else:
            self._send(404, b"{}")

    def do_POST(self):
        if self.headers.get("X-Transmission-Session-Id") != SESSION_ID:
            self._send(409, b"", {"X-Transmission-Session-Id": SESSION_ID})
            return
        n = int(self.headers.get("Content-Length", "0"))
        try:
            req = json.loads(self.rfile.read(n).decode("utf-8"))
            method = req.get("method", "")
            args = req.get("arguments", {}) or {}
            result = dispatch(method, args)
            summary = {k: v for k, v in args.items() if k in ("ids", "filename", "files-unwanted", "paused", "labels",
                                                               "delete-local-data")}
            if "metainfo" in args:
                summary["metainfo"] = f"<{len(args['metainfo'])} b64 chars>"
            if method != "torrent-get":
                print(f"[fake_transmission] {method} {json.dumps(summary, ensure_ascii=False)} -> "
                      f"{json.dumps(result, ensure_ascii=False)[:160]}", file=sys.stderr, flush=True)
            body = {"result": "success", "arguments": result}
        except Exception as e:  # noqa: BLE001
            print(f"[fake_transmission] error: {e}", file=sys.stderr, flush=True)
            body = {"result": str(e), "arguments": {}}
        self._send(200, json.dumps(body, ensure_ascii=False).encode("utf-8"))


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--port", type=int, default=9091)
    ap.add_argument("--fixture", help="JSON-lines file giving file lists for magnets")
    ap.add_argument("--metadata-delay", type=float, default=2.0)
    ap.add_argument("--download-seconds", type=float, default=40.0)
    ap.add_argument("--staging", help="write the files here when a download completes")
    # as the daemon of magnetifier's own Transmission
    ap.add_argument("--config-dir", help="take rpc-port and download-dir from settings.json here")
    ap.add_argument("--foreground", action="store_true", help="accepted, as the daemon's")
    ap.add_argument("--log-level", help="accepted, as the daemon's")
    ap.add_argument("--version", action="store_true", help="say which version it is, like transmission-daemon")
    ap.add_argument("--fake-version", default="", help="the version it claims (default: magnetifier's pinned one)")
    ap.add_argument("--ignore-close", action="store_true", help="answer session-close without quitting")
    ap.add_argument("--die-after", type=float, default=0.0, help="quit with exit code 5 after this many seconds")
    args = ap.parse_args()
    for stream in (sys.stdout, sys.stderr):          # torrent names on a cp1252 console
        stream.reconfigure(encoding="utf-8", errors="replace")
    if args.version or args.config_dir:
        if args.fake_version:
            pinned = args.fake_version
        else:
            sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
            from own_transmission import VERSION as pinned
        STATE["version"] = f"{pinned} (fake)"
        if args.version:
            print(f"transmission-daemon {STATE['version']}", file=sys.stderr)
            return 0
    STATE["metadata_delay"] = args.metadata_delay
    STATE["download_seconds"] = args.download_seconds
    STATE["ignore_close"] = args.ignore_close
    if args.config_dir:
        settings = json.loads((Path(args.config_dir) / "settings.json").read_text(encoding="utf-8"))
        args.port = int(settings["rpc-port"])
        args.staging = settings.get("download-dir") or args.staging
        STATE["config_dir"] = args.config_dir
    if args.die_after:
        threading.Timer(args.die_after, lambda: os._exit(5)).start()
    if args.staging:
        STATE["staging"] = str(Path(args.staging).resolve())
        Path(STATE["staging"]).mkdir(parents=True, exist_ok=True)
    if args.fixture:
        with open(args.fixture, "r", encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                t = bc.summary_to_torrent(json.loads(line))
                STATE["fixture"][t.infohash] = {"name": t.name, "files": t.files}
                STATE["fixture_by_name"][t.name] = STATE["fixture"][t.infohash]   # for randomised hashes
    srv = ThreadingHTTPServer(("127.0.0.1", args.port), Handler)
    STATE["server"] = srv
    print(f"[fake_transmission] listening on http://127.0.0.1:{args.port}/transmission/rpc "
          f"(metadata after {args.metadata_delay}s, download {args.download_seconds}s, "
          f"{len(STATE['fixture'])} fixture hashes, staging {STATE['staging'] or 'none'})", file=sys.stderr, flush=True)
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
    return 0


if __name__ == "__main__":
    sys.exit(main())
