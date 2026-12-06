"""The store: one SQLite file with every torrent seen, its decision and its
"tried" flag, plus the crawler's bookkeeping of hashes it has attempted."""
from __future__ import annotations

import json
import sqlite3
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Iterable, Iterator

from matching import Torrent

# Decisions. none/log/dry/blocked leave the torrent untried: a new rule may
# take it later. Everything else counts as tried.
ACTIVE = {"pending", "download", "done"}           # in Transmission, watched by the pusher
IN_TRANSMISSION = ACTIVE | {"dup"}
UNTRIED = {"none", "log", "dry", "blocked"}
ALL_DECISIONS = ["none", "blocked", "log", "dry", "queued", "waiting", "pending", "download", "done",
                 "finished", "post-failed", "stalled", "dup", "rejected", "nometa", "gone", "error",
                 "dismissed"]

SCHEMA = """
CREATE TABLE IF NOT EXISTS torrents (
    infohash   TEXT PRIMARY KEY,
    name       TEXT NOT NULL,
    size       INTEGER NOT NULL,
    nfiles     INTEGER NOT NULL,
    files      TEXT NOT NULL,
    seen_at    INTEGER NOT NULL,
    rule       TEXT,
    decision   TEXT NOT NULL,
    tr_id      INTEGER,
    pushed_at  INTEGER,
    tried      INTEGER NOT NULL DEFAULT 0,
    note       TEXT,
    info       BLOB,
    done_at    INTEGER,
    post       TEXT,
    updated_at INTEGER
);
CREATE TABLE IF NOT EXISTS seen (
    infohash     TEXT PRIMARY KEY,
    first_seen   INTEGER NOT NULL,
    last_attempt INTEGER,
    attempts     INTEGER NOT NULL DEFAULT 0,
    ok           INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT);
"""
# Created after _migrate(), so a database from an older version gets its new columns first.
INDEXES = """
CREATE INDEX IF NOT EXISTS torrents_decision ON torrents(decision);
CREATE INDEX IF NOT EXISTS torrents_seen ON torrents(seen_at);
CREATE INDEX IF NOT EXISTS torrents_tried ON torrents(tried);
"""

ROW_FIELDS = ["infohash", "name", "size", "nfiles", "seen_at", "rule", "decision", "tr_id", "pushed_at",
              "tried", "note", "done_at", "post", "updated_at"]
_ROW_SQL = ", ".join(ROW_FIELDS)


@dataclass
class Stored:
    torrent: Torrent
    decision: str
    rule: str | None
    tr_id: int | None = None
    tried: bool = False
    note: str | None = None
    info: bytes | None = None
    seen_at: int = 0
    pushed_at: int | None = None
    done_at: int | None = None
    post: dict | None = None


class Store:
    def __init__(self, path: str, commit_every: float = 2.0):
        self.path = path
        if path != ":memory:":
            Path(path).parent.mkdir(parents=True, exist_ok=True)
        # The web page's threads use this connection too, under Engine.lock.
        self.db = sqlite3.connect(path, check_same_thread=False)
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.execute("PRAGMA synchronous=NORMAL")
        self.db.executescript(SCHEMA)
        self._migrate()
        self.db.executescript(INDEXES)
        self.db.commit()
        self.commit_every = commit_every
        self._dirty = 0
        self._last_commit = time.monotonic()

    def _migrate(self) -> None:
        have = {row[1] for row in self.db.execute("PRAGMA table_info(torrents)")}
        for col, decl in (("tried", "INTEGER NOT NULL DEFAULT 0"), ("note", "TEXT"), ("info", "BLOB"),
                          ("done_at", "INTEGER"), ("post", "TEXT"), ("updated_at", "INTEGER")):
            if col not in have:
                self.db.execute(f"ALTER TABLE torrents ADD COLUMN {col} {decl}")

    # -- writes ---------------------------------------------------------------

    def insert(self, t: Torrent, rule: str | None, decision: str, info: bytes | None = None,
               note: str | None = None) -> bool:
        """INSERT OR IGNORE. Returns True when the torrent was new."""
        now = int(time.time())
        cur = self.db.execute(
            "INSERT OR IGNORE INTO torrents(infohash, name, size, nfiles, files, seen_at, rule, decision, tried,"
            " note, info, updated_at, pushed_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (t.infohash, t.name, t.total_size(), len(t.real_files()), json.dumps(t.files, ensure_ascii=False),
             now, rule, decision, 0 if decision in UNTRIED else 1, note, info, now,
             now if decision in ("pending", "download", "queued", "waiting") else None))
        self._dirty += 1
        return cur.rowcount == 1

    def set_decision(self, infohash: str, decision: str, tr_id: int | None = None, rule: str | None = None,
                     note: str | None = None, post: dict | None = None) -> None:
        now = int(time.time())
        self.db.execute(
            "UPDATE torrents SET decision=?, tr_id=COALESCE(?, tr_id), rule=COALESCE(?, rule),"
            " tried=CASE WHEN ? THEN tried ELSE 1 END,"
            " pushed_at=CASE WHEN ? IN ('download','pending','queued','waiting') THEN ? ELSE pushed_at END,"
            " done_at=CASE WHEN ? IN ('done','finished','post-failed') THEN COALESCE(done_at, ?) ELSE done_at END,"
            " note=COALESCE(?, note), post=COALESCE(?, post), updated_at=? WHERE infohash=?",
            (decision, tr_id, rule, decision in UNTRIED, decision, now, decision, now, note,
             json.dumps(post, ensure_ascii=False) if post is not None else None, now, infohash))
        self._dirty += 1

    def set_tr_id(self, infohash: str, tr_id: int) -> None:
        """Transmission numbers its torrents per session; after it restarts the same torrent can carry a new id."""
        self.db.execute("UPDATE torrents SET tr_id=?, updated_at=? WHERE infohash=?", (tr_id, int(time.time()), infohash))
        self._dirty += 1

    def set_info(self, infohash: str, info: bytes, files: list[tuple[str, int]] | None = None) -> None:
        if files is not None:
            self.db.execute("UPDATE torrents SET info=?, files=?, size=?, nfiles=? WHERE infohash=?",
                            (info, json.dumps(files, ensure_ascii=False),
                             sum(s for _, s in files), len(files), infohash))
        else:
            self.db.execute("UPDATE torrents SET info=? WHERE infohash=?", (info, infohash))
        self._dirty += 1

    def set_files(self, infohash: str, files: list[tuple[str, int]]) -> None:
        self.db.execute("UPDATE torrents SET files=?, size=?, nfiles=? WHERE infohash=?",
                        (json.dumps(files, ensure_ascii=False), sum(s for _, s in files), len(files), infohash))
        self._dirty += 1

    def reset_tried(self) -> int:
        """Makes every torrent that is not in Transmission eligible again."""
        active = ",".join("?" * len(IN_TRANSMISSION))
        cur = self.db.execute(
            f"UPDATE torrents SET tried=0, decision='none', rule=NULL, tr_id=NULL, note=NULL, post=NULL,"
            f" updated_at=? WHERE decision NOT IN ({active})", (int(time.time()), *IN_TRANSMISSION))
        self._dirty += 1
        return cur.rowcount

    def prune(self, days: int) -> int:
        if days <= 0:
            return 0
        cutoff = int(time.time()) - days * 86400
        cur = self.db.execute("DELETE FROM torrents WHERE tried=0 AND seen_at < ?", (cutoff,))
        n = cur.rowcount
        self.db.execute("DELETE FROM seen WHERE ok=0 AND COALESCE(last_attempt, first_seen) < ?", (cutoff,))
        self._dirty += 1
        return n

    def maybe_commit(self, force: bool = False) -> None:
        if self._dirty and (force or time.monotonic() - self._last_commit >= self.commit_every):
            self.db.commit()
            self._dirty = 0
            self._last_commit = time.monotonic()

    # -- the crawler's bookkeeping -------------------------------------------------

    def seen_attempt(self, infohash: str, ok: bool) -> None:
        now = int(time.time())
        self.db.execute(
            "INSERT INTO seen(infohash, first_seen, last_attempt, attempts, ok) VALUES (?,?,?,1,?)"
            " ON CONFLICT(infohash) DO UPDATE SET last_attempt=excluded.last_attempt,"
            " attempts=attempts+1, ok=MAX(ok, excluded.ok)", (infohash, now, now, 1 if ok else 0))
        self._dirty += 1

    def seen_stats(self) -> dict:
        total, ok = self.db.execute("SELECT COUNT(*), COALESCE(SUM(ok), 0) FROM seen").fetchone()
        return {"attempted": total, "fetched": ok, "failed": total - ok}

    # -- reads ----------------------------------------------------------------

    @staticmethod
    def _torrent(h: str, name: str, files: str) -> Torrent:
        return Torrent(h, name, [(p, int(s)) for p, s in json.loads(files)])

    def iter_torrents(self, untried_only: bool = False) -> Iterator[Stored]:
        sql = "SELECT infohash, name, files, decision, rule, tried FROM torrents"
        if untried_only:
            sql += " WHERE tried=0"
        for h, name, files, decision, rule, tried in self.db.execute(sql + " ORDER BY seen_at"):
            yield Stored(self._torrent(h, name, files), decision, rule, tried=bool(tried))

    def iter_recent(self, limit: int) -> Iterator[Stored]:
        cur = self.db.execute("SELECT infohash, name, files, decision, rule, tried FROM torrents"
                              " ORDER BY rowid DESC LIMIT ?", (limit,))
        for h, name, files, decision, rule, tried in cur:
            yield Stored(self._torrent(h, name, files), decision, rule, tried=bool(tried))

    def get(self, infohash: str) -> Stored | None:
        row = self.db.execute(
            "SELECT infohash, name, files, decision, rule, tr_id, tried, note, info, seen_at, pushed_at, done_at, post"
            " FROM torrents WHERE infohash=?", (infohash,)).fetchone()
        if row is None:
            return None
        h, name, files, decision, rule, tr_id, tried, note, info, seen_at, pushed_at, done_at, post = row
        return Stored(self._torrent(h, name, files), decision, rule, tr_id, bool(tried), note, info,
                      seen_at, pushed_at, done_at, json.loads(post) if post else None)

    def _rows(self, sql: str, params: Iterable) -> list[dict]:
        out = []
        for row in self.db.execute(sql, tuple(params)):
            d = dict(zip(ROW_FIELDS, row))
            d["tried"] = bool(d["tried"])
            d["post"] = json.loads(d["post"]) if d.get("post") else None
            out.append(d)
        return out

    def recent(self, limit: int = 200, decisions: Iterable[str] | None = None,
               exclude: Iterable[str] = ("none",)) -> list[dict]:
        """Newest first, as dicts for the page."""
        where, params = [], []
        if decisions:
            ds = list(decisions)
            where.append(f"decision IN ({','.join('?' * len(ds))})")
            params += ds
        ex = list(exclude or [])
        if ex:
            where.append(f"decision NOT IN ({','.join('?' * len(ex))})")
            params += ex
        sql = f"SELECT {_ROW_SQL} FROM torrents"
        if where:
            sql += " WHERE " + " AND ".join(where)
        sql += " ORDER BY rowid DESC LIMIT ?"
        params.append(limit)
        return self._rows(sql, params)

    def active(self, limit: int = 200) -> list[dict]:
        """What the pusher watches in Transmission, newest push first."""
        ds = ",".join("?" * len(ACTIVE))
        return self._rows(f"SELECT {_ROW_SQL} FROM torrents WHERE tr_id IS NOT NULL AND decision IN ({ds})"
                          " ORDER BY pushed_at DESC, rowid DESC LIMIT ?", (*ACTIVE, limit))

    def finished(self, limit: int = 50) -> list[dict]:
        return self._rows(f"SELECT {_ROW_SQL} FROM torrents WHERE decision IN ('finished','post-failed','stalled')"
                          " ORDER BY COALESCE(done_at, updated_at) DESC, rowid DESC LIMIT ?", (limit,))

    def waiting(self, limit: int = 50) -> list[dict]:
        """Matches waiting for a free download slot, oldest first."""
        return self._rows(f"SELECT {_ROW_SQL} FROM torrents WHERE decision='waiting'"
                          " ORDER BY pushed_at ASC, rowid ASC LIMIT ?", (limit,))

    def count(self, decision: str) -> int:
        return self.db.execute("SELECT COUNT(*) FROM torrents WHERE decision=?", (decision,)).fetchone()[0]

    def rule_counts(self) -> dict[str, int]:
        return dict(self.db.execute(
            "SELECT rule, COUNT(*) FROM torrents WHERE rule IS NOT NULL AND decision != 'none' GROUP BY rule"))

    def stats(self) -> dict:
        rows = self.db.execute("SELECT decision, COUNT(*) FROM torrents GROUP BY decision").fetchall()
        total = sum(c for _, c in rows)
        untried = self.db.execute("SELECT COUNT(*) FROM torrents WHERE tried=0").fetchone()[0]
        first, last = self.db.execute("SELECT MIN(seen_at), MAX(seen_at) FROM torrents").fetchone()
        return {"total": total, "untried": untried, "by_decision": dict(rows), "first_seen": first,
                "last_seen": last, "seen": self.seen_stats(),
                "db_bytes": Path(self.path).stat().st_size if Path(self.path).exists() else 0}

    def meta_get(self, key: str) -> str | None:
        row = self.db.execute("SELECT value FROM meta WHERE key=?", (key,)).fetchone()
        return row[0] if row else None

    def meta_set(self, key: str, value) -> None:
        self.db.execute("INSERT OR REPLACE INTO meta(key, value) VALUES (?,?)", (key, str(value)))
        self._dirty += 1

    def close(self) -> None:
        self.maybe_commit(force=True)
        self.db.close()


class KnownHashes:
    """A read-only view for the crawler's thread: is this hash already stored,
    or attempted too recently / too often to try again? WAL mode lets this
    second connection read while the main one writes."""

    def __init__(self, path: str, settings_get):
        self.settings_get = settings_get
        if path == ":memory:":
            self.db = None
        else:
            self.db = sqlite3.connect(f"file:{path}?mode=ro", uri=True, check_same_thread=False)

    def __call__(self, infohash: str) -> bool:
        if self.db is None:
            return False
        try:
            if self.db.execute("SELECT 1 FROM torrents WHERE infohash=?", (infohash,)).fetchone():
                return True
            row = self.db.execute("SELECT attempts, last_attempt, ok FROM seen WHERE infohash=?",
                                  (infohash,)).fetchone()
        except sqlite3.Error:
            return False
        if row is None:
            return False
        attempts, last_attempt, ok = row
        if ok:
            return True
        s = self.settings_get()
        if attempts > int(s.get("fetch_attempts", 2)):
            return True
        return bool(last_attempt) and time.time() - last_attempt < float(s.get("fetch_retry_hours", 6)) * 3600

    def close(self) -> None:
        if self.db is not None:
            self.db.close()
