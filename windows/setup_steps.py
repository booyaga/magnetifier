"""setup_steps.py: what the Windows setup does after it has copied the files,
and before the uninstaller removes them. The setup (windows/magnetifier.iss)
runs it with the Python it brings, so these steps are Python and tested:

    python windows/setup_steps.py finish [--web HOST:PORT] [--autostart on|off|keep] [--path on|off]
    python windows/setup_steps.py uninstall

finish:    removes the files an older version had and this one does not (the
           list of files of each version is .package-files; the setup renames
           the old one to .package-files.old before it copies), makes
           rules.toml from rules.example.toml when there is none, and sets
           "Start with Windows" and the `magnetifier` command on PATH.
uninstall: removes those two again, and the __pycache__ folders Python wrote
           next to the program's own files.

Everything else is the user's and stays: rules.toml, the store, the logs,
transmission/config and the downloads (the uninstaller asks about them).
"""
from __future__ import annotations

import argparse
import ctypes
import ntpath
import os
import shutil
import sys
import time
from pathlib import Path, PurePosixPath

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
for p in (str(ROOT), str(HERE)):
    if p not in sys.path:
        sys.path.insert(0, p)

import traycore as tc  # noqa: E402

MANIFEST = ".package-files"
OLD_MANIFEST = ".package-files.old"
ENV_KEY = "Environment"
DESTINATION = "library"       # where finished downloads go in a new setup, next to rules.toml


def say(root: Path, text: str) -> None:
    line = f"{time.strftime('%Y-%m-%d %H:%M:%S')} {text}\n"
    try:
        with open(root / "setup.log", "a", encoding="utf-8") as f:
            f.write(line)
    except OSError:
        pass
    print(text, flush=True)


# --------------------------------------------------------------------------
# The program's files
# --------------------------------------------------------------------------

def read_manifest(path: Path) -> set[str]:
    """The relative paths in a .package-files; anything that would leave the folder is dropped."""
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except OSError:
        return set()
    out = set()
    for line in lines:
        p = PurePosixPath(line.strip())
        if not line.strip() or p.is_absolute() or ".." in p.parts or ":" in line:
            continue
        out.add(str(p))
    return out


def remove_dropped(root: Path, old: set[str], new: set[str]) -> list[str]:
    """Deletes the files of the old version that the new one does not have, then
    the folders that left empty (never root itself)."""
    removed = []
    for rel in sorted(old - new):
        f = root / rel
        if f.is_file() or f.is_symlink():
            try:
                f.unlink()
                removed.append(rel)
            except OSError:
                continue
            parent = f.parent
            while parent != root and root in parent.parents:
                try:
                    parent.rmdir()          # only when empty
                except OSError:
                    break
                parent = parent.parent
    return removed


def package_dirs(files: set[str]) -> set[str]:
    return {str(PurePosixPath(f).parent) for f in files}


def remove_pycache(root: Path, files: set[str]) -> list[str]:
    """The __pycache__ folders in the program's own folders, not in the user's
    (a download may hold one of its own)."""
    removed = []
    for d in sorted(package_dirs(files)):
        cache = root / d / "__pycache__"
        if cache.is_dir():
            shutil.rmtree(cache, ignore_errors=True)
            removed.append(str(PurePosixPath(d) / "__pycache__"))
    return removed


# --------------------------------------------------------------------------
# rules.toml
# --------------------------------------------------------------------------

def new_settings(root: Path, web: str | None) -> bool:
    """rules.toml from rules.example.toml when there is none: magnetifier's own
    Transmission (as in the example), the page on web, and finished downloads
    into library/. An existing rules.toml is left as it is."""
    target = root / "rules.toml"
    if target.exists():
        return False
    import config
    shutil.copyfile(root / "rules.example.toml", target)
    cfg = config.load_config(target)
    if web is not None:
        cfg.magnetifier["web"] = web
    cfg.transmission["own"] = True
    cfg.downloads["destination"] = DESTINATION
    config.save_config(cfg)
    return True


# --------------------------------------------------------------------------
# The `magnetifier` command on PATH (the user's PATH, in HKCU\Environment)
# --------------------------------------------------------------------------

def _norm(p: str) -> str:
    """A PATH entry as Windows compares it (ntpath, so the tests agree on Linux)."""
    return ntpath.normcase(ntpath.normpath(ntpath.expandvars(p.strip().strip('"')))) if p.strip() else ""


def path_entries(value: str) -> list[str]:
    return [e for e in value.split(";") if e.strip()]


def with_folder(value: str, folder: str, on: bool) -> str:
    """value (a PATH) with folder added at the end, or every copy of it taken out."""
    kept = [e for e in path_entries(value) if _norm(e) != _norm(folder)]
    if on:
        kept.append(folder)
    return ";".join(kept)


def set_path(on: bool, folder: Path, key: str = ENV_KEY, name: str = "Path") -> bool:
    """Adds folder to (or takes it out of) the user's PATH. True when that changed it."""
    import winreg
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, key) as k:
            value, kind = winreg.QueryValueEx(k, name)
    except OSError:
        value, kind = "", winreg.REG_EXPAND_SZ
    if on == any(_norm(e) == _norm(str(folder)) for e in path_entries(value)):
        return False                        # already as asked
    new = with_folder(value, str(folder), on)
    with winreg.CreateKeyEx(winreg.HKEY_CURRENT_USER, key, 0, winreg.KEY_SET_VALUE) as k:
        if new:
            winreg.SetValueEx(k, name, 0, kind if kind in (winreg.REG_SZ, winreg.REG_EXPAND_SZ)
                              else winreg.REG_EXPAND_SZ, new)
        else:
            try:
                winreg.DeleteValue(k, name)
            except OSError:
                pass
    if key == ENV_KEY:
        _environment_changed()
    return True


def _environment_changed() -> None:
    """Tells running programs (Explorer) that the environment changed, so a new terminal sees PATH."""
    HWND_BROADCAST, WM_SETTINGCHANGE, SMTO_ABORTIFHUNG = 0xFFFF, 0x001A, 0x0002
    try:
        from ctypes import wintypes
        f = ctypes.WinDLL("user32").SendMessageTimeoutW
        f.argtypes = [wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPCWSTR, wintypes.UINT,
                      wintypes.UINT, ctypes.POINTER(ctypes.c_size_t)]
        f.restype = ctypes.c_ssize_t
        f(HWND_BROADCAST, WM_SETTINGCHANGE, 0, "Environment", SMTO_ABORTIFHUNG, 3000,
          ctypes.byref(ctypes.c_size_t()))
    except (OSError, AttributeError):
        pass


# --------------------------------------------------------------------------
# The steps
# --------------------------------------------------------------------------

def finish(root: Path, web: str | None = None, autostart: str = "keep", path: str | None = None) -> int:
    new = read_manifest(root / MANIFEST)
    old_file = root / OLD_MANIFEST
    if old_file.exists():
        removed = remove_dropped(root, read_manifest(old_file), new)
        old_file.unlink()
        say(root, f"removed {len(removed)} file{'s' if len(removed) != 1 else ''} the older version had"
                  + (": " + ", ".join(removed) if removed else ""))
    if new_settings(root, web):
        say(root, f"rules.toml made from rules.example.toml (the page on {web or 'the default address'}, "
                  f"downloads into {DESTINATION})")
    if autostart in ("on", "off"):
        tc.set_autostart(autostart == "on", tc.launch_command(root))
        say(root, f"start with Windows: {autostart}")
    if path in ("on", "off"):
        set_path(path == "on", root / "bin")
        say(root, f"the magnetifier command on PATH: {path}")
    return 0


def uninstall(root: Path) -> int:
    launch = tc.launch_command(root)
    if tc.autostart_enabled(launch):          # only this copy's entry
        tc.set_autostart(False, launch)
        say(root, "start with Windows: off")
    if set_path(False, root / "bin"):
        say(root, "the magnetifier command taken off PATH")
    files = read_manifest(root / MANIFEST)
    removed = remove_pycache(root, files)
    if removed:
        say(root, f"removed {len(removed)} __pycache__ folder{'s' if len(removed) != 1 else ''}")
    return 0


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="setup_steps.py", description="the Windows setup's own steps")
    ap.add_argument("--root", default=str(ROOT), help=argparse.SUPPRESS)
    sub = ap.add_subparsers(dest="step", required=True)
    f = sub.add_parser("finish", help="after the files are copied")
    f.add_argument("--web", default=None, help="the page's address for a new rules.toml")
    f.add_argument("--autostart", choices=("on", "off", "keep"), default="keep")
    f.add_argument("--path", choices=("on", "off"), default=None)
    sub.add_parser("uninstall", help="before the files are removed")
    args = ap.parse_args(argv)
    root = Path(args.root).resolve()
    try:
        if args.step == "finish":
            return finish(root, args.web, args.autostart, args.path)
        return uninstall(root)
    except Exception as e:      # noqa: BLE001  (the setup shows the exit code; the reason goes to setup.log)
        say(root, f"{args.step} failed: {type(e).__name__}: {e}")
        return 1


if __name__ == "__main__":
    sys.exit(main())
