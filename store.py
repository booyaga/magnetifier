"""The store: one SQLite file with every torrent seen, its decision and its
"tried" flag, the crawler's bookkeeping of hashes it has attempted, the
user's labels (this torrent is relevant, or not, to that rule) and every
version of the rules that decided something."""
from __future__ import annotations

import hashlib
import json
import sqlite3
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Iterable, Iterator

from matching import Rule, Torrent, extension, is_padding, normalize, rule_definition

# Decisions. none/log/dry/blocked/reupload leave the torrent untried: a new
# rule (or apply, once the other copy failed) may take it later. Everything
# else counts as tried.
ACTIVE = {"pending", "download", "done"}           # in Transmission, watched by the pusher
IN_TRANSMISSION = ACTIVE | {"dup"}
UNTRIED = {"none", "log", "dry", "blocked", "reupload"}
ALL_DECISIONS = ["none", "blocked", "log", "dry", "judging", "queued", "waiting", "pending", "download", "done",
                 "finished", "post-failed", "stalled", "dup", "reupload", "rejected", "nometa", "gone", "error",
                 "dismissed"]
# A copy with one of these was taken (or waits for a verdict): a renamed
# re-upload of the same files is not taken again (decision "reupload").
TAKEN = {"judging", "queued", "waiting", "pending", "download", "done", "finished", "post-failed", "dup"}
# Failed for want of peers: taken again when the DHT shows the hash again ([downloads] wake).
WAKE_FROM = {"nometa", "stalled"}
LABELS = ("relevant", "irrelevant")
MIB = 1 << 20


def sizes_hash(files: Iterable[tuple[str, int]]) -> str | None:
    """A hash of the exact sizes of a torrent's real files, sorted: the same
    files under other names (a renamed re-upload with another infohash) give
    the same hash. None when the sizes say too little to tell torrents apart:
    under 1 MiB in all, or one size only that is under 100 MiB or a whole
    number of MiB (disk images and test files come in such sizes)."""
    sizes = sorted(int(s) for p, s in files if not is_padding(p))
    if not sizes or sum(sizes) < MIB:
        return None
    if sizes[0] == sizes[-1] and (sizes[0] < 100 * MIB or sizes[0] % MIB == 0):
        return None
    return hashlib.sha1(",".join(map(str, sizes)).encode()).hexdigest()[:16]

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
    updated_at INTEGER,
    sizes_hash TEXT,                       -- sizes_hash(files): the same files under another name
    wakes      INTEGER NOT NULL DEFAULT 0, -- times taken again after failing for want of peers
    rule_version TEXT                      -- the version of the rule that decided (rule_versions)
);
CREATE TABLE IF NOT EXISTS rule_versions (
    rule       TEXT NOT NULL,
    version    TEXT NOT NULL,
    definition TEXT NOT NULL,              -- matching.rule_definition as JSON
    first_at   INTEGER NOT NULL,           -- when this version was first in force
    PRIMARY KEY (rule, version)
);
CREATE TABLE IF NOT EXISTS seen (
    infohash     TEXT PRIMARY KEY,
    first_seen   INTEGER NOT NULL,
    last_attempt INTEGER,
    attempts     INTEGER NOT NULL DEFAULT 0,
    ok           INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT);
CREATE TABLE IF NOT EXISTS labels (
    infohash TEXT NOT NULL,
    rule     TEXT NOT NULL DEFAULT '',
    label    TEXT NOT NULL,
    note     TEXT,
    at       INTEGER NOT NULL,
    PRIMARY KEY (infohash, rule)
);
"""
# Created after _migrate(), so a database from an older version gets its new columns first.
INDEXES = """
CREATE INDEX IF NOT EXISTS torrents_decision ON torrents(decision);
CREATE INDEX IF NOT EXISTS torrents_seen ON torrents(seen_at);
CREATE INDEX IF NOT EXISTS torrents_tried ON torrents(tried);
CREATE INDEX IF NOT EXISTS torrents_sizes ON torrents(sizes_hash);
CREATE INDEX IF NOT EXISTS torrents_version ON torrents(rule_version);
"""

ROW_FIELDS = ["infohash", "name", "size", "nfiles", "seen_at", "rule", "decision", "tr_id", "pushed_at",
              "tried", "note", "done_at", "post", "updated_at", "sizes_hash", "wakes", "rule_version"]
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
    wakes: int = 0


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
                          ("done_at", "INTEGER"), ("post", "TEXT"), ("updated_at", "INTEGER"),
                          ("sizes_hash", "TEXT"), ("wakes", "INTEGER NOT NULL DEFAULT 0"),
                          ("rule_version", "TEXT")):
            if col not in have:
                self.db.execute(f"ALTER TABLE torrents ADD COLUMN {col} {decl}")
        if "sizes_hash" not in have:        # once, for a store from before 0.4.0
            rows = self.db.execute("SELECT infohash, files FROM torrents").fetchall()
            self.db.executemany("UPDATE torrents SET sizes_hash=? WHERE infohash=?",
                                ((sizes_hash(json.loads(files)), h) for h, files in rows))

    # -- writes ---------------------------------------------------------------

    def insert(self, t: Torrent, rule: str | None, decision: str, info: bytes | None = None,
               note: str | None = None, version: str | None = None) -> bool:
        """INSERT OR IGNORE. Returns True when the torrent was new. version is
        the version of the rule that decided (Rule.version)."""
        now = int(time.time())
        cur = self.db.execute(
            "INSERT OR IGNORE INTO torrents(infohash, name, size, nfiles, files, seen_at, rule, decision, tried,"
            " note, info, updated_at, pushed_at, sizes_hash, rule_version) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (t.infohash, t.name, t.total_size(), len(t.real_files()), json.dumps(t.files, ensure_ascii=False),
             now, rule, decision, 0 if decision in UNTRIED else 1, note, info, now,
             now if decision in ("pending", "download", "queued", "waiting") else None,
             sizes_hash(t.files), (version or None) if rule else None))
        self._dirty += 1
        return cur.rowcount == 1

    def set_decision(self, infohash: str, decision: str, tr_id: int | None = None, rule: str | None = None,
                     note: str | None = None, post: dict | None = None, version: str | None = None) -> None:
        """version: the version of the rule that decided now (Rule.version; ""
        for the manual rule). Without it the stored version stays, unless
        another rule is named: then it is cleared."""
        now = int(time.time())
        self.db.execute(
            "UPDATE torrents SET decision=?, tr_id=COALESCE(?, tr_id), rule=COALESCE(?, rule),"
            " tried=CASE WHEN ? THEN tried ELSE 1 END,"
            " pushed_at=CASE WHEN ? IN ('download','pending','queued','waiting') THEN ? ELSE pushed_at END,"
            " done_at=CASE WHEN ? IN ('done','finished','post-failed') THEN COALESCE(done_at, ?) ELSE done_at END,"
            " note=COALESCE(?, note), post=COALESCE(?, post), updated_at=?,"
            " rule_version=CASE WHEN ? IS NOT NULL THEN NULLIF(?, '')"
            " WHEN ? IS NOT NULL AND ? IS NOT rule THEN NULL ELSE rule_version END WHERE infohash=?",
            (decision, tr_id, rule, decision in UNTRIED, decision, now, decision, now, note,
             json.dumps(post, ensure_ascii=False) if post is not None else None, now,
             version, version, rule, rule, infohash))
        self._dirty += 1

    def add_wake(self, infohash: str) -> int:
        """Counts one more wake (taken again after failing for want of peers); returns the count."""
        self.db.execute("UPDATE torrents SET wakes=wakes+1 WHERE infohash=?", (infohash,))
        self._dirty += 1
        row = self.db.execute("SELECT wakes FROM torrents WHERE infohash=?", (infohash,)).fetchone()
        return int(row[0]) if row else 0

    def note_rules(self, rules: Iterable[Rule]) -> None:
        """Keeps every rule version put in force: its name, version, definition
        and when it was first seen. Old versions stay, so what a rule matched
        before an edit can still be asked (rule_versions, find --rule-version)."""
        now = int(time.time())
        for r in rules:
            if r.version:
                self.db.execute("INSERT OR IGNORE INTO rule_versions(rule, version, definition, first_at)"
                                " VALUES (?,?,?,?)", (r.name, r.version,
                                                      json.dumps(rule_definition(r), ensure_ascii=False), now))
        self._dirty += 1

    def set_tr_id(self, infohash: str, tr_id: int) -> None:
        """Transmission numbers its torrents per session; after it restarts the same torrent can carry a new id."""
        self.db.execute("UPDATE torrents SET tr_id=?, updated_at=? WHERE infohash=?", (tr_id, int(time.time()), infohash))
        self._dirty += 1

    def set_info(self, infohash: str, info: bytes, files: list[tuple[str, int]] | None = None) -> None:
        self.db.execute("UPDATE torrents SET info=? WHERE infohash=?", (info, infohash))
        if files is not None:
            self.set_files(infohash, files)
        self._dirty += 1

    def set_files(self, infohash: str, files: list[tuple[str, int]]) -> None:
        self.db.execute("UPDATE torrents SET files=?, size=?, nfiles=?, sizes_hash=? WHERE infohash=?",
                        (json.dumps(files, ensure_ascii=False), sum(s for _, s in files), len(files),
                         sizes_hash(files), infohash))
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
        cur = self.db.execute("DELETE FROM torrents WHERE tried=0 AND seen_at < ?"
                              " AND infohash NOT IN (SELECT infohash FROM labels)", (cutoff,))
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
            "SELECT infohash, name, files, decision, rule, tr_id, tried, note, info, seen_at, pushed_at, done_at, post,"
            " wakes FROM torrents WHERE infohash=?", (infohash,)).fetchone()
        if row is None:
            return None
        h, name, files, decision, rule, tr_id, tried, note, info, seen_at, pushed_at, done_at, post, wakes = row
        return Stored(self._torrent(h, name, files), decision, rule, tr_id, bool(tried), note, info,
                      seen_at, pushed_at, done_at, json.loads(post) if post else None, int(wakes or 0))

    def same_files(self, t: Torrent, decisions: Iterable[str] = TAKEN) -> dict | None:
        """The first stored torrent, other than t, with the same file sizes
        (sizes_hash) and one of these decisions; None if there is none or if
        t's sizes say too little."""
        fp = sizes_hash(t.files)
        ds = list(decisions)
        if fp is None or not ds:
            return None
        row = self.db.execute(
            f"SELECT infohash, name, decision FROM torrents WHERE sizes_hash=? AND infohash!=?"
            f" AND decision IN ({','.join('?' * len(ds))}) ORDER BY seen_at, rowid LIMIT 1",
            (fp, t.infohash, *ds)).fetchone()
        return dict(zip(("infohash", "name", "decision"), row)) if row else None

    def rule_versions(self, rule: str | None = None) -> list[dict]:
        """Every rule version kept, per rule oldest first, with what each decided
        (stored torrents by decision, as last decided)."""
        sql, params = "SELECT rule, version, definition, first_at FROM rule_versions", []
        if rule:
            sql += " WHERE rule=?"
            params.append(rule)
        out = []
        for name, version, definition, first_at in self.db.execute(sql + " ORDER BY rule, first_at, rowid",
                                                                   params).fetchall():
            decided = dict(self.db.execute("SELECT decision, COUNT(*) FROM torrents WHERE rule_version=? AND rule=?"
                                           " GROUP BY decision ORDER BY decision", (version, name)))
            out.append({"rule": name, "version": version, "first_at": first_at, "decided": decided,
                        "definition": json.loads(definition)})
        return out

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

    # -- labels: the user's own judgement, to score rules and hooks against --------

    def set_label(self, infohash: str, label: str | None, rule: str = "", note: str | None = None) -> None:
        """Marks a stored torrent relevant or irrelevant to a rule ("" = in general);
        None, "" or "clear" removes the label."""
        if self.db.execute("SELECT 1 FROM torrents WHERE infohash=?", (infohash,)).fetchone() is None:
            raise KeyError("unknown torrent")
        if label in (None, "", "clear"):
            self.db.execute("DELETE FROM labels WHERE infohash=? AND rule=?", (infohash, rule or ""))
        elif label not in LABELS:
            raise ValueError(f"a label is {' or '.join(LABELS)}, not {label!r}")
        else:
            self.db.execute("INSERT INTO labels(infohash, rule, label, note, at) VALUES (?,?,?,?,?)"
                            " ON CONFLICT(infohash, rule) DO UPDATE SET label=excluded.label,"
                            " note=excluded.note, at=excluded.at",
                            (infohash, rule or "", label, note, int(time.time())))
        self._dirty += 1

    def labels(self, infohash: str | None = None, rule: str | None = None) -> list[dict]:
        where, params = [], []
        if infohash is not None:
            where.append("infohash=?")
            params.append(infohash)
        if rule is not None:
            where.append("rule=?")
            params.append(rule)
        sql = "SELECT infohash, rule, label, note, at FROM labels"
        if where:
            sql += " WHERE " + " AND ".join(where)
        return [dict(zip(("infohash", "rule", "label", "note", "at"), r))
                for r in self.db.execute(sql + " ORDER BY at, infohash, rule", params)]

    # -- find: the store as a search engine for scripts -------------------------------

    def find(self, words: Iterable[str] = (), in_files: bool = False, rule: str | None = None,
             decision: str | None = None, label: str | None = None, label_rule: str | None = None,
             types: Iterable[str] = (), size_min: int | None = None, size_max: int | None = None,
             since: int | None = None, limit: int = 50, version: str | None = None,
             same_as: str | None = None) -> list[dict]:
        """Newest first. Every word must occur in the name (or, with in_files, in
        the name or a file path), compared after NFKC + casefold. types keeps
        torrents with at least one file of those extensions. label is relevant,
        irrelevant or any. version keeps what that rule version decided;
        same_as, the other torrents with the same file sizes as that infohash.
        Blocked torrents are never returned."""
        words = [normalize(w) for w in words if w.strip()]
        types = [normalize(t).lstrip(".") for t in types if t.strip()]
        where, params = ["decision != 'blocked'"], []
        for w in words:                     # SQLite's lower() folds ASCII only: a coarse filter, refined below
            if w.isascii():
                where.append("(instr(lower(name), ?) > 0" + (" OR instr(lower(files), ?) > 0)" if in_files else ")"))
                params += [w, w] if in_files else [w]
        for col, val in (("rule", rule), ("decision", decision)):
            if val:
                where.append(f"{col}=?")
                params.append(val)
        if label:
            sub = "SELECT infohash FROM labels WHERE 1=1"
            if label != "any":
                sub += " AND label=?"
                params.append(label)
            if label_rule is not None:
                sub += " AND rule=?"
                params.append(label_rule)
            where.append(f"infohash IN ({sub})")
        if size_min is not None:
            where.append("size >= ?")
            params.append(size_min)
        if size_max is not None:
            where.append("size <= ?")
            params.append(size_max)
        if since is not None:
            where.append("seen_at >= ?")
            params.append(since)
        if version:
            where.append("rule_version=?")
            params.append(version)
        if same_as:
            where.append("sizes_hash=(SELECT sizes_hash FROM torrents WHERE infohash=?) AND infohash!=?")
            params += [same_as, same_as]
        sql = (f"SELECT {_ROW_SQL}, files FROM torrents WHERE " + " AND ".join(where) +
               " ORDER BY seen_at DESC, rowid DESC")
        out = []
        for row in self.db.execute(sql, params):
            d = dict(zip(ROW_FIELDS, row[:-1]))
            files = [(p, int(s)) for p, s in json.loads(row[-1])]
            name = normalize(d["name"])
            hay = [name] + ([normalize(p) for p, _ in files] if in_files else [])
            if any(not any(w in h for h in hay) for w in words):
                continue
            if types and not any(extension(p) in types for p, _ in files):
                continue
            d["tried"] = bool(d["tried"])
            d["post"] = json.loads(d["post"]) if d.get("post") else None
            out.append(d)
            if len(out) >= limit:
                break
        for d in out:
            d["labels"] = [{k: x[k] for k in ("rule", "label", "note")} for x in self.labels(d["infohash"])]
        return out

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
    second connection read while the main one writes. A stored torrent that
    failed for want of peers (WAKE_FROM) is also reported to seen_again: the
    DHT shows it again, so it may have peers now (Engine.wake decides)."""

    def __init__(self, path: str, settings_get, seen_again=None):
        self.settings_get = settings_get
        self.seen_again = seen_again
        if path == ":memory:":
            self.db = None
        else:
            self.db = sqlite3.connect(f"file:{path}?mode=ro", uri=True, check_same_thread=False)

    def __call__(self, infohash: str) -> bool:
        if self.db is None:
            return False
        try:
            stored = self.db.execute("SELECT decision FROM torrents WHERE infohash=?", (infohash,)).fetchone()
            if stored is not None:
                if stored[0] in WAKE_FROM and self.seen_again is not None:
                    self.seen_again(infohash)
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
