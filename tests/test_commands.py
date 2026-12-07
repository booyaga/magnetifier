"""The command line as scripts use it: find, label, score, versions, backup
(and hook and probe-plan in their own test files)."""
import contextlib
import io
import json
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import magnetifier as mg  # noqa: E402
from fakes import make_config  # noqa: E402
from matching import Torrent  # noqa: E402
from store import Store  # noqa: E402

ISO_RULE = {"name": "linux-iso", "require_any": ["ubuntu", "debian"], "exclude": ["beta"], "ext_allow": ["iso"]}


def T(n: int, name: str, files) -> Torrent:
    return Torrent(f"{n:040x}", name, files)


class CommandBase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.dir = Path(self.tmp.name)
        self.cfg = make_config(self.dir, [ISO_RULE])
        self.db = str(self.dir / "s.sqlite3")
        s = Store(self.db)
        s.insert(T(1, "debian-12.8.0-amd64-netinst.iso", [("debian-12.8.0-amd64-netinst.iso", 600_000_000)]),
                 "linux-iso", "finished")
        s.insert(T(2, "Fedora 40 Workstation", [("Fedora-40.iso", 2_000_000_000)]), None, "none")
        s.insert(T(3, "Ubuntu wallpapers as an iso", [("walls.iso", 50_000_000)]), "linux-iso", "finished")
        s.insert(T(4, "naked", [("x.iso", 1)]), None, "blocked")
        s.close()

    def run_cmd(self, *argv) -> tuple[int, list[dict], str]:
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = mg.main(["-c", str(self.cfg.path), "--db", self.db, *argv])
        lines = [json.loads(x) for x in out.getvalue().splitlines() if x.strip()]
        return code, lines, err.getvalue()


class FindLabelScoreTests(CommandBase):
    def test_find(self):
        code, rows, err = self.run_cmd("find", "iso")
        self.assertEqual(code, 0)
        self.assertEqual([r["name"] for r in rows], ["Ubuntu wallpapers as an iso", "debian-12.8.0-amd64-netinst.iso"])
        self.assertTrue(rows[0]["magnet"].startswith("magnet:?xt=urn:btih:" + "0" * 39 + "3"))
        self.assertIn("2 found", err)
        code, rows, _ = self.run_cmd("find", "--type", "iso", "--min-size", "1G")
        self.assertEqual([r["name"] for r in rows], ["Fedora 40 Workstation"])
        code, rows, _ = self.run_cmd("find", "naked")
        self.assertEqual((code, rows), (1, []), "blocked names never come out")

    def test_label_and_score(self):
        h = lambda n: f"{n:040x}"  # noqa: E731
        self.assertEqual(self.run_cmd("label", h(1), "relevant")[0], 0)              # the rule that took it
        self.assertEqual(self.run_cmd("label", h(2), "relevant", "--rule", "linux-iso", "--note", "Fedora counts")[0], 0)
        self.assertEqual(self.run_cmd("label", h(3), "irrelevant")[0], 0)
        self.assertEqual(self.run_cmd("label", "f" * 40, "relevant")[0], 2)
        code, rows, _ = self.run_cmd("find", "--label", "relevant", "--label-rule", "linux-iso")
        self.assertEqual([r["name"] for r in rows], ["Fedora 40 Workstation", "debian-12.8.0-amd64-netinst.iso"])
        code, rows, _ = self.run_cmd("score")
        s = rows[0]
        self.assertEqual((s["rule"], s["relevant"], s["relevant_taken"], s["irrelevant"], s["irrelevant_taken"]),
                         ("linux-iso", 2, 1, 1, 1))
        self.assertEqual((s["precision"], s["recall"]), (0.5, 0.5))
        self.assertEqual([(m["name"], m["reason"], m["note"]) for m in s["missed"]],
                         [("Fedora 40 Workstation", "none of require_any present", "Fedora counts")])
        self.assertEqual([m["name"] for m in s["wrongly_taken"]], ["Ubuntu wallpapers as an iso"])
        self.assertEqual(self.run_cmd("score", "nope")[0], 2)
        self.assertEqual(self.run_cmd("label", h(3), "clear")[0], 0)
        self.assertEqual(self.run_cmd("score", "linux-iso")[1][0]["irrelevant"], 0)


class SameFilesVersionsTests(CommandBase):
    def test_find_same_files(self):
        s = Store(self.db)
        s.insert(T(5, "debian 12 netinst (renamed)", [("netinst/d.iso", 600_000_000)]), None, "none")
        s.close()
        h = lambda n: f"{n:040x}"  # noqa: E731
        code, rows, _ = self.run_cmd("find", "--same-files", h(1))
        self.assertEqual((code, [r["name"] for r in rows]), (0, ["debian 12 netinst (renamed)"]))
        self.assertEqual(rows[0]["sizes_hash"], self.run_cmd("find", "--same-files", h(5))[1][0]["sizes_hash"])
        code, rows, err = self.run_cmd("find", "--same-files", h(3))
        self.assertEqual((code, rows), (1, []))
        self.assertIn("say too little", err, "one file of 50 MB: too common a size to compare")
        self.assertEqual(self.run_cmd("find", "--same-files", "f" * 40)[0], 2)

    def test_versions(self):
        v = self.cfg.rules_by_name["linux-iso"].version
        s = Store(self.db)
        s.insert(T(6, "ubuntu-24.04-server.iso", [("ubuntu-24.04-server.iso", 3_000_000_000)]), "linux-iso",
                 "queued", version=v)
        s.close()
        code, rows, _ = self.run_cmd("versions")
        self.assertEqual(code, 0)
        self.assertEqual([(r["rule"], r["version"], r["current"], r["decided"]) for r in rows],
                         [("linux-iso", v, True, {"queued": 1})])
        self.assertEqual(rows[0]["definition"]["require_any"], ["debian", "ubuntu"])
        code, rows, _ = self.run_cmd("find", "--rule-version", v)
        self.assertEqual([r["name"] for r in rows], ["ubuntu-24.04-server.iso"])
        self.assertEqual(self.run_cmd("versions", "nope")[0], 1)


class BackupTests(CommandBase):
    def test_backup_while_the_store_is_being_written(self):
        folder = self.dir / "copies"
        folder.mkdir()
        for day in range(1, 7):                               # older copies, named as backup names them
            (folder / f"s-200001{day:02d}-040000.sqlite3").write_bytes(b"an older copy")
        (folder / "s-notes.sqlite3").write_text("not a copy")
        writer = Store(self.db)                               # as run holds it: a write not yet committed
        self.addCleanup(writer.close)
        writer.insert(T(9, "not committed yet", [("u.iso", 5_000_000)]), None, "none")
        code, rows, err = self.run_cmd("backup", "--to", str(folder), "--keep", "3")
        self.assertEqual(code, 0, err)
        copy = Path(rows[0]["backup"])
        self.assertEqual(rows[0]["torrents"], 4, "the snapshot holds what was committed")
        self.assertEqual(sorted(Path(p).name for p in rows[0]["removed"]),
                         [f"s-200001{day:02d}-040000.sqlite3" for day in range(1, 5)])
        self.assertEqual(sorted(p.name for p in folder.iterdir()),
                         sorted(["s-20000105-040000.sqlite3", "s-20000106-040000.sqlite3", copy.name,
                                 "s-notes.sqlite3"]), "only copies of this store are ever deleted")
        s = Store(str(copy))
        self.addCleanup(s.close)
        self.assertEqual(s.get(T(1, "", []).infohash).decision, "finished")
        self.assertIn("4 torrents", err)

    def test_backup_next_to_the_store_and_refusals(self):
        code, rows, _ = self.run_cmd("backup")
        self.assertEqual(code, 0)
        self.assertEqual(Path(rows[0]["backup"]).parent, self.dir / "backups")
        self.assertEqual(rows[0]["removed"], [])
        self.assertEqual(self.run_cmd("backup", "--keep", "-1")[0], 2)
        err = io.StringIO()
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(err):
            code = mg.main(["-c", str(self.cfg.path), "--db", str(self.dir / "none.sqlite3"), "backup"])
        self.assertEqual(code, 2)
        self.assertIn("no store", err.getvalue())


if __name__ == "__main__":
    unittest.main()
