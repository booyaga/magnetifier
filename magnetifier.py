#!/usr/bin/env python3
"""magnetifier: a standing search over the BitTorrent DHT.

magnetifier = magnifier (the detective) + magnet (the torrent).

Its own crawler walks the DHT and fetches the metadata of what it finds (or
an outside feed such as magnetico supplies it); every torrent seen is kept
in a SQLite store; the global blacklist and the rules in rules.toml decide;
matches go to Transmission with only the wanted files selected; when a
download is done the files are moved where they belong, archives are
extracted, and the torrent and its leftovers are removed. A web page shows
and edits all of it.

Python 3.11 or newer, standard library only (pyzmq only for a magnetico feed).

    python magnetifier.py check
    python magnetifier.py run [--dry-run] [--no-crawler] [--source zmq://127.0.0.1:5555]
    python magnetifier.py replay capture.jsonl [--push]
    python magnetifier.py inject <magnet | infohash | file.torrent | JSON line> [--push]
    python magnetifier.py rerun <rule> [--push]
    python magnetifier.py apply [--push]        # all rules over the untried history
    python magnetifier.py reset [--apply]       # clear the tried flags
    python magnetifier.py stats
    python magnetifier.py backup [--to DIR] [--keep 5]   # a checked copy of the store, safe while run runs
    python magnetifier.py find [words ...] [--files] [--rule R] [--type jpg] [--label relevant] ...
    python magnetifier.py find --same-files <infohash>      # renamed re-uploads: the same file sizes
    python magnetifier.py versions [rule]       # every rule version kept, with what it decided
    python magnetifier.py label <infohash> relevant|irrelevant|clear [--rule R] [--note TEXT]
    python magnetifier.py score [rule]          # the rules against the labels
    python magnetifier.py hook <hook> <magnet | infohash | file.torrent | JSON line> [--rule R]
    python magnetifier.py probe-plan <infohash | file.torrent> [--max-file-size 8M] [--type nfo,jpg] [--budget 64M]
    python magnetifier.py transmission install [--force]   # magnetifier's own Transmission, pinned (own_transmission.py)
    python magnetifier.py transmission status

Every capability is a command first; the page, the hooks and any agent
build on these and on the store, never the other way round (AGENTS.md).
"""
from __future__ import annotations

import argparse
import base64
import json
import os
import queue
import re
import shutil
import sqlite3
import sys
import threading
import time
from collections import Counter, deque
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable, Iterable, Iterator

import tomllib

from bencode import (BencodeError, make_magnet, summary_to_torrent, torrent_from_any,  # noqa: F401
                     torrent_from_bytes, torrent_from_file, torrent_from_magnet)
from config import (SECTIONS, Config, check_section, clean_rule, compile_rules, load_config,  # noqa: F401
                    new_config, save_config)
from crawler import Crawler
from hookrun import HOOK_POINTS, HookResult, HookWorker, hook_argv, make_payload, run_hook
from matching import (MANUAL_RULE, FileCheck, Match, Rule, Torrent, check_files, evaluate, first_match, human,
                      parse_size)
import own_transmission
from own_transmission import OwnTransmission, OwnTransmissionError
from post import PostJob, PostWorker
from probe import info_dict, plan_probe
from store import (ACTIVE, ALL_DECISIONS, IN_TRANSMISSION, UNTRIED, WAKE_FROM, KnownHashes, Store,  # noqa: F401
                   Stored, sizes_hash)
from transmission import Transmission, TransmissionError

__version__ = "0.5.1"

# Decisions for which a torrent's info dict is kept in the store (a rule took it).
KEEP_INFO = {"pending", "queued", "waiting", "judging"}
# What _decide gives a match a rule is about to take (or would, in a dry run).
TAKING = KEEP_INFO | {"dry"}
REFETCH_TIMEOUT = 15.0      # seconds to look for a dropped info dict in the DHT before using a magnet

TR_FIELDS = ["id", "name", "hashString", "percentDone", "status", "isFinished", "leftUntilDone", "rateDownload",
             "error", "errorString", "metadataPercentComplete", "files", "wanted", "downloadDir", "doneDate"]


# --------------------------------------------------------------------------
# Log: one JSON line per event
# --------------------------------------------------------------------------

LOG_MAX_BYTES = 50 << 20    # the log file rotates at this size ...
LOG_KEEP = 3                # ... and this many old ones are kept (log.1 the newest)


class Log:
    """One JSON line per event on stdout and, when a path is set, in that file.
    The file rotates by size: past max_bytes it becomes path.1 (path.1 becomes
    path.2, and so on) and the oldest beyond keep goes."""

    def __init__(self, path: str = "", quiet: bool = False, max_bytes: int = LOG_MAX_BYTES, keep: int = LOG_KEEP):
        self.path = path
        self.f = open(path, "a", encoding="utf-8") if path else None
        self.quiet = quiet
        self.max_bytes = max_bytes
        self.keep = max(1, keep)
        self.rotate_at = max_bytes
        self.lock = threading.Lock()

    def event(self, ev: str, **kw) -> None:
        rec = {"t": datetime.now(timezone.utc).isoformat(timespec="seconds"), "ev": ev, **kw}
        line = json.dumps(rec, ensure_ascii=False, default=str)
        with self.lock:
            if not self.quiet:
                print(line, flush=True)
            if self.f:
                self.f.write(line + "\n")
                self.f.flush()
                if self.max_bytes > 0 and self.f.tell() >= self.rotate_at:
                    self._rotate()

    def _rotate(self) -> None:
        """Runs after the line that crossed the limit, so every line stays whole
        in one file. On Windows a file another program holds open cannot be
        renamed: then writing goes on in the same file, and the next try comes
        after another MiB."""
        size = self.f.tell()
        self.f.close()
        try:
            for i in range(self.keep - 1, 0, -1):
                if os.path.exists(f"{self.path}.{i}"):
                    os.replace(f"{self.path}.{i}", f"{self.path}.{i + 1}")
            os.replace(self.path, f"{self.path}.1")
            self.rotate_at = self.max_bytes
        except OSError as e:
            self.rotate_at = size + (1 << 20)
            print(f"[magnetifier] could not rotate {self.path}: {e}", file=sys.stderr)
        try:
            self.f = open(self.path, "a", encoding="utf-8")
        except OSError as e:
            self.f = None
            print(f"[magnetifier] stopped writing {self.path}: {e}; events still go to stdout", file=sys.stderr)

    def close(self) -> None:
        with self.lock:
            if self.f:
                self.f.close()
                self.f = None


# --------------------------------------------------------------------------
# Pusher: hands matches to Transmission, watches them, starts post-processing
# --------------------------------------------------------------------------

def narrow(fc: FileCheck, files: list[tuple[str, int]], name: str, only: frozenset[str]) -> FileCheck:
    """A hook's wanted list applied to a rule's file selection: the files both
    want. Transmission names the files of a multi-file torrent "name/path"; the
    crawler's list (which the hook saw) has "path"."""
    def rel(p: str) -> str:
        return p[len(name) + 1:] if name and p.startswith(name + "/") else p
    keep = [i for i in fc.wanted if rel(files[i][0]) in only or files[i][0] in only]
    if not keep:
        return FileCheck(False, "the hook wanted none of the files the rule takes", [], 0, fc.total_bytes, fc.nfiles)
    return FileCheck(True, "", keep, sum(files[i][1] for i in keep), fc.total_bytes, fc.nfiles)

@dataclass
class Watched:
    torrent: Torrent
    rule: Rule
    phase: str                 # pending (magnet, no metadata yet) | download | done
    deadline: float = 0.0      # monotonic: when a pending magnet gives up
    last_change: float = 0.0   # monotonic: when progress last moved
    percent: float = 0.0
    done_at: float = 0.0       # wall clock
    posted: bool = False
    only: frozenset[str] | None = None   # a hook narrowed the selection to these paths
    in_queue: bool = False     # waits in Transmission's own download queue (logged once)


class Pusher:
    def __init__(self, tr: Transmission, store: Store, log: Log, cfg_get: Callable[[], Config]):
        self.tr = tr
        self.store = store
        self.log = log
        self.cfg_get = cfg_get
        self.watched: dict[int, Watched] = {}
        self.counts: Counter = Counter()
        self.post: PostWorker | None = None
        self.last_poll = 0.0
        self.last_error = ""

    @property
    def active(self) -> int:
        return len(self.watched)

    def resume(self, rules_by_name: dict[str, Rule]) -> int:
        """Re-tracks what an earlier run left in Transmission."""
        n = 0
        now = time.monotonic()
        for row in self.store.active():
            rule = rules_by_name.get(row["rule"] or "") or MANUAL_RULE
            t = self.store.get(row["infohash"])
            if t is None:
                continue
            phase = row["decision"]
            self.watched[int(row["tr_id"])] = Watched(
                t.torrent, rule, phase, deadline=now + float(self.cfg_get().downloads["metadata_timeout"]),
                last_change=now, done_at=float(row["done_at"] or time.time()))
            n += 1
        return n

    def push(self, torrent: Torrent, match: Match, metainfo: bytes | None = None) -> str:
        """Adds the torrent. With the metainfo the file selection is made before
        anything downloads; with a magnet it is made when the metadata arrives
        (tick). Returns the decision stored."""
        rule = match.rule
        labels = [rule.label] if rule.label else []
        cfg = self.cfg_get()
        staging = cfg.transmission.get("staging_dir", "")
        if staging and cfg.transmission.get("own"):
            staging = cfg.resolve(staging)    # our own daemon runs here: relative to rules.toml, like every path
        now = time.monotonic()
        try:
            if metainfo is not None:
                tid, dup = self.tr.add(metainfo_b64=base64.b64encode(metainfo).decode(),
                                       download_dir=staging, labels=labels, paused=True)
                if dup:
                    return self._dup(torrent, rule, tid)
                t = self.tr.get([tid], ["id", "files"])
                files = [(f["name"], int(f["length"])) for f in (t[0].get("files") if t else [])]
                return self._select(tid, torrent, rule, files, start=True, only=match.only)
            tid, dup = self.tr.add(magnet=make_magnet(torrent.infohash, torrent.name),
                                   download_dir=staging, labels=labels, paused=False)
            if dup:
                return self._dup(torrent, rule, tid)
            self.watched[tid] = Watched(torrent, rule, "pending",
                                        deadline=now + float(self.cfg_get().downloads["metadata_timeout"]),
                                        last_change=now, only=match.only)
            self.store.set_decision(torrent.infohash, "pending", tr_id=tid, rule=rule.name)
            self.log.event("added", hash=torrent.infohash, name=torrent.name, rule=rule.name, tr_id=tid)
            return "pending"
        except TransmissionError as e:
            self.counts["error"] += 1
            self.last_error = str(e)
            self.store.set_decision(torrent.infohash, "error", rule=rule.name, note=str(e))
            self.log.event("error", hash=torrent.infohash, name=torrent.name, rule=rule.name, error=str(e))
            return "error"

    def _dup(self, torrent: Torrent, rule: Rule, tid: int) -> str:
        self.counts["dup"] += 1
        self.store.set_decision(torrent.infohash, "dup", tr_id=tid, rule=rule.name)
        self.log.event("dup", hash=torrent.infohash, name=torrent.name, rule=rule.name, tr_id=tid)
        return "dup"

    def _select(self, tid: int, torrent: Torrent, rule: Rule, files: list[tuple[str, int]], start: bool,
                only: frozenset[str] | None = None) -> str:
        fc = check_files(rule, files, self.cfg_get().bl)
        if fc.ok and only is not None:
            fc = narrow(fc, files, torrent.name, only)
        if not fc.ok:
            self.tr.remove([tid], delete_data=True)
            self.counts["rejected"] += 1
            self.watched.pop(tid, None)
            self.store.set_decision(torrent.infohash, "rejected", tr_id=tid, rule=rule.name, note=fc.reason)
            self.log.event("rejected", hash=torrent.infohash, name=torrent.name, rule=rule.name,
                           tr_id=tid, reason=fc.reason)
            return "rejected"
        wanted = set(fc.wanted)
        unwanted = [i for i in range(len(files)) if i not in wanted]
        if unwanted:
            self.tr.set([tid], **{"files-unwanted": unwanted})
        if start:
            self.tr.start([tid])
        now = time.monotonic()
        self.watched[tid] = Watched(torrent, rule, "download", last_change=now)
        self.counts["download"] += 1
        self.store.set_files(torrent.infohash, files)
        self.store.set_decision(torrent.infohash, "download", tr_id=tid, rule=rule.name)
        self.log.event("selected", hash=torrent.infohash, name=torrent.name, rule=rule.name, tr_id=tid,
                       wanted=len(fc.wanted), unwanted=len(unwanted), wanted_bytes=fc.wanted_bytes,
                       total_bytes=fc.total_bytes)
        return "download"

    def tick(self) -> None:
        """Polls Transmission: metadata of pending magnets, progress, stalls,
        completion, and when to hand a finished download to post-processing."""
        if not self.watched:
            return
        d = self.cfg_get().downloads
        now = time.monotonic()
        interval = 1.0 if any(w.phase == "pending" for w in self.watched.values()) else float(d["poll_interval"])
        if now - self.last_poll < interval:
            return
        self.last_poll = now
        try:
            rows = self.tr.get([w.torrent.infohash for w in self.watched.values()], TR_FIELDS)
            self.last_error = ""
        except TransmissionError as e:
            self.last_error = str(e)
            self.log.event("error", where="tick", error=str(e))
            return
        by_hash = {str(t.get("hashString") or "").lower(): t for t in rows}
        self._renumber(by_hash)
        for tid in list(self.watched):
            w = self.watched.get(tid)
            if w is None:
                continue
            t = by_hash.get(w.torrent.infohash.lower())
            if t is None:
                self._mark_gone(tid, w)
                del self.watched[tid]
                continue
            try:
                if w.phase == "pending":
                    self._tick_pending(tid, w, t, now)
                elif w.phase == "download":
                    self._tick_download(tid, w, t, now, d)
                if w.phase == "done" and not w.posted:
                    self._tick_done(tid, w, t, d)
            except TransmissionError as e:
                self.last_error = str(e)
                self.log.event("error", hash=w.torrent.infohash, name=w.torrent.name, tr_id=tid, error=str(e))

    def _mark_gone(self, tid: int, w: Watched) -> None:
        """Transmission no longer has it (someone removed it there). The caller drops it from the watch list."""
        self.counts["gone"] += 1
        self.store.set_decision(w.torrent.infohash, "gone", rule=w.rule.name)
        self.log.event("gone", hash=w.torrent.infohash, name=w.torrent.name, rule=w.rule.name, tr_id=tid)

    def _renumber(self, by_hash: dict[str, dict]) -> None:
        """Transmission numbers its torrents per session, so after it restarts a torrent we
        watch can carry a new id. Re-keys the watch list by what Transmission reports now;
        the torrents are matched by infohash."""
        moves = {}
        for tid, w in self.watched.items():
            t = by_hash.get(w.torrent.infohash.lower())
            if t is not None and int(t["id"]) != tid:
                moves[tid] = int(t["id"])
        if not moves:
            return
        kept = {moves[tid]: w for tid, w in self.watched.items() if tid in moves}
        gone = []
        for tid, w in self.watched.items():
            if tid in moves:
                continue
            if tid in kept:         # its old number now belongs to a live torrent: it is not in Transmission
                gone.append((tid, w))
            else:
                kept[tid] = w
        self.watched = kept
        for old, new in moves.items():
            w = kept[new]
            self.store.set_tr_id(w.torrent.infohash, new)
            self.log.event("renumbered", hash=w.torrent.infohash, name=w.torrent.name, old_tr_id=old, tr_id=new)
        for tid, w in gone:
            self._mark_gone(tid, w)

    def _tick_pending(self, tid: int, w: Watched, t: dict, now: float) -> None:
        if float(t.get("metadataPercentComplete", 0)) >= 1 and t.get("files"):
            files = [(f["name"], int(f["length"])) for f in t["files"]]
            self._select(tid, w.torrent, w.rule, files, start=False, only=w.only)
        elif now > w.deadline:
            self.counts["nometa"] += 1
            self.tr.remove([tid], delete_data=True)
            self.store.set_decision(w.torrent.infohash, "nometa", rule=w.rule.name)
            self.log.event("metadata-timeout", hash=w.torrent.infohash, name=w.torrent.name,
                           rule=w.rule.name, tr_id=tid)
            del self.watched[tid]

    def _tick_download(self, tid: int, w: Watched, t: dict, now: float, d: dict) -> None:
        pct = float(t.get("percentDone") or 0.0)
        status = int(t.get("status", 4))
        if pct > w.percent + 1e-9:
            w.percent = pct
            w.last_change = now
        if pct >= 1.0 and status not in (1, 2):
            w.phase = "done"
            w.done_at = time.time()
            self.counts["done"] += 1
            self.store.set_decision(w.torrent.infohash, "done", rule=w.rule.name)
            self.log.event("done", hash=w.torrent.infohash, name=w.torrent.name, rule=w.rule.name, tr_id=tid)
            return
        if status in (1, 2, 3):
            # Checking its data (1, 2) or held in Transmission's own download queue (3): that is no
            # stall, so the timer starts again from when Transmission lets it download.
            w.last_change = now
            if status == 3 and not w.in_queue:
                w.in_queue = True
                self.log.event("transmission-queue", hash=w.torrent.infohash, name=w.torrent.name,
                               rule=w.rule.name, tr_id=tid)
            return
        w.in_queue = False
        stall = float(d.get("stall_hours") or 0) * 3600
        if stall > 0 and now - w.last_change > stall:
            self.counts["stalled"] += 1
            self.tr.remove([tid], delete_data=True)
            self.store.set_decision(w.torrent.infohash, "stalled", rule=w.rule.name,
                                    note=f"no progress for {d['stall_hours']} h at {int(pct * 100)}%")
            self.log.event("stalled", hash=w.torrent.infohash, name=w.torrent.name, rule=w.rule.name,
                           tr_id=tid, percent=pct)
            del self.watched[tid]

    def _tick_done(self, tid: int, w: Watched, t: dict, d: dict) -> None:
        when = str(d.get("when_done") or "move")
        seed_hours = float(d.get("seed_hours") or 0)
        ready = (when == "move" or bool(t.get("isFinished")) or int(t.get("status", 0)) == 0
                 or (seed_hours > 0 and time.time() - w.done_at > seed_hours * 3600))
        if not ready:
            return
        w.posted = True
        try:
            self.tr.stop([tid])
        except TransmissionError as e:
            self.log.event("error", where="stop", tr_id=tid, error=str(e))
        files = [(f["name"], int(f["length"])) for f in t.get("files") or []]
        flags = t.get("wanted") or []
        wanted = [i for i, x in enumerate(flags) if x] if flags else list(range(len(files)))
        job = PostJob(w.torrent.infohash, w.torrent.name, tid, None if w.rule is MANUAL_RULE else w.rule,
                      files, wanted, str(t.get("downloadDir") or ""))
        self.log.event("post-start", hash=w.torrent.infohash, name=w.torrent.name, tr_id=tid, files=len(wanted))
        if self.post is None:
            self.post_done(job, {"ok": True, "note": "no post-processing worker", "moved": [], "extracted": [],
                                 "deleted": [], "errors": [], "removed": False, "cleaned": False, "mode": "none"})
        else:
            cfg = self.cfg_get()
            self.post.submit(job, cfg.downloads, cfg.transmission, cfg.hooks, str(cfg.path.parent))

    def post_done(self, job: PostJob, res: dict) -> None:
        """Called (under the engine lock) when post-processing of a job ended."""
        decision = "rejected" if res.get("rejected") else "finished" if res.get("ok") else "post-failed"
        note = res.get("note") or ("; ".join(res.get("errors") or [])[:300] or None)
        self.store.set_decision(job.infohash, decision, note=note, post=res)
        self.watched.pop(job.tr_id, None)
        self.counts[decision] += 1
        self.log.event("post-done", hash=job.infohash, name=job.name, decision=decision, moved=len(res.get("moved") or []),
                       extracted=len(res.get("extracted") or []), errors=(res.get("errors") or [])[:5])
        self.store.maybe_commit(force=True)


# --------------------------------------------------------------------------
# Engine: the loop
# --------------------------------------------------------------------------

class Engine:
    def __init__(self, cfg: Config, store: Store, log: Log, pusher: Pusher | None,
                 dry: bool = False, log_all: bool = False, defer: bool = False):
        self.cfg = cfg
        self.rules = cfg.rules
        self.store = store
        self.log = log
        self.pusher = pusher
        if pusher is not None:
            pusher.cfg_get = lambda: self.cfg
        # defer: a match to be taken waits in the store as "waiting", and run pushes it. The push
        # commands do this with magnetifier's own Transmission, which runs only while run runs.
        self.defer = defer and pusher is None and not dry
        self.dry = dry or (pusher is None and not self.defer)
        self.log_all = log_all
        self.counts: Counter = Counter()
        self.lock = threading.RLock()          # the web page's threads take it around store/pusher use
        self.feed: deque = deque(maxlen=300)   # the newest torrents seen, for the live feed
        self.seconds: deque = deque(maxlen=900)  # [second, seen, matched] per second, for rates
        self.started = time.time()
        self.rules_error = ""
        self.source = ""
        self.events: queue.Queue = queue.Queue()
        self.crawler: Crawler | None = None
        self.known: KnownHashes | None = None
        self.post: PostWorker | None = None
        self.hooks = HookWorker(self.hook_done, log.event)    # before_download hooks, off the lock
        self.threads: list[threading.Thread] = []
        self._stop = threading.Event()
        self._last_prune = time.monotonic()
        store.note_rules(self.rules)

    # -- rates ------------------------------------------------------------

    def _bump(self, idx: int) -> None:
        sec = int(time.monotonic())
        if not self.seconds or self.seconds[-1][0] != sec:
            self.seconds.append([sec, 0, 0])
        self.seconds[-1][idx] += 1

    def rate_per_min(self, idx: int, window: int = 60) -> float:
        cutoff = int(time.monotonic()) - window
        return sum(s[idx] for s in self.seconds if s[0] > cutoff) * (60.0 / window)

    # -- the decision for one torrent --------------------------------------

    def max_active_reached(self) -> bool:
        m = int(self.cfg.downloads.get("max_active") or 0)
        return m > 0 and self.pusher is not None and self.pusher.active >= m

    def _decide(self, match: Match | None) -> str:
        if match is None:
            return "none"
        if match.rule.action == "log":
            return "log"
        if not self.dry and hook_argv("before_download", match.rule, self.cfg.hooks):
            return "judging"                  # the hook decides; hook_done takes it from there
        return self._decide_taken(match)

    def _decide_taken(self, match: Match) -> str:
        """What happens to a match that is to be taken (no hook, or the hook said yes)."""
        if match.rule.ask:
            return "queued"
        if self.dry:
            return "dry"
        if self.defer or self.max_active_reached():
            return "waiting"
        return "pending"

    def _reupload(self, torrent: Torrent, decision: str) -> str:
        """For a match about to be taken: a note naming an earlier copy of the
        same files (store.sizes_hash) that was taken already; "" if none."""
        if decision not in TAKING:
            return ""
        copy = self.store.same_files(torrent)
        return f"same files as {copy['name']!r} ({copy['decision']}), {copy['infohash']}" if copy else ""

    def handle(self, torrent: Torrent, metainfo: bytes | None = None) -> str:
        with self.lock:
            self.counts["seen"] += 1
            self._bump(1)
            hit = self.cfg.bl.check(torrent)
            match = None if hit else first_match(self.rules, torrent, self.cfg.bl)
            decision = "blocked" if hit else self._decide(match)
            note = hit or self._reupload(torrent, decision) or None
            if note and not hit:
                decision = "reupload"
            rule_name = match.rule.name if match else None
            # The info dict (with every piece hash, ~60 KB) is kept only for torrents a rule takes;
            # a later rule that takes an old torrent fetches it again (see metainfo_for).
            keep = metainfo if decision in KEEP_INFO else None
            if not self.store.insert(torrent, rule_name, decision, info=keep, note=note,
                                     version=match.rule.version if match else None):
                self.counts["repeat"] += 1
                return "repeat"
            self.counts["new"] += 1
            entry = {"t": int(time.time()), "hash": torrent.infohash, "name": "" if hit else torrent.name,
                     "size": torrent.total_size(), "files": len(torrent.real_files()),
                     "rule": rule_name, "decision": decision, "blocked": hit}
            self.feed.append(entry)
            if hit:
                self.counts["blocked"] += 1
                if self.log_all:
                    self.log.event("blocked", hash=torrent.infohash, term=hit)
                return "blocked"
            if match is None:
                if self.log_all:
                    self.log.event("seen", hash=torrent.infohash, name=torrent.name,
                                   files=entry["files"], size=entry["size"])
                return "none"
            self.counts["matched"] += 1
            self._bump(2)
            if decision == "pending":
                entry["decision"] = self.pusher.push(torrent, match, metainfo)   # the pusher counts its outcomes
                return entry["decision"]
            if decision == "judging":
                self._submit_judging(torrent.infohash)
            fc = match.files
            self.log.event("match", hash=torrent.infohash, name=torrent.name, rule=rule_name, decision=decision,
                           wanted=len(fc.wanted) if fc else None, files=fc.nfiles if fc else None,
                           wanted_bytes=fc.wanted_bytes if fc else None, total_bytes=fc.total_bytes if fc else None,
                           version=match.rule.version, note=note)
            self.counts[decision] += 1
            return decision

    def emit(self, kind: str, *args) -> None:
        """Thread-safe entry for the crawler and the feed threads."""
        self.events.put((kind, args))

    def _event(self, kind: str, args: tuple) -> None:
        if kind == "torrent":
            torrent, metainfo = args
            self.handle(torrent, metainfo)
        elif kind == "attempt":
            with self.lock:
                self.store.seen_attempt(args[0], bool(args[1]))
        elif kind == "wake":
            self.wake(args[0])

    def wake(self, infohash: str) -> str:
        """Our crawler saw a torrent again that failed for want of peers
        (nometa, stalled): it may have peers now. Its rule takes it as a fresh
        match (a hook or "ask" decides again), at most [downloads] wake times.
        Returns the new decision, or "" when it stays as it is."""
        with self.lock:
            stored = self.store.get(infohash)
            limit = int(self.cfg.downloads.get("wake") or 0)
            if stored is None or stored.decision not in WAKE_FROM or stored.wakes >= limit or self.dry:
                return ""
            t = stored.torrent
            rule = self.cfg.rules_by_name.get(stored.rule or "")
            if rule is None or not rule.enabled or rule.action != "download" or self.cfg.bl.check(t):
                return ""
            m, _ = evaluate(rule, t, self.cfg.bl)
            if m is None or self.store.same_files(t):        # no longer matches, or another copy was taken
                return ""
            n = self.store.add_wake(infohash)
            decision = self._decide(m)
            self.store.set_decision(infohash, decision, rule=rule.name, version=rule.version,
                                    note=f"seen in the DHT again (wake {n} of {limit})")
            self.counts["woken"] += 1
            if decision == "pending":
                decision = self.pusher.push(t, m, stored.info)
            else:
                self.counts[decision] += 1
                if decision == "judging":
                    self._submit_judging(infohash)
            self.log.event("woken", hash=infohash, name=t.name, rule=rule.name, was=stored.decision, wake=n,
                           decision=decision)
            self.store.maybe_commit(force=True)
            return decision

    def drain(self, limit: int = 500) -> int:
        n = 0
        while n < limit:
            try:
                kind, args = self.events.get_nowait()
            except queue.Empty:
                break
            self._event(kind, args)
            n += 1
        return n

    # -- the periodic tick ---------------------------------------------------

    def tick(self) -> None:
        with self.lock:
            if self.pusher:
                self.pusher.tick()
                self._promote_waiting()
            self.store.maybe_commit()
            now = time.monotonic()
            if now - self._last_prune > 3600:
                self._last_prune = now
                n = self.store.prune(int(self.cfg.magnetifier.get("history_days") or 0))
                if n:
                    self.log.event("pruned", rows=n)
        self.reload_if_changed()

    def _promote_waiting(self) -> None:
        """Pushes matches that waited for a free download slot."""
        if self.pusher is None or self.dry:
            return
        guard = 0
        while not self.max_active_reached() and guard < 20:
            guard += 1
            rows = self.store.waiting(1)
            if not rows:
                return
            h = rows[0]["infohash"]
            stored = self.store.get(h)
            rule = self.cfg.rules_by_name.get(stored.rule or "") if stored else None
            if stored is None or rule is None or not rule.enabled:
                self.store.set_decision(h, "none")
                continue
            m, reason = evaluate(rule, stored.torrent, self.cfg.bl)
            if m is None:
                self.store.set_decision(h, "rejected", note=reason)
                continue
            self.store.set_decision(h, "pending", rule=rule.name, version=rule.version)
            self.pusher.push(stored.torrent, m, self.metainfo_for(stored))

    def metainfo_for(self, stored, timeout: float = REFETCH_TIMEOUT) -> bytes | None:
        """The info dict for a push: the stored one, else fetched again from the
        DHT by our crawler (the dict is dropped for torrents no rule took).
        None means the torrent goes to Transmission as a magnet."""
        if stored.info is not None or not stored.torrent.files_known:
            return stored.info
        if self.crawler is None or not self.crawler.running:
            return None
        try:
            _, metainfo = self.fetch_metadata(stored.torrent.infohash, timeout)
        except (ValueError, RuntimeError) as e:
            self.log.event("refetch", hash=stored.torrent.infohash, name=stored.torrent.name, ok=False, error=str(e))
            return None
        self.store.set_info(stored.torrent.infohash, metainfo)
        stored.info = metainfo
        self.log.event("refetch", hash=stored.torrent.infohash, name=stored.torrent.name, ok=True)
        return metainfo

    def post_done(self, job: PostJob, res: dict) -> None:
        with self.lock:
            if self.pusher:
                self.pusher.post_done(job, res)

    # -- hooks: before_download ----------------------------------------------------

    def _submit_judging(self, infohash: str) -> None:
        """Hands a torrent in "judging" to the hook worker. Called under the lock;
        the hook runs on the worker's thread and reports to hook_done."""
        stored = self.store.get(infohash)
        if stored is None:
            return
        rule = self.cfg.rules_by_name.get(stored.rule or "")
        argv = hook_argv("before_download", rule, self.cfg.hooks) if rule is not None else []
        if not argv:            # the hook (or the rule) was taken out meanwhile: as if it said yes
            self.hooks.submit(infohash, lambda: HookResult("before_download", [], verdict="yes",
                                                           note="no before_download hook any more"))
            return
        hc = dict(self.cfg.hooks)
        cfg_dir = str(self.cfg.path.parent)
        payload = make_payload("before_download", stored.torrent, rule, self.cfg.bl, version=__version__,
                               seen_at=stored.seen_at, decision=stored.decision)
        self.hooks.submit(infohash, lambda: run_hook("before_download", argv, payload, float(hc["timeout"]), cfg_dir,
                                                     hc["on_error"], hc["pass_env"], bool(hc["dry_run"])))

    def resume_judging(self) -> int:
        """Torrents an earlier run left in "judging" are judged again: one attempt per run."""
        with self.lock:
            rows = self.store.recent(100000, decisions=["judging"], exclude=())
            for r in reversed(rows):
                self._submit_judging(r["infohash"])
        return len(rows)

    def wait_hooks(self, timeout: float = 24 * 3600.0) -> bool:
        return self.hooks.wait(timeout)

    def hook_done(self, infohash: str, res: HookResult) -> None:
        """What a before_download hook said about a torrent in "judging" (on the hook thread)."""
        with self.lock:
            stored = self.store.get(infohash)
            if stored is None or stored.decision != "judging":
                self.log.event("hook", hook=res.hook, hash=infohash, code=res.code, verdict=res.verdict,
                               acted="nothing: it was decided meanwhile", duration=res.duration)
                return
            rule = self.cfg.rules_by_name.get(stored.rule or "")
        metainfo = stored.info
        if res.acted == "yes" and rule is not None and metainfo is None and self.pusher is not None:
            metainfo = self.metainfo_for(stored)        # outside the lock: it may wait for the DHT
        with self.lock:
            latest = self.store.get(infohash)
            if latest is None or latest.decision != "judging":
                return
            self._after_hook(stored, rule, res, metainfo)
            self.store.maybe_commit(force=True)

    def _after_hook(self, stored: Stored, rule: Rule | None, res: HookResult, metainfo: bytes | None) -> str:
        t = stored.torrent
        said = res.note or res.error or res.verdict
        note = f"hook: {said}" if not res.dry_run or res.verdict == "yes" else \
            f"hook said {res.verdict} (dry run, taken anyway): {said}"
        m = None
        if rule is None or not rule.enabled:
            decision, note = "none", "hook: its rule is gone or disabled"
        else:
            m, reason = evaluate(rule, t, self.cfg.bl)
            if m is None:
                decision, note = "rejected", reason
            elif res.acted == "no":
                decision = "rejected"
            elif res.acted == "ask":
                decision = "queued"
            else:
                decision = ""
                if res.wanted is not None and t.files_known:
                    m.only = frozenset(t.files[i][0] for i in res.wanted if 0 <= i < len(t.files))
                    if m.files is not None:
                        m.files = narrow(m.files, t.files, t.name, m.only)
                        if not m.files.ok:
                            decision, note = "rejected", f"hook: {m.files.reason}"
                decision = decision or self._decide_taken(m)
        if decision == "pending":
            self.store.set_decision(t.infohash, "pending", rule=rule.name, note=note, version=rule.version)
            decision = self.pusher.push(t, m, metainfo)       # the pusher counts its outcomes
        else:
            self.store.set_decision(t.infohash, decision, note=note)
            self.counts[decision] += 1
        self.log.event("hook", hook=res.hook, hash=t.infohash, name=t.name, rule=stored.rule, code=res.code,
                       verdict=res.verdict, acted=res.acted, decision=decision, duration=res.duration,
                       note=res.note or None, error=res.error or None,
                       stderr=(res.stderr or None) if res.error else None, problem=res.problem or None,
                       wanted=res.wanted, dry_run=res.dry_run)
        return decision

    # -- rules and settings file ------------------------------------------------

    def reload_if_changed(self) -> None:
        try:
            mtime = os.stat(self.cfg.path).st_mtime
        except OSError:
            return
        if mtime != self.cfg.mtime:
            self.reload()

    def reload(self) -> bool:
        """Re-reads the file. On an error the old rules and settings stay in force."""
        try:
            cfg = load_config(self.cfg.path)
        except (OSError, ValueError, tomllib.TOMLDecodeError) as e:
            with self.lock:
                self.rules_error = str(e)
                try:
                    self.cfg.mtime = os.stat(self.cfg.path).st_mtime   # don't retry every second
                except OSError:
                    pass
            self.log.event("error", where="rules", error=str(e))
            return False
        with self.lock:
            self.cfg = cfg
            self.rules = cfg.rules
            self.rules_error = ""
            self.store.note_rules(self.rules)
        self.log.event("rules-reloaded", rules=len(cfg.rules))
        return True

    def replace_rules(self, raw_rules: list[dict]) -> None:
        """Validates and writes a new rule list (from the page)."""
        with self.lock:
            cleaned = [clean_rule(r) for r in raw_rules]
            compile_rules(cleaned, self.cfg.defaults)      # raises ValueError with the reason
            self.cfg.raw_rules = cleaned
            save_config(self.cfg)
            self.rules = self.cfg.rules
            self.rules_error = ""
            self.store.note_rules(self.rules)
        self.log.event("rules-saved", rules=len(cleaned))

    def update_settings(self, section: str, values: dict) -> dict:
        """Validates and writes one settings section (from the page)."""
        if section not in SECTIONS:
            raise ValueError(f"unknown settings section {section!r}")
        with self.lock:
            merged = check_section(section, {**self.cfg.section(section), **values})
            setattr(self.cfg, section, merged)
            save_config(self.cfg)
            self.rules = self.cfg.rules
            self.rules_error = ""
        self.log.event("settings-saved", section=section)
        return merged

    # -- history: rules over what was seen before ----------------------------------

    def apply_history(self, push: bool = True, only_rule: str | None = None) -> dict:
        """Runs the rules over every untried torrent in the store. With push,
        matches are queued or sent like fresh ones. Returns counts per rule."""
        per_rule: Counter = Counter()
        decisions: Counter = Counter()
        with self.lock:
            rules = [r for r in self.rules if r.enabled and (only_rule is None or r.name == only_rule)]
            scanned = 0
            for stored in list(self.store.iter_torrents(untried_only=True)):
                scanned += 1
                t = stored.torrent
                hit = self.cfg.bl.check(t)
                if hit:
                    if stored.decision != "blocked":
                        self.store.set_decision(t.infohash, "blocked", note=hit)
                    continue
                match = first_match(rules, t, self.cfg.bl)
                if match is None:
                    continue
                per_rule[match.rule.name] += 1
                if not push:
                    continue
                decision = self._decide(match)
                note = self._reupload(t, decision) or None
                if note:
                    decision = "reupload"
                decisions[decision] += 1
                version = match.rule.version
                if decision == "pending":
                    full = self.store.get(t.infohash)
                    self.store.set_decision(t.infohash, "pending", rule=match.rule.name, version=version)
                    decisions[self.pusher.push(t, match, self.metainfo_for(full) if full else None)] += 1
                    decisions["pending"] -= 1
                else:
                    self.store.set_decision(t.infohash, decision, rule=match.rule.name, version=version, note=note)
                    self.log.event("match", hash=t.infohash, name=t.name, rule=match.rule.name, decision=decision,
                                   source="history", version=version, note=note)
                    if decision == "judging":
                        self._submit_judging(t.infohash)
            self.store.maybe_commit(force=True)
        out = {"scanned": scanned, "matched": sum(per_rule.values()), "per_rule": dict(per_rule),
               "pushed": push, "decisions": {k: v for k, v in decisions.items() if v}}
        if push:
            self.log.event("history-applied", **out)
        return out

    def reset_tried(self, apply: bool = False) -> dict:
        with self.lock:
            n = self.store.reset_tried()
            self.store.maybe_commit(force=True)
        self.log.event("tried-reset", rows=n)
        out = {"reset": n}
        if apply:
            out["applied"] = self.apply_history(push=True)
        return out

    # -- actions from the page --------------------------------------------

    def push_stored(self, infohash: str, rule_name: str | None = None) -> str:
        """Sends a stored torrent to Transmission: a queued match (its rule),
        or any torrent with the manual all-files rule."""
        with self.lock:
            stored = self.store.get(infohash)
            if stored is None:
                raise KeyError("unknown torrent")
            if self.pusher is None:
                raise RuntimeError("dry run: nothing is sent to Transmission")
            if stored.decision in IN_TRANSMISSION:
                raise ValueError(f"already in Transmission ({stored.decision})")
        metainfo = self.metainfo_for(stored)      # outside the lock: it may wait for the DHT
        with self.lock:
            torrent = stored.torrent
            latest = self.store.get(infohash)
            if latest is not None and latest.decision in IN_TRANSMISSION:
                raise ValueError(f"already in Transmission ({latest.decision})")
            rule = self.cfg.rules_by_name.get(rule_name or stored.rule or "") or MANUAL_RULE
            if torrent.files_known:
                fc = check_files(rule, torrent.files, self.cfg.bl)
                if not fc.ok:
                    if rule is MANUAL_RULE:
                        raise ValueError(fc.reason)
                    raise ValueError(f"rule {rule.name!r} rejects it: {fc.reason}")
                match = Match(rule, fc)
            else:
                match = Match(rule, None)
            if self.max_active_reached():
                self.store.set_decision(infohash, "waiting", rule=rule.name, version=rule.version)
                self.store.maybe_commit(force=True)
                return "waiting"
            self.store.set_decision(infohash, "pending", rule=rule.name, version=rule.version)
            result = self.pusher.push(torrent, match, metainfo)
            self.store.maybe_commit(force=True)
            return result

    def dismiss(self, infohash: str) -> None:
        with self.lock:
            stored = self.store.get(infohash)
            if stored is None:
                raise KeyError("unknown torrent")
            if stored.decision in IN_TRANSMISSION:
                raise ValueError(f"already in Transmission ({stored.decision})")
            self.store.set_decision(infohash, "dismissed")
            self.store.maybe_commit(force=True)

    def fetch_metadata(self, infohash: str, timeout: float = 45.0) -> tuple[Torrent, bytes]:
        """Looks a hash up in the DHT with the crawler (blocks up to timeout)."""
        if self.crawler is None or not self.crawler.running:
            raise RuntimeError("the crawler is not running")
        fut = self.crawler.fetch_now(infohash, timeout)
        try:
            return fut.result(timeout + 5)
        except LookupError as e:
            raise ValueError(str(e)) from None
        except Exception as e:  # noqa: BLE001
            raise ValueError(f"metadata fetch failed: {type(e).__name__}: {e}") from None

    def try_torrent(self, text: str, push: str | None = None, fetch: bool = False) -> dict:
        """The page's "try a magnet" box: which rules match, and optionally send it."""
        torrent, metainfo = torrent_from_any(text)
        with self.lock:
            stored = self.store.get(torrent.infohash)
        if stored is not None and stored.torrent.files_known and not torrent.files_known:
            torrent = stored.torrent
            metainfo = stored.info
            if metainfo is None and push:
                metainfo = self.metainfo_for(stored)                      # outside the lock: it may wait
        fetched = False
        if fetch and not torrent.files_known:
            torrent, metainfo = self.fetch_metadata(torrent.infohash)     # outside the lock: it waits
            fetched = True
        results = []
        match = None
        with self.lock:
            hit = self.cfg.bl.check(torrent)
            for rule in self.rules:
                m, reason = evaluate(rule, torrent, self.cfg.bl)
                results.append({"rule": rule.name, "enabled": rule.enabled, "match": bool(m),
                                "reason": reason or (f"wanted {len(m.files.wanted)} of {m.files.nfiles} files"
                                                     if m and m.files else "file list unknown; checked at metadata time")})
                if m and rule.enabled and match is None:
                    match = m
            out = {"hash": torrent.infohash, "name": torrent.name, "files": len(torrent.real_files()),
                   "size": torrent.total_size(), "files_known": torrent.files_known, "results": results,
                   "rule": match.rule.name if match else None, "blocked": hit, "fetched": fetched,
                   "stored": stored.decision if stored else None}
            if fetched or (stored is None and torrent.files_known):
                if stored is None:
                    self.store.insert(torrent, None, "none", info=metainfo)
                else:
                    self.store.set_info(torrent.infohash, metainfo, torrent.files)
            if push:
                if self.pusher is None:
                    raise RuntimeError("dry run: nothing is sent to Transmission")
                if push == "rule":
                    if match is None:
                        raise ValueError("no rule matches; use download all files")
                    if match.rule.action != "download":
                        raise ValueError(f"rule {match.rule.name!r} only logs")
                    rule, m = match.rule, match
                else:
                    rule = MANUAL_RULE
                    fc = check_files(rule, torrent.files) if torrent.files_known else None
                    if fc is not None and not fc.ok:
                        raise ValueError(fc.reason)
                    m = Match(rule, fc)
                existing = self.store.get(torrent.infohash)
                if existing and existing.decision in IN_TRANSMISSION:
                    raise ValueError(f"already in Transmission ({existing.decision})")
                if existing is None:
                    self.store.insert(torrent, rule.name, "pending", info=metainfo, version=rule.version)
                else:
                    self.store.set_decision(torrent.infohash, "pending", rule=rule.name, version=rule.version)
                out["decision"] = self.pusher.push(torrent, m, metainfo)
                self.store.maybe_commit(force=True)
        return out

    # -- status, sources, the loop ------------------------------------------------

    def all_counts(self) -> Counter:
        return self.counts + Counter(self.pusher.counts if self.pusher else {})

    def status(self) -> None:
        c = self.all_counts()
        active = self.pusher.active if self.pusher else 0
        cr = self.crawler.snapshot() if self.crawler else {}
        print(f"[magnetifier] seen={c['seen']} new={c['new']} blocked={c['blocked']} matched={c['matched']} "
              f"download={c['download']} done={c['done']} finished={c['finished']} queued={c['queued']} "
              f"waiting={c['waiting']} dup={c['dup']} reupload={c['reupload']} rejected={c['rejected']} "
              f"nometa={c['nometa']} stalled={c['stalled']} woken={c['woken']} error={c['error']} active={active}"
              + (f" | crawler nodes={cr.get('nodes')} samples={cr.get('samples')} fetched={cr.get('fetched')} "
                 f"failed={cr.get('failed')} queue={cr.get('queue')}" if cr else ""),
              file=sys.stderr, flush=True)

    def start_sources(self, source_spec: str | None = None, follow: bool = False, use_crawler: bool = True) -> None:
        if use_crawler and self.cfg.crawler.get("enabled", True):
            self.known = KnownHashes(self.store.path, lambda: self.cfg.crawler,
                                     seen_again=lambda h: self.emit("wake", h))
            self.crawler = Crawler(lambda: self.cfg.crawler, self.known, self.emit, self.log.event)
            self.crawler.start()
            self.source = "dht"
        spec = source_spec or str(self.cfg.crawler.get("source") or "")
        if spec:
            self.source = (self.source + " + " if self.source else "") + spec
            th = threading.Thread(target=self._source_thread, args=(spec, follow), name="source", daemon=True)
            th.start()
            self.threads.append(th)

    def _source_thread(self, spec: str, follow: bool) -> None:
        try:
            for item in open_source(spec, self, follow=follow):
                if self._stop.is_set():
                    return
                if item is not None:
                    self.emit("torrent", item, None)
        except Exception as e:  # noqa: BLE001
            self.log.event("error", where="source", source=spec, error=f"{type(e).__name__}: {e}")

    def stop_sources(self) -> None:
        self._stop.set()
        if self.crawler:
            self.crawler.stop()
        if self.known:
            self.known.close()

    def run(self, exit_after: float | None = None, status_every: float = 60.0,
            alive: Callable[[], bool] | None = None) -> None:
        """The loop, until Ctrl+C, exit_after, or alive() says no (checked once a
        second: magnetifier's own Transmission has quit)."""
        start = last_status = last_tick = time.monotonic()
        try:
            while True:
                try:
                    kind, args = self.events.get(timeout=0.2)
                except queue.Empty:
                    kind = None
                if kind:
                    self._event(kind, args)
                    self.drain(200)
                now = time.monotonic()
                if now - last_tick >= 1.0:
                    if alive is not None and not alive():
                        break
                    self.tick()
                    last_tick = now
                if now - last_status >= status_every:
                    self.status()
                    last_status = now
                if exit_after is not None and now - start >= exit_after:
                    break
        except KeyboardInterrupt:
            pass
        finally:
            self.stop_sources()
            self.drain(1000)
            self.tick()
            self.store.maybe_commit(force=True)
            self.status()

    def run_source(self, source: Iterable[Torrent | None], status_every: float = 3600.0) -> None:
        """Feeds a generator straight through (replay)."""
        last_status = last_tick = time.monotonic()
        try:
            for item in source:
                if item is not None:
                    self.handle(item)
                now = time.monotonic()
                if now - last_tick >= 1.0:
                    self.tick()
                    last_tick = now
                if now - last_status >= status_every:
                    self.status()
                    last_status = now
        except KeyboardInterrupt:
            pass
        finally:
            self.tick()
            self.store.maybe_commit(force=True)
            self.status()


# --------------------------------------------------------------------------
# Outside feeds
# --------------------------------------------------------------------------

def source_zmq(addr: str, idle: float = 1.0) -> Iterator[Torrent | None]:
    try:
        import zmq
    except ImportError:
        sys.exit("a zmq:// source needs pyzmq: pip install pyzmq")
    if addr.startswith("zmq://"):
        addr = "tcp://" + addr[len("zmq://"):]
    ctx = zmq.Context.instance()
    sock = ctx.socket(zmq.SUB)
    sock.setsockopt(zmq.SUBSCRIBE, b"")
    sock.connect(addr)
    while True:
        if not sock.poll(int(idle * 1000)):
            yield None
            continue
        while True:
            try:
                frames = sock.recv_multipart(zmq.NOBLOCK)
            except zmq.Again:
                break
            try:
                yield summary_to_torrent(json.loads(frames[-1]))
            except (ValueError, TypeError, IndexError):
                continue


def source_jsonl(path: str, follow: bool = False, idle: float = 1.0) -> Iterator[Torrent | None]:
    with open(path, "r", encoding="utf-8", errors="replace") as f:
        while True:
            line = f.readline()
            if not line:
                if not follow:
                    return
                time.sleep(idle)
                yield None
                continue
            line = line.strip()
            if not line:
                continue
            try:
                yield summary_to_torrent(json.loads(line))
            except (ValueError, TypeError):
                print(f"[magnetifier] skipped a bad line in {path}", file=sys.stderr)


def source_magnetico_sqlite(path: str, engine: Engine, poll: float = 5.0) -> Iterator[Torrent | None]:
    """Polls a magnetico SQLite database (magnetico --database=sqlite3:///...)
    for rows added after the last one seen. Assumes magnetico's schema:
    torrents(id, info_hash BLOB, name) and files(torrent_id, size, path).
    Not verified against the tgragnato fork."""
    src = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    with engine.lock:
        last = int(engine.store.meta_get("magnetico_last_id") or 0)
    while True:
        rows = src.execute("SELECT id, hex(info_hash), name FROM torrents WHERE id > ? ORDER BY id LIMIT 500",
                           (last,)).fetchall()
        if not rows:
            time.sleep(poll)
            yield None
            continue
        for tid, h, name in rows:
            files = [(p, int(s)) for p, s in src.execute("SELECT path, size FROM files WHERE torrent_id=?", (tid,))]
            last = int(tid)
            yield Torrent(h.lower(), name, files)
        with engine.lock:
            engine.store.meta_set("magnetico_last_id", last)
        yield None


def open_source(spec: str, engine: Engine, follow: bool = False) -> Iterator[Torrent | None]:
    if spec.startswith(("zmq://", "tcp://")):
        return source_zmq(spec)
    if spec.startswith("jsonl:"):
        return source_jsonl(spec[len("jsonl:"):], follow=follow)
    if spec.startswith("sqlite:"):
        return source_magnetico_sqlite(spec[len("sqlite:"):], engine)
    raise ValueError(f"unknown source {spec!r}: use zmq://host:port, jsonl:FILE or sqlite:FILE")


# --------------------------------------------------------------------------
# Labels: how the rules fare against the user's own judgement
# --------------------------------------------------------------------------

def score_rule(rule: Rule, store: Store, bl) -> dict:
    """Runs one rule over the torrents labelled for it: the relevant ones it
    takes and misses, the irrelevant ones it takes. Keywords and file filters
    only; hooks are not run. Blocked torrents are counted, never named."""
    out = {"rule": rule.name, "relevant": 0, "relevant_taken": 0, "irrelevant": 0, "irrelevant_taken": 0,
           "blocked": 0, "precision": None, "recall": None, "missed": [], "wrongly_taken": []}
    for lab in store.labels(rule=rule.name):
        stored = store.get(lab["infohash"])
        if stored is None:
            continue
        t = stored.torrent
        if bl.check(t):
            out["blocked"] += 1
            continue
        m, reason = evaluate(rule, t, bl)
        item = {"hash": t.infohash, "name": t.name, "note": lab["note"]}
        if lab["label"] == "relevant":
            out["relevant"] += 1
            if m:
                out["relevant_taken"] += 1
            else:
                out["missed"].append({**item, "reason": reason})
        else:
            out["irrelevant"] += 1
            if m:
                out["irrelevant_taken"] += 1
                out["wrongly_taken"].append(item)
    taken = out["relevant_taken"] + out["irrelevant_taken"]
    if taken:
        out["precision"] = round(out["relevant_taken"] / taken, 3)
    if out["relevant"]:
        out["recall"] = round(out["relevant_taken"] / out["relevant"], 3)
    return out


# --------------------------------------------------------------------------
# Command line
# --------------------------------------------------------------------------

def _open(cfg: Config, args, need_transmission: bool, for_run: bool = False) -> tuple[Store, Log, Pusher | None]:
    """The store, the log and, when something is to be sent, the pusher. With
    magnetifier's own Transmission only run gets a pusher: that Transmission runs
    while run runs, so the other commands hand their matches to run (_handed)."""
    db = args.db or cfg.resolve(cfg.magnetifier["db"])
    store = Store(db, float(cfg.magnetifier["commit_every"]))
    log = Log(cfg.resolve(cfg.magnetifier["log"]))
    pusher = None
    if need_transmission and (for_run or not cfg.transmission.get("own")):
        tr = Transmission(cfg.transmission["url"], cfg.transmission.get("user", ""),
                          cfg.transmission.get("password", ""))
        pusher = Pusher(tr, store, log, lambda: cfg)
    return store, log, pusher


def _hands_to_run(cfg: Config, push: bool) -> bool:
    """Whether a push command leaves its matches as "waiting" for run to send."""
    return bool(push and cfg.transmission.get("own"))


def _handed(cfg: Config, n: int) -> None:
    """Says what became of matches a push command left for run."""
    if not n:
        return
    try:
        own = OwnTransmission.from_config(cfg)
        s = own.answers()
        up = s is not None and own.is_ours(s)
    except ValueError:
        up = False
    when = "run is running and sends them within seconds" if up else "run sends them when it starts"
    print(f"[magnetifier] {n} torrent{'s' if n != 1 else ''} left as waiting for run: magnetifier's own Transmission "
          f"runs only while run runs; {when}", file=sys.stderr)


def _print_rule(r: Rule) -> None:
    kw = lambda ks: ", ".join(k.raw for k in ks) or "-"  # noqa: E731
    print(f"  [{r.name}] version={r.version} action={r.action} scope={r.scope}{' substring' if r.substring else ''}"
          f"{' ask-first' if r.ask else ''}{'' if r.enabled else ' DISABLED'}")
    print(f"    require_any: {kw(r.require_any)}   require_all: {kw(r.require_all)}   exclude: {kw(r.exclude)}")
    if r.regex or r.regex_exclude:
        print(f"    regex: {r.regex.pattern if r.regex else '-'}  regex_exclude: "
              f"{r.regex_exclude.pattern if r.regex_exclude else '-'}")
    print(f"    ext_allow: {', '.join(r.ext_allow) or '-'}  ext_deny: {', '.join(r.ext_deny) or '-'}"
          f"  min_allowed_share: {r.min_allowed_share}")
    bounds = []
    for k in ("size_min", "size_max", "file_size_min", "file_size_max"):
        v = getattr(r, k)
        if v is not None:
            bounds.append(f"{k}={human(v)}")
    if r.max_files is not None:
        bounds.append(f"max_files={r.max_files}")
    if r.files_need_keywords:
        bounds.append("files_need_keywords")
    if r.files_use_blacklist:
        bounds.append("files_use_blacklist")
    if bounds:
        print("    " + "  ".join(bounds))
    where = []
    if r.label:
        where.append(f"label={r.label}")
    if r.destination:
        where.append(f"destination={r.destination}")
    if r.move:
        where.append(f"move={r.move}")
    if r.routes:
        where.append("routes=" + "; ".join(f"{','.join(x['types'])} -> {x['dir']}" for x in r.routes))
    if where:
        print("    " + "  ".join(where))


def cmd_check(cfg: Config, args) -> int:
    print(f"config: {cfg.path}")
    print(f"db: {args.db or cfg.resolve(cfg.magnetifier['db'])}")
    c = cfg.crawler
    print(f"crawler: {'on' if c['enabled'] else 'off'} (max_rps {c['max_rps']}, {c['fetch_concurrency']} fetches at once)"
          f"{'  feed: ' + c['source'] if c['source'] else ''}")
    print(f"web: {cfg.magnetifier['web'] or '(off)'}")
    d = cfg.downloads
    print(f"downloads: destination {cfg.resolve(d['destination']) or '(none: files stay in Transmission)'};"
          f" move {d['move']}; extract {'on' if d['extract'] else 'off'}; stall after {d['stall_hours']} h;"
          f" max_active {d['max_active'] or 'unlimited'}")
    for r in d["routes"]:
        print(f"  route: {', '.join(r['types'])} -> {cfg.resolve(r['dir'])}")
    b = cfg.blacklist
    print(f"blacklist: {'on' if b['enabled'] else 'off'}, {len(b['words'])} words, {len(b['substrings'])} substrings,"
          f" {len(b['regex'])} regex, scope {b['scope']}")
    print(f"rules: {len(cfg.rules)}")
    for r in cfg.rules:
        _print_rule(r)
    if cfg.transmission.get("own"):
        _check_own(cfg)
    else:
        tr = Transmission(cfg.transmission["url"], cfg.transmission.get("user", ""),
                          cfg.transmission.get("password", ""))
        try:
            s = tr.session()
            print(f"transmission: {cfg.transmission['url']} -> version {s.get('version')} rpc {s.get('rpc-version')}"
                  f"; download-dir {s.get('download-dir')}")
        except TransmissionError as e:
            print(f"transmission: {cfg.transmission['url']} -> not reachable ({e})")
    from post import find_tool
    print(f"archive tools: 7z {find_tool('7z', '7zz', '7za') or 'missing'}; unrar {find_tool('unrar') or 'missing'}"
          f" (zip and tar work without them)")
    return 0


def _check_own(cfg: Config) -> None:
    pinned = own_transmission.VERSION
    own = OwnTransmission.from_config(cfg)
    st = own.status()
    print(f"transmission: magnetifier's own, pinned to {pinned}; {own.url}, peer port {own.peer_port}")
    if st["installed"] is None:
        print(f"  program: not installed ({st['program']}): run  python magnetifier.py transmission install")
    else:
        print(f"  program: {st['program']} ({st['installed']})")
        if st["installed"] != pinned:
            print(f"  warning: that is {st['installed']}, not the pinned {pinned}: "
                  "run  python magnetifier.py transmission install --force")
    print(f"  its settings and state: {st['config_dir']}; downloads: {st['download_dir']}; log: {st['log']}")
    if st["running"]:
        print(f"  running (version {st['version']}): run started it and stops it")
    elif st["answers"]:
        print(f"  warning: another Transmission answers on {own.url}; run will not start until it is gone or "
              "[transmission] url names another port")
    else:
        print("  not running: run starts it and stops it again (--dry-run needs none)")


def _signals_as_ctrl_c() -> Callable[[], None]:
    """Signals that end run the way Ctrl+C does: in order, with magnetifier's own
    Transmission stopped. On Linux SIGTERM (kill, or a service manager without
    KillSignal=SIGINT) and SIGHUP (the terminal or the SSH session closed; left
    ignored under nohup); on Windows Ctrl+Break. Returns what puts the previous
    handlers back."""
    if threading.current_thread() is not threading.main_thread():
        return lambda: None
    import signal

    def interrupt(signum, frame):
        raise KeyboardInterrupt

    previous = {}
    for name in ("SIGBREAK",) if os.name == "nt" else ("SIGTERM", "SIGHUP"):
        sig = getattr(signal, name, None)
        if sig is None or signal.getsignal(sig) is signal.SIG_IGN:
            continue
        previous[sig] = signal.signal(sig, interrupt)

    def restore() -> None:
        for sig, handler in previous.items():
            if handler is not None:
                signal.signal(sig, handler)
    return restore


def cmd_run(cfg: Config, args) -> int:
    restore_signals = _signals_as_ctrl_c()
    try:
        return _run(cfg, args)
    finally:
        restore_signals()


def _run(cfg: Config, args) -> int:
    store, log, pusher = _open(cfg, args, need_transmission=not args.dry_run, for_run=True)
    own = None
    if pusher and cfg.transmission.get("own"):
        own = OwnTransmission.from_config(cfg)
        try:
            started = own.start()
        except (OwnTransmissionError, KeyboardInterrupt) as e:
            if own.alive():
                own.stop()
            msg = str(e) or "interrupted while magnetifier's own Transmission was starting"
            log.event("error", where="transmission-start", error=msg)
            print(f"[magnetifier] {msg}", file=sys.stderr)
            store.close()
            return 1
        log.event("transmission-start", **started)
        if not str(started.get("version") or "").startswith(own_transmission.VERSION):
            print(f"[magnetifier] warning: magnetifier's own Transmission is {started.get('version')}, not the pinned "
                  f"{own_transmission.VERSION}: python magnetifier.py transmission install --force", file=sys.stderr)
    code = 0
    server = None
    try:        # from here on, whatever ends run stops magnetifier's own Transmission too
        engine = Engine(cfg, store, log, pusher, dry=args.dry_run,
                        log_all=args.log_all or cfg.magnetifier["log_all"])
        resumed = pusher.resume(cfg.rules_by_name) if pusher else 0
        if pusher:
            engine.post = PostWorker(pusher.tr, log.event, engine.post_done, __version__)
            pusher.post = engine.post
            engine.post.start()
            resumed += engine.resume_judging()
        web = None if args.no_web else (args.web or cfg.magnetifier["web"])
        if web:
            import webui
            server = webui.start(engine, web)
        engine.start_sources(args.source, follow=args.follow, use_crawler=not args.no_crawler)
        log.event("start", version=__version__, source=engine.source or "(none)", dry=engine.dry,
                  rules=len(cfg.rules), db=store.path, resumed=resumed, web=web or None)
        if not engine.source:
            print("[magnetifier] no source: the crawler is off and no feed is set", file=sys.stderr)
        engine.run(exit_after=args.exit_after, alive=own.alive if own else None)
    finally:
        if server:
            server.shutdown()
        if own is not None:
            if own.alive():
                log.event("transmission-stop", how=own.stop())
            else:   # it quit by itself: run stops too, and says why (a service manager starts both again)
                code = 3
                log.event("transmission-exit", code=own.returncode, log=str(own.log_path))
                print(f"[magnetifier] magnetifier's own Transmission quit by itself (exit code {own.returncode}), so "
                      f"run stops too. The end of {own.log_path}:\n{own.log_tail()}", file=sys.stderr)
        store.close()
    return code


def cmd_replay(cfg: Config, args) -> int:
    store, log, pusher = _open(cfg, args, need_transmission=args.push)
    engine = Engine(cfg, store, log, pusher, dry=not args.push, log_all=args.log_all,
                    defer=_hands_to_run(cfg, args.push))
    log.event("start", version=__version__, source=f"jsonl:{args.file}", dry=engine.dry, rules=len(cfg.rules),
              db=store.path)
    try:
        engine.run_source(source_jsonl(args.file, follow=args.follow))
        engine.wait_hooks()
    finally:
        store.close()
    if engine.defer:
        _handed(cfg, engine.counts["waiting"])
    return 0


def _wait_for_pusher(pusher: Pusher, seconds: float) -> None:
    deadline = time.monotonic() + seconds
    while any(w.phase == "pending" for w in pusher.watched.values()) and time.monotonic() < deadline:
        time.sleep(1.0)
        pusher.tick()


def cmd_inject(cfg: Config, args) -> int:
    try:
        torrent, metainfo = torrent_from_any(args.source)
    except (ValueError, OSError) as e:
        print(f"inject: {e}", file=sys.stderr)
        return 2
    rules = cfg.rules
    if args.rule:
        if args.rule not in cfg.rules_by_name:
            print(f"inject: no rule named {args.rule!r}", file=sys.stderr)
            return 2
        rules = [cfg.rules_by_name[args.rule]]
    print(json.dumps({"hash": torrent.infohash, "name": torrent.name, "files": len(torrent.real_files()),
                      "size": torrent.total_size(), "files_known": torrent.files_known}, ensure_ascii=False))
    hit = cfg.bl.check(torrent)
    if hit:
        print(json.dumps({"blocked": hit}, ensure_ascii=False))
        return 1
    match = None
    for rule in rules:
        m, reason = evaluate(rule, torrent, cfg.bl)
        print(json.dumps({"rule": rule.name, "match": bool(m), "reason": reason or
                          (f"wanted {len(m.files.wanted)} of {m.files.nfiles} files" if m and m.files else
                           "file list unknown, checked at metadata time")}, ensure_ascii=False))
        if m and match is None:
            match = m
    if match is None:
        print("no rule matches")
        return 1
    if not args.push:
        print(f"would use rule {match.rule.name!r} (action {match.rule.action}); add --push to send it")
        return 0
    if match.rule.action != "download":
        print(f"rule {match.rule.name!r} has action log; nothing sent")
        return 0
    store, log, pusher = _open(cfg, args, need_transmission=True)
    try:
        store.note_rules([match.rule])
        existing = store.get(torrent.infohash)
        if pusher is None and existing is not None and existing.decision in IN_TRANSMISSION:
            print(f"already in Transmission ({existing.decision}); nothing to hand to run")
            return 0
        first = "waiting" if pusher is None else "pending"      # waiting: for run (own Transmission)
        if not store.insert(torrent, match.rule.name, first, info=metainfo, version=match.rule.version):
            store.set_decision(torrent.infohash, first, rule=match.rule.name, version=match.rule.version)
            if metainfo is not None and existing is not None and existing.info is None:
                store.set_info(torrent.infohash, metainfo)
        if pusher is None:
            store.maybe_commit(force=True)
            log.event("match", hash=torrent.infohash, name=torrent.name, rule=match.rule.name, decision="waiting",
                      source="inject", version=match.rule.version)
            _handed(cfg, 1)
            return 0
        decision = pusher.push(torrent, match, metainfo)
        if decision == "pending":
            print("added; waiting for metadata (up to metadata_timeout) ...")
            _wait_for_pusher(pusher, float(cfg.downloads["metadata_timeout"]))
        store.maybe_commit(force=True)
    finally:
        store.close()
    return 0


def cmd_rerun(cfg: Config, args) -> int:
    rule = cfg.rules_by_name.get(args.rule)
    if rule is None:
        print(f"rerun: no rule named {args.rule!r}", file=sys.stderr)
        return 2
    store, log, pusher = _open(cfg, args, need_transmission=args.push)
    matched = pushed = handed = 0
    try:
        store.note_rules([rule])
        for stored in list(store.iter_torrents(untried_only=not args.all)):
            if stored.decision in IN_TRANSMISSION:
                continue
            t = stored.torrent
            if cfg.bl.check(t):
                continue
            m, _ = evaluate(rule, t, cfg.bl)
            if not m:
                continue
            matched += 1
            if args.push and rule.action == "download" and pusher is None:     # own Transmission: run sends it
                store.set_decision(t.infohash, "waiting", rule=rule.name, version=rule.version)
                log.event("match", hash=t.infohash, name=t.name, rule=rule.name, decision="waiting", source="rerun",
                          version=rule.version)
                handed += 1
            elif args.push and rule.action == "download":
                full = store.get(t.infohash)
                store.set_decision(t.infohash, "pending", rule=rule.name, version=rule.version)
                pusher.push(t, m, full.info if full else None)
                pushed += 1
            else:
                fc = m.files
                log.event("match", hash=t.infohash, name=t.name, rule=rule.name, decision="rerun",
                          previous=stored.decision, wanted=len(fc.wanted) if fc else None,
                          files=fc.nfiles if fc else None, wanted_bytes=fc.wanted_bytes if fc else None)
        if pusher:
            _wait_for_pusher(pusher, float(cfg.downloads["metadata_timeout"]))
    finally:
        store.close()
    print(f"rerun {rule.name!r}: {matched} match(es), {pushed} pushed", file=sys.stderr)
    _handed(cfg, handed)
    return 0


def cmd_apply(cfg: Config, args) -> int:
    store, log, pusher = _open(cfg, args, need_transmission=args.push)
    engine = Engine(cfg, store, log, pusher, dry=not args.push, defer=_hands_to_run(cfg, args.push))
    try:
        out = engine.apply_history(push=args.push)
        engine.wait_hooks()
        if pusher:
            _wait_for_pusher(pusher, float(cfg.downloads["metadata_timeout"]))
    finally:
        store.close()
    print(json.dumps(out, ensure_ascii=False))
    if engine.defer:
        _handed(cfg, out.get("decisions", {}).get("waiting", 0))
    return 0


def cmd_reset(cfg: Config, args) -> int:
    store, log, pusher = _open(cfg, args, need_transmission=args.apply)
    engine = Engine(cfg, store, log, pusher, dry=not args.apply, defer=_hands_to_run(cfg, args.apply))
    try:
        out = engine.reset_tried(apply=args.apply)
        engine.wait_hooks()
        if pusher:
            _wait_for_pusher(pusher, float(cfg.downloads["metadata_timeout"]))
    finally:
        store.close()
    print(json.dumps(out, ensure_ascii=False))
    if engine.defer:
        _handed(cfg, out.get("applied", {}).get("decisions", {}).get("waiting", 0))
    return 0


def cmd_stats(cfg: Config, args) -> int:
    store, _, _ = _open(cfg, args, need_transmission=False)
    try:
        s = store.stats()
    finally:
        store.close()
    fmt = lambda ts: datetime.fromtimestamp(ts, timezone.utc).isoformat(timespec="seconds") if ts else "-"  # noqa: E731
    print(f"torrents: {s['total']}   untried: {s['untried']}   db: {human(s['db_bytes'])}")
    print(f"first seen: {fmt(s['first_seen'])}   last seen: {fmt(s['last_seen'])}")
    sn = s["seen"]
    print(f"crawler: {sn['attempted']} metadata fetches tried, {sn['fetched']} fetched, {sn['failed']} failed")
    for k, v in sorted(s["by_decision"].items(), key=lambda kv: -kv[1]):
        print(f"  {k:<12} {v}")
    return 0


def cmd_hook(cfg: Config, args) -> int:
    """Runs a configured hook on one torrent and prints what it said. Nothing else
    happens: no decision is stored, nothing is sent. Exits like the hook."""
    try:
        torrent, _ = torrent_from_any(args.source)
    except (ValueError, OSError) as e:
        print(f"hook: {e}", file=sys.stderr)
        return 2
    store, _, _ = _open(cfg, args, need_transmission=False)
    try:
        stored = store.get(torrent.infohash)
    finally:
        store.close()
    if stored is not None and stored.torrent.files_known and not torrent.files_known:
        torrent = stored.torrent
    if cfg.bl.check(torrent):
        print("hook: blocked by the global blacklist; hooks never see such torrents", file=sys.stderr)
        return 2
    if args.rule:
        rule = cfg.rules_by_name.get(args.rule)
        if rule is None:
            print(f"hook: no rule named {args.rule!r}", file=sys.stderr)
            return 2
    else:
        m = first_match(cfg.rules, torrent, cfg.bl)
        rule = m.rule if m else None
    payload = make_payload(args.hook, torrent, rule, cfg.bl, version=__version__,
                           seen_at=stored.seen_at if stored else None, decision=stored.decision if stored else None,
                           paths=None if args.hook == "before_download" else {})
    if args.payload:
        print(json.dumps(payload, ensure_ascii=False, indent=2))
        return 0
    argv = hook_argv(args.hook, rule, cfg.hooks)
    if not argv:
        print(f"hook: no {args.hook} hook is set" + (f" for rule {rule.name!r}" if rule else ""), file=sys.stderr)
        return 2
    h = cfg.hooks
    res = run_hook(args.hook, argv, payload, float(h["timeout"]), str(cfg.path.parent), h["on_error"], h["pass_env"])
    print(json.dumps(res.summary(), ensure_ascii=False))
    return 3 if res.error else {"yes": 0, "no": 10, "ask": 20}[res.verdict]


def _size_arg(v: str | None) -> int | None:
    return parse_size(v) if v not in (None, "") else None


def cmd_backup(cfg: Config, args) -> int:
    """A checked copy of the store, safe while run is running: SQLite's VACUUM
    INTO reads one consistent snapshot and leaves the store as it is. Copies
    beyond --keep go, oldest first; only files named like a copy of this
    store are ever deleted."""
    if args.keep < 0:
        print("--keep is 0 (keep every copy) or more", file=sys.stderr)
        return 2
    db = Path(args.db or cfg.resolve(cfg.magnetifier["db"]))
    if not db.is_file():
        print(f"no store at {db}", file=sys.stderr)
        return 2
    folder = Path(args.to) if args.to else db.parent / "backups"
    folder.mkdir(parents=True, exist_ok=True)
    target = folder / f"{db.stem}-{time.strftime('%Y%m%d-%H%M%S')}{db.suffix}"
    if target.exists():
        print(f"{target} exists already; try again in a second", file=sys.stderr)
        return 1
    try:
        con = sqlite3.connect(str(db), timeout=30)
        try:
            con.execute("VACUUM INTO ?", (str(target),))
        finally:
            con.close()
        con = sqlite3.connect(str(target))
        try:
            check = con.execute("PRAGMA quick_check").fetchone()[0]
            torrents = con.execute("SELECT COUNT(*) FROM torrents").fetchone()[0]
        finally:
            con.close()
    except sqlite3.Error as e:
        check, torrents = str(e), 0
    if check != "ok":
        target.unlink(missing_ok=True)
        print(f"backup failed ({check}); the older copies are kept", file=sys.stderr)
        return 1
    copy_name = re.compile(re.escape(db.stem) + r"-\d{8}-\d{6}" + re.escape(db.suffix))
    copies = sorted(p for p in folder.iterdir() if p.is_file() and copy_name.fullmatch(p.name))
    removed = copies[:-args.keep] if args.keep else []
    for p in removed:
        p.unlink()
    size = target.stat().st_size
    print(json.dumps({"backup": str(target), "bytes": size, "torrents": torrents,
                      "removed": [str(p) for p in removed]}, ensure_ascii=False))
    print(f"backup: {target} ({human(size)}, {torrents} torrents); {len(removed)} older copies removed",
          file=sys.stderr)
    return 0


def cmd_find(cfg: Config, args) -> int:
    store, _, _ = _open(cfg, args, need_transmission=False)
    same = args.same_files.strip().lower() if args.same_files else None
    try:
        if same:
            stored = store.get(same)
            if stored is None:
                print(f"find: {same} is not in the store", file=sys.stderr)
                return 2
            if sizes_hash(stored.torrent.files) is None:
                print("find: its file sizes say too little to compare (under 1 MiB in all, or one size only "
                      "that is under 100 MiB or a whole number of MiB)", file=sys.stderr)
                return 1
        rows = store.find(args.words, in_files=args.files, rule=args.rule, decision=args.decision,
                          label=args.label, label_rule=args.label_rule,
                          types=[x for t in args.type or [] for x in t.split(",")],
                          size_min=_size_arg(args.min_size), size_max=_size_arg(args.max_size),
                          since=int(time.time() - args.days * 86400) if args.days else None, limit=args.limit,
                          version=args.rule_version, same_as=same)
    finally:
        store.close()
    for r in rows:
        r["magnet"] = make_magnet(r["infohash"], r["name"])
        print(json.dumps(r, ensure_ascii=False))
    print(f"find: {len(rows)} found{' (the limit)' if len(rows) >= args.limit else ''}", file=sys.stderr)
    return 0 if rows else 1


def cmd_versions(cfg: Config, args) -> int:
    """Every version of the rules the store kept, oldest first per rule, with
    what each decided; "current" marks the version in rules.toml now."""
    store, _, _ = _open(cfg, args, need_transmission=False)
    try:
        store.note_rules(cfg.rules)
        store.maybe_commit(force=True)
        rows = store.rule_versions(args.rule)
    finally:
        store.close()
    now = {r.name: r.version for r in cfg.rules}
    for r in rows:
        r["current"] = now.get(r["rule"]) == r["version"]
        r["first_at"] = datetime.fromtimestamp(r["first_at"], timezone.utc).isoformat(timespec="seconds")
        print(json.dumps(r, ensure_ascii=False))
    if not rows:
        print(f"versions: none kept{' for ' + repr(args.rule) if args.rule else ''}", file=sys.stderr)
    return 0 if rows else 1


def cmd_label(cfg: Config, args) -> int:
    store, log, _ = _open(cfg, args, need_transmission=False)
    try:
        h = args.infohash.strip().lower()
        stored = store.get(h)
        if stored is None:
            print(f"label: {h} is not in the store", file=sys.stderr)
            return 2
        rule = stored.rule or "" if args.rule is None else args.rule
        store.set_label(h, args.label, rule, args.note)
        store.maybe_commit(force=True)
        log.event("labelled", hash=h, rule=rule, label=args.label, note=args.note)
    finally:
        store.close()
    return 0


def cmd_score(cfg: Config, args) -> int:
    rules = cfg.rules
    if args.rule:
        if args.rule not in cfg.rules_by_name:
            print(f"score: no rule named {args.rule!r}", file=sys.stderr)
            return 2
        rules = [cfg.rules_by_name[args.rule]]
    store, _, _ = _open(cfg, args, need_transmission=False)
    try:
        for rule in rules:
            print(json.dumps(score_rule(rule, store, cfg.bl), ensure_ascii=False))
    finally:
        store.close()
    return 0


def cmd_probe_plan(cfg: Config, args) -> int:
    """What fetching only the small files of one torrent would cost, piece by
    piece (probe.py). Reads a .torrent file, or the store's copy of the info
    dict, which the store keeps for torrents a rule took. Nothing is fetched."""
    try:
        torrent, raw = torrent_from_any(args.source)
    except (ValueError, OSError) as e:
        print(f"probe-plan: {e}", file=sys.stderr)
        return 2
    if raw is None:
        store, _, _ = _open(cfg, args, need_transmission=False)
        try:
            stored = store.get(torrent.infohash)
        finally:
            store.close()
        if stored is None or stored.info is None:
            print("probe-plan: the store keeps no info dict for it (only for torrents a rule took); "
                  "give its .torrent file", file=sys.stderr)
            return 2
        torrent, raw = stored.torrent, stored.info
    if cfg.bl.check(torrent):
        print("probe-plan: blocked by the global blacklist", file=sys.stderr)
        return 2
    try:
        plan = plan_probe(info_dict(raw), parse_size(args.max_file_size),
                          [x for t in args.type or [] for x in t.split(",")],
                          parse_size(args.budget) if args.budget else None)
    except (BencodeError, ValueError) as e:
        print(f"probe-plan: {e}", file=sys.stderr)
        return 2
    print(json.dumps({"infohash": torrent.infohash, "name": torrent.name, **plan}, ensure_ascii=False, indent=1))
    p = plan["probe"]
    n = lambda k, word: f"{p[k]} {word}{'' if p[k] == 1 else 's'}"  # noqa: E731
    print(f"probe-plan: {n('files', 'file')} ({human(p['bytes'])}) in {n('pieces', 'piece')} of "
          f"{human(plan['piece_length'])}: {human(p['download'])} to download, {human(p['along'])} of it "
          f"from other files; {p['share']:.1%} of the torrent", file=sys.stderr)
    return 0 if p["files"] else 1


def cmd_transmission(cfg: Config, args) -> int:
    """magnetifier's own Transmission (own_transmission.py): `install` puts the pinned
    release in place, the one command that fetches anything; `status` says what is
    there and whether it answers. One JSON line out."""
    pinned = own_transmission.VERSION
    if args.action == "install":
        try:
            out = own_transmission.install(force=args.force, jobs=args.jobs)
        except OwnTransmissionError as e:
            print(f"[transmission] {e}", file=sys.stderr)
            return 1
        print(json.dumps(out, ensure_ascii=False))
        if not cfg.transmission.get("own"):
            print(f"[transmission] to use it, set own = true under [transmission] in {cfg.path}, with a url such as "
                  f"{own_transmission.EXAMPLE_URL}", file=sys.stderr)
        return 0
    if cfg.transmission.get("own"):
        st = OwnTransmission.from_config(cfg).status()
    else:
        home = own_transmission.default_home()
        st = {"pinned": pinned, "program": str(own_transmission.program_path(home)),
              "installed": own_transmission.installed_version(home)}
    st["own"] = bool(cfg.transmission.get("own"))
    print(json.dumps(st, ensure_ascii=False))
    return 0 if st["installed"] == pinned else 1


def main(argv: list[str] | None = None) -> int:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    ap = argparse.ArgumentParser(prog="magnetifier", description="A standing search over the BitTorrent DHT.")
    ap.add_argument("-c", "--config", default=str(Path(__file__).with_name("rules.toml")), help="settings and rules file")
    ap.add_argument("--db", default=None, help="override the SQLite store path")
    ap.add_argument("-V", "--version", action="version", version=f"magnetifier {__version__}")
    sub = ap.add_subparsers(dest="cmd", required=True)

    p = sub.add_parser("check", help="validate rules.toml, show the settings, try Transmission")
    p.set_defaults(fn=cmd_check)

    p = sub.add_parser("run", help="crawl, store, match, push, watch, post-process, serve the page")
    p.add_argument("--source", help="an outside feed: zmq://host:port, jsonl:FILE or sqlite:FILE")
    p.add_argument("--no-crawler", action="store_true", help="don't run our own DHT crawler")
    p.add_argument("--dry-run", action="store_true", help="store and log matches, send nothing")
    p.add_argument("--log-all", action="store_true", help="log every torrent seen, not only matches")
    p.add_argument("--follow", action="store_true", help="with jsonl: keep reading as the file grows")
    p.add_argument("--exit-after", type=float, default=None, help="seconds; stop after this long")
    p.add_argument("--web", help="HOST:PORT for the page (default from rules.toml)")
    p.add_argument("--no-web", action="store_true", help="don't serve the page")
    p.set_defaults(fn=cmd_run)

    p = sub.add_parser("replay", help="run the rules over a JSON-lines capture (dry unless --push)")
    p.add_argument("file")
    p.add_argument("--push", action="store_true")
    p.add_argument("--follow", action="store_true")
    p.add_argument("--log-all", action="store_true")
    p.set_defaults(fn=cmd_replay)

    p = sub.add_parser("inject", help="feed one torrent through the rules")
    p.add_argument("source", help="magnet link, infohash, .torrent file or JSON line")
    p.add_argument("--push", action="store_true", help="send it to Transmission when a rule matches")
    p.add_argument("--rule", help="only try this rule")
    p.set_defaults(fn=cmd_inject)

    p = sub.add_parser("rerun", help="apply one rule to the untried history")
    p.add_argument("rule")
    p.add_argument("--push", action="store_true")
    p.add_argument("--all", action="store_true", help="include torrents already tried")
    p.set_defaults(fn=cmd_rerun)

    p = sub.add_parser("apply", help="apply all rules to the untried history")
    p.add_argument("--push", action="store_true", help="queue or send the matches; without it only count")
    p.set_defaults(fn=cmd_apply)

    p = sub.add_parser("reset", help="clear the tried flags: everything not in Transmission may be taken again")
    p.add_argument("--apply", action="store_true", help="then apply the rules at once (re-downloads!)")
    p.set_defaults(fn=cmd_reset)

    p = sub.add_parser("stats", help="counts from the store")
    p.set_defaults(fn=cmd_stats)

    p = sub.add_parser("backup", help="a checked copy of the store, safe while run runs; the oldest beyond --keep go")
    p.add_argument("--to", help="the folder for the copies (default: backups next to the store; another disk is better)")
    p.add_argument("--keep", type=int, default=5, help="how many copies to keep, the newest (default 5; 0 keeps all)")
    p.set_defaults(fn=cmd_backup)

    p = sub.add_parser("find", help="search the store; JSON lines, newest first (blocked torrents never show)")
    p.add_argument("words", nargs="*", help="every word must occur in the name, case-insensitively")
    p.add_argument("--files", action="store_true", help="a word may also occur in a file path")
    p.add_argument("--rule", help="taken by this rule")
    p.add_argument("--decision", choices=ALL_DECISIONS)
    p.add_argument("--label", choices=["relevant", "irrelevant", "any"], help="only labelled torrents")
    p.add_argument("--label-rule", help="with --label: labelled for this rule")
    p.add_argument("--type", action="append", help="has a file of this type (jpg or jpg,png; repeatable)")
    p.add_argument("--min-size", help="total size, e.g. 700M")
    p.add_argument("--max-size")
    p.add_argument("--days", type=float, default=0, help="seen in the last N days")
    p.add_argument("--rule-version", help="decided by this rule version (see the versions command)")
    p.add_argument("--same-files", metavar="INFOHASH",
                   help="other torrents with exactly the same file sizes: renamed re-uploads")
    p.add_argument("--limit", type=int, default=50)
    p.set_defaults(fn=cmd_find)

    p = sub.add_parser("versions", help="every rule version kept, with its definition and what it decided")
    p.add_argument("rule", nargs="?")
    p.set_defaults(fn=cmd_versions)

    p = sub.add_parser("label", help="mark a stored torrent relevant or irrelevant to a rule (score uses it)")
    p.add_argument("infohash")
    p.add_argument("label", choices=["relevant", "irrelevant", "clear"])
    p.add_argument("--rule", help="the rule it is (ir)relevant to; default: the rule that took it, else none")
    p.add_argument("--note")
    p.set_defaults(fn=cmd_label)

    p = sub.add_parser("score", help="how each rule fares against the labels: relevant taken or missed, irrelevant taken")
    p.add_argument("rule", nargs="?")
    p.set_defaults(fn=cmd_score)

    p = sub.add_parser("hook", help="run a configured hook on one torrent and print its verdict; nothing is sent")
    p.add_argument("hook", choices=HOOK_POINTS)
    p.add_argument("source", help="magnet link, infohash, .torrent file or JSON line")
    p.add_argument("--rule", help="as if this rule matched (default: the first rule that matches)")
    p.add_argument("--payload", action="store_true", help="only print what the hook would get on stdin")
    p.set_defaults(fn=cmd_hook)

    p = sub.add_parser("probe-plan", help="what fetching only the small files of a torrent costs, piece by piece")
    p.add_argument("source", help="infohash, magnet link or .torrent file")
    p.add_argument("--max-file-size", default="8M", help="the probe takes files up to this size (default 8M)")
    p.add_argument("--type", action="append", help="only files of this type (nfo or jpg,png; repeatable)")
    p.add_argument("--budget", help="at most this much to download, e.g. 64M; the cheapest files first")
    p.set_defaults(fn=cmd_probe_plan)

    p = sub.add_parser("transmission", help="magnetifier's own Transmission, pinned: install it, or see its status")
    p.add_argument("action", choices=["install", "status"],
                   help="install: fetch the pinned release, check its hash, unpack (Windows) or build (Linux); "
                        "status: the program, its version, whether it answers")
    p.add_argument("--force", action="store_true", help="install again even when the pinned version is in place")
    p.add_argument("--jobs", type=int, default=0, help="Linux: compile jobs at once (default: CPUs, memory allowing)")
    p.set_defaults(fn=cmd_transmission)

    args = ap.parse_args(argv)
    try:
        if not Path(args.config).exists():
            example = Path(__file__).with_name("rules.example.toml")
            if example.exists():
                shutil.copyfile(example, args.config)
                print(f"[magnetifier] no {args.config}: created it from {example.name}; edit it or use the page",
                      file=sys.stderr)
        cfg = load_config(args.config)
    except (OSError, ValueError, tomllib.TOMLDecodeError) as e:
        print(f"config {args.config}: {e}", file=sys.stderr)
        return 2
    return args.fn(cfg, args)


if __name__ == "__main__":
    sys.exit(main())
