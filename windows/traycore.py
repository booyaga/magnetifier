"""traycore.py: what magnetifier's tray does, without the icon.

The tray (tray.pyw, Windows) starts `python magnetifier.py run` as a child
without a window, keeps its output in run.log, stops it in order and starts
it again a few times when it ends by itself. "In order" means Ctrl+Break, as
in a terminal: run then stops its own Transmission and closes the store
before it exits. Nothing here talks to Transmission or the store; the status
comes from the page's /api/status, like any browser.

The process control works on Linux too (SIGINT instead of Ctrl+Break), so
the tests run on both systems. The registry, the console and the window
functions are Windows-only.
"""
from __future__ import annotations

import collections
import hashlib
import json
import os
import signal
import subprocess
import sys
import threading
import time
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent         # the folder with magnetifier.py
STOP_TIMEOUT = 90.0       # seconds run gets to stop in order before it is killed
LOG_LIMIT = 20 * 1024 * 1024
RESTARTS = 3              # starts again after run ended by itself, within RESTART_WINDOW
RESTART_WINDOW = 600.0
AUTOSTART_KEY = r"Software\Microsoft\Windows\CurrentVersion\Run"
AUTOSTART_NAME = "magnetifier"

CREATE_NO_WINDOW = 0x08000000
CREATE_NEW_PROCESS_GROUP = 0x00000200
CTRL_BREAK_EVENT = 1


# --------------------------------------------------------------------------
# Where things are
# --------------------------------------------------------------------------

def python_for_run(root: Path = ROOT) -> str:
    """The python.exe that runs magnetifier: the bundled one in an installed copy,
    otherwise the one running this (python.exe beside pythonw.exe)."""
    bundled = root / "python" / ("python.exe" if os.name == "nt" else "bin/python3")
    if bundled.is_file():
        return str(bundled)
    exe = Path(sys.executable)
    if exe.name.lower() == "pythonw.exe" and exe.with_name("python.exe").is_file():
        return str(exe.with_name("python.exe"))
    return str(exe)


def run_command(config_path: Path, root: Path = ROOT, python: str | None = None) -> list[str]:
    """`run` as the tray starts it; -u so that its lines reach run.log at once."""
    return [python or python_for_run(root), "-u", str(root / "magnetifier.py"), "-c", str(config_path), "run"]


def launch_command(root: Path = ROOT) -> str:
    """What starts the tray: magnetifier.exe in an installed copy, otherwise
    pythonw with tray.pyw (a source checkout)."""
    exe = root / "magnetifier.exe"
    if exe.is_file():
        return f'"{exe}"'
    pyw = Path(sys.executable)
    if pyw.name.lower() == "python.exe" and pyw.with_name("pythonw.exe").is_file():
        pyw = pyw.with_name("pythonw.exe")
    return f'"{pyw}" "{root / "windows" / "tray.pyw"}"'


def instance_id(config_path: Path) -> str:
    """One tray per settings file: its window class and mutex carry this. The
    path is resolved, so a short (8.3) name and the long one give the same id."""
    norm = os.path.normcase(str(Path(config_path).resolve()))
    return hashlib.sha1(norm.encode("utf-8")).hexdigest()[:12]


def page_url(web: str) -> str | None:
    """The page's address from [magnetifier] web; an "every address" bind is
    reached on this machine's own."""
    web = (web or "").strip()
    if not web:
        return None
    host, _, port = web.rpartition(":")
    host = host.strip("[]")
    if host in ("", "0.0.0.0", "::"):
        host = "127.0.0.1"
    if ":" in host:
        host = f"[{host}]"
    return f"http://{host}:{port}/"


def downloads_folder(cfg) -> Path:
    """Where finished downloads go: [downloads] destination, or, without one,
    where Transmission downloads (staging_dir, or the own one's default)."""
    dest = cfg.downloads.get("destination") or ""
    if dest:
        return Path(cfg.resolve(dest))
    staging = cfg.transmission.get("staging_dir") or ""
    if staging:
        return Path(cfg.resolve(staging))
    return cfg.path.parent / "transmission" / "downloads"


# --------------------------------------------------------------------------
# The status, from the page
# --------------------------------------------------------------------------

def page_status(url: str | None, timeout: float = 3.0) -> dict | None:
    """/api/status as JSON, or None when the page does not answer."""
    if not url:
        return None
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        with opener.open(url + "api/status", timeout=timeout) as r:
            data = json.load(r)
        return data if isinstance(data, dict) else None
    except (OSError, ValueError):
        return None


def status_line(s: dict | None) -> str:
    """One short line for the tooltip (Windows shows at most 127 characters)."""
    if not s:
        return "magnetifier: starting, the page does not answer yet"
    store = s.get("store") or {}
    parts = [f"{int(store.get('total') or 0):,} torrents"]
    active = int(s.get("active") or 0)
    if s.get("dry"):
        parts.append("crawl only")
    else:
        parts.append(f"{active} downloading")
    tr = s.get("transmission") or {}
    if not s.get("dry") and tr and not tr.get("ok"):
        parts.append("Transmission does not answer")
    if (s.get("rules") or {}).get("error"):
        parts.append("rules.toml has an error")
    return ("magnetifier: " + ", ".join(parts))[:127]


# --------------------------------------------------------------------------
# run as a child
# --------------------------------------------------------------------------

class RotatingFile:
    """run's output: a file that starts again at `limit` bytes, keeping the
    previous one as <name>.1."""

    def __init__(self, path: Path, limit: int = LOG_LIMIT):
        self.path, self.limit = Path(path), limit
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.f = open(self.path, "ab")

    def rotate(self) -> None:
        self.f.close()
        os.replace(self.path, self.path.with_name(self.path.name + ".1"))
        self.f = open(self.path, "ab")

    def write(self, data: bytes) -> None:
        if self.f.tell() + len(data) > self.limit and self.f.tell() > 0:
            self.rotate()
        self.f.write(data)
        self.f.flush()

    def close(self) -> None:
        self.f.close()


def send_break(pid: int) -> bool:
    """Ctrl+Break to a process started with CREATE_NEW_PROCESS_GROUP, from a
    process without a console of its own (the tray is pythonw): attach to the
    child's hidden console for a moment, send it, detach."""
    import ctypes
    k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    had_console = bool(k32.GetConsoleCP())
    if had_console:
        k32.FreeConsole()
    try:
        if not k32.AttachConsole(pid):
            return False
        try:
            k32.SetConsoleCtrlHandler(None, True)      # this process ignores what it sends
            return bool(k32.GenerateConsoleCtrlEvent(CTRL_BREAK_EVENT, pid))
        finally:
            k32.FreeConsole()
            k32.SetConsoleCtrlHandler(None, False)
    finally:
        if had_console:
            k32.AttachConsole(-1)                         # back to the parent's console, if it has one


class Runner:
    """One child process (run) with its output in a rotating file."""

    def __init__(self, command: list[str], cwd: Path, log_path: Path, stop_timeout: float = STOP_TIMEOUT):
        self.command, self.cwd, self.log_path = command, Path(cwd), Path(log_path)
        self.stop_timeout = stop_timeout
        self.proc: subprocess.Popen | None = None
        self.stopping = False             # set by stop(): an exit then is not "by itself"
        self.tail: collections.deque[str] = collections.deque(maxlen=20)
        self._pump_thread: threading.Thread | None = None

    def start(self) -> None:
        if self.alive():
            return
        if self.log_path.exists() and self.log_path.stat().st_size:
            os.replace(self.log_path, self.log_path.with_name(self.log_path.name + ".1"))
        log = RotatingFile(self.log_path)
        log.write(f"--- {time.strftime('%Y-%m-%d %H:%M:%S')} started by the tray: {' '.join(self.command)}\n"
                  .encode("utf-8"))
        kw: dict = {}
        if os.name == "nt":
            kw["creationflags"] = CREATE_NO_WINDOW | CREATE_NEW_PROCESS_GROUP
        else:
            kw["start_new_session"] = True
        env = dict(os.environ, PYTHONIOENCODING="utf-8")
        try:
            self.proc = subprocess.Popen(self.command, cwd=str(self.cwd), stdin=subprocess.DEVNULL,
                                         stdout=subprocess.PIPE, stderr=subprocess.STDOUT, env=env, **kw)
        except OSError:
            log.close()
            raise
        self.stopping = False
        self._pump_thread = threading.Thread(target=self._pump, args=(self.proc, log), name="run-output",
                                             daemon=True)
        self._pump_thread.start()

    def _pump(self, proc: subprocess.Popen, log: RotatingFile) -> None:
        try:
            assert proc.stdout is not None
            for line in proc.stdout:
                log.write(line)
                self.tail.append(line.decode("utf-8", "replace").rstrip())
        finally:
            log.close()
            if proc.stdout:
                proc.stdout.close()

    def alive(self) -> bool:
        return self.proc is not None and self.proc.poll() is None

    @property
    def pid(self) -> int | None:
        return self.proc.pid if self.proc else None

    @property
    def returncode(self) -> int | None:
        return self.proc.poll() if self.proc else None

    def stop(self, timeout: float | None = None) -> str:
        """Stops run in order and waits; kills it only after the timeout.
        Returns "not running", "stopped" or "killed"."""
        if not self.alive():
            return "not running"
        self.stopping = True
        assert self.proc is not None
        timeout = self.stop_timeout if timeout is None else timeout
        if os.name == "nt":
            sent = send_break(self.proc.pid)
        else:
            try:
                self.proc.send_signal(signal.SIGINT)
                sent = True
            except OSError:
                sent = False
        how = "stopped"
        try:
            self.proc.wait(timeout if sent else 0.1)
        except subprocess.TimeoutExpired:
            how = "killed"
            self.proc.kill()          # on Windows run's job object takes its Transmission with it
            self.proc.wait(30)
        if self._pump_thread:
            self._pump_thread.join(10)
        return how


class RestartPolicy:
    """At most `limit` starts after an exit by itself within `window` seconds."""

    def __init__(self, limit: int = RESTARTS, window: float = RESTART_WINDOW):
        self.limit, self.window = limit, window
        self.times: list[float] = []

    def allow(self, now: float | None = None) -> bool:
        now = time.monotonic() if now is None else now
        self.times = [t for t in self.times if now - t < self.window]
        if len(self.times) >= self.limit:
            return False
        self.times.append(now)
        return True

    def reset(self) -> None:
        self.times = []


# --------------------------------------------------------------------------
# Start with Windows (the user's Run key)
# --------------------------------------------------------------------------

def autostart_value(name: str = AUTOSTART_NAME, key: str = AUTOSTART_KEY) -> str | None:
    import winreg
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, key) as k:
            value, _ = winreg.QueryValueEx(k, name)
            return str(value)
    except OSError:
        return None


def autostart_enabled(command: str, name: str = AUTOSTART_NAME, key: str = AUTOSTART_KEY) -> bool:
    """Whether Windows starts this copy's tray at log-on (an entry for another
    copy does not count)."""
    return autostart_value(name, key) == command


def set_autostart(on: bool, command: str, name: str = AUTOSTART_NAME, key: str = AUTOSTART_KEY) -> None:
    import winreg
    with winreg.CreateKey(winreg.HKEY_CURRENT_USER, key) as k:
        if on:
            winreg.SetValueEx(k, name, 0, winreg.REG_SZ, command)
        else:
            try:
                winreg.DeleteValue(k, name)
            except FileNotFoundError:
                pass


# --------------------------------------------------------------------------
# The tray's window, from outside: for --quit and for the tests
# --------------------------------------------------------------------------

def window_class(config_path: Path) -> str:
    return f"magnetifier-tray-{instance_id(config_path)}"


def find_tray(config_path: Path) -> int:
    """The window handle of the tray for this settings file, or 0."""
    import ctypes
    from ctypes import wintypes
    user32 = ctypes.WinDLL("user32", use_last_error=True)
    user32.FindWindowW.argtypes = [wintypes.LPCWSTR, wintypes.LPCWSTR]
    user32.FindWindowW.restype = wintypes.HWND
    return user32.FindWindowW(window_class(config_path), None) or 0


def post_and_wait(hwnd: int, message: int, timeout: float) -> bool:
    """Posts a message to the tray's window and waits for its process to end.
    True when it ended (or was not there)."""
    import ctypes
    from ctypes import wintypes
    user32 = ctypes.WinDLL("user32", use_last_error=True)
    k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    user32.GetWindowThreadProcessId.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.DWORD)]
    user32.PostMessageW.argtypes = [wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM]
    k32.OpenProcess.restype = wintypes.HANDLE
    k32.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]
    k32.CloseHandle.argtypes = [wintypes.HANDLE]
    pid = wintypes.DWORD()
    user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
    proc = k32.OpenProcess(0x00100000, False, pid.value)          # SYNCHRONIZE
    if not user32.PostMessageW(hwnd, message, 0, 0):
        if proc:
            k32.CloseHandle(proc)
        return False
    if not proc:
        return True
    try:
        return k32.WaitForSingleObject(proc, int(timeout * 1000)) == 0   # WAIT_OBJECT_0
    finally:
        k32.CloseHandle(proc)
