"""magnetifier's own Transmission (own_transmission.py): the url it accepts, the
settings it writes, start and stop against a stand-in daemon (the fake
Transmission, which answers like the daemon), what run does with it, how the
push commands hand their matches to run, the download check and the build
check. The real daemon: tools/own_check.py."""
import contextlib
import hashlib
import io
import json
import os
import socket
import subprocess
import sys
import tarfile
import tempfile
import threading
import time
import types
import unittest
import warnings
from functools import partial
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import config  # noqa: E402
import magnetifier as mg  # noqa: E402
import own_transmission as ot  # noqa: E402
from fakes import ROOT, FakeTransmission, make_config, make_metainfo  # noqa: E402
from own_transmission import OwnTransmission, OwnTransmissionError, ReleaseFile  # noqa: E402

FAKE = [sys.executable, str(ROOT / "tools" / "fake_transmission.py")]
ISO_RULE = {"name": "linux-iso", "require_any": ["ubuntu", "debian"], "ext_allow": ["iso"]}


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def url(port: int) -> str:
    return f"http://127.0.0.1:{port}/transmission/rpc"


def events(text: str) -> list[dict]:
    """The log events among the lines a command printed."""
    out = []
    for line in text.splitlines():
        try:
            rec = json.loads(line)
        except ValueError:
            continue
        if isinstance(rec, dict) and "ev" in rec:
            out.append(rec)
    return out


def temp_dir(case: unittest.TestCase) -> Path:
    """A folder for one test, by its full name (Windows may give the short 8.3 one)."""
    tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
    case.addCleanup(tmp.cleanup)
    return Path(tmp.name).resolve()


class UrlAndConfigTests(unittest.TestCase):
    def test_parse_url(self):
        self.assertEqual(ot.parse_url("http://127.0.0.1:9092/transmission/rpc"), ("127.0.0.1", 9092, "/transmission/"))
        self.assertEqual(ot.parse_url("http://localhost:9100/rpc"), ("127.0.0.1", 9100, "/"))
        self.assertEqual(ot.parse_url("http://[::1]:9092/transmission/rpc"), ("::1", 9092, "/transmission/"))
        for bad, why in (("http://192.168.1.5:9092/transmission/rpc", "this machine"),
                         ("https://127.0.0.1:9092/transmission/rpc", "this machine"),
                         ("http://127.0.0.1/transmission/rpc", "port"),
                         ("http://127.0.0.1:9092/transmission/", "/rpc"),
                         ("", "this machine")):
            with self.assertRaises(ValueError) as c:
                ot.parse_url(bad)
            self.assertIn(why, str(c.exception), bad)

    def test_config_keys(self):
        p = temp_dir(self) / "rules.toml"
        p.write_text('[transmission]\nurl = "http://127.0.0.1:9091/transmission/rpc"\n', encoding="utf-8")
        cfg = config.load_config(p)
        self.assertEqual((cfg.transmission["own"], cfg.transmission["peer_port"]), (False, 51424),
                         "a 0.4 file keeps talking to the user's Transmission")
        for body, why in (('own = true\nurl = "http://10.0.0.2:9091/transmission/rpc"', "this machine"),
                          ('own = true\nurl = "http://127.0.0.1:9092/transmission/rpc"\nstaging_dir_local = "/x"',
                           "staging_dir_local"),
                          ("peer_port = 70000", "peer_port"), ("peer_port = 0", "peer_port")):
            p.write_text("[transmission]\n" + body + "\n", encoding="utf-8")
            with self.assertRaises(ValueError) as c:
                config.load_config(p)
            self.assertIn(why, str(c.exception))
        p.write_text('[transmission]\nown = false\nurl = "http://10.0.0.2:9091/transmission/rpc"\n', encoding="utf-8")
        self.assertEqual(config.load_config(p).transmission["url"], "http://10.0.0.2:9091/transmission/rpc",
                         "without own, any Transmission")
        ex = config.load_config(ROOT / "rules.example.toml").transmission
        self.assertEqual((ex["own"], ex["url"], ex["peer_port"]), (True, ot.EXAMPLE_URL, 51424))

    def test_saving_keeps_the_new_keys(self):
        cfg = make_config(temp_dir(self), [ISO_RULE], transmission={"own": True, "url": ot.EXAMPLE_URL,
                                                                    "peer_port": 50000})
        again = config.load_config(cfg.path).transmission
        self.assertEqual((again["own"], again["url"], again["peer_port"]), (True, ot.EXAMPLE_URL, 50000))


class SettingsTests(unittest.TestCase):
    def setUp(self):
        self.dir = temp_dir(self)
        self.base = self.dir / "transmission"

    def own(self, **kw) -> OwnTransmission:
        return OwnTransmission(self.base, kw.pop("url", ot.EXAMPLE_URL), command=FAKE, **kw)

    def test_a_new_file(self):
        o = self.own(peer_port=50001)
        data = json.loads(o.write_settings().read_text(encoding="utf-8"))
        for k, v in ot.FIRST_TIME.items():
            self.assertEqual(data[k], v, k)
        self.assertEqual((data["rpc-bind-address"], data["rpc-port"], data["rpc-url"]),
                         ("127.0.0.1", 9092, "/transmission/"))
        self.assertEqual((data["rpc-whitelist-enabled"], data["rpc-whitelist"]), (True, "127.0.0.1,::1"))
        self.assertEqual((data["peer-port"], data["peer-port-random-on-start"], data["bind-address-ipv6"]),
                         (50001, False, "::"))
        self.assertEqual((data["download-queue-enabled"], data["seed-queue-enabled"]), (False, False))
        self.assertEqual(data["download-dir"], str(self.base / "downloads"))
        self.assertFalse(data["rpc-authentication-required"])
        self.assertNotIn("rpc-password", data)
        self.assertTrue((self.base / "downloads").is_dir())

    def test_the_users_keys_stay(self):
        o = self.own(user="me", password="pw")
        o.config_dir.mkdir(parents=True)
        o.settings_path.write_text(json.dumps({"speed-limit-down": 100, "speed-limit-down-enabled": True,
                                               "peer-port": 1234, "download-queue-enabled": True,
                                               "dht-enabled": False}), encoding="utf-8")
        data = json.loads(o.write_settings().read_text(encoding="utf-8"))
        self.assertEqual((data["speed-limit-down"], data["speed-limit-down-enabled"]), (100, True))
        self.assertFalse(data["dht-enabled"], "a preference stays as the user set it")
        self.assertNotIn("utp-enabled", data, "the first-time values are for a new file only")
        self.assertEqual((data["peer-port"], data["download-queue-enabled"]), (51424, False),
                         "what magnetifier needs wins")
        self.assertEqual((data["rpc-authentication-required"], data["rpc-username"], data["rpc-password"]),
                         (True, "me", "pw"))

    def test_a_broken_file_is_named_not_replaced(self):
        o = self.own()
        o.config_dir.mkdir(parents=True)
        o.settings_path.write_text("{not json", encoding="utf-8")
        with self.assertRaises(OwnTransmissionError) as c:
            o.write_settings()
        self.assertIn(str(o.settings_path), str(c.exception))
        self.assertEqual(o.settings_path.read_text(encoding="utf-8"), "{not json")

    def test_from_config(self):
        cfg = make_config(self.dir, [ISO_RULE], transmission={"own": True, "url": ot.EXAMPLE_URL,
                                                              "staging_dir": "dl", "peer_port": 50002})
        o = OwnTransmission.from_config(cfg)
        self.assertEqual(o.base, (self.dir / "transmission").resolve(), "next to rules.toml")
        self.assertEqual(o.download_dir, str((self.dir / "dl").resolve()), "relative to rules.toml")
        self.assertEqual((o.port, o.peer_port), (9092, 50002))
        self.assertEqual(o.home, ot.APP_DIR / "transmission" / ot.VERSION, "the program lives next to magnetifier.py")
        cfg.transmission["staging_dir"] = ""
        self.assertEqual(OwnTransmission.from_config(cfg).download_dir, str(o.base / "downloads"))
        cfg.crawler["bootstrap"] = ["node.example:6881"]
        self.assertEqual(OwnTransmission.from_config(cfg).bootstrap, ["node.example:6881"], "the crawler's nodes")
        cfg.crawler["bootstrap"] = []
        self.assertEqual(OwnTransmission.from_config(cfg).bootstrap, config.CRAWLER["bootstrap"],
                         "an empty list means the defaults, as for the crawler")

    def test_the_dht_bootstrap_file(self):
        o = self.own(bootstrap=["router.bittorrent.com:6881", "[2001:db8::1]:6881", "no-port", "bad:0",
                                "has space:1", " dht.libtorrent.org:25401 "])
        path = o.write_dht_bootstrap()
        self.assertEqual(path, o.config_dir / "dht.bootstrap")
        self.assertEqual(path.read_bytes(), b"router.bittorrent.com 6881\n2001:db8::1 6881\ndht.libtorrent.org 25401\n",
                         "Transmission's format: host, a space, the port; what is not an entry is left out")
        o.bootstrap = ["a.example:1"]
        o.write_dht_bootstrap()
        self.assertEqual(path.read_text(encoding="utf-8"), "a.example 1\n", "written anew from the list")
        o.bootstrap = ["nothing usable"]
        self.assertIsNone(o.write_dht_bootstrap())
        self.assertEqual(path.read_text(encoding="utf-8"), "a.example 1\n", "left alone without a usable entry")
        self.assertIsNone(self.own().write_dht_bootstrap(), "no list: nothing written")

    def test_split_host_port(self):
        self.assertEqual(ot.split_host_port(" router.bittorrent.com:6881 "), ("router.bittorrent.com", 6881))
        self.assertEqual(ot.split_host_port("[::1]:6881"), ("::1", 6881))
        self.assertEqual(ot.split_host_port("192.0.2.1:1"), ("192.0.2.1", 1))
        for bad in ("", "host", "host:", ":6881", "host:65536", "host:0", "host:x", "a b:1", "[]:1"):
            self.assertIsNone(ot.split_host_port(bad), bad)


class StartStopTests(unittest.TestCase):
    """The fake Transmission as the daemon: started, watched and stopped as a real process."""

    def setUp(self):
        self.dir = temp_dir(self)
        self.base = self.dir / "transmission"
        self.port, self.peer = free_port(), free_port()

    def popen(self, *argv) -> subprocess.Popen:
        p = subprocess.Popen(FAKE + list(argv), stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        self.addCleanup(self._end, p)
        return p

    def own(self, *extra, **kw) -> OwnTransmission:
        o = OwnTransmission(self.base, url(self.port), self.peer, command=FAKE + list(extra), **kw)
        self.addCleanup(lambda: o.proc is not None and self._end(o.proc))
        return o

    @staticmethod
    def _end(p: subprocess.Popen) -> None:
        if p.poll() is None:
            p.kill()
            p.wait(10)

    def wait_answers(self, o: OwnTransmission) -> dict:
        deadline = time.monotonic() + 15
        while True:
            s = o.answers()
            if s is not None:
                return s
            self.assertLess(time.monotonic(), deadline, "the stand-in did not come up")
            time.sleep(0.1)

    def test_start_and_stop(self):
        o = self.own(bootstrap=["router.bittorrent.com:6881"])
        info = o.start()
        self.assertEqual(o.bootstrap_path.read_text(encoding="utf-8"), "router.bittorrent.com 6881\n",
                         "the DHT's bootstrap nodes are written before the start")
        self.assertEqual(info["version"], f"{ot.VERSION} (fake)")
        self.assertEqual((info["pid"], info["peer_port"], info["replaced"]), (o.proc.pid, self.peer, False))
        self.assertEqual(info["download_dir"], str(self.base / "downloads"))
        self.assertTrue(o.alive())
        self.assertTrue(o.is_ours(o.answers()))
        self.assertEqual(int(o.pid_path.read_text()), o.proc.pid)
        self.assertIn("magnetifier starts", o.log_path.read_text(encoding="utf-8"))
        st = o.status()
        self.assertEqual((st["running"], st["answers"], st["installed"]), (True, True, ot.VERSION))
        self.assertEqual(o.stop(), "closed")
        self.assertFalse(o.alive())
        self.assertEqual(o.returncode, 0)
        self.assertIsNone(o.answers())
        self.assertFalse(o.pid_path.exists())
        self.assertEqual(o.stop(), "exited")
        self.assertEqual(OwnTransmission(self.base, url(self.port), self.peer, command=FAKE).stop(), "not started")

    def test_a_foreign_transmission_on_the_port(self):
        p = self.popen("--port", str(self.port))
        o = self.own()
        self.wait_answers(o)
        with self.assertRaises(OwnTransmissionError) as c:
            o.start()
        self.assertIn("another Transmission answers", str(c.exception))
        self.assertIsNone(o.proc, "nothing was started")
        self.assertIsNone(p.poll(), "and the other one is left alone")
        self.assertFalse(o.status()["running"])

    def test_a_leftover_of_ours_is_replaced(self):
        first = self.own()
        first.write_settings()
        p = self.popen("--config-dir", str(first.config_dir))
        self.assertTrue(first.is_ours(self.wait_answers(first)))
        o = self.own()
        info = o.start()
        self.assertTrue(info["replaced"])
        self.assertEqual(p.wait(10), 0, "the leftover quit on session-close")
        self.assertTrue(o.alive())
        self.assertEqual(o.stop(), "closed")

    def test_ports_in_use(self):
        with socket.socket() as s:
            s.bind(("0.0.0.0", self.peer))
            s.listen()
            with self.assertRaises(OwnTransmissionError) as c:
                self.own().start()
            self.assertIn(f"peer port (TCP) {self.peer} is in use", str(c.exception))
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
            s.bind(("0.0.0.0", self.peer))
            with self.assertRaises(OwnTransmissionError) as c:
                self.own().start()
            self.assertIn(f"peer port (UDP) {self.peer} is in use", str(c.exception))
        with socket.socket() as s:                  # a listener that is no Transmission
            s.bind(("127.0.0.1", self.port))
            s.listen()
            with self.assertRaises(OwnTransmissionError) as c:
                self.own().start()
            self.assertIn(f"RPC port {self.port} is in use", str(c.exception))

    def test_not_installed(self):
        o = OwnTransmission(self.base, url(self.port), self.peer, home=self.dir / "nothing")
        self.assertFalse(o.installed())
        with self.assertRaises(OwnTransmissionError) as c:
            o.start()
        self.assertIn("transmission install", str(c.exception))
        self.assertIn("--dry-run", str(c.exception))
        self.assertIsNone(o.status()["installed"])

    def test_quits_at_the_start(self):
        o = self.own("--die-after", "0.01")
        with self.assertRaises(OwnTransmissionError) as c:
            o.start()
        self.assertIn("exit code 5", str(c.exception))
        self.assertFalse(o.pid_path.exists())

    def test_killed_when_it_will_not_quit(self):
        o = self.own("--ignore-close")
        o.start()
        self.assertEqual(o.stop(timeout=1.0), "killed")
        self.assertFalse(o.alive())

    def test_dies_while_running(self):
        o = self.own("--die-after", "2")
        o.start()
        deadline = time.monotonic() + 15
        while o.alive() and time.monotonic() < deadline:
            time.sleep(0.1)
        self.assertFalse(o.alive())
        self.assertEqual(o.returncode, 5)
        self.assertEqual(o.stop(), "exited")

    @unittest.skipUnless(os.name == "nt", "the job object is Windows'; Linux has SIGHUP and the next run")
    def test_it_ends_with_a_killed_run(self):
        script = (f"import sys, time\nsys.path.insert(0, {str(ROOT)!r})\n"
                  "from own_transmission import OwnTransmission\n"
                  f"o = OwnTransmission({str(self.base)!r}, {url(self.port)!r}, {self.peer}, command={FAKE!r})\n"
                  "o.start()\nprint(o.proc.pid, flush=True)\ntime.sleep(120)\n")
        p = subprocess.Popen([sys.executable, "-c", script], stdout=subprocess.PIPE, text=True)
        self.addCleanup(p.stdout.close)
        self.addCleanup(self._end, p)
        pid = int(p.stdout.readline() or 0)
        o = OwnTransmission(self.base, url(self.port), self.peer, command=FAKE)
        self.addCleanup(lambda: o.answers() is not None and ot._kill_pid(pid))
        self.assertTrue(pid and o.is_ours(o.answers() or {}), "the daemon runs")
        p.kill()        # TerminateProcess: none of its cleanup runs, as when its console window is closed
        p.wait(10)
        deadline = time.monotonic() + 15
        while o.answers() is not None and time.monotonic() < deadline:
            time.sleep(0.2)
        self.assertIsNone(o.answers(), "the daemon went with the process that started it")

    def test_version(self):
        self.assertEqual(ot.installed_version(command=FAKE), ot.VERSION)
        self.assertEqual(ot.installed_version(command=FAKE + ["--fake-version", "4.1.3"]), "4.1.3")
        self.assertIsNone(ot.installed_version(self.dir / "nothing"))


class RunTests(unittest.TestCase):
    """run with own = true: starts the daemon (the stand-in), stops it, and stops
    itself when the daemon dies; the push commands hand their matches to run."""

    def setUp(self):
        self.dir = temp_dir(self)
        self.port, self.peer = free_port(), free_port()
        self.cfg = make_config(self.dir, [ISO_RULE], transmission={"own": True, "url": url(self.port),
                                                                   "peer_port": self.peer, "staging_dir": "dl"})
        self.db = str(self.dir / "s.sqlite3")

    def run_cmd(self, *argv, extra=()) -> tuple[int, str, str]:
        out, err = io.StringIO(), io.StringIO()
        with mock.patch.object(ot, "program_command", lambda home: FAKE + list(extra)), \
                contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = mg.main(["-c", str(self.cfg.path), "--db", self.db, *argv])
        return code, out.getvalue(), err.getvalue()

    def test_run_starts_and_stops_it(self):
        code, out, err = self.run_cmd("run", "--no-crawler", "--no-web", "--exit-after", "2")
        self.assertEqual(code, 0, err)
        by = {e["ev"]: e for e in events(out)}
        self.assertEqual(by["transmission-start"]["version"], f"{ot.VERSION} (fake)")
        self.assertEqual(by["transmission-start"]["download_dir"], self.cfg.resolve("dl"))
        self.assertEqual(by["transmission-stop"]["how"], "closed")
        self.assertNotIn("warning", err)
        self.assertIsNone(OwnTransmission.from_config(self.cfg).answers(), "nothing answers afterwards")

    def test_another_version_is_warned_about(self):
        code, out, err = self.run_cmd("run", "--no-crawler", "--no-web", "--exit-after", "1",
                                      extra=["--fake-version", "4.0.6"])
        self.assertEqual(code, 0, err)
        self.assertIn(f"not the pinned {ot.VERSION}", err)

    def test_run_stops_when_it_dies(self):
        t0 = time.monotonic()
        code, out, err = self.run_cmd("run", "--no-crawler", "--no-web", "--exit-after", "60",
                                      extra=["--die-after", "2"])
        self.assertEqual(code, 3)
        self.assertLess(time.monotonic() - t0, 30)
        self.assertEqual(next(e for e in events(out) if e["ev"] == "transmission-exit")["code"], 5)
        self.assertIn("quit by itself", err)

    def run_apart(self) -> tuple[subprocess.Popen, list[str]]:
        """run in a process of its own (with the stand-in daemon), once it is in its main loop."""
        script = ("import sys\nfrom unittest import mock\n"
                  f"sys.path.insert(0, {str(ROOT)!r})\n"
                  "import own_transmission as ot\nimport magnetifier as mg\n"
                  f"with mock.patch.object(ot, 'program_command', lambda home: {FAKE!r}):\n"
                  f"    sys.exit(mg.main(['-c', {str(self.cfg.path)!r}, '--db', {self.db!r}, 'run', '--no-crawler',"
                  " '--no-web', '--exit-after', '60']))\n")
        kw = {"creationflags": subprocess.CREATE_NEW_PROCESS_GROUP} if os.name == "nt" else {}
        p = subprocess.Popen([sys.executable, "-c", script], stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                             text=True, encoding="utf-8", errors="replace",
                             env=dict(os.environ, PYTHONUNBUFFERED="1"), **kw)
        self.addCleanup(p.stdout.close)
        self.addCleanup(lambda: p.poll() is None and (p.kill(), p.wait(10)))
        lines: list[str] = []

        def read():
            for line in p.stdout:
                lines.append(line)
        reader = threading.Thread(target=read, daemon=True)
        reader.start()
        deadline = time.monotonic() + 30
        while not any('"ev": "start"' in x for x in lines):
            if p.poll() is not None or time.monotonic() > deadline:
                p.poll() is None and p.kill()
                reader.join(10)
                self.fail("run did not get going:\n" + "".join(lines))
            time.sleep(0.1)
        return p, lines

    def stopped_in_order(self, p: subprocess.Popen, lines: list[str]) -> None:
        try:
            code = p.wait(30)
        except subprocess.TimeoutExpired:
            p.kill()
            self.fail("run did not stop:\n" + "".join(lines))
        time.sleep(0.2)             # the reader's last lines
        self.assertEqual(code, 0, "".join(lines))
        stops = [e for e in events("".join(lines)) if e["ev"] == "transmission-stop"]
        self.assertEqual([e["how"] for e in stops], ["closed"], "".join(lines))
        self.assertIsNone(OwnTransmission.from_config(self.cfg).answers())

    def test_a_signal_stops_run_in_order(self):
        import signal
        if os.name == "nt":         # Ctrl+Break
            p, lines = self.run_apart()
            try:
                os.kill(p.pid, signal.CTRL_BREAK_EVENT)
            except OSError as e:
                self.skipTest(f"no console to send Ctrl+Break through ({e})")
            self.stopped_in_order(p, lines)
            return
        for sig in (signal.SIGTERM, signal.SIGHUP):
            if signal.getsignal(sig) is signal.SIG_IGN:      # under nohup run leaves SIGHUP ignored too
                continue
            with self.subTest(signal=sig.name):
                p, lines = self.run_apart()
                p.send_signal(sig)
                self.stopped_in_order(p, lines)

    def test_dry_run_starts_nothing(self):
        code, out, _ = self.run_cmd("run", "--dry-run", "--no-crawler", "--no-web", "--exit-after", "1")
        self.assertEqual(code, 0)
        self.assertFalse([e for e in events(out) if e["ev"].startswith("transmission-")])

    def test_run_without_the_program(self):
        out, err = io.StringIO(), io.StringIO()
        with mock.patch.object(ot, "default_home", lambda: self.dir / "nothing"), \
                contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = mg.main(["-c", str(self.cfg.path), "--db", self.db, "run", "--no-crawler", "--no-web"])
        self.assertEqual(code, 1)
        self.assertIn("transmission install", err.getvalue())
        self.assertEqual([e["where"] for e in events(out.getvalue()) if e["ev"] == "error"], ["transmission-start"])

    def test_inject_push_hands_it_to_run(self):
        t, raw = make_metainfo("debian-13.2.0-amd64-netinst.iso", [("debian-13.2.0-amd64-netinst.iso", 700_000_000)])
        f = self.dir / "debian.torrent"
        f.write_bytes(raw)
        code, _, err = self.run_cmd("inject", str(f), "--push")
        self.assertEqual(code, 0, err)
        self.assertIn("1 torrent left as waiting for run", err)
        self.assertIn("run sends them when it starts", err)
        # What run does on its next tick (Engine._promote_waiting), with a stand-in for its Transmission.
        cfg = config.load_config(self.cfg.path)
        store, tr, log = mg.Store(self.db), FakeTransmission(), mg.Log(quiet=True)
        engine = mg.Engine(cfg, store, log, mg.Pusher(tr, store, log, lambda: cfg))
        try:
            stored = store.get(t.infohash)
            self.assertEqual(stored.decision, "waiting")
            self.assertIsNotNone(stored.info, "the info dict is kept for run")
            engine._promote_waiting()
            adds = tr.of_kind("add")
            self.assertEqual([a[:3] for a in adds], [("add", t.infohash, True)])
            self.assertEqual(adds[0][5], cfg.resolve("dl"), "into the staging folder, resolved")
            self.assertIn(store.get(t.infohash).decision, mg.ACTIVE)
            store.maybe_commit(force=True)
        finally:
            store.close()
        code, out, err = self.run_cmd("inject", str(f), "--push")
        self.assertEqual(code, 0, err)
        self.assertIn("nothing to hand to run", out)
        self.assertNotIn("left as waiting", err)

    def test_apply_push_hands_them_to_run(self):
        s = mg.Store(self.db)
        s.insert(mg.Torrent("a" * 40, "ubuntu-24.04.iso", [("ubuntu-24.04.iso", 6_000_000_000)]), None, "none")
        s.insert(mg.Torrent("b" * 40, "holiday photos", [("photos/1.jpg", 3_000_000)]), None, "none")
        s.close()
        code, _, err = self.run_cmd("apply", "--push")
        self.assertEqual(code, 0, err)
        self.assertIn("1 torrent left as waiting for run", err)
        s = mg.Store(self.db)
        self.addCleanup(s.close)
        self.assertEqual((s.get("a" * 40).decision, s.get("b" * 40).decision), ("waiting", "none"))

    def test_check_and_status(self):
        code, out, err = self.run_cmd("check")
        self.assertIn(f"transmission: magnetifier's own, pinned to {ot.VERSION}; {url(self.port)}, peer port "
                      f"{self.peer}", out)
        self.assertIn("not running: run starts it", out)
        code, out, _ = self.run_cmd("transmission", "status")
        st = json.loads(out.strip().splitlines()[-1])
        self.assertEqual((st["own"], st["pinned"], st["running"]), (True, ot.VERSION, False))
        self.assertEqual(code, 0 if st["installed"] == ot.VERSION else 1)


class QuietFiles(SimpleHTTPRequestHandler):
    def log_message(self, *a):
        pass


class InstallTests(unittest.TestCase):
    def setUp(self):
        self.dir = temp_dir(self)

    def serve(self, files: dict[str, bytes]) -> str:
        www = self.dir / "www"
        www.mkdir(exist_ok=True)
        for name, data in files.items():
            (www / name).write_bytes(data)
        srv = ThreadingHTTPServer(("127.0.0.1", 0), partial(QuietFiles, directory=str(www)))
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        self.addCleanup(srv.server_close)
        self.addCleanup(srv.shutdown)
        return f"http://127.0.0.1:{srv.server_address[1]}/"

    def test_download_checks_size_and_hash(self):
        data = os.urandom(200_000)
        base = self.serve({"x.bin": data})
        good = ReleaseFile(base + "x.bin", len(data), hashlib.sha256(data).hexdigest())
        said = []
        got = ot.download(good, self.dir / "dl" / "x.bin", say=said.append)
        self.assertEqual(got.read_bytes(), data)
        self.assertIn("size and sha256 as expected", said[-1])
        for bad, why in ((ReleaseFile(good.url, good.size, "0" * 64), "expected"),
                         (ReleaseFile(good.url, good.size - 1, good.sha256), "more than"),
                         (ReleaseFile(good.url, good.size + 1, good.sha256), "expected"),
                         (ReleaseFile(base + "missing.bin", 10, good.sha256), "failed")):
            dest = self.dir / "dl2" / "x.bin"
            with self.assertRaises(OwnTransmissionError) as c:
                ot.download(bad, dest, say=lambda s: None)
            self.assertIn(why, str(c.exception))
            self.assertFalse(dest.exists())
            self.assertFalse(dest.with_name("x.bin.part").exists())

    def test_build_problems(self):
        def everything(name):
            return "/usr/bin/" + name

        def run(cmd, **kw):
            return types.SimpleNamespace(returncode=0, stdout="cmake version 3.25.1\n" if cmd[0] == "cmake" else "")
        self.assertEqual(ot.build_problems(everything, run), [])
        problems = ot.build_problems(lambda name: None, run)
        self.assertEqual(problems, ["cmake", "make", "pkg-config", "a C++ compiler (g++)", "a C compiler (gcc)"])

        def old_and_bare(cmd, **kw):
            if cmd[0] == "cmake":
                return types.SimpleNamespace(returncode=0, stdout="cmake version 3.13.4\n")
            return types.SimpleNamespace(returncode=1, stdout="")
        self.assertEqual(ot.build_problems(everything, old_and_bare),
                         ["cmake 3.16.3 or newer (this one is 3.13.4)", "the curl development files",
                          "the OpenSSL development files"])

    def test_installed_already(self):
        with mock.patch.object(ot, "installed_version", lambda home=None, command=None: ot.VERSION), \
                mock.patch.object(ot, "download", side_effect=AssertionError("nothing is downloaded")):
            out = ot.install(home=self.dir / ot.VERSION, say=lambda s: None)
        self.assertTrue(out["already"])

    def test_a_failed_install_leaves_the_old_program(self):
        home = self.dir / "transmission" / ot.VERSION
        home.mkdir(parents=True)
        (home / "old.txt").write_text("the old one", encoding="utf-8")

        def fails(*a, **kw):
            raise OwnTransmissionError("the build step failed")
        with mock.patch.object(ot, "installed_version", lambda home=None, command=None: None), \
                mock.patch.object(ot, "_from_msi", fails), mock.patch.object(ot, "_from_source", fails), \
                mock.patch.object(ot.sys, "platform", "linux"):
            with self.assertRaises(OwnTransmissionError):
                ot.install(home=home, say=lambda s: None)
        self.assertEqual((home / "old.txt").read_text(encoding="utf-8"), "the old one")
        self.assertEqual(sorted(p.name for p in home.parent.iterdir()), [ot.VERSION], "no .work, .new or .old left")

    def tar_with(self, name: str, entries: list[tarfile.TarInfo]) -> Path:
        tar = self.dir / name
        with tarfile.open(tar, "w:xz") as tf:
            for info in entries:
                tf.addfile(info, io.BytesIO(b"x" * info.size) if info.isfile() else None)
        return tar

    @staticmethod
    def entry(name: str, size: int = 1, link: str = "") -> tarfile.TarInfo:
        info = tarfile.TarInfo(name)
        if link:
            info.type, info.linkname = tarfile.SYMTYPE, link
        else:
            info.size = size
        return info

    def test_extract_source_refuses_escapes(self):
        # With the data filter (Python 3.11.4 and newer) and with the checks by hand (older 3.11).
        without_filter = types.SimpleNamespace(open=tarfile.open, TarError=tarfile.TarError)
        bad = [self.tar_with("up.tar.xz", [self.entry("transmission-x/CMakeLists.txt"), self.entry("../evil.txt")]),
               self.tar_with("abs.tar.xz", [self.entry("transmission-x/a", link="/etc/passwd")]),
               self.tar_with("out.tar.xz", [self.entry("transmission-x/a", link="../../evil.txt")])]
        good = self.tar_with("ok.tar.xz", [self.entry("transmission-x/COPYING", 3)])
        for n, module in enumerate((tarfile, without_filter)):
            for tar in bad:
                with mock.patch.object(ot, "tarfile", module), self.assertRaises(OwnTransmissionError):
                    ot._extract_source(tar, self.dir / f"out{n}" / tar.stem)
            self.assertFalse((self.dir / "evil.txt").exists())
            into = self.dir / f"ok{n}"
            with mock.patch.object(ot, "tarfile", module), warnings.catch_warnings():
                warnings.simplefilter("ignore", DeprecationWarning)     # 3.12+ asks for a filter; 3.11.3 has none
                ot._extract_source(good, into)
            self.assertEqual((into / "transmission-x" / "COPYING").read_bytes(), b"xxx")

    def test_default_jobs(self):
        self.assertGreaterEqual(ot.default_jobs(), 1)


if __name__ == "__main__":
    unittest.main()
