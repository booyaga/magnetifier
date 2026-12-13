"""The Linux setup and menu (linux/tui.py, setup.py, menu.py): the questions,
through a stand-in whiptail (fake_whiptail.py) and as plain prompts; what
the setup reads from an installed system and the files it writes. The run
with sudo, systemd and apt is the linux-setup job in CI."""
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path, PurePosixPath

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "linux"))

import config  # noqa: E402
import menu  # noqa: E402
import own_transmission as ot  # noqa: E402
import setup as lsetup  # noqa: E402
from fakes import ROOT  # noqa: E402
from tui import UI, Cancelled  # noqa: E402

HERE = Path(__file__).resolve().parent


def temp_dir(case: unittest.TestCase) -> Path:
    d = tempfile.TemporaryDirectory()
    case.addCleanup(d.cleanup)
    return Path(d.name)


def plain(answers: list[str]) -> tuple[UI, list[str]]:
    shown: list[str] = []
    feed = iter(answers)

    def inp(prompt: str) -> str:
        shown.append(prompt)
        try:
            return next(feed)
        except StopIteration:
            raise EOFError from None
    return UI(plain=True, inp=inp, out=shown.append), shown


class Dialogs:
    """A UI on the stand-in whiptail, answering from a list."""

    def __init__(self, case: unittest.TestCase, answers: list[tuple[int, str]]):
        self.state = temp_dir(case) / "whiptail.json"
        self.state.write_text(json.dumps({"answers": [list(a) for a in answers], "calls": []}), encoding="utf-8")
        old = os.environ.get("FAKE_WHIPTAIL")
        os.environ["FAKE_WHIPTAIL"] = str(self.state)
        case.addCleanup(lambda: os.environ.__setitem__("FAKE_WHIPTAIL", old) if old is not None
                        else os.environ.pop("FAKE_WHIPTAIL", None))
        self.ui = UI(whiptail=[sys.executable, str(HERE / "fake_whiptail.py")])

    @property
    def calls(self) -> list[dict]:
        return json.loads(self.state.read_text(encoding="utf-8"))["calls"]

    @property
    def left(self) -> list:
        return json.loads(self.state.read_text(encoding="utf-8"))["answers"]


class TestPlain(unittest.TestCase):
    def test_yesno(self):
        ui, _ = plain(["", "n", "maybe", "y"])
        self.assertTrue(ui.yesno("Go on?"))
        self.assertFalse(ui.yesno("Go on?"))
        self.assertTrue(ui.yesno("Go on?", default=False), "asks again after a word it does not know")

    def test_menu(self):
        items = [("a", "First"), ("b", "Second")]
        ui, shown = plain(["", "2", "9", "q"])
        self.assertEqual(ui.menu("Pick", items, "a"), "a")
        self.assertEqual(ui.menu("Pick", items, "a"), "b")
        self.assertIsNone(ui.menu("Pick", items, "a"), "9 is asked again, then q")
        self.assertTrue(any(" *" in s and "First" in s for s in shown))

    def test_input_checklist_and_the_end_of_input(self):
        ui, _ = plain(["", "8080", "1", "", ])
        self.assertEqual(ui.input("Port:", "5190"), "5190")
        self.assertEqual(ui.input("Port:", "5190"), "8080")
        self.assertEqual(ui.checklist("Also:", [("x", "X", True), ("y", "Y", False)]), [])
        with self.assertRaises(Cancelled):
            ui.yesno("again?")

    def test_gauge_prints_steps(self):
        ui, shown = plain([])
        with ui.gauge("Building") as g:
            for p in (1, 5, 12, 13, 50, 100):
                g.update(p)
        self.assertEqual([s for s in shown if s.strip().endswith("%")], ["  1%", "  12%", "  50%", "  100%"])


class TestDialogs(unittest.TestCase):
    def test_answers_and_arguments(self):
        d = Dialogs(self, [(0, ""), (1, ""), (0, "lan"), (0, "6000"), (0, '"commands" "backup"'), (255, "")])
        ui = d.ui
        self.assertTrue(ui.yesno("Go on?"))
        self.assertFalse(ui.yesno("Go on?", default=False))
        self.assertEqual(ui.menu("Page?", [("local", "Here"), ("lan", "Network")], "local"), "lan")
        self.assertEqual(ui.input("Port:", "5190"), "6000")
        self.assertEqual(ui.checklist("Also:", [("backup", "B", True), ("commands", "C", False)]),
                         ["commands", "backup"])
        with self.assertRaises(Cancelled):
            ui.yesno("Esc")
        calls = d.calls
        self.assertIn("--defaultno", calls[1]["argv"])
        menu_args = calls[2]["argv"]
        self.assertIn("--notags", menu_args)
        self.assertEqual(menu_args[menu_args.index("--default-item") + 1], "local")
        self.assertEqual(menu_args[-4:], ["local", "Here", "lan", "Network"])
        self.assertEqual(calls[3]["argv"][-1], "5190")
        self.assertEqual(calls[4]["argv"][-6:], ["backup", "B", "ON", "commands", "C", "OFF"])
        h, w = int(calls[0]["argv"][-2]), int(calls[0]["argv"][-1])
        self.assertTrue(7 <= h and 40 <= w <= 78)

    def test_cancel_in_a_menu_is_none(self):
        d = Dialogs(self, [(1, "")])
        self.assertIsNone(d.ui.menu("Pick", [("a", "A")]))

    def test_text_gauge_and_info_ask_nothing(self):
        d = Dialogs(self, [])
        d.ui.text("line 1\nline 2", "Output")
        with d.ui.gauge("Building") as g:
            g.update(40, "[ 40%] Building CXX object")
            g.update(100)
        d.ui.info("Working")
        calls = d.calls
        self.assertEqual(calls[0]["file"], "line 1\nline 2")
        self.assertIn("--scrolltext", calls[0]["argv"])
        self.assertIn("XXX\n40\n", calls[1]["stdin"])
        self.assertTrue(calls[1]["stdin"].endswith("100\n"))
        self.assertIn("--infobox", calls[2]["argv"])


class TestSetupState(unittest.TestCase):
    def test_reads_what_is_installed(self):
        root, sysd, bin_dir = temp_dir(self), temp_dir(self), temp_dir(self)
        cfg = config.load_config(ROOT / "rules.example.toml")
        cfg.path = root / "rules.toml"
        cfg.downloads["destination"] = "/srv/media"
        cfg.transmission["own"] = False
        config.save_config(cfg)
        (sysd / "magnetifier.service").write_text(
            f"[Service]\nWorkingDirectory={root}\nExecStart={root}/.venv/bin/python {root}/magnetifier.py run "
            f"--web 127.0.0.1:6100\n", encoding="utf-8")
        (sysd / "magnetifier.service.d").mkdir()
        (sysd / "magnetifier.service.d" / "override.conf").write_text("[Service]\nExecStart=\nExecStart=x run --dry-run\n")
        (sysd / "magnetifier-backup.timer").write_text("[Timer]\n")
        (bin_dir / "magnetifier").write_text("#!/bin/sh\n")
        s = lsetup.read_state(root, sysd, bin_dir, which=lambda _: None)
        self.assertEqual((s.has_rules, s.web, s.destination, s.own, s.dry), (True, "127.0.0.1:6100", "/srv/media",
                                                                              False, True))
        self.assertEqual((s.service, s.backup_timer, s.commands, s.apt, s.sudo), (True, True, True, False, False))

    def test_another_folders_service_is_not_ours(self):
        root, sysd = temp_dir(self), temp_dir(self)
        (sysd / "magnetifier.service").write_text("[Service]\nWorkingDirectory=/opt/other\n", encoding="utf-8")
        s = lsetup.read_state(root, sysd, temp_dir(self), which=lambda _: None)
        self.assertFalse(s.service)
        self.assertFalse(s.has_rules)
        self.assertEqual((s.web, s.destination, s.own), ("127.0.0.1:5190", "library", True))


class TestSetupQuestions(unittest.TestCase):
    def state(self, **kw) -> "lsetup.State":
        s = lsetup.State(root=temp_dir(self), systemd=True, apt=True, sudo=True, own_installed=False)
        for k, v in kw.items():
            setattr(s, k, v)
        return s

    def ask(self, ui: UI, state, missing=(), have=("7z", "unrar"), venv=True):
        """The machine is given, not read: this Python's own ensurepip (the Windows
        setup's Python has none) must not change the answers."""
        return lsetup.ask(ui, state, disk_free=50 * 1024 ** 3, which=lambda t: t if t in have else None,
                          build_problems=lambda: list(missing), apt_has=lambda _: True, venv=lambda: venv)

    def test_all_defaults_in_plain_prompts(self):
        ui, shown = plain([""] * 12)
        c = self.ask(ui, self.state())
        self.assertEqual((c.dry, c.own, c.web, c.destination, c.service, c.backup_timer, c.commands, c.packages),
                         (False, True, "127.0.0.1:5190", "library", True, True, True, []))
        self.assertTrue(any("Free space here: 50.0 GB" in s for s in shown))

    def test_choices_in_dialogs(self):
        d = Dialogs(self, [(0, ""),                 # go on
                           (0, "dry"),              # crawl only
                           (0, ""),                 # own Transmission: yes
                           (0, ""),                 # apt-get the build packages: yes
                           (0, '"p7zip-full"'),     # archive tools: only p7zip
                           (0, "lan"), (0, "6200"),  # the page
                           (0, "/srv/media"),        # destination
                           (1, ""),                  # no service
                           (0, '"commands"'),        # extras
                           (0, "")])                 # do it
        c = self.ask(d.ui, self.state(), missing=["cmake"], have=())
        self.assertEqual((c.dry, c.own, c.web, c.destination, c.service, c.backup_timer, c.commands),
                         (True, True, "0.0.0.0:6200", "/srv/media", False, False, True))
        self.assertEqual(c.packages, lsetup.apt_build_packages() + ["p7zip-full"])
        self.assertIn("cmake", c.packages)
        self.assertEqual(d.left, [])

    def test_no_at_the_start_or_the_end_changes_nothing(self):
        to_the_end = [(0, ""), (0, "download"), (0, ""), (0, "local"), (0, "5190"), (0, "library"), (0, ""),
                      (0, '"backup"'), (1, "")]
        for answers in ([(1, "")], to_the_end):
            d = Dialogs(self, answers)
            with self.assertRaises(Cancelled):
                self.ask(d.ui, self.state(own_installed=True), have=("7z", "unrar"))
            self.assertEqual(d.left, [], "every question was asked")

    def test_without_systemd_no_service_questions(self):
        ui, _ = plain([""] * 8)
        c = self.ask(ui, self.state(systemd=False))
        self.assertEqual((c.service, c.backup_timer, c.commands, c.needs_sudo), (False, False, False, False))

    def test_a_missing_venv_is_installed_or_stops_the_setup(self):
        v = sys.version_info
        ui, shown = plain([""] * 12)
        c = self.ask(ui, self.state(), venv=False)
        self.assertEqual(c.packages, [f"python{v.major}.{v.minor}-venv"])
        self.assertTrue(c.needs_sudo)
        self.assertTrue(any("venv is missing" in s for s in shown))
        ui, shown = plain(["", ""])          # go on, then the message
        with self.assertRaises(Cancelled):
            self.ask(ui, self.state(apt=False), venv=False)
        self.assertTrue(any("no apt-get with sudo" in s for s in shown))


class TestSetupFiles(unittest.TestCase):
    def test_settings_new_and_changed(self):
        root = temp_dir(self)
        (root / "rules.example.toml").write_bytes((ROOT / "rules.example.toml").read_bytes())
        c = lsetup.Choices(web="0.0.0.0:5190", destination="library", own=True)
        self.assertEqual(lsetup.apply_settings(root, c, "s1"), ["destination = 'library'"])
        self.assertFalse((root / "backups").exists(), "a new file needs no copy")
        c.web, c.own = "", False
        changed = lsetup.apply_settings(root, c, "s2")
        self.assertEqual(changed, ["web = ''", "own = False"])
        self.assertTrue((root / "backups" / "rules.toml.before-setup-s2").is_file())
        cfg = config.load_config(root / "rules.toml")
        self.assertEqual((cfg.magnetifier["web"], cfg.transmission["own"]), ("", False))
        self.assertEqual(lsetup.apply_settings(root, c, "s3"), [])

    def test_unit_files(self):
        root = PurePosixPath("/home/u/magnetifier")
        text = lsetup.dropin_text(root, True, ["/srv/media"])
        self.assertIn("ExecStart=\nExecStart=/home/u/magnetifier/.venv/bin/python /home/u/magnetifier/magnetifier.py "
                      "run --dry-run\n", text)
        self.assertIn("ReadWritePaths=/home/u/magnetifier -/srv/media\n", text)
        for line in ("KillMode=mixed", "TimeoutStopSec=90", "ProtectSystem=strict", "NoNewPrivileges=yes"):
            self.assertIn(line + "\n", text)
        self.assertNotIn("--dry-run", lsetup.dropin_text(root, False, []))
        units = lsetup.backup_units(root, "u", "u")
        self.assertIn("magnetifier.py backup --keep 3", units["magnetifier-backup.service"])
        self.assertIn("OnCalendar=", units["magnetifier-backup.timer"])
        cmds = lsetup.command_files(root)
        self.assertIn('"/home/u/magnetifier/linux/menu.py" "$@"', cmds["magnetifier-menu"])

    def test_write_paths_and_install_args(self):
        root = temp_dir(self).resolve()
        cfg = config.new_config(root / "rules.toml")
        cfg.downloads["destination"] = "library"
        self.assertEqual(lsetup.write_paths(root, cfg), [])
        elsewhere = temp_dir(self)
        cfg.downloads["destination"] = str(elsewhere)
        self.assertEqual(lsetup.write_paths(root, cfg), [str(elsewhere.resolve())])
        s = lsetup.State(root=root)
        self.assertEqual(lsetup.install_args(lsetup.Choices(own=True, service=True), s), ["--transmission", "--service"])
        s.own_installed = True
        self.assertEqual(lsetup.install_args(lsetup.Choices(own=True, service=False), s), [])

    def test_apt_packages_from_own_transmission(self):
        self.assertIn("cmake", lsetup.apt_build_packages())
        self.assertIn("libssl-dev", lsetup.apt_build_packages())


class TestMenu(unittest.TestCase):
    def test_rows_text(self):
        line = json.dumps({"name": "debian-13.2.0-amd64-netinst.iso", "size": 700 * 1024 ** 2, "seen_at": 0,
                           "decision": "finished", "rule": "linux-iso"})
        out = menu.rows_text(line + "\nfind: 1 found")
        self.assertIn("700.0 MB  finished   linux-iso       debian-13.2.0-amd64-netinst.iso", out)
        self.assertTrue(out.endswith("find: 1 found"))

    def test_page_address_and_tunnel(self):
        root = temp_dir(self)
        cfg = config.new_config(root / "rules.toml")
        cfg.magnetifier["web"] = "0.0.0.0:5199"
        config.save_config(cfg)
        self.assertEqual(menu.web_address(root), "http://127.0.0.1:5199/")
        self.assertIn("ssh -N -L 5199:127.0.0.1:5199", menu.tunnel_text(root))
        self.assertIn("does not answer", menu.status_text(root))

    def test_entries_through_plain_prompts(self):
        root = temp_dir(self)
        config.save_config(config.new_config(root / "rules.toml"))
        ui, shown = plain(["", "", ""])
        self.assertTrue(menu.act(ui, "transmission", root))
        self.assertTrue(any(ot.VERSION in s for s in shown), "transmission status names the pinned version")
        self.assertTrue(menu.act(ui, "tunnel", root))
        self.assertFalse(menu.act(ui, "quit", root))


if __name__ == "__main__":
    unittest.main()
