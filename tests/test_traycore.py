"""The Windows tray (windows/traycore.py, windows/tray.pyw): the page address
and status line it shows, the restart limit, run's output file, and starting
and stopping run through a stand-in, from a process without a console as the
tray is. On Windows also: the autostart entry (under a test key), the icon
self-test, one tray per settings file, and --quit."""
import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "windows"))

import config  # noqa: E402
import traycore as tc  # noqa: E402
from fakes import ROOT  # noqa: E402

HERE = Path(__file__).resolve().parent
WINDOWS = os.name == "nt"
DETACHED_PROCESS = 0x00000008


def temp_dir(case: unittest.TestCase) -> Path:
    d = tempfile.TemporaryDirectory()
    case.addCleanup(d.cleanup)
    return Path(d.name)


class TestPageAndStatus(unittest.TestCase):
    def test_page_url(self):
        self.assertIsNone(tc.page_url(""))
        self.assertEqual(tc.page_url("0.0.0.0:5190"), "http://127.0.0.1:5190/")
        self.assertEqual(tc.page_url("127.0.0.1:5195"), "http://127.0.0.1:5195/")
        self.assertEqual(tc.page_url(":5190"), "http://127.0.0.1:5190/")
        self.assertEqual(tc.page_url("[::]:5190"), "http://127.0.0.1:5190/")
        self.assertEqual(tc.page_url("[::1]:5190"), "http://[::1]:5190/")
        self.assertEqual(tc.page_url("192.168.1.5:80"), "http://192.168.1.5:80/")

    def test_status_line(self):
        self.assertIn("does not answer", tc.status_line(None))
        s = {"store": {"total": 12345}, "active": 2, "dry": False, "transmission": {"ok": True}, "rules": {}}
        self.assertEqual(tc.status_line(s), "magnetifier: 12,345 torrents, 2 downloading")
        s.update(dry=True)
        self.assertEqual(tc.status_line(s), "magnetifier: 12,345 torrents, crawl only")
        s.update(dry=False, transmission={"ok": False}, rules={"error": "bad"})
        line = tc.status_line(s)
        self.assertIn("Transmission does not answer", line)
        self.assertIn("rules.toml has an error", line)
        self.assertLessEqual(len(tc.status_line({"store": {"total": 10 ** 120}})), 127)

    def test_page_status_without_a_page(self):
        self.assertIsNone(tc.page_status(None))
        self.assertIsNone(tc.page_status("http://127.0.0.1:9/", timeout=0.5))

    def test_downloads_folder(self):
        d = temp_dir(self)
        cfg = config.new_config(d / "rules.toml")
        self.assertEqual(tc.downloads_folder(cfg), d / "transmission" / "downloads")
        cfg.transmission["staging_dir"] = "stage"
        self.assertEqual(tc.downloads_folder(cfg), (d / "stage").resolve())
        cfg.downloads["destination"] = "library"
        self.assertEqual(tc.downloads_folder(cfg), (d / "library").resolve())

    def test_commands_and_ids(self):
        d = temp_dir(self)
        cmd = tc.run_command(d / "rules.toml", root=d, python="py")
        self.assertEqual(cmd, ["py", "-u", str(d / "magnetifier.py"), "-c", str(d / "rules.toml"), "run"])
        self.assertIn("tray.pyw", tc.launch_command(d))
        (d / "magnetifier.exe").write_bytes(b"")
        self.assertEqual(tc.launch_command(d), f'"{d / "magnetifier.exe"}"')
        (d / "python").mkdir()
        bundled = d / "python" / ("python.exe" if WINDOWS else "bin/python3")
        bundled.parent.mkdir(parents=True, exist_ok=True)
        bundled.write_bytes(b"")
        self.assertEqual(tc.python_for_run(d), str(bundled))
        a, b = tc.instance_id(d / "rules.toml"), tc.instance_id(d / "other.toml")
        self.assertNotEqual(a, b)
        self.assertEqual(a, tc.instance_id(d / "." / "rules.toml"))
        self.assertTrue(tc.window_class(d / "rules.toml").startswith("magnetifier-tray-"))


class TestRestartPolicy(unittest.TestCase):
    def test_three_in_ten_minutes(self):
        p = tc.RestartPolicy(limit=3, window=600)
        self.assertEqual([p.allow(t) for t in (0, 10, 20, 30)], [True, True, True, False])
        self.assertTrue(p.allow(611))          # 0 and 10 have left the window: 20 and 611 count
        self.assertTrue(p.allow(612))
        self.assertFalse(p.allow(613))
        p.reset()
        self.assertTrue(p.allow(614))


class TestRotatingFile(unittest.TestCase):
    def test_rotates_and_keeps_one(self):
        d = temp_dir(self)
        f = tc.RotatingFile(d / "run.log", limit=100)
        for i in range(30):
            f.write(f"line {i:02d}\n".encode())
        f.close()
        self.assertTrue((d / "run.log.1").exists())
        self.assertLessEqual((d / "run.log").stat().st_size, 100)
        self.assertTrue((d / "run.log").read_text().endswith("line 29\n"))


class TestRunner(unittest.TestCase):
    """Through tray_driver.py, started without a console, as pythonw starts the tray."""

    def drive(self, mode: str, timeout: float) -> tuple[dict, Path]:
        d = temp_dir(self)
        kw = {"creationflags": DETACHED_PROCESS} if WINDOWS else {"start_new_session": True}
        p = subprocess.Popen([sys.executable, str(HERE / "tray_driver.py"), str(d), mode, str(timeout)],
                             stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, **kw)
        p.wait(120)
        result = json.loads((d / "result.json").read_text(encoding="utf-8"))
        self.assertNotIn("error", result, result)
        return result, d

    def test_stops_in_order(self):
        r, d = self.drive("ordered", 30)
        self.assertTrue(r["ready"], r)
        self.assertEqual((r["how"], r["code"]), ("stopped", 0), r)
        self.assertLess(r["seconds"], 15, r)
        self.assertEqual((d / "child.txt").read_text(encoding="utf-8"), "stopped in order")
        log = (d / "run.log").read_text(encoding="utf-8")
        self.assertIn("started by the tray", log)
        self.assertIn("ready", log)
        self.assertIn("bye", log)

    def test_killed_after_the_timeout(self):
        r, d = self.drive("ignore", 2)
        self.assertEqual(r["how"], "killed", r)
        self.assertNotEqual(r["code"], 0)
        self.assertGreaterEqual(r["seconds"], 1.9, r)
        self.assertFalse((d / "child.txt").exists())

    def test_an_exit_by_itself(self):
        r, d = self.drive("exit", 30)
        self.assertEqual((r["alive"], r["stopping"], r["how"], r["code"]), (False, False, "not running", 7), r)
        self.assertIn("leaving with 7", r["tail"])

    def test_the_previous_output_is_kept(self):
        d = temp_dir(self)
        (d / "run.log").write_text("old\n", encoding="utf-8")
        r = tc.Runner([sys.executable, "-c", "print('new')"], d, d / "run.log")
        r.start()
        r.proc.wait(30)
        r._pump_thread.join(10)
        self.assertEqual((d / "run.log.1").read_text(encoding="utf-8"), "old\n")
        self.assertIn("new", (d / "run.log").read_text(encoding="utf-8"))
        self.assertEqual(r.stop(), "not running")


@unittest.skipUnless(WINDOWS, "the registry, the notification area and window messages are Windows")
class TestWindows(unittest.TestCase):
    KEY = r"Software\magnetifier-tests\Run"

    def tearDown(self):
        import winreg
        for key in (self.KEY, r"Software\magnetifier-tests"):
            try:
                winreg.DeleteKey(winreg.HKEY_CURRENT_USER, key)
            except OSError:
                pass

    def test_autostart(self):
        cmd = '"C:\\somewhere\\magnetifier.exe"'
        self.assertFalse(tc.autostart_enabled(cmd, key=self.KEY))
        tc.set_autostart(True, cmd, key=self.KEY)
        self.assertTrue(tc.autostart_enabled(cmd, key=self.KEY))
        self.assertFalse(tc.autostart_enabled('"C:\\elsewhere\\magnetifier.exe"', key=self.KEY))
        tc.set_autostart(False, cmd, key=self.KEY)
        self.assertIsNone(tc.autostart_value(key=self.KEY))
        tc.set_autostart(False, cmd, key=self.KEY)          # already off: no error

    def settings(self) -> Path:
        d = temp_dir(self)
        cfg = config.load_config(ROOT / "rules.example.toml")
        cfg.path = d / "rules.toml"
        cfg.magnetifier["web"] = ""
        config.save_config(cfg)
        return cfg.path

    def tray(self, *args: str, wait: bool = True):
        cmd = [sys.executable, str(ROOT / "windows" / "tray.pyw"), *args]
        if wait:
            return subprocess.run(cmd, capture_output=True, text=True, timeout=120)
        return subprocess.Popen(cmd, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                creationflags=tc.CREATE_NO_WINDOW)

    def test_selftest(self):
        r = self.tray("--selftest", "--config", str(self.settings()))
        self.assertEqual(r.returncode, 0, r.stderr)
        for state in ("running", "stopped", "error"):
            self.assertTrue((ROOT / "windows" / "icons" / f"{state}.ico").is_file())

    def test_one_tray_per_settings_file_and_quit(self):
        cfg = self.settings()
        self.assertEqual(self.tray("--quit", "--config", str(cfg)).returncode, 0, "no tray: --quit has nothing to do")
        first = self.tray("--no-run", "--config", str(cfg), wait=False)

        def end_first():
            if first.poll() is None:
                first.kill()
                first.wait(30)
        self.addCleanup(end_first)
        deadline = time.monotonic() + 30
        while not tc.find_tray(cfg) and time.monotonic() < deadline:
            time.sleep(0.1)
        self.assertTrue(tc.find_tray(cfg), "the tray's window did not appear")
        second = self.tray("--no-run", "--config", str(cfg))
        self.assertEqual(second.returncode, 0)
        self.assertIsNone(first.poll(), "the first tray still runs")
        self.assertTrue((cfg.parent / "tray.log").is_file())
        r = self.tray("--quit", "--config", str(cfg))
        self.assertEqual(r.returncode, 0, r.stderr)
        first.wait(30)
        self.assertEqual(first.returncode, 0)
        self.assertFalse(tc.find_tray(cfg))


if __name__ == "__main__":
    unittest.main()
