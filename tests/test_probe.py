"""probe.py: the piece cost of fetching only the small files of a torrent,
and the probe-plan command."""
import contextlib
import io
import json
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import magnetifier as mg  # noqa: E402
from bencode import BencodeError, bencode, metainfo_from_info  # noqa: E402
from fakes import make_config, make_metainfo  # noqa: E402
from probe import info_dict, layout, plan_probe  # noqa: E402
from store import Store  # noqa: E402

P = 16384    # make_metainfo's piece length
MOVIE = [("big.mkv", 16000), ("info.nfo", 1000), ("tail.mkv", 50000)]
PADDED = [("big.mkv", 16000), (".pad/384", 384), ("info.nfo", 1000), (".pad/15384", 15384), ("tail.mkv", 50000)]


def info_of(files, name="T"):
    return info_dict(make_metainfo(name, files)[1])


class PlanTests(unittest.TestCase):
    def test_a_small_file_across_a_piece_boundary_costs_two_pieces(self):
        plen, total, files = layout(info_of(MOVIE))
        self.assertEqual((plen, total), (P, 67000))
        self.assertEqual([(f["first"], f["last"]) for f in files], [(0, 0), (0, 1), (1, 4)])
        plan = plan_probe(info_of(MOVIE), 8192)                          # only the nfo is that small
        self.assertEqual((plan["pieces"], plan["size"], plan["padded"]), (5, 67000, False))
        (f,) = plan["files"]
        self.assertEqual((f["path"], f["pieces"], f["download"], f["along"]), ("info.nfo", 2, 2 * P, 2 * P - 1000))
        self.assertEqual(plan["probe"], {"files": 1, "bytes": 1000, "pieces": 2, "download": 2 * P,
                                         "along": 2 * P - 1000, "share": round(2 * P / 67000, 4)})

    def test_padding_aligns_a_file_to_its_own_piece(self):
        plan = plan_probe(info_of(PADDED), 8192)
        self.assertTrue(plan["padded"])
        self.assertEqual(plan["size"], 67000, "padding is not the torrent's data")
        (f,) = plan["files"]
        self.assertEqual((f["path"], f["pieces"], f["download"], f["along"]), ("info.nfo", 1, P, 0))
        self.assertEqual(plan["probe"]["along"], 0, "the rest of the piece is padding, not another file")

    def test_the_last_piece_is_short(self):
        plan = plan_probe(info_of([("a.mkv", 40000), ("z.nfo", 10)]), 100)
        (f,) = plan["files"]
        self.assertEqual((f["pieces"], f["download"]), (1, 40010 - 2 * P))

    def test_a_budget_keeps_the_cheapest_files_and_counts_shared_pieces_once(self):
        files = [("a.nfo", 100), ("b.jpg", 30000), ("c.txt", 100), ("movie.mkv", 100000)]
        plan = plan_probe(info_of(files), 64 * 1024, budget=P)
        self.assertEqual([f["path"] for f in plan["files"]], ["a.nfo"])
        self.assertEqual([f["path"] for f in plan["over_budget"]], ["b.jpg", "c.txt"])
        plan = plan_probe(info_of(files), 64 * 1024, budget=2 * P)
        self.assertEqual([f["path"] for f in plan["files"]], ["a.nfo", "b.jpg", "c.txt"])
        self.assertEqual((plan["probe"]["pieces"], plan["probe"]["download"], plan["over_budget"]), (2, 2 * P, []))

    def test_filters(self):
        files = [("cover.jpg", 900), ("notes.txt", 300), ("readme.NFO", 200), ("movie.mkv", 100000), (".pad/7", 7)]
        info = info_of(files)
        self.assertEqual([f["path"] for f in plan_probe(info, 1000)["files"]], ["cover.jpg", "notes.txt", "readme.NFO"])
        self.assertEqual([f["path"] for f in plan_probe(info, 1000, types=["nfo", ".txt"])["files"]],
                         ["notes.txt", "readme.NFO"])
        self.assertEqual([f["path"] for f in plan_probe(info, 1000, skip=lambda p: "cover" in p)["files"]],
                         ["notes.txt", "readme.NFO"])
        self.assertEqual(plan_probe(info, 10)["probe"]["files"], 0)

    def test_single_file_and_bare_info_and_v2(self):
        _, raw = make_metainfo("tiny.iso", [("tiny.iso", 5000)])
        info = info_dict(raw)
        self.assertEqual(plan_probe(info, 8000)["probe"]["download"], 5000)
        self.assertEqual(info_dict(bencode(info)), info, "a bare info dict reads the same")
        self.assertEqual(info_dict(metainfo_from_info(bencode(info))), info)
        with self.assertRaises(BencodeError):
            layout({b"name": b"x", b"piece length": P, b"meta version": 2, b"file tree": {}})
        with self.assertRaises(BencodeError):
            layout({b"name": b"x", b"length": 5})


class CommandTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.dir = Path(self.tmp.name)
        self.cfg = make_config(self.dir, [{"name": "films", "require_any": ["big"]}], blacklist={"words": ["sample"]})
        self.db = str(self.dir / "s.sqlite3")

    def run_cmd(self, *argv):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = mg.main(["-c", str(self.cfg.path), "--db", self.db, "probe-plan", *argv])
        return code, (json.loads(out.getvalue()) if out.getvalue().strip() else None), err.getvalue()

    def test_from_a_file_and_from_the_store(self):
        t, raw = make_metainfo("Big", MOVIE)
        path = self.dir / "big.torrent"
        path.write_bytes(raw)
        code, plan, err = self.run_cmd(str(path), "--max-file-size", "8K")
        self.assertEqual(code, 0, err)
        self.assertEqual((plan["infohash"], plan["name"]), (t.infohash, "Big"))
        self.assertEqual([f["path"] for f in plan["files"]], ["info.nfo"])
        self.assertIn("1 file (1000 B) in 2 pieces of 16 KB", err)
        blocked = self.dir / "sample.torrent"
        blocked.write_bytes(make_metainfo("Big", [*MOVIE, ("sample.nfo", 500)])[1])
        code, plan, err = self.run_cmd(str(blocked))
        self.assertEqual((code, plan), (2, None))
        self.assertIn("blacklist", err)
        self.assertEqual(self.run_cmd(t.infohash)[0], 2, "not in the store yet")
        s = Store(self.db)
        s.insert(t, "films", "finished")
        s.set_info(t.infohash, raw)
        s.close()
        code, plan, _ = self.run_cmd(t.infohash, "--type", "nfo", "--budget", "16K")
        self.assertEqual((code, plan["probe"]["files"], plan["budget"]), (1, 0, P), "info.nfo needs two pieces")
        self.assertEqual(self.run_cmd(str(path), "--max-file-size", "nonsense")[0], 2)


if __name__ == "__main__":
    unittest.main()
