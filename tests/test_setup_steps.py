"""The Windows setup's own steps (windows/setup_steps.py) and the icons
(windows/make_icons.py): which files an update removes, the new rules.toml,
the PATH entry, and well-formed icon files. The setup itself is built and
installed in CI (the windows-setup job)."""
import os
import shutil
import struct
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "windows"))

import config  # noqa: E402
import make_icons  # noqa: E402
import setup_steps as st  # noqa: E402
from fakes import ROOT  # noqa: E402

WINDOWS = os.name == "nt"


def temp_dir(case: unittest.TestCase) -> Path:
    d = tempfile.TemporaryDirectory()
    case.addCleanup(d.cleanup)
    return Path(d.name)


def touch(p: Path, text: str = "x") -> Path:
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(text, encoding="utf-8")
    return p


class TestManifest(unittest.TestCase):
    def test_read_leaves_out_what_would_leave_the_folder(self):
        d = temp_dir(self)
        touch(d / ".package-files", "a.py\nwindows/tray.pyw\n\n../evil.txt\n/abs.txt\nC:/x.txt\nsub/../../y\n")
        self.assertEqual(st.read_manifest(d / ".package-files"), {"a.py", "windows/tray.pyw"})
        self.assertEqual(st.read_manifest(d / "none"), set())

    def test_remove_dropped(self):
        d = temp_dir(self)
        for f in ("keep.py", "old.py", "gone/only.py", "mixed/old.py", "mixed/new.py"):
            touch(d / f)
        touch(d / "mixed" / "users-own.txt")
        removed = st.remove_dropped(d, {"keep.py", "old.py", "gone/only.py", "mixed/old.py", "missing.py"},
                                    {"keep.py", "mixed/new.py"})
        self.assertEqual(sorted(removed), ["gone/only.py", "mixed/old.py", "old.py"])
        self.assertTrue((d / "keep.py").exists())
        self.assertFalse((d / "gone").exists(), "a folder left empty goes")
        self.assertTrue((d / "mixed" / "users-own.txt").exists(), "a file not in either list stays")
        self.assertTrue(d.exists())

    def test_remove_pycache_only_in_the_programs_folders(self):
        d = temp_dir(self)
        touch(d / "__pycache__" / "a.cpython-314.pyc")
        touch(d / "windows" / "__pycache__" / "b.pyc")
        touch(d / "library" / "project" / "__pycache__" / "theirs.pyc")
        removed = st.remove_pycache(d, {"magnetifier.py", "windows/tray.pyw"})
        self.assertEqual(sorted(removed), ["__pycache__", "windows/__pycache__"])
        self.assertTrue((d / "library" / "project" / "__pycache__" / "theirs.pyc").exists())


class TestSettings(unittest.TestCase):
    def root(self) -> Path:
        d = temp_dir(self)
        shutil.copyfile(ROOT / "rules.example.toml", d / "rules.example.toml")
        return d

    def test_a_new_rules_toml(self):
        d = self.root()
        self.assertTrue(st.new_settings(d, "127.0.0.1:5190"))
        cfg = config.load_config(d / "rules.toml")
        self.assertEqual(cfg.magnetifier["web"], "127.0.0.1:5190")
        self.assertEqual(cfg.downloads["destination"], "library")
        self.assertTrue(cfg.transmission["own"])
        example = config.load_config(ROOT / "rules.example.toml")
        self.assertEqual([r["name"] for r in cfg.raw_rules], [r["name"] for r in example.raw_rules])

    def test_an_existing_rules_toml_stays(self):
        d = self.root()
        touch(d / "rules.toml", "# mine\n")
        self.assertFalse(st.new_settings(d, "0.0.0.0:5190"))
        self.assertEqual((d / "rules.toml").read_text(encoding="utf-8"), "# mine\n")

    def test_finish_removes_the_old_list(self):
        d = self.root()
        touch(d / ".package-files", "a.py\n")
        touch(d / ".package-files.old", "a.py\nb.py\n")
        touch(d / "a.py")
        touch(d / "b.py")
        self.assertEqual(st.finish(d, web="127.0.0.1:5190"), 0)
        self.assertFalse((d / "b.py").exists())
        self.assertTrue((d / "a.py").exists())
        self.assertFalse((d / ".package-files.old").exists())
        self.assertIn("removed 1 file", (d / "setup.log").read_text(encoding="utf-8"))


class TestPath(unittest.TestCase):
    def test_with_folder(self):
        self.assertEqual(st.with_folder("C:\\a;C:\\b", "C:\\m\\bin", True), "C:\\a;C:\\b;C:\\m\\bin")
        self.assertEqual(st.with_folder("C:\\a;c:\\M\\BIN\\;C:\\b;C:\\m\\bin", "C:\\m\\bin", False), "C:\\a;C:\\b")
        self.assertEqual(st.with_folder(";C:\\a;;", "C:\\m\\bin", False), "C:\\a")
        self.assertEqual(st.with_folder("", "C:\\m\\bin", True), "C:\\m\\bin")

    @unittest.skipUnless(WINDOWS, "the registry is Windows")
    def test_set_path_on_a_test_key(self):
        import winreg
        key = r"Software\magnetifier-tests\Environment"

        def cleanup():
            for k in (key, r"Software\magnetifier-tests"):
                try:
                    winreg.DeleteKey(winreg.HKEY_CURRENT_USER, k)
                except OSError:
                    pass
        self.addCleanup(cleanup)
        with winreg.CreateKey(winreg.HKEY_CURRENT_USER, key) as k:
            winreg.SetValueEx(k, "Path", 0, winreg.REG_EXPAND_SZ, "%USERPROFILE%\\tools;C:\\other")
        folder = Path("C:\\Somewhere\\magnetifier\\bin")
        self.assertTrue(st.set_path(True, folder, key=key))
        self.assertFalse(st.set_path(True, folder, key=key), "already there")
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, key) as k:
            value, kind = winreg.QueryValueEx(k, "Path")
        self.assertEqual(value, "%USERPROFILE%\\tools;C:\\other;C:\\Somewhere\\magnetifier\\bin")
        self.assertEqual(kind, winreg.REG_EXPAND_SZ)
        self.assertTrue(st.set_path(False, folder, key=key))
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, key) as k:
            self.assertEqual(winreg.QueryValueEx(k, "Path")[0], "%USERPROFILE%\\tools;C:\\other")
        self.assertFalse(st.set_path(False, folder, key=key), "already gone")


class TestIcons(unittest.TestCase):
    def test_well_formed_icon_files(self):
        d = temp_dir(self)
        files = make_icons.write_icons(d, (16, 32, 256))
        self.assertEqual(sorted(p.name for p in files), ["error.ico", "running.ico", "stopped.ico"])
        data = (d / "running.ico").read_bytes()
        reserved, kind, count = struct.unpack_from("<HHH", data)
        self.assertEqual((reserved, kind, count), (0, 1, 3))
        for i, size in enumerate((16, 32, 256)):
            w, h, _, _, planes, bits, length, offset = struct.unpack_from("<BBBBHHII", data, 6 + 16 * i)
            self.assertEqual((w, h, planes, bits), (size % 256, size % 256, 1, 32))
            image = data[offset:offset + length]
            self.assertEqual(len(image), length)
            if size == 256:
                self.assertTrue(image.startswith(b"\x89PNG\r\n\x1a\n"))
            else:
                self.assertEqual(struct.unpack_from("<Iii", image), (40, size, size * 2))

    def test_states_differ(self):
        running, stopped, error = (make_icons.render(s, 16) for s in make_icons.STATES)
        self.assertNotEqual(running, stopped)
        self.assertNotEqual(stopped, error)
        self.assertEqual(running[0], (0, 0, 0, 0), "the corner is clear")


if __name__ == "__main__":
    unittest.main()
