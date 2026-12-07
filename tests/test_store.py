import sqlite3
import sys
import tempfile
import time
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from matching import Torrent  # noqa: E402
from store import IN_TRANSMISSION, UNTRIED, KnownHashes, Store  # noqa: E402


def T(n: int, name: str = "", files=None) -> Torrent:
    return Torrent(f"{n:040x}", name or f"torrent {n}", files if files is not None else [(f"f{n}.iso", 1000 * n)])


class StoreTests(unittest.TestCase):
    def setUp(self):
        self.s = Store(":memory:")
        self.addCleanup(self.s.close)

    def test_insert_and_repeat(self):
        self.assertTrue(self.s.insert(T(1), None, "none"))
        self.assertFalse(self.s.insert(T(1), "r", "download"), "the second insert is ignored")
        row = self.s.get(T(1).infohash)
        self.assertEqual((row.decision, row.rule, row.tried), ("none", None, False))
        self.assertEqual(row.torrent.files, [("f1.iso", 1000)])

    def test_tried_follows_the_decision(self):
        for n, decision in enumerate(["none", "log", "dry", "blocked", "queued", "download", "finished", "rejected"], 1):
            self.s.insert(T(n), None, decision)
            self.assertEqual(self.s.get(T(n).infohash).tried, decision not in UNTRIED, decision)

    def test_set_decision(self):
        self.s.insert(T(1), None, "none")
        self.s.set_decision(T(1).infohash, "download", tr_id=7, rule="r")
        row = self.s.get(T(1).infohash)
        self.assertEqual((row.decision, row.tr_id, row.rule, row.tried), ("download", 7, "r", True))
        self.assertIsNotNone(row.pushed_at)
        self.s.set_decision(T(1).infohash, "finished", note="moved", post={"ok": True})
        row = self.s.get(T(1).infohash)
        self.assertEqual((row.decision, row.note, row.post, row.tr_id), ("finished", "moved", {"ok": True}, 7))
        self.assertIsNotNone(row.done_at)
        self.s.set_decision(T(1).infohash, "none")
        self.assertTrue(self.s.get(T(1).infohash).tried, "going back to an untried decision keeps the flag")

    def test_info_and_files(self):
        self.s.insert(T(1), None, "none", info=b"d4:infoe")
        self.assertEqual(self.s.get(T(1).infohash).info, b"d4:infoe")
        self.s.set_files(T(1).infohash, [("a", 1), ("b", 2)])
        row = self.s.get(T(1).infohash)
        self.assertEqual(row.torrent.files, [("a", 1), ("b", 2)])
        self.s.set_info(T(1).infohash, b"x", [("c", 3)])
        row = self.s.get(T(1).infohash)
        self.assertEqual((row.info, row.torrent.files), (b"x", [("c", 3)]))

    def test_reset_tried_spares_transmission(self):
        decisions = ["finished", "rejected", "none", "download", "pending", "dup", "queued", "blocked", "waiting"]
        for n, d in enumerate(decisions, 1):
            self.s.insert(T(n), "r", d)
        n = self.s.reset_tried()
        self.assertEqual(n, len(decisions) - len([d for d in decisions if d in IN_TRANSMISSION]))
        for i, d in enumerate(decisions, 1):
            row = self.s.get(T(i).infohash)
            if d in IN_TRANSMISSION:
                self.assertEqual((row.decision, row.rule, row.tried), (d, "r", True))
            else:
                self.assertEqual((row.decision, row.rule, row.tried), ("none", None, False))

    def test_prune(self):
        self.s.insert(T(1), None, "none")
        self.s.insert(T(2), None, "none")
        self.s.insert(T(3), "r", "finished")
        old = int(time.time()) - 10 * 86400
        self.s.db.execute("UPDATE torrents SET seen_at=? WHERE infohash IN (?, ?)", (old, T(1).infohash, T(3).infohash))
        self.assertEqual(self.s.prune(0), 0)
        self.assertEqual(self.s.prune(5), 1, "only untried old rows go")
        self.assertIsNone(self.s.get(T(1).infohash))
        self.assertIsNotNone(self.s.get(T(2).infohash))
        self.assertIsNotNone(self.s.get(T(3).infohash))

    def test_lists(self):
        self.s.insert(T(1), None, "none")
        self.s.insert(T(2), "r", "download")
        self.s.set_decision(T(2).infohash, "download", tr_id=5)
        self.s.insert(T(3), "r", "finished")
        self.s.insert(T(4), "q", "waiting")
        self.s.insert(T(5), "q", "queued")
        self.assertEqual([r["infohash"] for r in self.s.recent()], [T(5).infohash, T(4).infohash, T(3).infohash, T(2).infohash])
        self.assertEqual([r["infohash"] for r in self.s.recent(decisions=["queued"], exclude=())], [T(5).infohash])
        self.assertEqual([r["infohash"] for r in self.s.active()], [T(2).infohash])
        self.assertEqual([r["infohash"] for r in self.s.finished()], [T(3).infohash])
        self.assertEqual([r["infohash"] for r in self.s.waiting()], [T(4).infohash])
        self.assertEqual(self.s.count("waiting"), 1)
        self.assertEqual(self.s.rule_counts(), {"r": 2, "q": 2})
        st = self.s.stats()
        self.assertEqual((st["total"], st["untried"]), (5, 1))
        self.assertEqual(st["by_decision"]["download"], 1)
        self.assertEqual(list(self.s.iter_torrents(untried_only=True))[0].torrent.infohash, T(1).infohash)
        self.assertEqual([x.torrent.infohash for x in self.s.iter_recent(2)], [T(5).infohash, T(4).infohash])

    def test_meta(self):
        self.assertIsNone(self.s.meta_get("k"))
        self.s.meta_set("k", 5)
        self.assertEqual(self.s.meta_get("k"), "5")

    def test_seen_stats(self):
        self.s.seen_attempt("a" * 40, False)
        self.s.seen_attempt("a" * 40, True)
        self.s.seen_attempt("b" * 40, False)
        self.assertEqual(self.s.seen_stats(), {"attempted": 2, "fetched": 1, "failed": 1})
        self.assertEqual(self.s.db.execute("SELECT attempts FROM seen WHERE infohash=?", ("a" * 40,)).fetchone()[0], 2)


def ids(rows) -> list[int]:
    return [int(r["infohash"], 16) for r in rows]


class LabelAndFindTests(unittest.TestCase):
    def setUp(self):
        self.s = Store(":memory:")
        self.addCleanup(self.s.close)
        for n, name, files, rule, decision in [
                (1, "Doom 1.666 Shareware", [("DOOM1.WAD", 4_000_000), ("README.TXT", 2000)], "doom", "finished"),
                (2, "Debian 12 netinst", [("debian-12.iso", 600_000_000)], None, "none"),
                (3, "Ubuntu 24.04 Desktop", [("ubuntu.iso", 6_000_000_000)], "iso", "download"),
                (4, "Blocked Thing", [("x.iso", 1)], None, "blocked"),
                (5, "ÆØÅ Ölbilder", [("bilder/Öl.JPG", 10)], None, "none")]:
            self.s.insert(T(n, name, files), rule, decision)
            self.s.db.execute("UPDATE torrents SET seen_at=? WHERE infohash=?", (1000 + n, T(n).infohash))

    def test_labels(self):
        h = T(1).infohash
        self.s.set_label(h, "relevant", "doom", "the real thing")
        self.s.set_label(h, "irrelevant", "doom")               # replaces the first
        self.s.set_label(h, "relevant", "")                     # a general one beside it
        self.assertEqual([(x["rule"], x["label"], x["note"]) for x in self.s.labels(h)],
                         [("", "relevant", None), ("doom", "irrelevant", None)])
        self.s.set_label(h, "clear", "doom")
        self.assertEqual([x["rule"] for x in self.s.labels(h)], [""])
        self.assertEqual(self.s.labels(rule="doom"), [])
        with self.assertRaises(ValueError):
            self.s.set_label(h, "maybe")
        with self.assertRaises(KeyError):
            self.s.set_label("f" * 40, "relevant")

    def test_labelled_torrents_survive_pruning(self):
        self.s.set_label(T(2).infohash, "relevant", "iso")
        self.s.db.execute("UPDATE torrents SET seen_at=0")
        self.assertEqual(self.s.prune(1), 2, "the untried 4 and 5 go, the labelled 2 stays")
        self.assertIsNotNone(self.s.get(T(2).infohash))

    def test_find(self):
        f = self.s.find
        self.assertEqual(ids(f()), [5, 3, 2, 1], "newest first, never the blocked one")
        self.assertEqual(ids(f(["DOOM", "666"])), [1])
        self.assertEqual(ids(f(["wad"])), [])
        self.assertEqual(ids(f(["wad"], in_files=True)), [1])
        self.assertEqual(ids(f(["ölbilder"])), [5], "case folding beyond ASCII")
        self.assertEqual(ids(f(["æøå"])), [5])
        self.assertEqual(ids(f(["blocked"])), [])
        self.assertEqual(ids(f(types=["iso"])), [3, 2])
        self.assertEqual(ids(f(types=[".JPG"])), [5])
        self.assertEqual(ids(f(rule="doom")), [1])
        self.assertEqual(ids(f(decision="download")), [3])
        self.assertEqual(ids(f(size_min=1_000_000_000)), [3])
        self.assertEqual(ids(f(size_max=10_000)), [5])
        self.assertEqual(ids(f(since=1003)), [5, 3])
        self.assertEqual(ids(f(limit=2)), [5, 3])
        self.s.set_label(T(2).infohash, "relevant", "iso", "a miss")
        self.assertEqual(ids(f(label="relevant")), [2])
        self.assertEqual(ids(f(label="any")), [2])
        self.assertEqual(ids(f(label="irrelevant")), [])
        self.assertEqual(ids(f(label="relevant", label_rule="doom")), [])
        self.assertEqual(f(label="any")[0]["labels"], [{"rule": "iso", "label": "relevant", "note": "a miss"}])


class FileStoreTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = str(Path(self.tmp.name) / "s.sqlite3")

    def test_known_hashes(self):
        s = Store(self.path)
        self.addCleanup(s.close)
        settings = {"fetch_attempts": 2, "fetch_retry_hours": 6}
        known = KnownHashes(self.path, lambda: settings)
        self.addCleanup(known.close)
        self.assertFalse(known("1" * 40))
        s.insert(T(1), None, "none")
        s.seen_attempt("2" * 40, True)
        s.seen_attempt("3" * 40, False)
        s.seen_attempt("4" * 40, False)
        s.db.execute("UPDATE seen SET last_attempt=? WHERE infohash=?", (int(time.time()) - 2 * 86400, "4" * 40))
        for _ in range(3):
            s.seen_attempt("5" * 40, False)
        s.db.execute("UPDATE seen SET last_attempt=? WHERE infohash=?", (int(time.time()) - 2 * 86400, "5" * 40))
        s.maybe_commit(force=True)
        self.assertTrue(known(T(1).infohash), "stored")
        self.assertTrue(known("2" * 40), "fetched before")
        self.assertTrue(known("3" * 40), "failed a moment ago: wait")
        self.assertFalse(known("4" * 40), "failed once, long ago: try again")
        self.assertTrue(known("5" * 40), "failed too often")
        settings["fetch_retry_hours"] = 0
        self.assertFalse(known("3" * 40), "settings are read live")
        self.assertFalse(KnownHashes(":memory:", lambda: settings)("2" * 40))

    def test_old_database_gets_new_columns(self):
        con = sqlite3.connect(self.path)
        con.executescript("""
            CREATE TABLE torrents (infohash TEXT PRIMARY KEY, name TEXT NOT NULL, size INTEGER NOT NULL,
                nfiles INTEGER NOT NULL, files TEXT NOT NULL, seen_at INTEGER NOT NULL, rule TEXT,
                decision TEXT NOT NULL, tr_id INTEGER, pushed_at INTEGER);""")
        con.execute("INSERT INTO torrents VALUES (?,?,?,?,?,?,?,?,?,?)",
                    ("a" * 40, "old", 1, 1, '[["x", 1]]', 1, "r", "download", 3, 1))
        con.commit()
        con.close()
        s = Store(self.path)
        self.addCleanup(s.close)
        row = s.get("a" * 40)
        self.assertEqual((row.decision, row.tried, row.note, row.post, row.tr_id), ("download", False, None, None, 3))
        s.set_decision("a" * 40, "finished", post={"ok": True})
        self.assertEqual(s.get("a" * 40).post, {"ok": True})
        self.assertEqual(s.active(), [])
        cols = {r[1] for r in s.db.execute("PRAGMA table_info(torrents)")}
        self.assertTrue({"tried", "note", "info", "done_at", "post", "updated_at"} <= cols)

    def test_stats_db_bytes(self):
        s = Store(self.path)
        self.addCleanup(s.close)
        s.insert(T(1), None, "none")
        s.maybe_commit(force=True)
        self.assertGreater(s.stats()["db_bytes"], 0)


if __name__ == "__main__":
    unittest.main()
