"""menu.py: magnetifier's menu in the terminal, over the commands it has.

    magnetifier-menu        (installed by linux/setup.py), or: python3 linux/menu.py

One screen; each entry runs one existing command (magnetifier.py, systemctl,
journalctl, the editor) and shows its output in a scrolling box.
"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import time
import urllib.request
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
for p in (str(ROOT), str(HERE)):
    if p not in sys.path:
        sys.path.insert(0, p)

from tui import UI, Cancelled  # noqa: E402

UNIT_FILE = Path("/etc/systemd/system/magnetifier.service")


def python() -> str:
    venv = ROOT / ".venv" / "bin" / "python"
    return str(venv) if venv.exists() else sys.executable


def mg(*args: str, root: Path = ROOT) -> list[str]:
    """A magnetifier.py command on the rules.toml in root (this folder's, unless a test says otherwise)."""
    return [python(), str(ROOT / "magnetifier.py"), "-c", str(root / "rules.toml"), *args]


def capture(cmd: list[str], timeout: float = 120) -> tuple[int, str]:
    try:
        r = subprocess.run(cmd, capture_output=True, text=True, errors="replace", timeout=timeout,
                           stdin=subprocess.DEVNULL)
        return r.returncode, (r.stdout + ("\n" + r.stderr if r.stderr.strip() else "")).strip()
    except (OSError, subprocess.TimeoutExpired) as e:
        return 1, f"{' '.join(cmd)}: {e}"


def human(n: int | None) -> str:
    size = float(n or 0)
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if size < 1024 or unit == "TB":
            return f"{size:.0f} {unit}" if unit == "B" else f"{size:.1f} {unit}"
        size /= 1024
    return ""


def rows_text(out: str) -> str:
    """find's JSON lines as one line each: when, size, decision, rule, name."""
    lines = []
    for line in out.splitlines():
        try:
            r = json.loads(line)
        except ValueError:
            lines.append(line)              # find's own count line
            continue
        when = time.strftime("%Y-%m-%d %H:%M", time.localtime(r.get("seen_at") or 0))
        lines.append(f"{when}  {human(r.get('size')):>9}  {r.get('decision', ''):<9}  {r.get('rule') or '-':<14}  "
                     f"{r.get('name', '')}")
    return "\n".join(lines)


def web_address(root: Path = ROOT) -> str | None:
    try:
        import config
        web = config.load_config(root / "rules.toml").magnetifier.get("web", "")
    except Exception:       # noqa: BLE001
        return None
    if not web:
        return None
    host, _, port = web.rpartition(":")
    host = host.strip("[]")
    if host in ("", "0.0.0.0", "::"):
        host = "127.0.0.1"
    return f"http://{'[' + host + ']' if ':' in host else host}:{port}/"


def page_status(url: str | None) -> dict | None:
    if not url:
        return None
    try:
        with urllib.request.build_opener(urllib.request.ProxyHandler({})).open(url + "api/status", timeout=3) as r:
            return json.loads(r.read())
    except Exception:       # noqa: BLE001
        return None


def has_service() -> bool:
    return UNIT_FILE.is_file() and bool(shutil.which("systemctl"))


def status_text(root: Path = ROOT) -> str:
    lines = []
    if has_service():
        _, active = capture(["systemctl", "is-active", "magnetifier"])
        _, since = capture(["systemctl", "show", "magnetifier", "-p", "ActiveEnterTimestamp", "--value"])
        lines.append(f"Service: {active}" + (f", since {since}" if since and active == "active" else ""))
    else:
        lines.append("Service: none (setup.sh makes one); run it from this menu instead")
    url = web_address(root)
    s = page_status(url)
    if s:
        store, tr = s.get("store") or {}, s.get("transmission") or {}
        lines.append(f"Page: {url}  (magnetifier {s.get('version')}, "
                     f"{'crawl only' if s.get('dry') else 'downloads on'})")
        lines.append(f"Store: {store.get('total', 0):,} torrents; downloading now: {s.get('active', 0)}")
        lines.append("Transmission: " + ("answers" if tr.get("ok") else f"does not answer ({tr.get('error') or '?'})"))
        if (s.get("rules") or {}).get("error"):
            lines.append(f"rules.toml: {s['rules']['error']}")
    else:
        lines.append(f"Page: {url or 'off in rules.toml'}" + (" does not answer (not running?)" if url else ""))
    return "\n".join(lines)


def tunnel_text(root: Path = ROOT) -> str:
    url = web_address(root) or "http://127.0.0.1:5190/"
    port = url.rstrip("/").rsplit(":", 1)[-1]
    return (f"The page listens on this machine. From your own computer, open an SSH tunnel:\n\n"
            f"  ssh -N -L {port}:127.0.0.1:{port} USER@THIS-MACHINE\n\n"
            f"then open http://127.0.0.1:{port}/ there. The tunnel lasts while that ssh runs.")


def in_terminal(ui: UI, cmd: list[str], note: str) -> int:
    """A command that owns the terminal (the editor, run, a log that follows); Ctrl+C returns here."""
    if ui.dialogs:
        subprocess.run(["clear"])
    print(note, flush=True)
    try:
        return subprocess.run(cmd).returncode
    except KeyboardInterrupt:
        return 130


ITEMS = [
    ("status", "Status"),
    ("find", "Search the store"),
    ("newest", "The newest torrents"),
    ("download", "Taken, downloading"),
    ("finished", "Finished downloads"),
    ("service", "Start / stop / restart"),
    ("log", "Follow the log"),
    ("edit", "Edit rules.toml (then check it)"),
    ("backup", "Back up the store now"),
    ("transmission", "magnetifier's own Transmission"),
    ("check", "Check the settings"),
    ("tunnel", "The page from another machine (SSH tunnel)"),
    ("quit", "Quit"),
]


def act(ui: UI, choice: str, root: Path = ROOT) -> bool:
    """Does one entry; False to quit."""
    if choice == "quit":
        return False
    if choice == "status":
        ui.text(status_text(root), "Status")
    elif choice == "find":
        words = ui.input("Words that must all be in the name:")
        if words:
            ui.text(rows_text(capture(mg("find", *words.split(), "--limit", "100", root=root))[1]), f"find {words}")
    elif choice in ("newest", "download", "finished"):
        args = ["find", "--limit", "100"] + ([] if choice == "newest" else ["--decision", choice])
        ui.text(rows_text(capture(mg(*args, root=root))[1]), dict(ITEMS)[choice])
    elif choice == "service":
        service(ui, root)
    elif choice == "log":
        if has_service():
            in_terminal(ui, ["journalctl", "-u", "magnetifier", "-f", "-n", "50"],
                        "The service's log (Ctrl+C returns to the menu):")
        else:
            ui.msg("There is no service, so no journal: a run started from this menu writes to the terminal.")
    elif choice == "edit":
        editor = os.environ.get("VISUAL") or os.environ.get("EDITOR") or "nano"
        in_terminal(ui, [*editor.split(), str(root / "rules.toml")], "")
        code, out = capture(mg("check", root=root))
        ui.text(("rules.toml is fine; a running magnetifier takes it up by itself.\n\n" if code == 0 else
                 "rules.toml has a problem; a running magnetifier keeps the last good one until it is fixed.\n\n")
                + out, "check")
    elif choice == "backup":
        ui.text(capture(mg("backup", root=root), timeout=3600)[1], "backup")
    elif choice == "transmission":
        ui.text(capture(mg("transmission", "status", root=root))[1], "transmission status")
    elif choice == "check":
        ui.text(capture(mg("check", root=root))[1], "check")
    elif choice == "tunnel":
        ui.msg(tunnel_text(root))
    return True


def service(ui: UI, root: Path) -> None:
    if not has_service():
        if ui.yesno("There is no service. Run magnetifier in this terminal now? Ctrl+C stops it in order and "
                    "returns to the menu."):
            dry = ui.yesno("Crawl only (nothing is downloaded)?", default=False)
            in_terminal(ui, mg("run", *(["--dry-run"] if dry else []), root=root),
                        "magnetifier runs; Ctrl+C stops it and returns to the menu.")
        return
    _, active = capture(["systemctl", "is-active", "magnetifier"])
    what = ui.menu(f"The service is {active}.", [("start", "Start"), ("stop", "Stop (in order; up to 90 seconds)"),
                                                 ("restart", "Restart")], "stop" if active == "active" else "start")
    if what:
        in_terminal(ui, ["sudo", "systemctl", what, "magnetifier"], f"sudo systemctl {what} magnetifier")
        ui.text(status_text(root), "Status")


def main(argv: list[str] | None = None) -> int:
    ui = UI("magnetifier")
    choice = "status"
    try:
        while True:
            got = ui.menu(f"magnetifier in {ROOT}", ITEMS, choice, cancel="Quit")
            if got is None or not act(ui, got, ROOT):
                break
            choice = got
    except (Cancelled, KeyboardInterrupt):
        pass
    if ui.dialogs:
        subprocess.run(["clear"])
    return 0


if __name__ == "__main__":
    sys.exit(main())
