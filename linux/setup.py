"""setup.py: magnetifier's installer for Linux, with questions in the terminal.

    bash linux/setup.sh            (finds python3 3.11 or newer, then runs this)

It installs in place, in this folder, as install.sh does, and calls
install.sh for the work install.sh does (the venv, rules.toml, magnetifier's
own Transmission, the systemd unit). On top of that it sets rules.toml
(the page, where finished downloads go) through config.save_config, after a
copy into backups/, and writes what install.sh does not: a systemd drop-in
(magnetifier.service.d/mode.conf: crawl only or not, and the limits of the
VPS pack), a nightly backup timer, and the commands magnetifier and
magnetifier-menu in /usr/local/bin. Run again, it offers the current
choices as the defaults: that is how to change them, or to update after
a git pull. Everything it does goes into setup-<time>.log.
"""
from __future__ import annotations

import importlib.util
import os
import re
import shutil
import subprocess
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
for p in (str(ROOT), str(HERE)):
    if p not in sys.path:
        sys.path.insert(0, p)

import config  # noqa: E402
import own_transmission as ot  # noqa: E402
from tui import UI, Cancelled  # noqa: E402

SYSTEMD = Path("/etc/systemd/system")
BIN = Path("/usr/local/bin")
UNIT = "magnetifier.service"
DROPIN = "magnetifier.service.d/mode.conf"
BACKUP_UNIT, BACKUP_TIMER = "magnetifier-backup.service", "magnetifier-backup.timer"
KEEP = 3
PORT = 5190
PAGES = {"local": "127.0.0.1", "lan": "0.0.0.0", "off": ""}
FREE_WARN = 5 * 1024 ** 3


def apt_build_packages() -> list[str]:
    """The Debian/Ubuntu packages own_transmission names for the build."""
    m = re.search(r"Debian/Ubuntu: sudo apt install ([^;]+)", ot.BUILD_PACKAGES)
    return m.group(1).split() if m else []


# --------------------------------------------------------------------------
# What is there now: the defaults of the questions
# --------------------------------------------------------------------------

@dataclass
class State:
    root: Path
    has_rules: bool = False
    web: str = "127.0.0.1:5190"
    destination: str = "library"
    own: bool = True
    dry: bool = False
    service: bool = False          # a magnetifier.service for this folder
    service_active: bool = False
    backup_timer: bool = False
    commands: bool = False
    own_installed: bool = False
    systemd: bool = False
    apt: bool = False
    sudo: bool = False


def _unit_is_ours(text: str, root: Path) -> bool:
    return any(line.strip() in (f"WorkingDirectory={root}", f"WorkingDirectory={root}/") for line in text.splitlines()) \
        or f"{root}/magnetifier.py" in text


def read_state(root: Path = ROOT, systemd_dir: Path = SYSTEMD, bin_dir: Path = BIN,
               which=shutil.which, run=subprocess.run) -> State:
    s = State(root)
    rules = root / "rules.toml"
    if rules.is_file():
        try:
            cfg = config.load_config(rules)
            s.has_rules = True
            s.web = cfg.magnetifier.get("web", s.web)
            s.destination = cfg.downloads.get("destination", "") or ""
            s.own = bool(cfg.transmission.get("own"))
        except Exception:      # noqa: BLE001  (a broken file: the questions start from the defaults)
            pass
    unit = systemd_dir / UNIT
    if unit.is_file():
        text = unit.read_text(encoding="utf-8", errors="replace")
        if _unit_is_ours(text, root):
            s.service = True
            m = re.search(r"--web\s+(\S+)", text)       # the VPS pack set the page here
            if m:
                s.web = m.group(1)
    dropins = sorted((systemd_dir / (UNIT + ".d")).glob("*.conf")) if (systemd_dir / (UNIT + ".d")).is_dir() else []
    for d in dropins:
        text = d.read_text(encoding="utf-8", errors="replace")
        if "--dry-run" in text:
            s.dry = True
        m = re.search(r"--web\s+(\S+)", text)
        if m:
            s.web = m.group(1)
    s.backup_timer = (systemd_dir / BACKUP_TIMER).is_file()
    s.commands = (bin_dir / "magnetifier").is_file()
    s.own_installed = ot.installed_version(root / "transmission" / ot.VERSION) == ot.VERSION
    s.systemd = Path("/run/systemd/system").is_dir() and bool(which("systemctl"))
    s.apt = bool(which("apt-get"))
    s.sudo = bool(which("sudo"))
    if s.service and s.systemd:
        try:
            s.service_active = run(["systemctl", "is-active", "--quiet", "magnetifier"]).returncode == 0
        except OSError:
            pass
    return s


# --------------------------------------------------------------------------
# The questions
# --------------------------------------------------------------------------

@dataclass
class Choices:
    dry: bool = False
    own: bool = True
    packages: list[str] = field(default_factory=list)     # to install with apt-get
    web: str = "127.0.0.1:5190"
    destination: str = "library"
    service: bool = True
    backup_timer: bool = True
    commands: bool = True

    @property
    def needs_sudo(self) -> bool:
        return bool(self.packages) or self.service or self.backup_timer or self.commands


def split_web(web: str) -> tuple[str, int]:
    if not web:
        return "off", PORT
    host, _, port = web.rpartition(":")
    host = host.strip("[]")
    kind = "local" if host in ("127.0.0.1", "localhost", "::1") else "lan"
    return kind, int(port) if port.isdigit() else PORT


def has_ensurepip() -> bool:
    """Whether this Python can make a venv (Debian puts ensurepip into pythonX.Y-venv)."""
    return importlib.util.find_spec("ensurepip") is not None


def checks(state: State, disk_free: int, port_free=ot.port_free, venv=has_ensurepip) -> tuple[str, list[str]]:
    """The first screen's text, and the packages Python itself is missing."""
    lines, packages = [], []
    v = sys.version_info
    lines.append(f"Python {v.major}.{v.minor} ({sys.executable}): fine")
    if not venv() and not (state.root / ".venv" / "bin" / "python").exists():
        packages.append(f"python{v.major}.{v.minor}-venv")
        lines.append(f"Python's venv is missing: python{v.major}.{v.minor}-venv will be installed")
    gb = disk_free / 1024 ** 3
    lines.append(f"Free space here: {gb:.1f} GB" + ("  (little for downloads)" if disk_free < FREE_WARN else ""))
    _, web_port = split_web(state.web)
    for name, port, udp in (("page", web_port, False), ("Transmission", 9092, False),
                            ("Transmission's peers", ot.PEER_PORT, False)):
        free = port_free(port, udp)
        note = "free" if free else ("in use (magnetifier's own, it runs)" if state.service_active else "IN USE")
        lines.append(f"Port {port} ({name}): {note}")
    text = ("This sets magnetifier up in\n  " + str(state.root) + "\nas install.sh does, with a few questions. "
            "Nothing changes until the summary at the end.\n\n" + "\n".join(lines))
    return text, packages


def ask(ui: UI, state: State, disk_free: int | None = None, which=shutil.which,
        build_problems=ot.build_problems, apt_has=None, venv=has_ensurepip) -> Choices:
    c = Choices(dry=state.dry, own=state.own, web=state.web or "", destination=state.destination,
                service=state.service or not state.has_rules, backup_timer=state.backup_timer or not state.has_rules,
                commands=state.commands or not state.has_rules)
    if disk_free is None:
        disk_free = shutil.disk_usage(state.root).free
    text, c.packages = checks(state, disk_free, venv=venv)
    if not ui.yesno(text + "\n\nGo on?"):
        raise Cancelled()
    if c.packages and not (state.apt and state.sudo):
        ui.msg("Python's venv is missing and this machine has no apt-get with sudo. Install "
               + ", ".join(c.packages) + " (or your system's python3-venv), then run this again.")
        raise Cancelled()

    mode = ui.menu("What should magnetifier do with what the rules take?",
                   [("download", "Download it"), ("dry", "Crawl only: find and log it, download nothing (--dry-run)")],
                   "dry" if c.dry else "download", cancel="Cancel")
    if mode is None:
        raise Cancelled()
    c.dry = mode == "dry"

    c.own = ui.yesno(f"magnetifier's own Transmission {ot.VERSION}: magnetifier starts and stops it, and a "
                     "Transmission of yours is left alone. It is built here from the official source "
                     "(a few minutes)." + ("\n\nIt is built already." if state.own_installed else "")
                     + "\n\nUse it? (No: a Transmission of yours, at [transmission] url in rules.toml.)", c.own)
    if c.own and not state.own_installed:
        missing = build_problems()
        if missing:
            pkgs = apt_build_packages()
            if state.apt and state.sudo and pkgs and ui.yesno(
                    "The build needs what this machine lacks: " + "; ".join(missing)
                    + ".\n\nInstall these with apt-get?\n  " + " ".join(pkgs)):
                c.packages += pkgs
            else:
                ui.msg("Then the build cannot run now. To install what it needs: " + ot.BUILD_PACKAGES
                       + "\n\nmagnetifier's own Transmission stays chosen; run this setup again afterwards.")

    tools = []
    if not any(which(t) for t in ("7z", "7zz", "7za")):
        tools.append(("p7zip-full", "p7zip-full: 7z, for zip, 7z and most archives", True))
    if not which("unrar"):
        available = apt_has("unrar") if apt_has else apt_candidate("unrar")
        if available:
            tools.append(("unrar", "unrar: for rar archives (non-free)", True))
    if tools and state.apt and state.sudo:
        c.packages += ui.checklist("magnetifier unpacks finished archives with these tools, which are missing. "
                                   "Install them with apt-get?", tools)

    kind, port = split_web(c.web)
    page = ui.menu("The page (what magnetifier found and downloads, in a browser): who may open it?",
                   [("local", f"This machine only (from elsewhere: an SSH tunnel)"),
                    ("lan", "Other machines too (the local network; mind a firewall on a server)"),
                    ("off", "Nobody: no page")], kind, cancel="Cancel")
    if page is None:
        raise Cancelled()
    if page == "off":
        c.web = ""
    else:
        got = ui.input("The page's port:", str(port))
        if got is None:
            raise Cancelled()
        c.web = f"{PAGES[page]}:{int(got) if got.isdigit() and 0 < int(got) < 65536 else port}"

    dest = ui.input("Where finished downloads go (relative to this folder, or a full path):",
                    c.destination or "library")
    if dest is None:
        raise Cancelled()
    c.destination = dest.strip() or "library"

    if state.systemd and state.sudo:
        c.service = ui.yesno("Run magnetifier as a systemd service, started with the machine and again when it "
                             "stops? (sudo)", c.service)
        extras = ui.checklist("Also:", [
            ("backup", f"A copy of the store every night into backups/ (the newest {KEEP} are kept)", c.backup_timer),
            ("commands", "The commands magnetifier and magnetifier-menu in /usr/local/bin", c.commands)])
        c.backup_timer, c.commands = "backup" in extras, "commands" in extras
    else:
        c.service = c.backup_timer = c.commands = False
    if not ui.yesno(summary(c, state) + "\n\nDo it?"):
        raise Cancelled()
    return c


def apt_candidate(package: str) -> bool:
    try:
        r = subprocess.run(["apt-cache", "policy", package], capture_output=True, text=True, timeout=60)
    except (OSError, subprocess.TimeoutExpired):
        return False
    m = re.search(r"Candidate:\s*(\S+)", r.stdout)
    return bool(m) and m.group(1) != "(none)"


def summary(c: Choices, state: State) -> str:
    lines = [f"Mode: {'crawl only (--dry-run)' if c.dry else 'download what the rules take'}",
             "Transmission: " + ("magnetifier's own " + ot.VERSION + (" (built already)" if state.own_installed
                                                                       else " (built now)")
                                 if c.own else "yours, at [transmission] url"),
             "Page: " + (f"http://{c.web}/" if c.web else "off"),
             f"Finished downloads: {c.destination}",
             "Service: " + ("yes" if c.service else "no")
             + (", with a nightly backup" if c.backup_timer else "")
             + (", commands in /usr/local/bin" if c.commands else "")]
    if c.packages:
        lines.append("apt-get install: " + " ".join(c.packages))
    lines.append(("rules.toml is changed through the page's own writer; a copy goes into backups/ first."
                  if state.has_rules else "rules.toml is made from rules.example.toml."))
    return "\n".join(lines)


# --------------------------------------------------------------------------
# The files it writes
# --------------------------------------------------------------------------

def venv_python(root: Path) -> Path:
    return root / ".venv" / "bin" / "python"


def write_paths(root: Path, cfg) -> list[str]:
    """The folders the service may write to besides its own: the destination and Transmission's
    staging folder, when they are elsewhere."""
    out, root = [], root.resolve()
    for value in (cfg.downloads.get("destination", ""), cfg.transmission.get("staging_dir", "")):
        if value:
            p = Path(cfg.resolve(value)).resolve()
            if root not in p.parents and p != root:
                out.append(str(p))
    return out


def dropin_text(root: Path, dry: bool, extra_paths: list[str]) -> str:
    rw = " ".join([str(root)] + [f"-{p}" for p in extra_paths])
    return (f"# Written by linux/setup.py; run it again to change this, or delete this file.\n"
            f"[Service]\nExecStart=\nExecStart={venv_python(root)} {root}/magnetifier.py run"
            f"{' --dry-run' if dry else ''}\n"
            "KillMode=mixed\nTimeoutStopSec=90\nLimitNOFILE=65536\n"
            "NoNewPrivileges=yes\nPrivateTmp=yes\nProtectSystem=strict\n"
            f"ReadWritePaths={rw}\n")


def backup_units(root: Path, user: str, group: str, keep: int = KEEP) -> dict[str, str]:
    return {
        BACKUP_UNIT: (f"[Unit]\nDescription=magnetifier: a checked copy of the store into {root}/backups "
                      f"(the newest {keep} are kept)\n\n[Service]\nType=oneshot\nUser={user}\nGroup={group}\n"
                      f"WorkingDirectory={root}\nExecStart={venv_python(root)} {root}/magnetifier.py backup "
                      f"--keep {keep}\nNice=10\nNoNewPrivileges=yes\nPrivateTmp=yes\nProtectSystem=strict\n"
                      f"ReadWritePaths={root}\n"),
        BACKUP_TIMER: ("[Unit]\nDescription=magnetifier: back up the store every night\n\n[Timer]\n"
                       "OnCalendar=*-*-* 04:00:00\nRandomizedDelaySec=15min\nPersistent=true\n\n"
                       "[Install]\nWantedBy=timers.target\n"),
    }


def command_files(root: Path) -> dict[str, str]:
    return {
        "magnetifier": f'#!/bin/sh\nexec "{venv_python(root)}" "{root}/magnetifier.py" "$@"\n',
        "magnetifier-menu": f'#!/bin/sh\nexec "{venv_python(root)}" "{root}/linux/menu.py" "$@"\n',
    }


def apply_settings(root: Path, c: Choices, stamp: str) -> list[str]:
    """rules.toml: from the example when there is none (a copy of the old one into backups/ otherwise),
    then the page, the destination and own. Returns what changed."""
    rules = root / "rules.toml"
    if rules.exists():
        (root / "backups").mkdir(exist_ok=True)
        shutil.copy2(rules, root / "backups" / f"rules.toml.before-setup-{stamp}")
    else:
        shutil.copyfile(root / "rules.example.toml", rules)
    cfg = config.load_config(rules)
    changed = []
    for section, key, value in ((cfg.magnetifier, "web", c.web), (cfg.downloads, "destination", c.destination),
                                (cfg.transmission, "own", c.own)):
        if section.get(key) != value:
            section[key] = value
            changed.append(f"{key} = {value!r}")
    if c.own and cfg.transmission["url"] == config.TRANSMISSION["url"]:
        cfg.transmission["url"] = ot.EXAMPLE_URL
        changed.append(f"url = {ot.EXAMPLE_URL!r}")
    if changed:
        config.save_config(cfg)
    return changed


def install_args(c: Choices, state: State) -> list[str]:
    args = []
    if c.own and not state.own_installed:
        args.append("--transmission")
    if c.service:
        args.append("--service")
    return args


# --------------------------------------------------------------------------
# Doing it
# --------------------------------------------------------------------------

class Work:
    """Runs the steps, everything into the log; sudo steps only after sudo -v worked."""

    def __init__(self, ui: UI, root: Path, log_path: Path):
        self.ui, self.root, self.log_path = ui, root, log_path
        self.log = open(log_path, "a", encoding="utf-8")
        self.sudo_ok = False
        self.skipped: list[str] = []
        self.failed: list[str] = []

    def note(self, text: str) -> None:
        self.log.write(f"{time.strftime('%H:%M:%S')} {text}\n")
        self.log.flush()

    def run(self, cmd: list[str], what: str, sudo: bool = False, gauge: bool = False, stdin: str | None = None,
            env: dict | None = None) -> bool:
        if sudo:
            if not self.sudo_ok:
                self.skipped.append(what)
                self.note(f"skipped (no sudo): {what}")
                return False
            cmd = ["sudo", *cmd]
        self.note("$ " + " ".join(cmd))
        self.ui.info(what + " ...")
        p = subprocess.Popen(cmd, cwd=self.root, stdin=subprocess.PIPE if stdin is not None else subprocess.DEVNULL,
                             stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, errors="replace",
                             env={**os.environ, **(env or {})})
        if stdin is not None:
            p.stdin.write(stdin)
            p.stdin.close()
        if gauge:
            with self.ui.gauge(what) as g:
                for line in p.stdout:
                    self.log.write(line)
                    m = re.search(r"(\d{1,3})%", line)
                    if m:
                        g.update(int(m.group(1)), line.strip())
        else:
            for line in p.stdout:
                self.log.write(line)
        code = p.wait()
        self.log.flush()
        if code != 0:
            self.failed.append(f"{what} (exit code {code})")
        return code == 0

    def write_root(self, path: Path, text: str, what: str, mode: str = "644") -> bool:
        return (self.run(["mkdir", "-p", str(path.parent)], what, sudo=True)
                and self.run(["tee", str(path)], what, sudo=True, stdin=text)
                and self.run(["chmod", mode, str(path)], what, sudo=True))


def do(ui: UI, c: Choices, state: State) -> Work:
    stamp = time.strftime("%Y%m%d-%H%M%S")
    w = Work(ui, state.root, state.root / f"setup-{stamp}.log")
    w.note(f"magnetifier setup in {state.root}\n{summary(c, state)}")
    if c.needs_sudo:
        if ui.dialogs:
            subprocess.run(["clear"])
        print("Some steps need sudo; it may ask for your password now (once).", flush=True)
        w.sudo_ok = subprocess.run(["sudo", "-v"]).returncode == 0
        w.note(f"sudo -v: {'ok' if w.sudo_ok else 'refused'}")
    if c.packages:
        w.run(["apt-get", "update"], "apt-get update", sudo=True)
        w.run(["env", "DEBIAN_FRONTEND=noninteractive", "apt-get", "install", "-y", *c.packages],
              "apt-get install " + " ".join(c.packages), sudo=True)
    changed = apply_settings(state.root, c, stamp)
    w.note("rules.toml: " + (", ".join(changed) if changed else "as it was"))
    if c.service:
        cfg = config.load_config(state.root / "rules.toml")
        w.write_root(SYSTEMD / DROPIN, dropin_text(state.root, c.dry, write_paths(state.root, cfg)),
                     "the service's drop-in (" + DROPIN + ")")
    # install.sh twice when there is a service: the build may outlast sudo's few minutes, so sudo
    # is renewed after it, before the unit is written.
    args = install_args(c, state)
    build = [a for a in args if a != "--service"]
    w.run(["bash", str(state.root / "install.sh"), *build],
          "install.sh " + " ".join(build) if build else "install.sh (the venv and rules.toml)",
          gauge=bool(build), env={"PYTHON": sys.executable})
    if c.service and w.sudo_ok:
        if subprocess.run(["sudo", "-n", "true"], stderr=subprocess.DEVNULL).returncode != 0:
            if ui.dialogs:
                subprocess.run(["clear"])
            print("sudo again, for the service:", flush=True)
            w.sudo_ok = subprocess.run(["sudo", "-v"]).returncode == 0
    if c.service:
        if w.sudo_ok:
            w.run(["bash", str(state.root / "install.sh"), "--service"], "install.sh --service (the unit)",
                  env={"PYTHON": sys.executable})
        else:
            w.skipped.append("the service")
        w.run(["systemctl", "daemon-reload"], "systemctl daemon-reload", sudo=True)
        if state.service_active:
            w.run(["systemctl", "restart", "magnetifier"], "restarting the service", sudo=True)
    if c.backup_timer:
        user, group = _user_group()
        for name, text in backup_units(state.root, user, group).items():
            w.write_root(SYSTEMD / name, text, "the backup timer (" + name + ")")
        w.run(["systemctl", "daemon-reload"], "systemctl daemon-reload", sudo=True)
        w.run(["systemctl", "enable", "--now", BACKUP_TIMER], "enabling the backup timer", sudo=True)
    if c.commands:
        for name, text in command_files(state.root).items():
            w.write_root(BIN / name, text, f"the command {name}", mode="755")
    w.log.close()
    return w


def _user_group() -> tuple[str, str]:
    import grp
    import pwd
    return pwd.getpwuid(os.getuid()).pw_name, grp.getgrgid(os.getgid()).gr_name


def result_text(c: Choices, w: Work) -> str:
    out = []
    if w.failed:
        out.append("These steps failed (see the log): " + "; ".join(w.failed))
    if w.skipped:
        out.append("Skipped without sudo: " + "; ".join(sorted(set(w.skipped))))
    out.append("Done." if not w.failed else "")
    if c.web:
        kind, port = split_web(c.web)
        out.append(f"The page: http://127.0.0.1:{port}/ on this machine"
                   + ("" if kind == "lan" else f"; from elsewhere: ssh -L {port}:127.0.0.1:{port} this-machine"))
    cmd = "magnetifier" if c.commands else f"{venv_python(w.root)} {w.root}/magnetifier.py"
    if c.service:
        out.append("The service: sudo systemctl status magnetifier; its log: sudo journalctl -u magnetifier -f")
    else:
        out.append(f"Start it: {cmd} run" + (" --dry-run" if c.dry else ""))
    out.append("The menu: " + ("magnetifier-menu" if c.commands else f"python3 {w.root}/linux/menu.py"))
    out.append(f"This setup's log: {w.log_path}")
    return "\n\n".join(x for x in out if x)


def main() -> int:
    ui = UI("magnetifier setup")
    try:
        state = read_state()
        c = ask(ui, state)
    except Cancelled:
        if ui.dialogs:
            subprocess.run(["clear"])
        print("Cancelled: nothing was changed.")
        return 1
    w = do(ui, c, state)
    text = result_text(c, w)
    try:
        ui.msg(text)
    except Cancelled:
        pass
    if ui.dialogs:
        subprocess.run(["clear"])
        print(text)
    return 1 if w.failed else 0


if __name__ == "__main__":
    sys.exit(main())
