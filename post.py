"""Post-processing: when a download is done, move the wanted files where they
belong (each file by its type, or the whole torrent folder as it is), extract
archives, remove the torrent from Transmission and delete what it left in
the staging folder.

Every step is tried once. An archive that will not extract with the one or
two methods available is left as it is and noted (what it partly wrote into
its own new folder is removed); nothing is retried later.
Archives are extracted one at a time, the smallest first, each deleted as
soon as it has extracted; the archives one of them unpacked are extracted
too, right after it (two levels; an archive found deeper stays a file).
Only paths inside the staging folder are ever deleted, apart from archives
that have been extracted.

Two hooks run here (see hookrun.py): after_download before anything moves
(no: the torrent is removed with its data), after_move when the files have
moved (logged only).
"""
from __future__ import annotations

import os
import queue
import re
import shutil
import subprocess
import sys
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable

from hookrun import HookResult, hook_argv, make_payload, run_hook
from matching import Rule, Torrent, ext_matches
from transmission import Transmission, TransmissionError

_PART_RAR = re.compile(r"^(?P<stem>.+)\.part(?P<n>\d+)\.rar$", re.I)
_RNN = re.compile(r"^(?P<stem>.+)\.r\d\d$", re.I)
_SEVEN_PART = re.compile(r"^(?P<stem>.+)\.7z\.(?P<n>\d{3})$", re.I)
_ZIP_PART = re.compile(r"^(?P<stem>.+)\.z\d\d$", re.I)
_TAR = re.compile(r"^(?P<stem>.+?)\.(tar|tar\.gz|tgz|tar\.bz2|tbz2|tar\.xz|txz|tar\.zst)$", re.I)


def archive_kind(name: str) -> tuple[str | None, bool, str]:
    """(kind, is_first_part, stem) for zip / tar / rar / 7z names, else (None, False, "")."""
    base = name.rsplit("/", 1)[-1]
    low = base.lower()
    m = _PART_RAR.match(base)
    if m:
        return "rar", int(m.group("n")) == 1, m.group("stem")
    if _RNN.match(base):
        return "rar", False, _RNN.match(base).group("stem")
    if low.endswith(".rar"):
        return "rar", True, base[:-4]
    m = _SEVEN_PART.match(base)
    if m:
        return "7z", int(m.group("n")) == 1, m.group("stem")
    if low.endswith(".7z"):
        return "7z", True, base[:-3]
    if _ZIP_PART.match(base):
        return "zip", False, _ZIP_PART.match(base).group("stem")
    if low.endswith(".zip"):
        return "zip", True, base[:-4]
    m = _TAR.match(base)
    if m:
        return "tar", True, m.group("stem")
    return None, False, ""


def companion_parts(path: Path) -> list[Path]:
    """The other parts of a multi-part archive next to `path` (existing files)."""
    kind, _, stem = archive_kind(path.name)
    if not kind or not path.parent.is_dir():
        return []
    out = []
    for p in path.parent.iterdir():
        if p == path or not p.is_file():
            continue
        k2, _, stem2 = archive_kind(p.name)
        if k2 == kind and stem2.lower() == stem.lower():
            out.append(p)
    return out


def find_tool(*names: str) -> str | None:
    for n in names:
        p = shutil.which(n)
        if p:
            return p
    return None


def extract_archive(path: Path, into: Path, timeout: float) -> tuple[bool, str, str]:
    """Tries the one or two methods that fit the archive, each once.
    Returns (ok, method, error)."""
    kind, first, _ = archive_kind(path.name)
    if not kind:
        return False, "", "not an archive"
    if not first:
        return False, "", "not the first part"
    py = sys.executable
    seven = find_tool("7z", "7zz", "7za")
    unrar = find_tool("unrar")
    seven_cmd = [seven, "x", "-y", "-p", f"-o{into}", str(path)] if seven else None
    methods: list[tuple[str, list[str] | None]] = []
    if kind == "zip":
        methods = [("zipfile", [py, "-m", "zipfile", "-e", str(path), str(into)]), ("7z", seven_cmd)]
    elif kind == "tar":
        methods = [("tarfile", [py, "-m", "tarfile", "-e", str(path), str(into)]), ("7z", seven_cmd)]
    elif kind == "rar":
        methods = [("unrar", [unrar, "x", "-y", "-o+", "-p-", str(path), str(into) + os.sep] if unrar else None),
                   ("7z", seven_cmd)]
    elif kind == "7z":
        methods = [("7z", seven_cmd)]
    methods = [(name, cmd) for name, cmd in methods if cmd]
    if not methods:
        return False, "", f"no tool for {kind} archives (install p7zip / unrar)"
    created = not into.exists()
    into.mkdir(parents=True, exist_ok=True)
    last = ""
    for name, cmd in methods:
        try:
            r = subprocess.run(cmd, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                               timeout=timeout)
        except subprocess.TimeoutExpired:
            last = f"{name}: timed out after {int(timeout)}s"
            continue
        except OSError as e:
            last = f"{name}: {e}"
            continue
        if r.returncode == 0:
            return True, name, ""
        tail = r.stdout.decode("utf-8", "replace").strip().splitlines()[-3:]
        last = f"{name}: exit {r.returncode}: {' | '.join(t.strip() for t in tail)}"
    if created:
        # the folder this call made, with whatever a failed extraction left in it (on a full disk
        # that is space the next archive needs); the archive itself stays as it is
        shutil.rmtree(into, ignore_errors=True)
    return False, "", last


def unique_path(target: Path, policy: str) -> Path | None:
    """Where to put a file when the target may exist. None = skip it."""
    if not target.exists():
        return target
    if policy == "skip":
        return None
    if policy == "overwrite":
        if target.is_dir() and not target.is_symlink():
            shutil.rmtree(target)
        else:
            target.unlink()
        return target
    stem, suffix = target.stem, target.suffix
    if target.is_dir():
        stem, suffix = target.name, ""
    for n in range(2, 1000):
        cand = target.with_name(f"{stem} ({n}){suffix}")
        if not cand.exists():
            return cand
    raise OSError(f"no free name for {target}")


def route_dir(path: str, routes: list[dict], default: str) -> str:
    for r in routes or []:
        if ext_matches(path, r.get("types") or []):
            return str(r.get("dir") or default)
    return default


def local_path(remote_dir: str, staging_remote: str, staging_local: str) -> Path:
    """Transmission's download folder as magnetifier sees it."""
    remote_dir = str(remote_dir or "")
    if staging_remote and staging_local:
        base = staging_remote.rstrip("/\\")
        if remote_dir == base or remote_dir.startswith(base + "/") or remote_dir.startswith(base + "\\"):
            rel = remote_dir[len(base):].lstrip("/\\")
            return Path(staging_local) / rel if rel else Path(staging_local)
    return Path(remote_dir)


@dataclass
class PostJob:
    infohash: str
    name: str
    tr_id: int
    rule: Rule | None
    files: list[tuple[str, int]]       # Transmission's file names, relative to download_dir
    wanted: list[int]
    download_dir: str                  # as Transmission reports it
    submitted_at: float = field(default_factory=time.time)


def from_config_dir(p: str, cfg_dir: str) -> str:
    """A folder from rules.toml as magnetifier uses it: a relative one is taken from
    the folder of rules.toml, like every path there, not from wherever run started."""
    if not p or not cfg_dir or Path(p).is_absolute():
        return p
    return str((Path(cfg_dir) / p).resolve())


def _effective(job: PostJob, downloads: dict, cfg_dir: str = "") -> dict:
    r = job.rule
    routes = list((r.routes if r else []) or []) + list(downloads.get("routes") or [])
    return {
        "mode": (r.move if r and r.move else str(downloads.get("move") or "by_type")),
        "destination": from_config_dir(r.destination if r and r.destination
                                       else str(downloads.get("destination") or ""), cfg_dir),
        "routes": [dict(x, dir=from_config_dir(str(x.get("dir") or ""), cfg_dir)) for x in routes],
        "keep_structure": (r.keep_structure if r and r.keep_structure is not None
                           else bool(downloads.get("keep_structure", False))),
        "extract": (r.extract if r and r.extract is not None else bool(downloads.get("extract", True))),
        "extract_into_folder": bool(downloads.get("extract_into_folder", True)),
        "extract_timeout": float(downloads.get("extract_timeout", 1800)),
        "delete_archives": bool(downloads.get("delete_archives", True)),
        "on_collision": str(downloads.get("on_collision") or "rename"),
    }


def archive_size(path: Path) -> int:
    """What an archive takes on disk, all its parts together."""
    total = 0
    for p in [path, *companion_parts(path)]:
        try:
            total += p.stat().st_size
        except OSError:
            pass
    return total


NESTED_LEVELS = 2      # a torrent's archives, and the archives they unpack; one found deeper stays a file


def _files_under(folder: Path) -> set[Path]:
    """The regular files under a folder (none if it isn't there); links are not followed or listed."""
    out = set()
    if folder.is_dir() and not folder.is_symlink():
        for d, _, fs in os.walk(folder, followlinks=False):
            out.update(p for p in (Path(d) / f for f in fs) if p.is_file() and not p.is_symlink())
    return out


def _extract_moved(targets: list[Path], eff: dict, res: dict, level: int = 1) -> None:
    """Extracts the archives among `targets` one at a time, the smallest first
    (all its parts counted), and deletes each with its parts as soon as it has
    extracted, so a nearly full disk unpacks as many as it can. One that fails
    is left as it is; the others are still tried. The archives that one
    unpacked are extracted the same way right after it (level 2), before the
    next of the torrent's own; an archive inside those is left as a file."""
    firsts = []
    for target in targets:
        if target.is_file() and not target.is_symlink():
            kind, first, stem = archive_kind(target.name)
            if kind and first:
                firsts.append((archive_size(target), str(target), target, stem))
    for _, _, target, stem in sorted(firsts):
        if not target.is_file():        # deleted with another archive's parts
            continue
        into = target.parent / stem if eff["extract_into_folder"] else target.parent
        before = _files_under(into) if level < NESTED_LEVELS else set()
        ok, method, err = extract_archive(target, into, eff["extract_timeout"])
        if ok:
            res["extracted"].append({"archive": str(target), "into": str(into), "method": method, "level": level})
            if eff["delete_archives"]:
                for p in [target, *companion_parts(target)]:
                    try:
                        p.unlink()
                        res["deleted"].append(str(p))
                    except OSError as e:
                        res["errors"].append(f"delete {p.name}: {e}")
            if level < NESTED_LEVELS:
                _extract_moved(sorted(_files_under(into) - before), eff, res, level + 1)
        else:
            res["errors"].append(f"extract {target.name}: {err} (left as it is)")


def _post_hook(name: str, job: PostJob, hooks: dict | None, cfg_dir: str, version: str, paths: dict,
               res: dict, log: Callable[..., None] | None) -> HookResult | None:
    argv = hook_argv(name, job.rule, hooks or {})
    if not argv:
        return None
    payload = make_payload(name, Torrent(job.infohash, job.name, job.files), job.rule, version=version,
                           wanted=job.wanted, paths=paths)
    r = run_hook(name, argv, payload, float(hooks.get("timeout") or 120), cfg_dir or ".",
                 str(hooks.get("on_error") or "ask"), hooks.get("pass_env") or [], bool(hooks.get("dry_run")))
    res.setdefault("hooks", []).append({k: v for k, v in r.summary().items()
                                        if k in ("hook", "code", "verdict", "acted", "note", "error", "duration")})
    if log:
        log("hook", hook=name, hash=job.infohash, name=job.name, code=r.code, verdict=r.verdict, acted=r.acted,
            duration=r.duration, note=r.note or None, error=r.error or None,
            stderr=(r.stderr or None) if r.error else None, problem=r.problem or None, dry_run=r.dry_run)
    return r


def run_job(job: PostJob, downloads: dict, transmission: dict, tr: Transmission | None,
            log: Callable[..., None] | None = None, hooks: dict | None = None, cfg_dir: str = "",
            version: str = "") -> dict:
    """Runs the after_download hook, moves, extracts, cleans, runs the after_move
    hook. Returns a result dict that the store keeps."""
    eff = _effective(job, downloads, cfg_dir)
    res: dict = {"ok": False, "mode": eff["mode"], "moved": [], "extracted": [], "deleted": [], "errors": [],
                 "removed": False, "cleaned": False, "note": "", "started": int(time.time())}
    staging = local_path(job.download_dir, transmission.get("staging_dir", ""),
                         from_config_dir(transmission.get("staging_dir_local", ""), cfg_dir))
    files = [str(staging / job.files[i][0]) for i in job.wanted if 0 <= i < len(job.files)]
    r = _post_hook("after_download", job, hooks, cfg_dir, version, {"staging": str(staging), "files": files}, res, log)
    if r is not None and r.acted == "no":
        res.update(rejected=True, note=f"hook: {r.note or r.error or 'no'}")
        if tr is not None:
            try:
                tr.remove([job.tr_id], delete_data=True)
                res["removed"] = True
            except TransmissionError as e:
                res["errors"].append(f"transmission remove: {e}")
        return res
    _move_and_clean(job, eff, staging, tr, res, log)
    if r is not None and r.acted == "ask":
        res["note"] = "; ".join(x for x in (f"hook unsure, kept: {r.note or r.error}", res["note"]) if x)
    if res["moved"]:
        _post_hook("after_move", job, hooks, cfg_dir, version,
                   {"moved": list(res["moved"]), "extracted": [x["into"] for x in res["extracted"]]}, res, log)
    return res


def _move_and_clean(job: PostJob, eff: dict, staging: Path, tr: Transmission | None, res: dict,
                    log: Callable[..., None] | None) -> dict:
    if eff["mode"] == "none" or not eff["destination"]:
        res["ok"] = True
        res["note"] = "left in Transmission (no destination)" if eff["mode"] != "none" else "left in Transmission"
        return res
    if not job.files:
        res["errors"].append("no file list")
        return res
    if not staging.is_dir():
        res["errors"].append(f"staging folder not found here: {staging}")
        return res
    top_name = job.files[0][0].split("/", 1)[0]
    top = staging / top_name
    try:
        if top.resolve().parent != staging.resolve() or not top_name or top_name in (".", ".."):
            res["errors"].append(f"refusing to touch {top}")
            return res
    except OSError as e:
        res["errors"].append(f"cannot resolve {top}: {e}")
        return res
    if not top.exists():
        res["errors"].append(f"nothing at {top}")
        return res
    dest = Path(eff["destination"])
    try:
        if dest.resolve() == staging.resolve():
            res["errors"].append("destination is the staging folder")
            return res
    except OSError:
        pass

    def remove_from_transmission(delete_data: bool) -> None:
        if tr is None:
            return
        try:
            tr.remove([job.tr_id], delete_data=delete_data)
            res["removed"] = True
        except TransmissionError as e:
            res["errors"].append(f"transmission remove: {e}")

    if eff["mode"] == "all":
        try:
            dest.mkdir(parents=True, exist_ok=True)
            target = unique_path(dest / top.name, eff["on_collision"])
            if target is None:
                res["errors"].append(f"{dest / top.name} exists; skipped")
                return res
            shutil.move(str(top), str(target))
            res["moved"].append(str(target))
        except OSError as e:
            res["errors"].append(f"move {top.name}: {e}")
            return res
        if eff["extract"]:
            found = [target] if target.is_file() else [Path(d) / f for d, _, fs in os.walk(target) for f in fs]
            _extract_moved(found, eff, res)
        remove_from_transmission(delete_data=False)
        res["ok"] = True
        res["cleaned"] = not top.exists()
        return res

    # by type
    targets: list[Path] = []
    all_moved = True
    for i in job.wanted:
        if i < 0 or i >= len(job.files):
            continue
        path, _ = job.files[i]
        src = staging / path
        if not src.is_file():
            res["errors"].append(f"missing: {path}" + (" (still .part)" if src.with_name(src.name + ".part").exists() else ""))
            all_moved = False
            continue
        ddir = Path(route_dir(path, eff["routes"], eff["destination"]))
        rel = Path(path) if eff["keep_structure"] else Path(Path(path).name)
        try:
            target = unique_path(ddir / rel, eff["on_collision"])
            if target is None:
                res["errors"].append(f"{ddir / rel} exists; skipped")
                all_moved = False
                continue
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.move(str(src), str(target))
            res["moved"].append(str(target))
            targets.append(target)
        except OSError as e:
            res["errors"].append(f"move {path}: {e}")
            all_moved = False
    if eff["extract"]:
        _extract_moved(targets, eff, res)
    if all_moved:
        remove_from_transmission(delete_data=True)
        try:
            if top.exists():
                if top.is_dir() and not top.is_symlink():
                    shutil.rmtree(top)
                else:
                    top.unlink()
            res["cleaned"] = True
        except OSError as e:
            res["errors"].append(f"clean up {top.name}: {e}")
        res["ok"] = True
    else:
        res["note"] = "some files could not be moved; the torrent and its folder are left as they are"
    if log:
        log("post", hash=job.infohash, name=job.name, ok=res["ok"], moved=len(res["moved"]),
            extracted=len(res["extracted"]), errors=res["errors"][:5])
    return res


class PostWorker:
    """Runs post-processing jobs one at a time in a thread."""

    def __init__(self, tr: Transmission | None, log: Callable[..., None] | None,
                 on_done: Callable[[PostJob, dict], None], version: str = ""):
        self.tr = tr
        self.log = log
        self.on_done = on_done
        self.version = version
        self.q: queue.Queue = queue.Queue()
        self.busy: str | None = None
        self.done = 0
        self.thread = threading.Thread(target=self._run, name="post", daemon=True)

    def start(self) -> None:
        self.thread.start()

    def submit(self, job: PostJob, downloads: dict, transmission: dict, hooks: dict | None = None,
               cfg_dir: str = "") -> None:
        self.q.put((job, dict(downloads), dict(transmission), dict(hooks or {}), cfg_dir))

    def pending(self) -> int:
        return self.q.qsize() + (1 if self.busy else 0)

    def _run(self) -> None:
        while True:
            job, downloads, transmission, hooks, cfg_dir = self.q.get()
            self.busy = job.infohash
            try:
                res = run_job(job, downloads, transmission, self.tr, self.log, hooks, cfg_dir, self.version)
            except Exception as e:  # noqa: BLE001
                res = {"ok": False, "errors": [f"{type(e).__name__}: {e}"], "moved": [], "extracted": [],
                       "deleted": [], "removed": False, "cleaned": False, "note": "", "mode": ""}
            self.busy = None
            self.done += 1
            try:
                self.on_done(job, res)
            except Exception as e:  # noqa: BLE001
                if self.log:
                    self.log("error", where="post-done", error=f"{type(e).__name__}: {e}")
