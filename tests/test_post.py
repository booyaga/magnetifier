import io
import os
import subprocess
import sys
import tarfile
import tempfile
import threading
import unittest
import unittest.mock
import zipfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import config  # noqa: E402
import post  # noqa: E402
from fakes import FakeTransmission  # noqa: E402
from matching import compile_rule  # noqa: E402
from post import (PostJob, PostWorker, archive_kind, companion_parts, extract_archive, local_path, route_dir,  # noqa: E402
                  run_job, unique_path)


class ArchiveNameTests(unittest.TestCase):
    def test_kinds(self):
        cases = [("x.zip", ("zip", True, "x")), ("x.z01", ("zip", False, "x")),
                 ("set.part1.rar", ("rar", True, "set")), ("set.part02.rar", ("rar", False, "set")),
                 ("set.r00", ("rar", False, "set")), ("set.rar", ("rar", True, "set")),
                 ("a.7z", ("7z", True, "a")), ("a.7z.001", ("7z", True, "a")), ("a.7z.002", ("7z", False, "a")),
                 ("a.tar.gz", ("tar", True, "a")), ("a.tgz", ("tar", True, "a")), ("dir/A.TAR.XZ", ("tar", True, "A")),
                 ("movie.mkv", (None, False, "")), ("noext", (None, False, ""))]
        for name, want in cases:
            self.assertEqual(archive_kind(name), want, name)

    def test_companions(self):
        with tempfile.TemporaryDirectory() as d:
            for n in ("set.part1.rar", "set.part2.rar", "set.r00", "other.rar", "set.sfv"):
                (Path(d) / n).write_bytes(b"x")
            got = sorted(p.name for p in companion_parts(Path(d) / "set.part1.rar"))
            self.assertEqual(got, ["set.part2.rar", "set.r00"])
            self.assertEqual(companion_parts(Path(d) / "set.sfv"), [])


class PathTests(unittest.TestCase):
    def test_unique_path(self):
        with tempfile.TemporaryDirectory() as d:
            f = Path(d) / "f.txt"
            self.assertEqual(unique_path(f, "rename"), f)
            f.write_text("1")
            self.assertEqual(unique_path(f, "rename"), Path(d) / "f (2).txt")
            (Path(d) / "f (2).txt").write_text("2")
            self.assertEqual(unique_path(f, "rename"), Path(d) / "f (3).txt")
            self.assertIsNone(unique_path(f, "skip"))
            self.assertEqual(unique_path(f, "overwrite"), f)
            self.assertFalse(f.exists(), "overwrite removes the old file")
            folder = Path(d) / "folder"
            folder.mkdir()
            self.assertEqual(unique_path(folder, "rename"), Path(d) / "folder (2)")

    def test_route_dir(self):
        routes = [{"types": ["iso"], "dir": "/iso"}, {"types": ["jpg", "png"], "dir": "/pics"}]
        self.assertEqual(route_dir("a/b.ISO", routes, "/d"), "/iso")
        self.assertEqual(route_dir("x.png", routes, "/d"), "/pics")
        self.assertEqual(route_dir("x.txt", routes, "/d"), "/d")
        self.assertEqual(route_dir("x.txt", [], "/d"), "/d")

    def test_local_path(self):
        self.assertEqual(local_path("/downloads/sub", "/downloads", "Z:\\dl"), Path("Z:\\dl") / "sub")
        self.assertEqual(local_path("/downloads", "/downloads/", "/mnt/dl"), Path("/mnt/dl"))
        self.assertEqual(local_path("/other", "/downloads", "/mnt/dl"), Path("/other"))
        self.assertEqual(local_path("/downloadsX", "/downloads", "/mnt/dl"), Path("/downloadsX"))
        self.assertEqual(local_path("/downloads/x", "", ""), Path("/downloads/x"))


class ExtractTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.dir = Path(self.tmp.name)

    def test_zip_and_tar(self):
        z = self.dir / "a.zip"
        with zipfile.ZipFile(z, "w") as zf:
            zf.writestr("inner/hello.txt", "hi")
        ok, method, err = extract_archive(z, self.dir / "out", 60)
        self.assertEqual((ok, method, err), (True, "zipfile", ""))
        self.assertEqual((self.dir / "out" / "inner" / "hello.txt").read_text(), "hi")
        t = self.dir / "b.tar.gz"
        src = self.dir / "src.txt"
        src.write_text("tar me")
        with tarfile.open(t, "w:gz") as tf:
            tf.add(src, arcname="src.txt")
        ok, method, err = extract_archive(t, self.dir / "out2", 60)
        self.assertEqual((ok, method, err), (True, "tarfile", ""))
        self.assertEqual((self.dir / "out2" / "src.txt").read_text(), "tar me")

    def test_not_archives(self):
        self.assertEqual(extract_archive(self.dir / "x.mkv", self.dir, 1), (False, "", "not an archive"))
        self.assertEqual(extract_archive(self.dir / "x.part2.rar", self.dir, 1), (False, "", "not the first part"))

    def test_corrupt_archive_is_tried_once_per_method(self):
        bad = self.dir / "bad.zip"
        bad.write_bytes(b"this is not a zip file")
        calls = []
        real_run = post.subprocess.run

        def counting_run(cmd, **kw):
            calls.append(cmd)
            return real_run(cmd, **kw)

        with unittest.mock.patch.object(post, "find_tool", lambda *n: None), \
                unittest.mock.patch.object(post.subprocess, "run", counting_run):
            ok, method, err = extract_archive(bad, self.dir / "out", 60)
        self.assertFalse(ok)
        self.assertEqual(len(calls), 1, "zipfile once, no 7z available, no retry")
        self.assertTrue(err.startswith("zipfile: exit "), err)
        self.assertTrue(bad.exists(), "the archive is left as it is")

    def test_a_failed_extraction_leaves_nothing_half_written(self):
        z = self.dir / "pics.zip"
        with zipfile.ZipFile(z, "w") as zf:
            zf.writestr("a.jpg", "x" * 1000)

        def half_then_full(cmd, **kw):          # writes part of the content, then the disk is full
            (self.dir / "pics").mkdir(exist_ok=True)
            (self.dir / "pics" / "a.jpg").write_bytes(b"x" * 100)
            return subprocess.CompletedProcess(cmd, 2, b"errno=28 : No space left on device")

        with unittest.mock.patch.object(post, "find_tool", lambda *n: None), \
                unittest.mock.patch.object(post.subprocess, "run", half_then_full):
            ok, _, err = extract_archive(z, self.dir / "pics", 60)
            self.assertFalse(ok)
            self.assertFalse((self.dir / "pics").exists(), "its own folder, half-written file and all, is gone")
            self.assertTrue(z.is_file(), "the archive is left as it is")
            mine = self.dir / "pics"                # a folder that was there before is not touched
            mine.mkdir()
            (mine / "keep.txt").write_text("mine")
            self.assertFalse(extract_archive(z, mine, 60)[0])
        self.assertEqual((mine / "keep.txt").read_text(), "mine")

    def test_no_tool(self):
        with unittest.mock.patch.object(post, "find_tool", lambda *n: None):
            ok, _, err = extract_archive(self.dir / "x.rar", self.dir, 1)
        self.assertFalse(ok)
        self.assertIn("no tool for rar", err)

    def test_timeout_is_reported(self):
        z = self.dir / "a.zip"
        with zipfile.ZipFile(z, "w") as zf:
            zf.writestr("x", "y")

        def slow_run(cmd, **kw):
            raise subprocess.TimeoutExpired(cmd, kw.get("timeout", 0))

        with unittest.mock.patch.object(post, "find_tool", lambda *n: None), \
                unittest.mock.patch.object(post.subprocess, "run", slow_run):
            ok, _, err = extract_archive(z, self.dir / "out", 7)
        self.assertEqual((ok, err), (False, "zipfile: timed out after 7s"))


class ExtractOrderTests(unittest.TestCase):
    """Several archives in one torrent: one at a time, the smallest first (all
    parts counted), each deleted as soon as it has extracted, and one that
    fails does not stop the rest."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.dir = Path(self.tmp.name)
        self.eff = {"extract_into_folder": True, "extract_timeout": 60, "delete_archives": True}

    def zip(self, name: str, size: int) -> Path:
        p = self.dir / name
        with zipfile.ZipFile(p, "w", zipfile.ZIP_STORED) as zf:
            zf.writestr(f"{p.stem}.bin", os.urandom(size))
        return p

    def test_smallest_first_each_deleted_before_the_next(self):
        big, small, mid = self.zip("big.zip", 300_000), self.zip("small.zip", 1_000), self.zip("mid.zip", 50_000)
        bad = self.dir / "bad.zip"
        bad.write_bytes(b"not a zip" * 2000)            # 18 KB: between small and mid
        archives = [big, bad, small, mid]
        seen = []
        real = post.extract_archive

        def watching(path, into, timeout):
            seen.append((path.name, sorted(a.name for a in archives if a.exists())))
            return real(path, into, timeout)

        res = {"extracted": [], "deleted": [], "errors": []}
        (self.dir / "notes.txt").write_text("not an archive")
        with unittest.mock.patch.object(post, "extract_archive", watching), \
                unittest.mock.patch.object(post, "find_tool", lambda *n: None):
            post._extract_moved([big, bad, self.dir / "notes.txt", small, mid], self.eff, res)
        self.assertEqual([n for n, _ in seen], ["small.zip", "bad.zip", "mid.zip", "big.zip"])
        self.assertEqual(seen[1][1], ["bad.zip", "big.zip", "mid.zip"], "small.zip deleted before the next started")
        self.assertEqual(seen[3][1], ["bad.zip", "big.zip"], "mid.zip deleted before big.zip started")
        self.assertEqual([Path(x["archive"]).name for x in res["extracted"]], ["small.zip", "mid.zip", "big.zip"])
        self.assertEqual(res["deleted"], [str(small), str(mid), str(big)])
        self.assertEqual(len(res["errors"]), 1)
        self.assertIn("extract bad.zip", res["errors"][0])
        self.assertTrue(bad.exists(), "the one that failed is left as it is")
        for a in (small, mid, big):
            self.assertTrue((self.dir / a.stem / f"{a.stem}.bin").is_file(), a.name)

    def test_size_counts_every_part(self):
        for n, size in (("set.part1.rar", 10), ("set.part2.rar", 5000), ("set.r00", 70), ("other.rar", 100)):
            (self.dir / n).write_bytes(b"x" * size)
        self.assertEqual(post.archive_size(self.dir / "set.part1.rar"), 5080)
        self.assertEqual(post.archive_size(self.dir / "other.rar"), 100)
        order = []

        def failing(path, into, timeout):
            order.append(path.name)
            return False, "", "not tried in this test"

        res = {"extracted": [], "deleted": [], "errors": []}
        with unittest.mock.patch.object(post, "extract_archive", failing):
            post._extract_moved([self.dir / n for n in ("set.part1.rar", "set.part2.rar", "set.r00", "other.rar")],
                                self.eff, res)
        self.assertEqual(order, ["other.rar", "set.part1.rar"], "a small first part with large others comes later")


class NestedExtractTests(unittest.TestCase):
    """Archives inside a torrent's archives: extracted too, right after the one
    that held them (two levels); an archive found deeper stays a file."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.dir = Path(self.tmp.name)
        self.eff = {"extract_into_folder": True, "extract_timeout": 60, "delete_archives": True}
        self.res = {"extracted": [], "deleted": [], "errors": []}

    @staticmethod
    def zip_bytes(members: dict[str, bytes]) -> bytes:
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w", zipfile.ZIP_STORED) as zf:
            for name, data in members.items():
                zf.writestr(name, data)
        return buf.getvalue()

    def extract(self, targets, eff=None):
        calls = []
        real = post.extract_archive

        def watching(path, into, timeout):
            calls.append((path.name, sorted(p.name for p in self.dir.rglob("*.zip"))))
            return real(path, into, timeout)

        with unittest.mock.patch.object(post, "extract_archive", watching), \
                unittest.mock.patch.object(post, "find_tool", lambda *n: None):
            post._extract_moved(targets, eff or self.eff, self.res)
        return calls

    def test_two_levels_and_not_three(self):
        deep = self.zip_bytes({"deep.txt": b"three levels down"})
        inner = self.zip_bytes({"inner.txt": b"two", "deep.zip": deep})
        outer = self.dir / "outer.zip"
        outer.write_bytes(self.zip_bytes({"outer.txt": b"one", "inner.zip": inner}))
        calls = self.extract([outer])
        self.assertEqual([c[0] for c in calls], ["outer.zip", "inner.zip"])
        self.assertEqual(self.res["errors"], [])
        self.assertEqual([(Path(x["archive"]).name, x["level"]) for x in self.res["extracted"]],
                         [("outer.zip", 1), ("inner.zip", 2)])
        self.assertEqual((self.dir / "outer" / "outer.txt").read_bytes(), b"one")
        self.assertEqual((self.dir / "outer" / "inner" / "inner.txt").read_bytes(), b"two")
        self.assertEqual((self.dir / "outer" / "inner" / "deep.zip").read_bytes(), deep, "the third level stays a file")
        self.assertFalse((self.dir / "outer" / "inner" / "deep").exists())
        self.assertFalse(outer.exists() or (self.dir / "outer" / "inner.zip").exists(), "both extracted ones deleted")

    def test_each_archive_with_its_inner_ones_before_the_next(self):
        a = self.dir / "a.zip"
        a.write_bytes(self.zip_bytes({"a-in.zip": self.zip_bytes({"a.bin": os.urandom(2_000)})}))
        b = self.dir / "b.zip"
        b.write_bytes(self.zip_bytes({"b-in.zip": self.zip_bytes({"b.bin": os.urandom(90_000)})}))
        calls = self.extract([b, a])
        self.assertEqual([c[0] for c in calls], ["a.zip", "a-in.zip", "b.zip", "b-in.zip"])
        self.assertEqual(calls[2][1], ["b.zip"], "a.zip and a-in.zip deleted before b.zip started")
        self.assertTrue((self.dir / "a" / "a-in" / "a.bin").is_file() and (self.dir / "b" / "b-in" / "b.bin").is_file())

    def test_a_broken_inner_archive_is_left_and_the_rest_still_done(self):
        outer = self.dir / "pack.zip"
        outer.write_bytes(self.zip_bytes({"broken.zip": b"not a zip" * 100,
                                          "good.zip": self.zip_bytes({"good.txt": b"ok"})}))
        self.extract([outer])
        self.assertEqual(len(self.res["errors"]), 1)
        self.assertIn("extract broken.zip", self.res["errors"][0])
        self.assertTrue((self.dir / "pack" / "broken.zip").is_file(), "left as it is")
        self.assertEqual((self.dir / "pack" / "good" / "good.txt").read_bytes(), b"ok")

    def test_only_what_the_archive_unpacked_is_looked_at(self):
        """Without a folder per archive, the files already beside it are not its
        contents: an archive that was there before is not touched."""
        old = self.dir / "already-here.zip"
        old.write_bytes(self.zip_bytes({"old.txt": b"old"}))
        outer = self.dir / "outer.zip"
        outer.write_bytes(self.zip_bytes({"inner.zip": self.zip_bytes({"inner.txt": b"in"})}))
        calls = self.extract([outer], dict(self.eff, extract_into_folder=False))
        self.assertEqual([c[0] for c in calls], ["outer.zip", "inner.zip"])
        self.assertTrue(old.is_file() and not (self.dir / "old.txt").exists(), "the archive already there is not extracted")
        self.assertEqual((self.dir / "inner.txt").read_bytes(), b"in")


class RunJobTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.dir = Path(self.tmp.name)
        self.staging = self.dir / "staging"
        self.dest = self.dir / "dest"
        self.staging.mkdir()
        self.tr = FakeTransmission(download_dir=str(self.staging))
        self.downloads = {**config.DOWNLOADS, "destination": str(self.dest),
                          "routes": [{"types": ["zip"], "dir": str(self.dest / "archives")}]}
        self.transmission = {"staging_dir": "", "staging_dir_local": ""}

    def doom(self, extra_part=True) -> PostJob:
        """A finished DOOM torrent on disk, as Transmission would leave it."""
        name = "DOOM Shareware v1.9"
        top = self.staging / name
        top.mkdir()
        with zipfile.ZipFile(top / "doom19s.zip", "w") as zf:
            zf.writestr("doom19s.txt", "contents")
        for f in ("README.TXT", "DOOM1.WAD", "DOOM.EXE"):
            (top / f).write_text(f)
        files = [(f"{name}/doom19s.zip", 100), (f"{name}/README.TXT", 10), (f"{name}/DOOM1.WAD", 50),
                 (f"{name}/DOOM.EXE", 20), (f"{name}/extra.nfo", 5)]
        if extra_part:
            (top / "extra.nfo.part").write_bytes(b"leftover")
        return PostJob("a" * 40, name, 1, None, files, [0, 1, 2, 3], str(self.staging))

    def test_by_type_moves_extracts_and_cleans(self):
        job = self.doom()
        res = run_job(job, self.downloads, self.transmission, self.tr)
        self.assertEqual(res["errors"], [])
        self.assertTrue(res["ok"] and res["removed"] and res["cleaned"])
        self.assertEqual(res["mode"], "by_type")
        self.assertEqual(len(res["moved"]), 4)
        self.assertEqual(len(res["extracted"]), 1)
        self.assertEqual(res["extracted"][0]["method"], "zipfile")
        for f in ("README.TXT", "DOOM1.WAD", "DOOM.EXE"):
            self.assertTrue((self.dest / f).is_file(), f)
        self.assertTrue((self.dest / "archives" / "doom19s" / "doom19s.txt").is_file())
        self.assertFalse((self.dest / "archives" / "doom19s.zip").exists(), "archive deleted after extraction")
        self.assertEqual(res["deleted"], [str(self.dest / "archives" / "doom19s.zip")])
        self.assertFalse((self.staging / job.name).exists(), "the torrent folder and its .part leftover are gone")
        self.assertEqual(self.tr.calls, [("remove", [1], True)])

    def test_rule_overrides_destination_routes_and_extract(self):
        job = self.doom()
        job.rule = compile_rule({"name": "d", "ext_allow": ["zip"], "destination": str(self.dir / "mine"),
                                 "routes": [{"types": ["wad"], "dir": str(self.dir / "wads")}], "extract": False,
                                 "keep_structure": True})
        res = run_job(job, self.downloads, self.transmission, self.tr)
        self.assertTrue(res["ok"], res)
        self.assertTrue((self.dir / "wads" / job.name / "DOOM1.WAD").is_file(), "rule route, structure kept")
        self.assertTrue((self.dir / "mine" / job.name / "README.TXT").is_file(), "rule destination")
        self.assertTrue((self.dest / "archives" / job.name / "doom19s.zip").is_file(), "global routes still apply")
        self.assertEqual(res["extracted"], [], "extract off for this rule")

    def test_all_moves_the_folder_whole(self):
        job = self.doom()
        job.rule = compile_rule({"name": "d", "ext_allow": ["zip"], "move": "all"})
        res = run_job(job, self.downloads, self.transmission, self.tr)
        self.assertEqual(res["errors"], [])
        self.assertTrue(res["ok"] and res["removed"] and res["cleaned"])
        moved = self.dest / job.name
        self.assertEqual(res["moved"], [str(moved)])
        self.assertTrue((moved / "DOOM.EXE").is_file())
        self.assertTrue((moved / "extra.nfo.part").is_file(), "whole folder, leftovers included")
        self.assertTrue((moved / "doom19s" / "doom19s.txt").is_file(), "extracted inside the moved folder")
        self.assertFalse((moved / "doom19s.zip").exists())
        self.assertEqual(self.tr.calls, [("remove", [1], False)], "data already moved: remove without deleting")
        self.assertFalse((self.staging / job.name).exists())

    def test_all_with_a_single_file_torrent(self):
        (self.staging / "disc.iso").write_bytes(b"iso")
        job = PostJob("b" * 40, "disc.iso", 2, None, [("disc.iso", 3)], [0], str(self.staging))
        res = run_job(job, {**self.downloads, "move": "all"}, self.transmission, self.tr)
        self.assertTrue(res["ok"], res)
        self.assertTrue((self.dest / "disc.iso").is_file())
        self.assertFalse((self.staging / "disc.iso").exists())

    def test_missing_file_leaves_everything_in_place(self):
        job = self.doom()
        (self.staging / job.name / "DOOM1.WAD").unlink()
        (self.staging / job.name / "DOOM1.WAD.part").write_bytes(b"half")
        res = run_job(job, self.downloads, self.transmission, self.tr)
        self.assertFalse(res["ok"])
        self.assertIn("missing: DOOM Shareware v1.9/DOOM1.WAD (still .part)", res["errors"])
        self.assertIn("could not be moved", res["note"])
        self.assertFalse(res["removed"] or res["cleaned"])
        self.assertEqual(self.tr.calls, [])
        self.assertTrue((self.staging / job.name).is_dir())
        self.assertTrue((self.dest / "README.TXT").is_file(), "what could be moved was moved")

    def test_collision_policies(self):
        self.dest.mkdir()
        (self.dest / "README.TXT").write_text("old")
        job = self.doom()
        res = run_job(job, {**self.downloads, "on_collision": "skip"}, self.transmission, self.tr)
        self.assertFalse(res["ok"])
        self.assertTrue(any("exists; skipped" in e for e in res["errors"]))
        self.assertEqual((self.dest / "README.TXT").read_text(), "old")
        # put back what the skipped run moved, then run again with rename
        (self.staging / job.name / "README.TXT").write_text("README.TXT")
        for f in ("DOOM1.WAD", "DOOM.EXE"):
            (self.staging / job.name / f).write_text(f)
        with zipfile.ZipFile(self.staging / job.name / "doom19s.zip", "w") as zf:
            zf.writestr("doom19s.txt", "contents")
        res = run_job(job, {**self.downloads, "on_collision": "rename"}, self.transmission, self.tr)
        self.assertTrue(res["ok"], res)
        self.assertTrue((self.dest / "README (2).TXT").is_file())

    def test_none_and_no_destination(self):
        job = self.doom()
        res = run_job(job, {**self.downloads, "move": "none"}, self.transmission, self.tr)
        self.assertEqual((res["ok"], res["note"], res["moved"]), (True, "left in Transmission", []))
        res = run_job(job, {**self.downloads, "destination": ""}, self.transmission, self.tr)
        self.assertEqual((res["ok"], res["note"]), (True, "left in Transmission (no destination)"))
        self.assertTrue((self.staging / job.name / "DOOM.EXE").is_file())
        self.assertEqual(self.tr.calls, [])

    def test_guards(self):
        job = self.doom()
        res = run_job(job, {**self.downloads, "destination": str(self.staging)}, self.transmission, self.tr)
        self.assertIn("destination is the staging folder", res["errors"])
        bad = PostJob("c" * 40, "x", 3, None, [("../x", 1)], [0], str(self.staging))
        res = run_job(bad, self.downloads, self.transmission, self.tr)
        self.assertTrue(res["errors"][0].startswith("refusing to touch"), res)
        gone = PostJob("c" * 40, "x", 3, None, [("x/y", 1)], [0], str(self.dir / "nowhere"))
        res = run_job(gone, self.downloads, self.transmission, self.tr)
        self.assertTrue(res["errors"][0].startswith("staging folder not found"), res)
        empty = PostJob("c" * 40, "x", 3, None, [], [], str(self.staging))
        self.assertEqual(run_job(empty, self.downloads, self.transmission, self.tr)["errors"], ["no file list"])
        nothing = PostJob("c" * 40, "x", 3, None, [("notthere/y", 1)], [0], str(self.staging))
        self.assertTrue(run_job(nothing, self.downloads, self.transmission, self.tr)["errors"][0].startswith("nothing at"))
        self.assertEqual(self.tr.calls, [])

    def test_corrupt_archive_does_not_fail_the_job(self):
        job = self.doom()
        (self.staging / job.name / "doom19s.zip").write_bytes(b"garbage")
        with unittest.mock.patch.object(post, "find_tool", lambda *n: None):
            res = run_job(job, self.downloads, self.transmission, self.tr)
        self.assertTrue(res["ok"] and res["cleaned"])
        self.assertEqual(len(res["errors"]), 1)
        self.assertIn("extract doom19s.zip", res["errors"][0])
        self.assertIn("(left as it is)", res["errors"][0])
        self.assertTrue((self.dest / "archives" / "doom19s.zip").is_file(), "the bad archive is kept, not deleted")
        self.assertEqual(res["extracted"], [])

    def test_mapped_staging_folder(self):
        job = self.doom()
        job.download_dir = "/remote/downloads"
        transmission = {"staging_dir": "/remote/downloads", "staging_dir_local": str(self.staging)}
        res = run_job(job, self.downloads, transmission, self.tr)
        self.assertTrue(res["ok"], res)
        self.assertTrue((self.dest / "DOOM1.WAD").is_file())

    def test_relative_folders_come_from_the_rules_folder(self):
        """destination, route folders and staging_dir_local are relative to rules.toml
        (cfg_dir), not to the folder run was started in."""
        job = self.doom()
        elsewhere = self.dir / "elsewhere"
        elsewhere.mkdir()
        self.addCleanup(os.chdir, os.getcwd())
        os.chdir(elsewhere)
        downloads = {**self.downloads, "destination": "dest", "routes": [{"types": ["zip"], "dir": "zips"}]}
        job.download_dir = "/remote/downloads"
        transmission = {"staging_dir": "/remote/downloads", "staging_dir_local": "staging"}
        res = run_job(job, downloads, transmission, self.tr, cfg_dir=str(self.dir))
        self.assertTrue(res["ok"], res)
        self.assertTrue((self.dest / "DOOM1.WAD").is_file())
        self.assertTrue((self.dir / "zips" / "doom19s" / "doom19s.txt").is_file())
        self.assertEqual(list(elsewhere.iterdir()), [], "nothing where run was started")

    def test_transmission_error_is_noted(self):
        job = self.doom()
        self.tr.fail = True
        res = run_job(job, self.downloads, self.transmission, self.tr)
        self.assertTrue(res["ok"], "files were moved; the remove failed")
        self.assertFalse(res["removed"])
        self.assertTrue(any(e.startswith("transmission remove:") for e in res["errors"]))

    def test_worker_thread(self):
        done = threading.Event()
        results = []

        def on_done(job, res):
            results.append((job, res))
            done.set()

        w = PostWorker(self.tr, None, on_done)
        w.start()
        job = PostJob("c" * 40, "x", 3, None, [("x/y", 1)], [0], str(self.dir / "nowhere"))
        w.submit(job, self.downloads, self.transmission)
        self.assertTrue(done.wait(5))
        self.assertIs(results[0][0], job)
        self.assertFalse(results[0][1]["ok"])
        self.assertEqual(w.done, 1)
        self.assertEqual(w.pending(), 0)


class EffectiveSettingsTests(unittest.TestCase):
    def test_globals_and_rule_overrides(self):
        d = {**config.DOWNLOADS, "destination": "/d", "routes": [{"types": ["iso"], "dir": "/iso"}]}
        job = PostJob("a" * 40, "n", 1, None, [], [], "/x")
        eff = post._effective(job, d)
        self.assertEqual((eff["mode"], eff["destination"], eff["keep_structure"], eff["extract"]), ("by_type", "/d", False, True))
        job.rule = compile_rule({"name": "r", "ext_allow": ["iso"], "move": "all", "destination": "/r",
                                 "keep_structure": True, "extract": False, "routes": [{"types": ["nfo"], "dir": "/nfo"}]})
        eff = post._effective(job, d)
        self.assertEqual((eff["mode"], eff["destination"], eff["keep_structure"], eff["extract"]), ("all", "/r", True, False))
        self.assertEqual(eff["routes"], [{"types": ["nfo"], "dir": "/nfo"}, {"types": ["iso"], "dir": "/iso"}])


if __name__ == "__main__":
    unittest.main()
