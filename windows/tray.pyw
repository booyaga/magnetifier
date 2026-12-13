"""tray.pyw: magnetifier in the Windows notification area.

    pythonw windows/tray.pyw [--config rules.toml]     the tray; starts run
    pythonw windows/tray.pyw --quit                     stops a running tray in order and waits (the setup uses it)
    python  windows/tray.pyw --selftest                 shows and removes the icon, exit code 0 when that worked

magnetifier.exe, in an installed copy, starts the first. The tray starts
`python magnetifier.py run` without a window (traycore.Runner), shows its
state in the icon (running, stopped, error) and a status line from the page,
and stops it in order on Stop, on Quit and when Windows logs off. A second
start opens the page (or starts magnetifier when it is stopped). Everything
it does without the icon is in traycore.py; this file is the window, the
icon and the menu, through ctypes (standard library only).
"""
from __future__ import annotations

import argparse
import ctypes
import logging
import logging.handlers
import os
import sys
import threading
import time
from ctypes import wintypes
from pathlib import Path

HERE = Path(__file__).resolve().parent
for p in (str(HERE.parent), str(HERE)):
    if p not in sys.path:
        sys.path.insert(0, p)

import traycore as tc  # noqa: E402

log = logging.getLogger("tray")

# --------------------------------------------------------------------------
# Win32, through ctypes
# --------------------------------------------------------------------------

user32 = ctypes.WinDLL("user32", use_last_error=True)
shell32 = ctypes.WinDLL("shell32", use_last_error=True)
kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)

LRESULT = ctypes.c_ssize_t
WNDPROC = ctypes.WINFUNCTYPE(LRESULT, wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM)


class WNDCLASSW(ctypes.Structure):
    _fields_ = [("style", wintypes.UINT), ("lpfnWndProc", WNDPROC), ("cbClsExtra", ctypes.c_int),
                ("cbWndExtra", ctypes.c_int), ("hInstance", wintypes.HINSTANCE), ("hIcon", wintypes.HICON),
                ("hCursor", wintypes.HANDLE), ("hbrBackground", wintypes.HBRUSH),
                ("lpszMenuName", wintypes.LPCWSTR), ("lpszClassName", wintypes.LPCWSTR)]


class GUID(ctypes.Structure):
    _fields_ = [("Data1", wintypes.DWORD), ("Data2", wintypes.WORD), ("Data3", wintypes.WORD),
                ("Data4", ctypes.c_ubyte * 8)]


class NOTIFYICONDATAW(ctypes.Structure):
    _fields_ = [("cbSize", wintypes.DWORD), ("hWnd", wintypes.HWND), ("uID", wintypes.UINT),
                ("uFlags", wintypes.UINT), ("uCallbackMessage", wintypes.UINT), ("hIcon", wintypes.HICON),
                ("szTip", wintypes.WCHAR * 128), ("dwState", wintypes.DWORD), ("dwStateMask", wintypes.DWORD),
                ("szInfo", wintypes.WCHAR * 256), ("uVersion", wintypes.UINT), ("szInfoTitle", wintypes.WCHAR * 64),
                ("dwInfoFlags", wintypes.DWORD), ("guidItem", GUID), ("hBalloonIcon", wintypes.HICON)]


def _sig(fn, args, res):
    fn.argtypes, fn.restype = args, res


_sig(user32.RegisterClassW, [ctypes.POINTER(WNDCLASSW)], wintypes.ATOM)
_sig(user32.UnregisterClassW, [wintypes.LPCWSTR, wintypes.HINSTANCE], wintypes.BOOL)
_sig(user32.CreateWindowExW, [wintypes.DWORD, wintypes.LPCWSTR, wintypes.LPCWSTR, wintypes.DWORD, ctypes.c_int,
                              ctypes.c_int, ctypes.c_int, ctypes.c_int, wintypes.HWND, wintypes.HMENU,
                              wintypes.HINSTANCE, wintypes.LPVOID], wintypes.HWND)
_sig(user32.DefWindowProcW, [wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM], LRESULT)
_sig(user32.DestroyWindow, [wintypes.HWND], wintypes.BOOL)
_sig(user32.PostQuitMessage, [ctypes.c_int], None)
_sig(user32.GetMessageW, [ctypes.POINTER(wintypes.MSG), wintypes.HWND, wintypes.UINT, wintypes.UINT], wintypes.BOOL)
_sig(user32.TranslateMessage, [ctypes.POINTER(wintypes.MSG)], wintypes.BOOL)
_sig(user32.DispatchMessageW, [ctypes.POINTER(wintypes.MSG)], LRESULT)
_sig(user32.PostMessageW, [wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM], wintypes.BOOL)
_sig(user32.SetTimer, [wintypes.HWND, ctypes.c_size_t, wintypes.UINT, wintypes.LPVOID], ctypes.c_size_t)
_sig(user32.KillTimer, [wintypes.HWND, ctypes.c_size_t], wintypes.BOOL)
_sig(user32.CreatePopupMenu, [], wintypes.HMENU)
_sig(user32.AppendMenuW, [wintypes.HMENU, wintypes.UINT, ctypes.c_size_t, wintypes.LPCWSTR], wintypes.BOOL)
_sig(user32.SetMenuDefaultItem, [wintypes.HMENU, wintypes.UINT, wintypes.UINT], wintypes.BOOL)
_sig(user32.TrackPopupMenu, [wintypes.HMENU, wintypes.UINT, ctypes.c_int, ctypes.c_int, ctypes.c_int, wintypes.HWND,
                             wintypes.LPVOID], wintypes.BOOL)
_sig(user32.DestroyMenu, [wintypes.HMENU], wintypes.BOOL)
_sig(user32.GetCursorPos, [ctypes.POINTER(wintypes.POINT)], wintypes.BOOL)
_sig(user32.SetForegroundWindow, [wintypes.HWND], wintypes.BOOL)
_sig(user32.LoadImageW, [wintypes.HINSTANCE, wintypes.LPCWSTR, wintypes.UINT, ctypes.c_int, ctypes.c_int,
                         wintypes.UINT], wintypes.HANDLE)
_sig(user32.LoadIconW, [wintypes.HINSTANCE, wintypes.LPVOID], wintypes.HICON)
_sig(user32.DestroyIcon, [wintypes.HICON], wintypes.BOOL)
_sig(user32.GetSystemMetrics, [ctypes.c_int], ctypes.c_int)
_sig(user32.RegisterWindowMessageW, [wintypes.LPCWSTR], wintypes.UINT)
_sig(user32.ShutdownBlockReasonCreate, [wintypes.HWND, wintypes.LPCWSTR], wintypes.BOOL)
_sig(user32.ShutdownBlockReasonDestroy, [wintypes.HWND], wintypes.BOOL)
_sig(shell32.Shell_NotifyIconW, [wintypes.DWORD, ctypes.POINTER(NOTIFYICONDATAW)], wintypes.BOOL)
_sig(kernel32.GetModuleHandleW, [wintypes.LPCWSTR], wintypes.HMODULE)
_sig(kernel32.CreateMutexW, [wintypes.LPVOID, wintypes.BOOL, wintypes.LPCWSTR], wintypes.HANDLE)
_sig(kernel32.CloseHandle, [wintypes.HANDLE], wintypes.BOOL)

WM_NULL, WM_DESTROY, WM_CLOSE, WM_QUERYENDSESSION, WM_ENDSESSION = 0x0000, 0x0002, 0x0010, 0x0011, 0x0016
WM_TIMER, WM_LBUTTONDBLCLK, WM_RBUTTONUP, WM_CONTEXTMENU = 0x0113, 0x0203, 0x0205, 0x007B
WM_APP = 0x8000
WM_TRAY, WM_APP_QUIT, WM_APP_OPEN, WM_APP_STOPPED = WM_APP + 1, WM_APP + 2, WM_APP + 3, WM_APP + 4
NIM_ADD, NIM_MODIFY, NIM_DELETE = 0, 1, 2
NIF_MESSAGE, NIF_ICON, NIF_TIP, NIF_INFO = 0x1, 0x2, 0x4, 0x10
NIIF_INFO, NIIF_WARNING, NIIF_ERROR = 1, 2, 3
MF_STRING, MF_GRAYED, MF_CHECKED, MF_SEPARATOR = 0x0, 0x1, 0x8, 0x800
TPM_RIGHTBUTTON, TPM_RETURNCMD = 0x2, 0x100
IMAGE_ICON, LR_LOADFROMFILE = 1, 0x10
SM_CXSMICON, SM_CYSMICON = 49, 50
IDI_APPLICATION = 32512
ERROR_ALREADY_EXISTS = 183

ID_STATUS, ID_PAGE, ID_DOWNLOADS, ID_STARTSTOP, ID_AUTOSTART, ID_FOLDER, ID_QUIT = range(100, 107)
TICK_MS = 2000
POLL_SECONDS = 10.0


def _dpi_aware() -> None:
    try:
        ctypes.WinDLL("shcore").SetProcessDpiAwareness(2)
    except (OSError, AttributeError):
        try:
            user32.SetProcessDPIAware()
        except (OSError, AttributeError):
            pass


# --------------------------------------------------------------------------
# The tray
# --------------------------------------------------------------------------

class Tray:
    def __init__(self, config_path: Path, start_run: bool = True):
        self.config_path = config_path
        self.start_at_launch = start_run
        self.test_mode = not start_run          # --no-run: the tests' tray never starts run
        self.cls = tc.window_class(config_path)
        self.runner = tc.Runner(tc.run_command(config_path), tc.ROOT, config_path.parent / "run.log")
        self.policy = tc.RestartPolicy()
        self.state = "stopped"                  # running, stopping, stopped, error, other
        self.message = ""                       # why, for error and other
        self.status: dict | None = None
        self.quitting = False
        self.hwnd = None
        self.hinst = kernel32.GetModuleHandleW(None)
        self.icons: dict[str, int] = {}
        self.shown_icon = None
        self.tip = ""
        self.launch = tc.launch_command()
        self.taskbar_created = user32.RegisterWindowMessageW("TaskbarCreated")
        self._wndproc = WNDPROC(self._proc)     # kept: Windows calls it for as long as the window lives
        self._wake = threading.Event()

    # -- settings --------------------------------------------------------------

    def cfg(self):
        try:
            import config
            return config.load_config(self.config_path)
        except Exception as e:                  # a bad rules.toml: run says why in run.log
            log.info("rules.toml not read: %s", e)
            return None

    def url(self) -> str | None:
        c = self.cfg()
        return tc.page_url(c.magnetifier.get("web", "") if c else "")

    # -- window and icon ----------------------------------------------------------

    def create(self) -> bool:
        wc = WNDCLASSW()
        wc.lpfnWndProc = self._wndproc
        wc.hInstance = self.hinst
        wc.lpszClassName = self.cls
        if not user32.RegisterClassW(ctypes.byref(wc)):
            log.error("RegisterClassW failed: %s", ctypes.get_last_error())
            return False
        # A hidden top-level window: a message-only one would miss the log-off broadcasts.
        self.hwnd = user32.CreateWindowExW(0, self.cls, "magnetifier", 0, 0, 0, 0, 0, None, None, self.hinst, None)
        if not self.hwnd:
            log.error("CreateWindowExW failed: %s", ctypes.get_last_error())
            return False
        self.load_icons()
        return True

    def load_icons(self) -> None:
        folder = HERE / "icons"
        if not all((folder / f"{s}.ico").is_file() for s in ("running", "stopped", "error")):
            try:
                import make_icons
                make_icons.write_icons(folder, make_icons.SMALL)
            except OSError as e:
                log.warning("icons not written: %s", e)
        cx, cy = user32.GetSystemMetrics(SM_CXSMICON), user32.GetSystemMetrics(SM_CYSMICON)
        for s in ("running", "stopped", "error"):
            h = user32.LoadImageW(None, str(folder / f"{s}.ico"), IMAGE_ICON, cx, cy, LR_LOADFROMFILE)
            self.icons[s] = h or user32.LoadIconW(None, ctypes.c_void_p(IDI_APPLICATION))

    def _nid(self, flags: int) -> NOTIFYICONDATAW:
        nid = NOTIFYICONDATAW()
        nid.cbSize = ctypes.sizeof(NOTIFYICONDATAW)
        nid.hWnd = self.hwnd
        nid.uID = 1
        nid.uFlags = flags
        return nid

    def icon_for_state(self) -> str:
        return {"running": "running", "error": "error"}.get(self.state, "stopped")

    def tooltip(self) -> str:
        if self.state == "running":
            return tc.status_line(self.status)
        if self.state == "stopping":
            return "magnetifier: stopping (it saves what it has first)"
        if self.state in ("error", "other"):
            return f"magnetifier: {self.message}"[:127]
        return "magnetifier: stopped"

    def add_icon(self) -> bool:
        nid = self._nid(NIF_MESSAGE | NIF_ICON | NIF_TIP)
        nid.uCallbackMessage = WM_TRAY
        self.shown_icon = self.icon_for_state()
        nid.hIcon = self.icons[self.shown_icon]
        self.tip = self.tooltip()
        nid.szTip = self.tip
        return bool(shell32.Shell_NotifyIconW(NIM_ADD, ctypes.byref(nid)))

    def update_icon(self) -> None:
        icon, tip = self.icon_for_state(), self.tooltip()
        if icon == self.shown_icon and tip == self.tip:
            return
        nid = self._nid(NIF_ICON | NIF_TIP)
        nid.hIcon = self.icons[icon]
        nid.szTip = tip
        shell32.Shell_NotifyIconW(NIM_MODIFY, ctypes.byref(nid))
        self.shown_icon, self.tip = icon, tip

    def remove_icon(self) -> None:
        nid = self._nid(0)
        shell32.Shell_NotifyIconW(NIM_DELETE, ctypes.byref(nid))

    def balloon(self, text: str, level: int = NIIF_INFO) -> None:
        log.info("balloon: %s", text)
        nid = self._nid(NIF_INFO)
        nid.szInfoTitle = "magnetifier"
        nid.szInfo = text[:255]
        nid.dwInfoFlags = level
        shell32.Shell_NotifyIconW(NIM_MODIFY, ctypes.byref(nid))

    # -- run ------------------------------------------------------------------

    def start_run(self) -> None:
        if self.runner.alive() or self.state == "stopping":
            return
        url = self.url()
        if url and tc.page_status(url, timeout=1.5) is not None:
            self.state, self.message = "other", f"another magnetifier already serves {url}"
            self.balloon(f"The page already answers on {url}: another magnetifier runs, so this one did not start.",
                         NIIF_WARNING)
            self.update_icon()
            return
        if not self.config_path.is_file():
            self.state, self.message = "error", f"no settings file at {self.config_path}"
            self.balloon(f"There is no {self.config_path.name} at {self.config_path.parent}: run the setup again.",
                         NIIF_ERROR)
            self.update_icon()
            return
        self.runner.command = tc.run_command(self.config_path)
        try:
            self.runner.start()
        except OSError as e:
            self.state, self.message = "error", f"run could not start ({e})"
            self.balloon(f"magnetifier could not start: {e}", NIIF_ERROR)
            self.update_icon()
            return
        log.info("run started, pid %s", self.runner.pid)
        self.policy.reset()
        self.state, self.message, self.status = "running", "", None
        self._wake.set()
        self.update_icon()

    def stop_run(self) -> None:
        """Stops run in order on a worker thread; WM_APP_STOPPED says when it is done."""
        if not self.runner.alive():
            self.state = "stopped"
            self.update_icon()
            if self.quitting:
                user32.DestroyWindow(self.hwnd)
            return
        self.state = "stopping"
        self.update_icon()

        def work():
            how = self.runner.stop()
            log.info("run %s (exit code %s)", how, self.runner.returncode)
            user32.PostMessageW(self.hwnd, WM_APP_STOPPED, 0, 0)
        threading.Thread(target=work, name="stop-run", daemon=True).start()

    def tick(self) -> None:
        if self.state == "running" and not self.runner.alive() and not self.runner.stopping:
            code = self.runner.returncode
            tail = " | ".join(list(self.runner.tail)[-2:])
            log.warning("run ended by itself with exit code %s: %s", code, tail)
            if self.policy.allow():
                self.state = "stopped"
                self.start_run()
            else:
                self.state = "error"
                self.message = f"stopped by itself (exit code {code}); see run.log"
                self.balloon(f"magnetifier stopped by itself (exit code {code}) and was not started again. "
                             f"Its output is in {self.runner.log_path}.", NIIF_ERROR)
        self.update_icon()

    def poll(self) -> None:
        """The status line, from the page, on its own thread (a slow page never blocks the menu)."""
        while not self.quitting:
            self._wake.wait(POLL_SECONDS)
            self._wake.clear()
            if self.quitting:
                break
            if self.state == "running":
                time.sleep(3)
                self.status = tc.page_status(self.url())

    def quit(self) -> None:
        if self.quitting:
            return
        log.info("quit")
        self.quitting = True
        self._wake.set()
        self.stop_run()

    # -- the menu ---------------------------------------------------------------

    def open_page(self) -> None:
        url = self.url()
        if url and self.state in ("running", "other"):
            os.startfile(url)

    def menu(self) -> None:
        m = user32.CreatePopupMenu()
        running = self.state == "running"
        url = self.url()
        user32.AppendMenuW(m, MF_STRING | MF_GRAYED, ID_STATUS, self.tooltip())
        user32.AppendMenuW(m, MF_SEPARATOR, 0, None)
        user32.AppendMenuW(m, MF_STRING | (0 if url and self.state in ("running", "other") else MF_GRAYED), ID_PAGE,
                           "Open the page")
        user32.AppendMenuW(m, MF_STRING, ID_DOWNLOADS, "Open the downloads folder")
        user32.AppendMenuW(m, MF_SEPARATOR, 0, None)
        if self.state == "stopping":
            user32.AppendMenuW(m, MF_STRING | MF_GRAYED, ID_STARTSTOP, "Stopping ...")
        else:
            user32.AppendMenuW(m, MF_STRING, ID_STARTSTOP, "Stop magnetifier" if running else "Start magnetifier")
        on = tc.autostart_enabled(self.launch)
        user32.AppendMenuW(m, MF_STRING | (MF_CHECKED if on else 0), ID_AUTOSTART, "Start with Windows")
        user32.AppendMenuW(m, MF_STRING, ID_FOLDER, "Open the magnetifier folder")
        user32.AppendMenuW(m, MF_SEPARATOR, 0, None)
        user32.AppendMenuW(m, MF_STRING, ID_QUIT, "Quit (stops magnetifier)")
        user32.SetMenuDefaultItem(m, ID_PAGE, False)
        pt = wintypes.POINT()
        user32.GetCursorPos(ctypes.byref(pt))
        user32.SetForegroundWindow(self.hwnd)          # without it the menu does not close on a click elsewhere
        cmd = user32.TrackPopupMenu(m, TPM_RIGHTBUTTON | TPM_RETURNCMD, pt.x, pt.y, 0, self.hwnd, None)
        user32.PostMessageW(self.hwnd, WM_NULL, 0, 0)
        user32.DestroyMenu(m)
        self.command(cmd)

    def command(self, cmd: int) -> None:
        if cmd == ID_PAGE:
            self.open_page()
        elif cmd == ID_DOWNLOADS:
            c = self.cfg()
            folder = tc.downloads_folder(c) if c else self.config_path.parent
            folder.mkdir(parents=True, exist_ok=True)
            os.startfile(str(folder))
        elif cmd == ID_STARTSTOP:
            if self.runner.alive():
                self.stop_run()
            else:
                self.start_run()
        elif cmd == ID_AUTOSTART:
            tc.set_autostart(not tc.autostart_enabled(self.launch), self.launch)
        elif cmd == ID_FOLDER:
            os.startfile(str(self.config_path.parent))
        elif cmd == ID_QUIT:
            self.quit()

    # -- messages -------------------------------------------------------------

    def _proc(self, hwnd, msg, wparam, lparam):
        try:
            return self.handle(hwnd, msg, wparam, lparam)
        except Exception:
            log.exception("in the window procedure (message %#x)", msg)
            return 0

    def handle(self, hwnd, msg, wparam, lparam):
        if msg == WM_TRAY:
            if lparam in (WM_RBUTTONUP, WM_CONTEXTMENU):
                self.menu()
            elif lparam == WM_LBUTTONDBLCLK:
                self.open_page()
            return 0
        if msg == WM_TIMER:
            self.tick()
            return 0
        if msg == WM_APP_QUIT or msg == WM_CLOSE:
            self.quit()
            return 0
        if msg == WM_APP_OPEN:                      # another start of magnetifier.exe
            if self.test_mode:
                log.info("open request (test mode: ignored)")
            elif self.state in ("running", "other"):
                self.open_page()
            elif self.state != "stopping":
                self.start_run()
            return 0
        if msg == WM_APP_STOPPED:
            if self.state == "stopping":
                self.state = "stopped"
            self.update_icon()
            if self.quitting:
                user32.DestroyWindow(hwnd)
            return 0
        if msg == WM_QUERYENDSESSION:
            return 1
        if msg == WM_ENDSESSION:
            if wparam and self.runner.alive():  # Windows logs off: stop in order while it waits
                user32.ShutdownBlockReasonCreate(hwnd, "magnetifier is saving what it has")
                self.runner.stop(timeout=20)
                user32.ShutdownBlockReasonDestroy(hwnd)
            return 0
        if msg == self.taskbar_created and msg:       # Explorer started again: the icon is gone
            self.add_icon()
            return 0
        if msg == WM_DESTROY:
            self.remove_icon()
            user32.PostQuitMessage(0)
            return 0
        return user32.DefWindowProcW(hwnd, msg, wparam, lparam)

    # -- the loop -----------------------------------------------------------------

    def run(self) -> int:
        if not self.create():
            return 1
        if not self.add_icon():
            log.warning("the icon was not added (no notification area?)")
        user32.SetTimer(self.hwnd, 1, TICK_MS, None)
        threading.Thread(target=self.poll, name="status", daemon=True).start()
        if self.start_at_launch:
            self.start_run()
        msg = wintypes.MSG()
        while user32.GetMessageW(ctypes.byref(msg), None, 0, 0) > 0:
            user32.TranslateMessage(ctypes.byref(msg))
            user32.DispatchMessageW(ctypes.byref(msg))
        if self.runner.alive():                       # the loop ended some other way
            self.runner.stop()
        return 0

    def selftest(self) -> int:
        """Creates the window and the icon in each state, removes them; nothing starts."""
        ok = self.create()
        if ok:
            added = self.add_icon()
            for state in ("running", "error", "stopped"):
                self.state = state
                self.update_icon()
            if added:
                self.remove_icon()
            ok = all(self.icons.values())
            user32.DestroyWindow(self.hwnd)
        return 0 if ok else 1


# --------------------------------------------------------------------------

def setup_logging(folder: Path) -> None:
    handler = logging.handlers.RotatingFileHandler(folder / "tray.log", maxBytes=1_000_000, backupCount=1,
                                                   encoding="utf-8")
    handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(message)s"))
    logging.basicConfig(level=logging.INFO, handlers=[handler])


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="tray.pyw", description="magnetifier in the notification area")
    ap.add_argument("--config", default=str(tc.ROOT / "rules.toml"), help="the settings file (default: rules.toml)")
    ap.add_argument("--quit", action="store_true", help="stop a running tray in order and wait for it")
    ap.add_argument("--selftest", action="store_true", help="show and remove the icon; exit code 0 when it worked")
    ap.add_argument("--no-run", action="store_true", help=argparse.SUPPRESS)      # the tests' tray
    args = ap.parse_args(argv)
    config_path = Path(args.config).resolve()
    if args.quit:
        hwnd = tc.find_tray(config_path)
        if not hwnd:
            return 0
        return 0 if tc.post_and_wait(hwnd, WM_APP_QUIT, tc.STOP_TIMEOUT + 60) else 1
    try:
        setup_logging(config_path.parent)
    except OSError:
        pass
    _dpi_aware()
    tray = Tray(config_path, start_run=not args.no_run)
    if args.selftest:
        tray.cls += "-selftest"
        return tray.selftest()
    mutex = kernel32.CreateMutexW(None, False, f"Local\\{tc.window_class(config_path)}")
    if mutex and ctypes.get_last_error() == ERROR_ALREADY_EXISTS:
        hwnd = tc.find_tray(config_path)
        if hwnd:
            user32.PostMessageW(hwnd, WM_APP_OPEN, 0, 0)
        return 0
    try:
        log.info("tray starts for %s", config_path)
        return tray.run()
    finally:
        log.info("tray ends")
        if mutex:
            kernel32.CloseHandle(mutex)


if __name__ == "__main__":
    sys.exit(main())
