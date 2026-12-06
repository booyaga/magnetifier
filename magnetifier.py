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
"""
from __future__ import annotations

import argparse
import base64
import json
import os
import queue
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

from bencode import (make_magnet, summary_to_torrent, torrent_from_any, torrent_from_bytes,  # noqa: F401
                     torrent_from_file, torrent_from_magnet)
from config import (SECTIONS, Config, check_section, clean_rule, compile_rules, load_config,  # noqa: F401
                    new_config, save_config)
from crawler import Crawler
from matching import (MANUAL_RULE, Match, Rule, Torrent, check_files, evaluate, first_match, human)
from post import PostJob, PostWorker
from store import ACTIVE, ALL_DECISIONS, IN_TRANSMISSION, UNTRIED, KnownHashes, Store, Stored  # noqa: F401
from transmission import Transmission, TransmissionError

__version__ = "0.2.2"

# Decisions for which a torrent's info dict is kept in the store (a rule took it).
KEEP_INFO = {"pending", "queued", "waiting"}
REFETCH_TIMEOUT = 15.0      # seconds to look for a dropped info dict in the DHT before using a magnet

TR_FIELDS = ["id", "name", "hashString", "percentDone", "status", "isFinished", "leftUntilDone", "rateDownload",
             "error", "errorString", "metadataPercentComplete", "files", "wanted", "downloadDir", "doneDate"]


# --------------------------------------------------------------------------
# Log: one JSON line per event
# --------------------------------------------------------------------------

class Log:
    def __init__(self, path: str = "", quiet: bool = False):
        self.f = open(path, "a", encoding="utf-8") if path else None
        self.quiet = quiet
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


# --------------------------------------------------------------------------
# Pusher: hands matches to Transmission, watches them, starts post-processing
# --------------------------------------------------------------------------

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
        staging = self.cfg_get().transmission.get("staging_dir", "")
        now = time.monotonic()
        try:
            if metainfo is not None:
                tid, dup = self.tr.add(metainfo_b64=base64.b64encode(metainfo).decode(),
                                       download_dir=staging, labels=labels, paused=True)
                if dup:
                    return self._dup(torrent, rule, tid)
                t = self.tr.get([tid], ["id", "files"])
                files = [(f["name"], int(f["length"])) for f in (t[0].get("files") if t else [])]
                return self._select(tid, torrent, rule, files, start=True)
            tid, dup = self.tr.add(magnet=make_magnet(torrent.infohash, torrent.name),
                                   download_dir=staging, labels=labels, paused=False)
            if dup:
                return self._dup(torrent, rule, tid)
            self.watched[tid] = Watched(torrent, rule, "pending",
                                        deadline=now + float(self.cfg_get().downloads["metadata_timeout"]),
                                        last_change=now)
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

    def _select(self, tid: int, torrent: Torrent, rule: Rule, files: list[tuple[str, int]], start: bool) -> str:
        fc = check_files(rule, files, self.cfg_get().bl)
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
            self._select(tid, w.torrent, w.rule, files, start=False)
        elif now > w.deadline:
            self.counts["nometa"] += 1
            self.tr.remove([tid], delete_data=True)
            self.store.set_decision(w.torrent.infohash, "nometa", rule=w.rule.name)
            self.log.event("metadata-timeout", hash=w.torrent.infohash, name=w.torrent.name,
                           rule=w.rule.name, tr_id=tid)
            del self.watched[tid]

    def _tick_download(self, tid: int, w: Watched, t: dict, now: float, d: dict) -> None:
        pct = float(t.get("percentDone") or 0.0)
        if pct > w.percent + 1e-9:
            w.percent = pct
            w.last_change = now
        if pct >= 1.0 and int(t.get("status", 4)) not in (1, 2):
            w.phase = "done"
            w.done_at = time.time()
            self.counts["done"] += 1
            self.store.set_decision(w.torrent.infohash, "done", rule=w.rule.name)
            self.log.event("done", hash=w.torrent.infohash, name=w.torrent.name, rule=w.rule.name, tr_id=tid)
            return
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
            self.post.submit(job, cfg.downloads, cfg.transmission)

    def post_done(self, job: PostJob, res: dict) -> None:
        """Called (under the engine lock) when post-processing of a job ended."""
        decision = "finished" if res.get("ok") else "post-failed"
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
                 dry: bool = False, log_all: bool = False):
        self.cfg = cfg
        self.rules = cfg.rules
        self.store = store
        self.log = log
        self.pusher = pusher
        if pusher is not None:
            pusher.cfg_get = lambda: self.cfg
        self.dry = dry or pusher is None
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
        self.threads: list[threading.Thread] = []
        self._stop = threading.Event()
        self._last_prune = time.monotonic()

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
        if match.rule.ask:
            return "queued"
        if self.dry:
            return "dry"
        if self.max_active_reached():
            return "waiting"
        return "pending"

    def handle(self, torrent: Torrent, metainfo: bytes | None = None) -> str:
        with self.lock:
            self.counts["seen"] += 1
            self._bump(1)
            hit = self.cfg.bl.check(torrent)
            match = None if hit else first_match(self.rules, torrent, self.cfg.bl)
            decision = "blocked" if hit else self._decide(match)
            rule_name = match.rule.name if match else None
            # The info dict (with every piece hash, ~60 KB) is kept only for torrents a rule takes;
            # a later rule that takes an old torrent fetches it again (see metainfo_for).
            keep = metainfo if decision in KEEP_INFO else None
            if not self.store.insert(torrent, rule_name, decision, info=keep, note=hit or None):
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
            fc = match.files
            self.log.event("match", hash=torrent.infohash, name=torrent.name, rule=rule_name, decision=decision,
                           wanted=len(fc.wanted) if fc else None, files=fc.nfiles if fc else None,
                           wanted_bytes=fc.wanted_bytes if fc else None, total_bytes=fc.total_bytes if fc else None)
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
            self.store.set_decision(h, "pending", rule=rule.name)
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
                decisions[decision] += 1
                if decision == "pending":
                    full = self.store.get(t.infohash)
                    self.store.set_decision(t.infohash, "pending", rule=match.rule.name)
                    decisions[self.pusher.push(t, match, self.metainfo_for(full) if full else None)] += 1
                    decisions["pending"] -= 1
                else:
                    self.store.set_decision(t.infohash, decision, rule=match.rule.name)
                    self.log.event("match", hash=t.infohash, name=t.name, rule=match.rule.name, decision=decision,
                                   source="history")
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
                self.store.set_decision(infohash, "waiting", rule=rule.name)
                self.store.maybe_commit(force=True)
                return "waiting"
            self.store.set_decision(infohash, "pending", rule=rule.name)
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
                    self.store.insert(torrent, rule.name, "pending", info=metainfo)
                else:
                    self.store.set_decision(torrent.infohash, "pending", rule=rule.name)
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
              f"waiting={c['waiting']} dup={c['dup']} rejected={c['rejected']} nometa={c['nometa']} "
              f"stalled={c['stalled']} error={c['error']} active={active}"
              + (f" | crawler nodes={cr.get('nodes')} samples={cr.get('samples')} fetched={cr.get('fetched')} "
                 f"failed={cr.get('failed')} queue={cr.get('queue')}" if cr else ""),
              file=sys.stderr, flush=True)

    def start_sources(self, source_spec: str | None = None, follow: bool = False, use_crawler: bool = True) -> None:
        if use_crawler and self.cfg.crawler.get("enabled", True):
            self.known = KnownHashes(self.store.path, lambda: self.cfg.crawler)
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

    def run(self, exit_after: float | None = None, status_every: float = 60.0) -> None:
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
# Command line
# --------------------------------------------------------------------------

def _open(cfg: Config, args, need_transmission: bool) -> tuple[Store, Log, Pusher | None]:
    db = args.db or cfg.resolve(cfg.magnetifier["db"])
    store = Store(db, float(cfg.magnetifier["commit_every"]))
    log = Log(cfg.resolve(cfg.magnetifier["log"]))
    pusher = None
    if need_transmission:
        tr = Transmission(cfg.transmission["url"], cfg.transmission.get("user", ""),
                          cfg.transmission.get("password", ""))
        pusher = Pusher(tr, store, log, lambda: cfg)
    return store, log, pusher


def _print_rule(r: Rule) -> None:
    kw = lambda ks: ", ".join(k.raw for k in ks) or "-"  # noqa: E731
    print(f"  [{r.name}] action={r.action} scope={r.scope}{' substring' if r.substring else ''}"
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
    print(f"db: {cfg.resolve(cfg.magnetifier['db'])}")
    c = cfg.crawler
    print(f"crawler: {'on' if c['enabled'] else 'off'} (max_rps {c['max_rps']}, {c['fetch_concurrency']} fetches at once)"
          f"{'  feed: ' + c['source'] if c['source'] else ''}")
    print(f"web: {cfg.magnetifier['web'] or '(off)'}")
    d = cfg.downloads
    print(f"downloads: destination {d['destination'] or '(none: files stay in Transmission)'}; move {d['move']};"
          f" extract {'on' if d['extract'] else 'off'}; stall after {d['stall_hours']} h; max_active {d['max_active'] or 'unlimited'}")
    for r in d["routes"]:
        print(f"  route: {', '.join(r['types'])} -> {r['dir']}")
    b = cfg.blacklist
    print(f"blacklist: {'on' if b['enabled'] else 'off'}, {len(b['words'])} words, {len(b['substrings'])} substrings,"
          f" {len(b['regex'])} regex, scope {b['scope']}")
    print(f"rules: {len(cfg.rules)}")
    for r in cfg.rules:
        _print_rule(r)
    tr = Transmission(cfg.transmission["url"], cfg.transmission.get("user", ""), cfg.transmission.get("password", ""))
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


def cmd_run(cfg: Config, args) -> int:
    store, log, pusher = _open(cfg, args, need_transmission=not args.dry_run)
    engine = Engine(cfg, store, log, pusher, dry=args.dry_run, log_all=args.log_all or cfg.magnetifier["log_all"])
    resumed = pusher.resume(cfg.rules_by_name) if pusher else 0
    if pusher:
        engine.post = PostWorker(pusher.tr, log.event, engine.post_done)
        pusher.post = engine.post
        engine.post.start()
    web = None if args.no_web else (args.web or cfg.magnetifier["web"])
    server = None
    if web:
        import webui
        server = webui.start(engine, web)
    engine.start_sources(args.source, follow=args.follow, use_crawler=not args.no_crawler)
    log.event("start", version=__version__, source=engine.source or "(none)", dry=engine.dry, rules=len(cfg.rules),
              db=store.path, resumed=resumed, web=web or None)
    if not engine.source:
        print("[magnetifier] no source: the crawler is off and no feed is set", file=sys.stderr)
    try:
        engine.run(exit_after=args.exit_after)
    finally:
        if server:
            server.shutdown()
        store.close()
    return 0


def cmd_replay(cfg: Config, args) -> int:
    store, log, pusher = _open(cfg, args, need_transmission=args.push)
    engine = Engine(cfg, store, log, pusher, dry=not args.push, log_all=args.log_all)
    log.event("start", version=__version__, source=f"jsonl:{args.file}", dry=engine.dry, rules=len(cfg.rules),
              db=store.path)
    try:
        engine.run_source(source_jsonl(args.file, follow=args.follow))
    finally:
        store.close()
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
        store.insert(torrent, match.rule.name, "pending", info=metainfo)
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
    matched = pushed = 0
    try:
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
            if args.push and rule.action == "download":
                full = store.get(t.infohash)
                store.set_decision(t.infohash, "pending", rule=rule.name)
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
    return 0


def cmd_apply(cfg: Config, args) -> int:
    store, log, pusher = _open(cfg, args, need_transmission=args.push)
    engine = Engine(cfg, store, log, pusher, dry=not args.push)
    try:
        out = engine.apply_history(push=args.push)
        if pusher:
            _wait_for_pusher(pusher, float(cfg.downloads["metadata_timeout"]))
    finally:
        store.close()
    print(json.dumps(out, ensure_ascii=False))
    return 0


def cmd_reset(cfg: Config, args) -> int:
    store, log, pusher = _open(cfg, args, need_transmission=args.apply)
    engine = Engine(cfg, store, log, pusher, dry=not args.apply)
    try:
        out = engine.reset_tried(apply=args.apply)
        if pusher:
            _wait_for_pusher(pusher, float(cfg.downloads["metadata_timeout"]))
    finally:
        store.close()
    print(json.dumps(out, ensure_ascii=False))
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
