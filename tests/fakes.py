"""Helpers shared by the tests: an in-process Transmission that remembers
every call, configs and engines built in a temp folder, fixtures and metainfo."""
from __future__ import annotations

import base64
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import config  # noqa: E402
import magnetifier as mg  # noqa: E402
from bencode import bencode, summary_to_torrent, torrent_from_bytes, torrent_from_magnet  # noqa: E402
from matching import Torrent  # noqa: E402
from store import Store  # noqa: E402
from transmission import TransmissionError  # noqa: E402

FIXTURES = ROOT / "fixtures" / "sample.jsonl"


def load_fixtures() -> dict[str, Torrent]:
    """The fixture torrents by the last two characters of their hash."""
    out = {}
    with open(FIXTURES, "r", encoding="utf-8") as f:
        for line in f:
            if line.strip():
                t = summary_to_torrent(json.loads(line))
                out[t.infohash[-2:]] = t
    return out


def make_metainfo(name: str, files: list[tuple[str, int]]) -> tuple[Torrent, bytes]:
    """A minimal .torrent for a name and a file list; the Torrent carries the real infohash."""
    if len(files) == 1 and files[0][0] == name:
        info = {b"name": name.encode(), b"piece length": 16384, b"pieces": b"\0" * 20, b"length": files[0][1]}
    else:
        entries = []
        for p, s in files:
            e = {b"length": s, b"path": [c.encode() for c in p.split("/")]}
            if p.startswith(".pad/"):
                e[b"attr"] = b"p"
            entries.append(e)
        info = {b"name": name.encode(), b"piece length": 16384, b"pieces": b"\0" * 20, b"files": entries}
    raw = bencode({b"announce": b"udp://tracker.invalid:1", b"info": info})
    return torrent_from_bytes(raw), raw


def tr_names(name: str, files: list[tuple[str, int]]) -> list[tuple[str, int]]:
    """File names as Transmission reports them: under a folder named after the
    torrent, except for a single-file torrent."""
    if len(files) == 1 and files[0][0] == name:
        return list(files)
    return [(f"{name}/{p}", s) for p, s in files]


class FakeTransmission:
    """The methods of transmission.Transmission that magnetifier uses, in memory."""

    def __init__(self, download_dir: str = "/downloads", fail: bool = False):
        self.download_dir = download_dir
        self.fail = fail
        self.torrents: dict[int, dict] = {}
        self.calls: list[tuple] = []
        self.next_id = 1

    def _check(self) -> None:
        if self.fail:
            raise TransmissionError("fake: refused")

    def add(self, *, magnet=None, metainfo_b64=None, download_dir="", labels=(), paused=False):
        self._check()
        if metainfo_b64:
            t = torrent_from_bytes(base64.b64decode(metainfo_b64))
            files, meta = tr_names(t.name, t.files), True
        else:
            t = torrent_from_magnet(magnet)
            files, meta = [], False
        self.calls.append(("add", t.infohash, bool(metainfo_b64), paused, list(labels), download_dir))
        for tid, x in self.torrents.items():
            if x["hash"] == t.infohash:
                return tid, True
        tid = self.next_id
        self.next_id += 1
        self.torrents[tid] = {"id": tid, "hash": t.infohash, "name": t.name, "files": files, "metadata": meta,
                              "wanted": [True] * len(files), "paused": paused, "percent": 0.0,
                              "labels": list(labels), "downloadDir": download_dir or self.download_dir,
                              "finished": False}
        return tid, False

    def give_metadata(self, tid: int, name: str, files: list[tuple[str, int]]) -> None:
        t = self.torrents[tid]
        t["name"] = name
        t["files"] = tr_names(name, files)
        t["wanted"] = [True] * len(t["files"])
        t["metadata"] = True

    def progress(self, tid: int, percent: float) -> None:
        self.torrents[tid]["percent"] = percent

    def renumber(self, mapping: dict[int, int]) -> None:
        """Pretends Transmission restarted and numbered its torrents anew (old id -> new id)."""
        self.torrents = {mapping.get(tid, tid): dict(t, id=mapping.get(tid, tid)) for tid, t in self.torrents.items()}

    def get(self, ids, fields):
        self._check()
        out = []
        for tid, t in list(self.torrents.items()):
            if ids is not None and tid not in ids and t["hash"] not in ids:
                continue
            status = 0 if t["paused"] else 3 if t.get("queued") else (6 if t["percent"] >= 1 else 4)
            has = t["metadata"]
            out.append({
                "id": tid, "hashString": t["hash"], "name": t["name"], "percentDone": t["percent"],
                "status": status, "isFinished": t["finished"], "leftUntilDone": 0, "rateDownload": 0,
                "rateUpload": 0, "eta": -1, "error": 0, "errorString": "", "uploadRatio": 0.0,
                "metadataPercentComplete": 1.0 if has else 0.0,
                "files": [{"name": n, "length": s, "bytesCompleted": int(s * t["percent"])}
                          for n, s in t["files"]] if has else [],
                "wanted": list(t["wanted"]) if has else [], "downloadDir": t["downloadDir"], "doneDate": 0,
                "labels": t["labels"],
                "sizeWhenDone": sum(s for (_, s), w in zip(t["files"], t["wanted"]) if w),
            })
        return out

    def set(self, ids, **kw):
        self._check()
        self.calls.append(("set", list(ids), kw))
        for tid in ids:
            t = self.torrents[tid]
            for i in kw.get("files-unwanted", []):
                t["wanted"][i] = False
            for i in kw.get("files-wanted", []):
                t["wanted"][i] = True

    def start(self, ids):
        self._check()
        self.calls.append(("start", list(ids)))
        for tid in ids:
            self.torrents[tid]["paused"] = False

    def stop(self, ids):
        self._check()
        self.calls.append(("stop", list(ids)))
        for tid in ids:
            self.torrents[tid]["paused"] = True

    def remove(self, ids, delete_data=False):
        self._check()
        self.calls.append(("remove", list(ids), bool(delete_data)))
        for tid in ids:
            self.torrents.pop(tid, None)

    def session(self):
        self._check()
        return {"version": "fake 0.2", "rpc-version": 17, "download-dir": self.download_dir}

    def of_kind(self, kind: str) -> list[tuple]:
        return [c for c in self.calls if c[0] == kind]


def make_config(folder: Path | str, rules: list[dict], defaults: dict | None = None, **sections) -> config.Config:
    """A rules.toml in `folder` with the shipped blacklist, these rules and any
    section overrides, e.g. downloads={"max_active": 1}."""
    cfg = config.new_config(Path(folder) / "rules.toml")
    cfg.defaults = dict(defaults or {})
    cfg.raw_rules = [dict(r) for r in rules]
    for name, values in sections.items():
        cfg.section(name).update(values)
    config.save_config(cfg)
    return cfg


def make_engine(cfg: config.Config, tr: FakeTransmission | None = None, dry: bool = False) -> mg.Engine:
    store = Store(":memory:")
    log = mg.Log(quiet=True)
    pusher = mg.Pusher(tr, store, log, lambda: cfg) if tr is not None else None
    return mg.Engine(cfg, store, log, pusher, dry=dry)


def force_tick(engine: mg.Engine) -> None:
    """A tick that polls Transmission whatever the interval."""
    if engine.pusher:
        engine.pusher.last_poll = 0.0
    engine.tick()
