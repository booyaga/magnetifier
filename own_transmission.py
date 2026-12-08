"""magnetifier's own Transmission: one release, pinned, which `run` starts and stops.

magnetifier talks to Transmission over its RPC (transmission.py). With
`[transmission] own = true`, that Transmission is magnetifier's own copy of
one release (VERSION below), so the downloader magnetifier talks to is the
one it was tested with, and a Transmission of the user's is left alone:

    transmission/4.1.4/       the program, next to magnetifier.py; SOURCE.txt says where it came from
    transmission/config/      its settings and state, next to rules.toml
    transmission/downloads/   where it downloads, unless staging_dir says otherwise
    transmission/daemon.log   what it printed

`python magnetifier.py transmission install` puts the program in place: on
Windows from the official MSI, unpacked and not installed; on Linux from
the official source, built as the daemon alone. Both files are checked
against the sizes and hashes below before they are used. It is the one
command in magnetifier that fetches anything, and only when the user runs
it (AGENTS.md, "No outside services").

`run` writes the settings magnetifier depends on and the DHT's bootstrap
nodes, starts the daemon as its child and asks it to quit on the way out
(OwnTransmission.start and stop).
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import signal
import socket
import subprocess
import sys
import tarfile
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable

import config
from transmission import Transmission, TransmissionError

VERSION = "4.1.4"
APP_DIR = Path(__file__).resolve().parent


@dataclass(frozen=True)
class ReleaseFile:
    url: str
    size: int
    sha256: str

    @property
    def name(self) -> str:
        return self.url.rsplit("/", 1)[-1]


_RELEASE = f"https://github.com/transmission/transmission/releases/download/{VERSION}/"
WINDOWS_MSI = ReleaseFile(_RELEASE + "transmission-4.1.4-x64.msi", 23_457_792,
                          "cf51e5772f39a3ead3c8f763b689399b9b4b8b016a4c0ca68ab5d6c634be2e1c")
SOURCE_TAR = ReleaseFile(_RELEASE + "transmission-4.1.4.tar.xz", 11_901_656,
                         "86e7aa020cdf64826447034bc85f4d3b7c848d8c0891d9dc9b9fddfb2c805d22")
SOURCE_PAGE = f"https://github.com/transmission/transmission/releases/tag/{VERSION}"
LICENSE = ("Transmission can be redistributed and/or modified under the terms of the GNU GPLv2, the GNU GPLv3, "
           "or any future license endorsed by Mnemosyne LLC; linking to and/or using OpenSSL is allowed "
           "(COPYING in its source).")

# What is kept from the MSI: the daemon, the remote client, the four libraries the
# daemon needs, and the web interface (public_html). The GUI and its Qt libraries go.
WINDOWS_KEEP = ("transmission-daemon.exe", "transmission-remote.exe", "libcrypto-3-x64.dll", "libssl-3-x64.dll",
                "libcurl.dll", "z.dll")
# The daemon alone: no GUI, utilities, command-line client, tests or translations.
CMAKE_OPTIONS = ["-DCMAKE_BUILD_TYPE=Release", "-DENABLE_DAEMON=ON", "-DENABLE_GTK=OFF", "-DENABLE_QT=OFF",
                 "-DENABLE_MAC=OFF", "-DENABLE_UTILS=OFF", "-DENABLE_CLI=OFF", "-DENABLE_TESTS=OFF",
                 "-DENABLE_NLS=OFF", "-DREBUILD_WEB=OFF", "-DINSTALL_WEB=ON", "-DWITH_SYSTEMD=OFF",
                 "-DWITH_CRYPTO=openssl"]
BUILD_PACKAGES = ("Debian/Ubuntu: sudo apt install build-essential cmake pkg-config libcurl4-openssl-dev libssl-dev; "
                  "Fedora: sudo dnf install gcc-c++ make cmake pkgconf-pkg-config libcurl-devel openssl-devel")
CMAKE_MINIMUM = (3, 16, 3)

PEER_PORT = 51424
LOOPBACK = ("127.0.0.1", "localhost", "::1")
EXAMPLE_URL = "http://127.0.0.1:9092/transmission/rpc"
START_TIMEOUT = 60.0      # seconds for its RPC to answer after the start
STOP_TIMEOUT = 30.0       # seconds to quit after session-close; then it is killed
LOG_LIMIT = 10 * 1024 * 1024

# Written into a new settings file only: preferences the user may change afterwards
# (in transmission/config/settings.json, while it is not running).
FIRST_TIME = {
    "dht-enabled": True, "pex-enabled": True, "utp-enabled": True, "lpd-enabled": False,
    "port-forwarding-enabled": False, "encryption": 1, "start-added-torrents": True,
    "trash-original-torrent-files": False, "ratio-limit-enabled": False, "idle-seeding-limit-enabled": False,
}


class OwnTransmissionError(Exception):
    pass


def _say(text: str) -> None:
    print(f"[transmission] {text}", file=sys.stderr, flush=True)


def _no_window() -> dict:
    return {"creationflags": getattr(subprocess, "CREATE_NO_WINDOW", 0)} if os.name == "nt" else {}


def _rmtree(p: Path) -> None:
    if p.exists():
        shutil.rmtree(p, ignore_errors=True)


def _same_path(a: str | Path, b: str | Path) -> bool:
    norm = lambda p: os.path.normcase(os.path.normpath(os.path.abspath(str(p))))  # noqa: E731
    return bool(str(a)) and norm(a) == norm(b)


# --------------------------------------------------------------------------
# Where the program is, and what it says it is
# --------------------------------------------------------------------------

def default_home() -> Path:
    return APP_DIR / "transmission" / VERSION


def program_path(home: Path) -> Path:
    return home / "transmission-daemon.exe" if os.name == "nt" else home / "bin" / "transmission-daemon"


def web_home(home: Path) -> Path:
    return home / "public_html" if os.name == "nt" else home / "share" / "transmission" / "public_html"


def program_command(home: Path) -> list[str]:
    """The daemon as a command; the tests put a stand-in here."""
    return [str(program_path(home))]


def installed_version(home: Path | None = None, command: list[str] | None = None) -> str | None:
    """What the program says it is (`--version`), or None when there is none that runs."""
    cmd = command or program_command(home or default_home())
    if command is None and not Path(cmd[0]).is_file():
        return None
    try:
        r = subprocess.run(cmd + ["--version"], capture_output=True, text=True, errors="replace", timeout=20,
                           stdin=subprocess.DEVNULL, **_no_window())
    except (OSError, subprocess.TimeoutExpired):
        return None
    m = re.search(r"transmission-daemon\s+(\S+)", (r.stdout or "") + "\n" + (r.stderr or ""))
    return m.group(1) if m else None


def parse_url(url: str) -> tuple[str, int, str]:
    """(bind address, port, rpc-url) for magnetifier's own Transmission from
    [transmission] url. ValueError when the url is not one it can serve: http
    on this machine, with a port, ending in /rpc."""
    parts = urllib.parse.urlsplit(str(url or ""))
    host = (parts.hostname or "").lower()
    try:
        port = parts.port
    except ValueError:
        port = None
    if parts.scheme != "http" or host not in LOOPBACK:
        raise ValueError(f"[transmission] url must be on this machine with own = true, like {EXAMPLE_URL}")
    if not port:
        raise ValueError(f"[transmission] url needs a port with own = true, like {EXAMPLE_URL}")
    if not parts.path.endswith("/rpc"):
        raise ValueError(f"[transmission] url must end in /rpc with own = true, like {EXAMPLE_URL}")
    return ("::1" if host == "::1" else "127.0.0.1"), port, parts.path[:-len("rpc")]


def split_host_port(entry: str) -> tuple[str, int] | None:
    """("host", port) from a "host:port" entry of [crawler] bootstrap ("[::1]:6881" for an
    IPv6 address), split at the last colon as the crawler does; None when it is not one."""
    host, sep, port = str(entry).strip().rpartition(":")
    if host.startswith("[") and host.endswith("]"):
        host = host[1:-1]
    if not sep or not host or not port.isdigit() or not 0 < int(port) < 65536 or any(c.isspace() for c in host):
        return None
    return host, int(port)


def port_free(port: int, udp: bool = False, host: str = "") -> bool:
    """Whether this machine has the port free, by binding it for a moment."""
    family = socket.AF_INET6 if ":" in host else socket.AF_INET
    s = socket.socket(family, socket.SOCK_DGRAM if udp else socket.SOCK_STREAM)
    try:
        if os.name != "nt" and not udp:
            # A connection of the last run in TIME_WAIT is no conflict; a listener still is.
            # (On Windows this option would let the bind succeed over a listener.)
            s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        s.bind((host or ("::" if family == socket.AF_INET6 else "0.0.0.0"), int(port)))
        return True
    except OSError:
        return False
    finally:
        s.close()


# --------------------------------------------------------------------------
# The running daemon
# --------------------------------------------------------------------------

class OwnTransmission:
    """magnetifier's own transmission-daemon for one rules.toml: its settings,
    start, watch and stop. `base` holds the settings and state (config/), the
    downloads (unless download_dir says otherwise), daemon.log and daemon.pid;
    `home` holds the program."""

    def __init__(self, base: Path | str, url: str, peer_port: int = PEER_PORT, download_dir: str = "",
                 user: str = "", password: str = "", home: Path | None = None, command: list[str] | None = None,
                 bootstrap: list[str] | tuple[str, ...] = ()):
        self.base = Path(base)
        self.url = url
        self.bind, self.port, self.rpc_url = parse_url(url)
        self.peer_port = int(peer_port)
        self.download_dir = str(download_dir or (self.base / "downloads"))
        self.user = user or ""
        self.password = password or ""
        self.home = Path(home) if home else default_home()
        self.command = list(command) if command else program_command(self.home)
        self.bootstrap = list(bootstrap or ())    # "host:port" entries, as in [crawler] bootstrap
        self.proc: subprocess.Popen | None = None
        self._job = None      # Windows: the job object that ends the daemon with magnetifier's process

    @classmethod
    def from_config(cls, cfg) -> "OwnTransmission":
        t = cfg.transmission
        base = Path(cfg.resolve("transmission"))
        staging = cfg.resolve(t["staging_dir"]) if t.get("staging_dir") else str(base / "downloads")
        # the crawler's bootstrap nodes; the crawler, too, falls back to the defaults when the list is empty
        bootstrap = cfg.crawler.get("bootstrap") or config.CRAWLER["bootstrap"]
        return cls(base, t["url"], int(t.get("peer_port") or PEER_PORT), staging, t.get("user", ""),
                   t.get("password", ""), bootstrap=bootstrap)

    @property
    def config_dir(self) -> Path:
        return self.base / "config"

    @property
    def settings_path(self) -> Path:
        return self.config_dir / "settings.json"

    @property
    def bootstrap_path(self) -> Path:
        return self.config_dir / "dht.bootstrap"

    @property
    def log_path(self) -> Path:
        return self.base / "daemon.log"

    @property
    def pid_path(self) -> Path:
        return self.base / "daemon.pid"

    def installed(self) -> bool:
        return Path(self.command[0]).is_file()

    def client(self, timeout: float = 5.0) -> Transmission:
        return Transmission(self.url, self.user, self.password, timeout=timeout)

    def answers(self) -> dict | None:
        """session-get from whatever Transmission answers on the url, or None."""
        try:
            return self.client(3.0).session()
        except TransmissionError:
            return None

    def is_ours(self, session: dict) -> bool:
        return _same_path(session.get("config-dir") or "", self.config_dir)

    def alive(self) -> bool:
        return self.proc is not None and self.proc.poll() is None

    @property
    def returncode(self) -> int | None:
        return self.proc.returncode if self.proc is not None else None

    # -- settings ------------------------------------------------------------------

    def required_settings(self) -> dict:
        """Written over whatever settings.json says at every start: magnetifier depends on these."""
        s = {
            "rpc-enabled": True, "rpc-bind-address": self.bind, "rpc-port": self.port, "rpc-url": self.rpc_url,
            "rpc-whitelist-enabled": True, "rpc-whitelist": "127.0.0.1,::1", "rpc-host-whitelist-enabled": True,
            "rpc-authentication-required": bool(self.user),
            "download-dir": self.download_dir, "incomplete-dir-enabled": False, "watch-dir-enabled": False,
            "rename-partial-files": True,
            # A fixed port: with peer-port-random-on-start the 4.1 GUI ended up with its DHT/uTP
            # socket on another port than the peer port and found no peers through the DHT.
            "peer-port": self.peer_port, "peer-port-random-on-start": False,
            # Left unset, 4.1 binds web requests (trackers, web seeds) to the computer's global IPv6
            # address, and they stall where IPv6 is advertised but does not reach the internet.
            "bind-address-ipv6": "::",
            # magnetifier is the queue (max_active); Transmission's own would hold downloads back.
            "download-queue-enabled": False, "seed-queue-enabled": False,
        }
        if self.user:
            s["rpc-username"] = self.user
            s["rpc-password"] = self.password     # Transmission stores a salted hash of it when it quits
        return s

    def write_settings(self) -> Path:
        """Merges the required settings into settings.json, leaving the user's other keys
        as they are. Only while the daemon is stopped: it rewrites the file when it quits."""
        self.config_dir.mkdir(parents=True, exist_ok=True)
        Path(self.download_dir).mkdir(parents=True, exist_ok=True)
        path = self.settings_path
        if path.exists():
            try:
                data = json.loads(path.read_text(encoding="utf-8-sig"))
            except (OSError, ValueError) as e:
                raise OwnTransmissionError(f"{path} cannot be read ({e}): mend it, or delete it to start "
                                           "from magnetifier's settings") from None
            if not isinstance(data, dict):
                raise OwnTransmissionError(f"{path} is not a JSON object: mend it, or delete it")
        else:
            data = dict(FIRST_TIME)
        data.update(self.required_settings())
        tmp = path.with_name(path.name + ".tmp")
        tmp.write_text(json.dumps(data, indent=4, ensure_ascii=False) + "\n", encoding="utf-8")
        os.replace(tmp, path)
        return path

    def write_dht_bootstrap(self) -> Path | None:
        """Writes the bootstrap nodes into dht.bootstrap ("host port" a line), which Transmission
        reads at every start. Alone it knows one bootstrap host (two addresses): from an empty
        state on the test line its first DHT peer came after 141 s, or not within 300 s; with
        the crawler's list after 30 to 90 s. Returns None, and leaves the file alone, without a
        usable entry."""
        lines = [f"{hp[0]} {hp[1]}" for hp in map(split_host_port, self.bootstrap) if hp]
        if not lines:
            return None
        text = "\n".join(lines) + "\n"
        path = self.bootstrap_path
        try:
            if path.read_text(encoding="utf-8") == text:
                return path
        except OSError:
            pass
        self.config_dir.mkdir(parents=True, exist_ok=True)
        tmp = path.with_name(path.name + ".tmp")
        tmp.write_text(text, encoding="utf-8", newline="\n")
        os.replace(tmp, path)
        return path

    # -- start and stop ------------------------------------------------------------

    def start(self) -> dict:
        """Starts the daemon and waits for its RPC. Returns what the start event logs."""
        if not self.installed():
            raise OwnTransmissionError(
                f"magnetifier's own Transmission is not installed ({self.command[0]} is missing): run "
                "`python magnetifier.py transmission install`, or start with --dry-run")
        replaced = False
        s = self.answers()
        if s is not None:
            if not self.is_ours(s):
                raise OwnTransmissionError(
                    f"another Transmission answers on {self.url} (its settings are in {s.get('config-dir') or '?'}):"
                    " stop it, or give [transmission] url another port")
            self._close_leftover()
            replaced = True
        for what, port, udp, host in (("the RPC port", self.port, False, self.bind),
                                      ("the peer port (TCP)", self.peer_port, False, ""),
                                      ("the peer port (UDP)", self.peer_port, True, "")):
            if not port_free(port, udp=udp, host=host):
                raise OwnTransmissionError(
                    f"{what} {port} is in use by another program; free it, or set [transmission] "
                    f"{'url' if 'RPC' in what else 'peer_port'} to another port")
        self.write_settings()
        self.write_dht_bootstrap()
        self._rotate_log()
        env = dict(os.environ)
        web = web_home(self.home)
        if web.is_dir():
            env["TRANSMISSION_WEB_HOME"] = str(web)
        cmd = self.command + ["--foreground", "--config-dir", str(self.config_dir), "--log-level", "info"]
        if os.name == "nt":   # no console of its own, and out of the way of Ctrl+C in magnetifier's window
            kw: dict = {"creationflags": getattr(subprocess, "CREATE_NO_WINDOW", 0)
                        | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)}
        else:                 # its own session: Ctrl+C in the terminal reaches magnetifier only
            kw = {"start_new_session": True}
        with open(self.log_path, "ab") as out:
            out.write(f"--- {_now()} magnetifier starts {' '.join(cmd)}\n".encode("utf-8"))
            out.flush()
            self.proc = subprocess.Popen(cmd, stdin=subprocess.DEVNULL, stdout=out, stderr=subprocess.STDOUT,
                                         cwd=str(self.base), env=env, **kw)
        self._job = _ends_with_us(self.proc)
        try:
            self.pid_path.write_text(str(self.proc.pid), encoding="ascii")
        except OSError:
            pass
        deadline = time.monotonic() + START_TIMEOUT
        while True:
            if self.proc.poll() is not None:
                self._clear_pid()
                self._job = _close_handle(self._job)
                raise OwnTransmissionError(f"Transmission quit at the start with exit code {self.proc.returncode}."
                                           f" The end of {self.log_path}:\n{self.log_tail()}")
            s = self.answers()
            if s is not None:
                break
            if time.monotonic() > deadline:
                self.stop(timeout=10)
                raise OwnTransmissionError(f"Transmission did not answer on {self.url} within {START_TIMEOUT:.0f} s."
                                           f" The end of {self.log_path}:\n{self.log_tail()}")
            time.sleep(0.25)
        return {"version": s.get("version"), "pid": self.proc.pid, "url": self.url, "peer_port": self.peer_port,
                "config_dir": str(self.config_dir), "download_dir": s.get("download-dir"), "replaced": replaced}

    def stop(self, timeout: float = STOP_TIMEOUT) -> str:
        """Asks the daemon to quit (session-close) and waits; kills it when it has not
        quit in time. Returns "closed", "killed", "exited" (it had quit already) or "not started"."""
        p = self.proc
        if p is None:
            return "not started"
        if p.poll() is not None:
            self._clear_pid()
            self._job = _close_handle(self._job)
            return "exited"
        try:
            self.client(5.0).call("session-close")
        except TransmissionError:
            pass        # on its way out already (systemd's signal, say), or hung: the wait decides
        try:
            p.wait(timeout)
            how = "closed"
        except subprocess.TimeoutExpired:
            p.kill()
            try:
                p.wait(10)
            except subprocess.TimeoutExpired:
                pass
            how = "killed"
        self._clear_pid()
        self._job = _close_handle(self._job)
        return how

    def _close_leftover(self) -> None:
        """A daemon of ours that a killed run left behind: asked to quit, and killed by
        its pid file if it will not."""
        try:
            self.client(5.0).call("session-close")
        except TransmissionError:
            pass
        if self._wait_gone(STOP_TIMEOUT):
            return
        pid = self._read_pid()
        s = self.answers()
        if pid and s is not None and self.is_ours(s):
            _kill_pid(pid)
            if self._wait_gone(10):
                return
        raise OwnTransmissionError(f"a Transmission of ours left over from an earlier run answers on {self.url} and "
                                   f"does not quit; end it by hand (process {pid or 'unknown'})")

    def _wait_gone(self, timeout: float) -> bool:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if self.answers() is None and port_free(self.peer_port):
                self._clear_pid()
                return True
            time.sleep(0.25)
        return False

    # -- files ---------------------------------------------------------------------

    def log_tail(self, lines: int = 15) -> str:
        try:
            with open(self.log_path, "rb") as f:
                f.seek(0, os.SEEK_END)
                f.seek(max(0, f.tell() - 8192))
                text = f.read().decode("utf-8", "replace")
        except OSError:
            return "(no log)"
        return "\n".join(text.splitlines()[-lines:])

    def _rotate_log(self) -> None:
        self.base.mkdir(parents=True, exist_ok=True)
        try:
            if self.log_path.stat().st_size > LOG_LIMIT:
                os.replace(self.log_path, self.log_path.with_name(self.log_path.name + ".1"))
        except OSError:
            pass

    def _read_pid(self) -> int | None:
        try:
            return int(self.pid_path.read_text(encoding="ascii").strip())
        except (OSError, ValueError):
            return None

    def _clear_pid(self) -> None:
        try:
            self.pid_path.unlink()
        except OSError:
            pass

    def status(self) -> dict:
        """What `transmission status` and `check` show."""
        s = self.answers()
        return {"pinned": VERSION, "program": self.command[0], "installed": installed_version(command=self.command)
                if self.installed() else None, "url": self.url, "peer_port": self.peer_port,
                "config_dir": str(self.config_dir), "download_dir": self.download_dir,
                "running": s is not None and self.is_ours(s), "answers": s is not None,
                "version": s.get("version") if s else None, "log": str(self.log_path)}


def _kill_pid(pid: int) -> None:
    try:
        os.kill(pid, signal.SIGTERM if os.name == "nt" else signal.SIGKILL)   # Windows: TerminateProcess
    except OSError:
        pass


def _ends_with_us(proc: subprocess.Popen):
    """Windows: puts the daemon in a job object that ends it when magnetifier's
    process ends, however that ends. A closed console window ends run without its
    cleanup, and the daemon has no window of its own to show it still runs. Returns
    the job's handle, open for as long as the daemon runs; None elsewhere, or when
    Windows refuses (then a daemon left over is replaced by the next run, as on Linux)."""
    if os.name != "nt":
        return None
    try:
        import ctypes
        from ctypes import wintypes

        class Basic(ctypes.Structure):          # JOBOBJECT_BASIC_LIMIT_INFORMATION
            _fields_ = [("PerProcessUserTimeLimit", ctypes.c_int64), ("PerJobUserTimeLimit", ctypes.c_int64),
                        ("LimitFlags", wintypes.DWORD), ("MinimumWorkingSetSize", ctypes.c_size_t),
                        ("MaximumWorkingSetSize", ctypes.c_size_t), ("ActiveProcessLimit", wintypes.DWORD),
                        ("Affinity", ctypes.c_size_t), ("PriorityClass", wintypes.DWORD),
                        ("SchedulingClass", wintypes.DWORD)]

        class Extended(ctypes.Structure):       # JOBOBJECT_EXTENDED_LIMIT_INFORMATION
            _fields_ = [("BasicLimitInformation", Basic), ("IoInfo", ctypes.c_ulonglong * 6),
                        ("ProcessMemoryLimit", ctypes.c_size_t), ("JobMemoryLimit", ctypes.c_size_t),
                        ("PeakProcessMemoryUsed", ctypes.c_size_t), ("PeakJobMemoryUsed", ctypes.c_size_t)]

        k32 = ctypes.WinDLL("kernel32", use_last_error=True)
        k32.CreateJobObjectW.restype = wintypes.HANDLE
        k32.CreateJobObjectW.argtypes = (wintypes.LPVOID, wintypes.LPCWSTR)
        k32.SetInformationJobObject.argtypes = (wintypes.HANDLE, ctypes.c_int, wintypes.LPVOID, wintypes.DWORD)
        k32.AssignProcessToJobObject.argtypes = (wintypes.HANDLE, wintypes.HANDLE)
        job = k32.CreateJobObjectW(None, None)
        if not job:
            return None
        info = Extended()
        info.BasicLimitInformation.LimitFlags = 0x2000      # JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
        if (k32.SetInformationJobObject(job, 9, ctypes.byref(info), ctypes.sizeof(info))   # ExtendedLimitInformation
                and k32.AssignProcessToJobObject(job, int(proc._handle))):
            return job
        _close_handle(job)
    except (OSError, AttributeError, ValueError, TypeError):
        pass
    return None


def _close_handle(handle) -> None:
    """Closes a job handle of _ends_with_us; returns None, for `x = _close_handle(x)`."""
    if handle:
        try:
            import ctypes
            from ctypes import wintypes
            k32 = ctypes.WinDLL("kernel32", use_last_error=True)
            k32.CloseHandle.argtypes = (wintypes.HANDLE,)
            k32.CloseHandle(handle)
        except (OSError, AttributeError):
            pass
    return None


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


# --------------------------------------------------------------------------
# transmission install
# --------------------------------------------------------------------------

def download(f: ReleaseFile, dest: Path, say: Callable[[str], None] = _say, timeout: float = 60.0) -> Path:
    """Fetches one release file and keeps it only when its size and sha256 are the
    ones written above."""
    dest.parent.mkdir(parents=True, exist_ok=True)
    part = dest.with_name(dest.name + ".part")
    h = hashlib.sha256()
    n = 0
    step = 0.25
    say(f"downloading {f.url} ({f.size / 1048576:.1f} MiB)")
    try:
        req = urllib.request.Request(f.url, headers={"User-Agent": "magnetifier"})
        with urllib.request.urlopen(req, timeout=timeout) as r, open(part, "wb") as out:
            while True:
                chunk = r.read(1 << 16)
                if not chunk:
                    break
                n += len(chunk)
                if n > f.size:
                    raise OwnTransmissionError(f"{f.name}: more than the {f.size} bytes expected; not used")
                h.update(chunk)
                out.write(chunk)
                if n >= step * f.size and n < f.size:
                    say(f"  {n * 100 // f.size}%")
                    step += 0.25
    except OwnTransmissionError:
        part.unlink(missing_ok=True)
        raise
    except (OSError, ValueError) as e:      # URLError and HTTPError are OSErrors
        part.unlink(missing_ok=True)
        if isinstance(e, urllib.error.HTTPError):
            e.close()                        # its connection
        raise OwnTransmissionError(f"the download of {f.url} failed: {e}") from None
    got = h.hexdigest()
    if n != f.size or got != f.sha256:
        part.unlink(missing_ok=True)
        raise OwnTransmissionError(f"{f.name}: {n} bytes with sha256 {got}; expected {f.size} bytes with sha256 "
                                   f"{f.sha256}. Not used.")
    os.replace(part, dest)
    say(f"  {f.name}: size and sha256 as expected")
    return dest


def cmake_version(run: Callable = subprocess.run) -> tuple[int, ...] | None:
    try:
        r = run(["cmake", "--version"], capture_output=True, text=True, timeout=30)
    except (OSError, subprocess.TimeoutExpired):
        return None
    m = re.search(r"(\d+)\.(\d+)\.(\d+)", r.stdout or "")
    return tuple(int(x) for x in m.groups()) if m else None


def build_problems(which: Callable[[str], str | None] = shutil.which, run: Callable = subprocess.run) -> list[str]:
    """What the Linux build needs and this machine lacks, checked before anything is downloaded."""
    missing = []
    for tool in ("cmake", "make", "pkg-config"):
        if not which(tool):
            missing.append(tool)
    if not any(which(c) for c in ("c++", "g++", "clang++")):
        missing.append("a C++ compiler (g++)")
    if not any(which(c) for c in ("cc", "gcc", "clang")):
        missing.append("a C compiler (gcc)")
    if which("cmake"):
        v = cmake_version(run)
        if v is not None and v < CMAKE_MINIMUM:
            missing.append(f"cmake {'.'.join(map(str, CMAKE_MINIMUM))} or newer (this one is {'.'.join(map(str, v))})")
    if which("pkg-config"):
        for module, what in (("libcurl", "the curl development files"), ("openssl", "the OpenSSL development files")):
            try:
                ok = run(["pkg-config", "--exists", module], capture_output=True, timeout=30).returncode == 0
            except (OSError, subprocess.TimeoutExpired):
                ok = False
            if not ok:
                missing.append(what)
    try:
        import lzma  # noqa: F401   (the source is a .tar.xz)
    except ImportError:
        missing.append("Python's lzma module")
    return missing


def default_jobs() -> int:
    """Compile jobs at once: one per CPU, but no more than GiB of free memory (a C++ job needs about one)."""
    n = os.cpu_count() or 1
    try:
        with open("/proc/meminfo", encoding="ascii") as f:
            for line in f:
                if line.startswith("MemAvailable:"):
                    n = min(n, int(line.split()[1]) // (1024 * 1024))
                    break
    except (OSError, ValueError):
        pass
    return max(1, n)


def _extract_source(tar: Path, into: Path) -> None:
    into.mkdir(parents=True, exist_ok=True)
    try:
        with tarfile.open(tar, "r:xz") as tf:
            if hasattr(tarfile, "data_filter"):
                tf.extractall(into, filter="data")
                return
            # Python 3.11 before 3.11.4 has no filter: the same checks by hand. Files, folders
            # and relative links that stay inside; anything else is refused.
            root = into.resolve()
            for m in tf.getmembers():
                target = (into / m.name).resolve()
                ok = m.isfile() or m.isdir()
                if m.issym():
                    ok = (not os.path.isabs(m.linkname)
                          and root in (into / m.name).parent.joinpath(m.linkname).resolve().parents)
                if not ok or root not in target.parents:
                    raise OwnTransmissionError(f"{tar.name}: unexpected entry {m.name}; not used")
            tf.extractall(into)
    except (tarfile.TarError, EOFError) as e:      # the data filter's refusals are TarErrors too
        raise OwnTransmissionError(f"{tar.name} cannot be unpacked ({e}); not used") from None


def _run_logged(cmd: list[str], log, say: Callable[[str], None], progress: bool = False) -> int:
    """Runs a build step with its output in the log; with progress, says CMake's
    percentage now and then."""
    log.write(f"$ {' '.join(cmd)}\n")
    log.flush()
    p = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL,
                         text=True, errors="replace")
    shown = -1
    assert p.stdout is not None
    for line in p.stdout:
        log.write(line)
        m = re.match(r"\[\s*(\d+)%\]", line) if progress else None
        if m and int(m.group(1)) // 10 > shown:
            shown = int(m.group(1)) // 10
            say(f"  {int(m.group(1))}%")
    log.flush()
    return p.wait()


def _write_source(home: Path, f: ReleaseFile, how: str) -> None:
    (home / "SOURCE.txt").write_text(
        f"Transmission {VERSION}, the daemon, for magnetifier.\n"
        f"From: {f.url}\nSize: {f.size} bytes\nsha256: {f.sha256}\nHow: {how}\nWhen: {_now()}\n"
        f"Source: {SOURCE_PAGE}\nLicense: {LICENSE}\n", encoding="utf-8")


def _from_msi(home: Path, new: Path, work: Path, say: Callable[[str], None]) -> ReleaseFile:
    msi = download(WINDOWS_MSI, work / WINDOWS_MSI.name, say)
    unpacked, log = work / "msi", work / "msiexec.log"
    say("unpacking it with msiexec /a (an administrative image: nothing is installed in Windows)")
    # msiexec reads its command line as one string; the quotes keep paths with spaces whole.
    r = subprocess.run(f'msiexec /a "{msi}" /qn TARGETDIR="{unpacked}" /l*v "{log}"', timeout=900)
    src = unpacked / "PFiles" / "Transmission"
    if r.returncode != 0 or not (src / "transmission-daemon.exe").is_file():
        raise OwnTransmissionError(f"msiexec /a ended with code {r.returncode} and no daemon; its log is {log}")
    new.mkdir(parents=True)
    for name in WINDOWS_KEEP:
        shutil.copy2(src / name, new / name)
    if (src / "public_html").is_dir():
        shutil.copytree(src / "public_html", new / "public_html")
    _write_source(new, WINDOWS_MSI, "unpacked from the official MSI with msiexec /a; kept: "
                  + ", ".join(WINDOWS_KEEP) + " and public_html (the web interface)")
    return WINDOWS_MSI


def _from_source(home: Path, new: Path, work: Path, jobs: int, say: Callable[[str], None]) -> ReleaseFile:
    problems = build_problems()
    if problems:
        raise OwnTransmissionError("Transmission cannot be built here; missing: " + "; ".join(problems)
                                   + ". To install them, " + BUILD_PACKAGES)
    tar = download(SOURCE_TAR, work / SOURCE_TAR.name, say)
    say("unpacking the source")
    _extract_source(tar, work / "src")
    src = work / "src" / f"transmission-{VERSION}"
    build = work / "build"
    log_path = home.parent / "build.log"
    jobs = jobs or default_jobs()
    say(f"building the daemon with {jobs} job{'s' if jobs != 1 else ''}: a few minutes on a small box ({log_path})")
    # Configured for its final place, installed into the new folder that then takes that place.
    steps = (("configure", ["cmake", "-S", str(src), "-B", str(build), f"-DCMAKE_INSTALL_PREFIX={home}",
                            *CMAKE_OPTIONS], False),
             ("build", ["cmake", "--build", str(build), "--parallel", str(jobs)], True),
             ("install", ["cmake", "--install", str(build), "--prefix", str(new)], False))
    with open(log_path, "w", encoding="utf-8") as log:
        for step, cmd, progress in steps:
            say(step)
            code = _run_logged(cmd, log, say, progress)
            if code != 0:
                log.close()
                tail = "\n".join(log_path.read_text(encoding="utf-8", errors="replace").splitlines()[-25:])
                raise OwnTransmissionError(f"the {step} step failed (exit code {code}). The end of {log_path}:\n{tail}")
    shutil.copy2(src / "COPYING", new / "COPYING")
    if (src / "licenses").is_dir():
        shutil.copytree(src / "licenses", new / "licenses")
    _write_source(new, SOURCE_TAR, "built from the official source with CMake: " + " ".join(CMAKE_OPTIONS))
    return SOURCE_TAR


def install(force: bool = False, jobs: int = 0, home: Path | None = None,
            say: Callable[[str], None] = _say) -> dict:
    """Puts the pinned Transmission daemon into home (transmission/<VERSION> next to
    magnetifier.py). Returns what `transmission install` prints."""
    home = Path(home) if home else default_home()
    have = installed_version(home)
    if have == VERSION and not force:
        say(f"Transmission {VERSION} is installed already ({program_path(home)}); --force installs it again")
        return {"installed": VERSION, "program": str(program_path(home)), "already": True}
    if os.name != "nt" and not sys.platform.startswith("linux"):
        raise OwnTransmissionError(f"magnetifier installs its own Transmission on Windows and Linux only; on "
                                   f"{sys.platform}, set [transmission] own = false and use a Transmission of yours")
    work, new, old = home.parent / ".work", home.with_name(home.name + ".new"), home.with_name(home.name + ".old")
    for p in (work, new, old):
        _rmtree(p)
    work.mkdir(parents=True)
    try:
        f = _from_msi(home, new, work, say) if os.name == "nt" else _from_source(home, new, work, jobs, say)
        got = installed_version(new)
        if got != VERSION:
            raise OwnTransmissionError(f"the new program says it is {got or 'nothing'}, not {VERSION}; not used")
        if home.exists():
            try:
                os.replace(home, old)
            except OSError as e:
                raise OwnTransmissionError(f"{home} is in use ({e}): stop magnetifier's run, then install again") from None
        try:
            os.replace(new, home)
        except OSError:
            if old.exists() and not home.exists():
                os.replace(old, home)       # the old program back rather than none
            raise
    except (OSError, subprocess.TimeoutExpired) as e:     # a full disk, a missing msiexec, a hung step
        raise OwnTransmissionError(f"the install failed: {e}") from None
    finally:
        for p in (work, new, old):
            _rmtree(p)
    say(f"installed: {program_path(home)} ({VERSION})")
    return {"installed": VERSION, "program": str(program_path(home)), "from": f.url, "sha256": f.sha256}
