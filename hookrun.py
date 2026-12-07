"""Hooks: the user's own programs, run at three points with JSON on stdin.
magnetifier never judges content itself; hooks do.

    before_download   a rule wants a torrent; runs before anything is sent
    after_download    the wanted files are complete; runs before they move
    after_move        the files have moved; logged only

The verdict is the exit code:

    0    yes   (download it / keep it)
    10   no    (skip it; after a download: remove it with its data)
    20   ask   (put it in the queue on the page, with the hook's note)

Anything else, a timeout or a program that does not start is an error, and
[hooks] on_error decides (ask, skip or allow). The codes are 10 and 20, not
1 and 2, so that a crash (Python exits with 1, a usage error with 2) is never
read as a verdict.

A hook may print one JSON object on stdout: {"note": "...", "wanted": [i, ...]}.
The note is stored and shown on the page; wanted (indices into
torrent.files) narrows the file selection of a before_download yes. Neither
overrides the exit code. A hook runs without a shell, with a small
environment, in the folder of rules.toml, one at a time; on a timeout it is
stopped together with every process it started.
"""
from __future__ import annotations

import json
import os
import queue
import signal
import subprocess
import sys
import threading
import time
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Callable

from matching import Rule, Torrent, check_files, extension, is_padding

HOOK_POINTS = ("before_download", "after_download", "after_move")
VERDICTS = {0: "yes", 10: "no", 20: "ask"}
ON_ERROR = {"ask": "ask", "skip": "no", "allow": "yes"}
STDOUT_CAP = 64 * 1024
STDERR_KEEP = 2000
NOTE_CAP = 500
# What a hook's environment keeps; everything else (keys, tokens) stays out unless pass_env names it.
KEEP_ENV = {"PATH", "PATHEXT", "SYSTEMROOT", "SYSTEMDRIVE", "WINDIR", "COMSPEC", "TEMP", "TMP", "TMPDIR",
            "HOME", "USERPROFILE", "APPDATA", "LOCALAPPDATA", "LANG", "LC_ALL", "LC_CTYPE", "TZ"}


@dataclass
class HookResult:
    hook: str
    argv: list[str]
    code: int | None = None        # None: it did not finish (timeout, did not start)
    verdict: str = ""              # yes | no | ask: what the hook said, or what on_error made of an error
    note: str = ""
    wanted: list[int] | None = None
    duration: float = 0.0
    error: str = ""                # set when the verdict came from on_error
    stderr: str = ""               # the end of stderr (the log keeps it on errors)
    problem: str = ""              # something wrong with stdout that did not change the verdict
    dry_run: bool = False

    @property
    def acted(self) -> str:
        """What magnetifier does: the verdict, or yes in a dry run."""
        return "yes" if self.dry_run else self.verdict

    def summary(self) -> dict:
        d = asdict(self)
        d["acted"] = self.acted
        return d


def hook_argv(hook: str, rule: Rule | None, hooks_cfg: dict) -> list[str]:
    """The rule's own command for this hook if it sets one ([] switches the hook
    off for that rule), else the one in [hooks]."""
    own = getattr(rule, hook, None) if rule is not None else None
    return [str(a) for a in (own if own is not None else hooks_cfg.get(hook) or [])]


def resolve_argv(argv: list[str], cfg_dir: str | Path) -> list[str]:
    """python and python3 become the interpreter that runs magnetifier (its
    virtual environment), so one rules.toml works on Linux and Windows; a
    relative program path is taken from the folder of rules.toml."""
    out = [str(a) for a in argv]
    if out and out[0] in ("python", "python3"):
        out[0] = sys.executable
    elif out and ("/" in out[0] or "\\" in out[0]) and not Path(out[0]).is_absolute():
        out[0] = str(Path(cfg_dir) / out[0])
    return out


def hook_env(hook: str, cfg_dir: str | Path, pass_env=()) -> dict:
    passed = {p.upper() for p in pass_env or []}
    env = {k: v for k, v in os.environ.items() if k.upper() in KEEP_ENV or k.upper() in passed}
    env.update({"MAGNETIFIER_HOOK": hook, "MAGNETIFIER_CONFIG_DIR": str(cfg_dir),
                "PYTHONIOENCODING": "utf-8", "PYTHONUTF8": "1"})
    return env


def kill_tree(proc: subprocess.Popen) -> None:
    """Stops a hook and every process it started (each hook runs in a process
    group of its own, so a model server it spawned does not outlive it)."""
    try:
        if os.name == "nt":
            subprocess.run(["taskkill", "/T", "/F", "/PID", str(proc.pid)], capture_output=True, timeout=30)
        else:
            os.killpg(proc.pid, signal.SIGKILL)
    except (OSError, subprocess.SubprocessError):
        pass
    try:
        proc.kill()
    except OSError:
        pass


def _parse_stdout(text: str) -> tuple[dict | None, str]:
    """The JSON object a hook printed: the whole output, else its last line."""
    text = text.strip()
    if not text:
        return None, ""
    for candidate in (text, text.splitlines()[-1].strip()):
        try:
            obj = json.loads(candidate)
        except ValueError:
            continue
        if isinstance(obj, dict):
            return obj, ""
    return None, "stdout is not a JSON object; ignored"


def run_hook(hook: str, argv: list[str], payload: dict, timeout: float, cfg_dir: str | Path,
             on_error: str = "ask", pass_env=(), dry_run: bool = False) -> HookResult:
    """Runs one hook to its end or its timeout. Never raises."""
    argv = resolve_argv(argv, cfg_dir)
    res = HookResult(hook, argv, dry_run=dry_run)
    start = time.monotonic()
    out = err = b""
    kw: dict = {}
    if os.name == "nt":
        kw["creationflags"] = subprocess.CREATE_NEW_PROCESS_GROUP | getattr(subprocess, "CREATE_NO_WINDOW", 0)
    else:
        kw["start_new_session"] = True
    try:
        proc = subprocess.Popen(argv, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                cwd=str(cfg_dir), env=hook_env(hook, cfg_dir, pass_env), **kw)
    except (OSError, ValueError) as e:
        res.error = f"did not start: {e}"
    else:
        data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        try:
            out, err = proc.communicate(data, timeout=timeout)
            res.code = proc.returncode
        except subprocess.TimeoutExpired:
            kill_tree(proc)
            try:
                out, err = proc.communicate(timeout=10)
            except (subprocess.TimeoutExpired, ValueError, OSError):
                out, err = b"", b""
            res.error = f"no answer within {timeout:g} s; stopped it and everything it started"
    res.duration = round(time.monotonic() - start, 3)
    res.stderr = err.decode("utf-8", "replace")[-STDERR_KEEP:].strip()
    obj, res.problem = _parse_stdout(out[:STDOUT_CAP].decode("utf-8", "replace"))
    if obj:
        if isinstance(obj.get("note"), str):
            res.note = obj["note"].strip()[:NOTE_CAP]
        w = obj.get("wanted")
        if isinstance(w, list) and all(isinstance(i, int) and not isinstance(i, bool) for i in w):
            res.wanted = sorted(set(w))
        elif w is not None:
            res.problem = "wanted is not a list of file indices; ignored"
    if res.error == "" and res.code in VERDICTS:
        res.verdict = VERDICTS[res.code]
    else:
        if not res.error:
            res.error = f"exit code {res.code} (0 yes, 10 no, 20 ask)"
        res.verdict = ON_ERROR.get(on_error, "ask")
    return res


def make_payload(hook: str, torrent: Torrent, rule: Rule | None, blacklist=None, *, version: str = "",
                 seen_at: int | None = None, decision: str | None = None, wanted: list[int] | None = None,
                 paths: dict | None = None, extra: dict | None = None) -> dict:
    """What a hook gets on stdin. Fields are only ever added, never renamed.
    File indices are positions in torrent.files (padding files are left out of
    the list but keep their positions)."""
    if wanted is None and rule is not None and torrent.files_known:
        fc = check_files(rule, torrent.files, blacklist)
        wanted = fc.wanted
    ws = set(wanted or [])
    out = {
        "hook": hook,
        "magnetifier": {"version": version},
        "torrent": {"infohash": torrent.infohash, "name": torrent.name, "size": torrent.total_size(),
                    "files_known": torrent.files_known,
                    "files": [{"index": i, "path": p, "size": s, "type": extension(p), "wanted": i in ws}
                              for i, (p, s) in enumerate(torrent.files) if not is_padding(p)]},
        "rule": {"name": rule.name, "label": rule.label, "action": rule.action} if rule is not None else None,
        "match": {"wanted": sorted(ws)},
        "store": {"seen_at": seen_at, "decision": decision},
    }
    if paths is not None:
        out["paths"] = paths
    out.update(extra or {})
    return out


class HookWorker:
    """Runs hooks one at a time on a thread of their own, so that a slow hook
    (a model taking a minute) never holds the engine's lock. The thread starts
    with the first job; results go to on_done(key, HookResult)."""

    def __init__(self, on_done: Callable[[str, HookResult], None], log: Callable[..., None] | None = None):
        self.on_done = on_done
        self.log = log
        self.q: queue.Queue = queue.Queue()
        self.busy: str | None = None
        self.outstanding = 0
        self._lock = threading.Lock()
        self.thread: threading.Thread | None = None

    def submit(self, key: str, fn: Callable[[], HookResult]) -> None:
        with self._lock:
            self.outstanding += 1
            if self.thread is None:
                self.thread = threading.Thread(target=self._run, name="hooks", daemon=True)
                self.thread.start()
        self.q.put((key, fn))

    def pending(self) -> int:
        with self._lock:
            return self.outstanding

    def wait(self, timeout: float) -> bool:
        """Waits until every job submitted so far has been delivered."""
        deadline = time.monotonic() + timeout
        while self.pending() and time.monotonic() < deadline:
            time.sleep(0.05)
        return not self.pending()

    def _run(self) -> None:
        while True:
            key, fn = self.q.get()
            self.busy = key
            try:
                res = fn()
                self.on_done(key, res)
            except Exception as e:  # noqa: BLE001
                if self.log:
                    self.log("error", where="hooks", hash=key, error=f"{type(e).__name__}: {e}")
            finally:
                self.busy = None
                with self._lock:
                    self.outstanding -= 1
