"""tui.py: questions and boxes in the terminal, for linux/setup.py and
linux/menu.py. With whiptail (on Debian and Ubuntu by default) they are
dialogs; without it, or with MAGNETIFIER_PLAIN=1, plain questions on the
terminal. Standard library only; whiptail runs as a separate program and
answers on stderr.
"""
from __future__ import annotations

import os
import shlex
import shutil
import subprocess
import sys
import tempfile
from typing import Callable, Iterable


class Cancelled(Exception):
    """Esc in a dialog, or the end of input in plain mode."""


class UI:
    def __init__(self, title: str = "magnetifier", whiptail: list[str] | None = None, plain: bool | None = None,
                 inp: Callable[[str], str] = input, out: Callable[[str], None] | None = None):
        if plain is None:
            plain = os.environ.get("MAGNETIFIER_PLAIN") == "1"
        if whiptail is None and not plain:
            found = shutil.which("whiptail")
            whiptail = [found] if found else None
        self.wt = None if plain else whiptail
        self.title = title
        self.inp = inp
        self.out = out or (lambda s: print(s, flush=True))

    @property
    def dialogs(self) -> bool:
        return self.wt is not None

    # -- whiptail ---------------------------------------------------------------

    @staticmethod
    def _screen() -> tuple[int, int]:
        cols, lines = shutil.get_terminal_size((80, 24))
        return cols, lines

    def _size(self, text: str, rows: int = 0) -> tuple[int, int]:
        """Height and width that fit the text and the terminal."""
        cols, lines = self._screen()
        w = max(40, min(78, cols - 4))
        inner = w - 4
        needed = sum(max(1, -(-len(line) // inner)) for line in text.split("\n"))
        return max(7, min(lines - 2, needed + rows + 6)), w

    def _run(self, box: str, text: str, after: Iterable[str] = (), opts: Iterable[str] = (),
             rows: int = 0) -> tuple[int, str]:
        h, w = self._size(text, rows)
        cmd = [*self.wt, "--title", self.title, *opts, box, text, str(h), str(w), *after]
        r = subprocess.run(cmd, stderr=subprocess.PIPE, text=True)
        return r.returncode, r.stderr.strip()

    def _list_height(self, text: str, n: int) -> int:
        h, _ = self._size(text, n)
        return max(1, min(n, h - 8))

    # -- plain --------------------------------------------------------------------

    def _ask(self, prompt: str) -> str:
        try:
            return self.inp(prompt)
        except EOFError:
            raise Cancelled() from None

    def _show(self, text: str) -> None:
        self.out("")
        self.out(f"== {self.title} ==")
        self.out(text)

    # -- the boxes ---------------------------------------------------------------

    def msg(self, text: str) -> None:
        """A message to read; long ones scroll."""
        if self.wt:
            _, lines = self._screen()
            opts = ["--scrolltext"] if text.count("\n") + 8 > lines else []
            rc, _ = self._run("--msgbox", text, opts=opts)
            if rc == 255:
                raise Cancelled()
            return
        self._show(text)
        self._ask("[Enter] ")

    def text(self, text: str, title: str | None = None) -> None:
        """Output of a command: always a scrolling box."""
        old = self.title
        if title:
            self.title = title
        try:
            if self.wt:
                _, lines = self._screen()
                h, w = lines - 2, max(40, min(100, self._screen()[0] - 4))
                with tempfile.NamedTemporaryFile("w", suffix=".txt", delete=False, encoding="utf-8") as f:
                    f.write(text if text.strip() else "(nothing)")
                try:
                    subprocess.run([*self.wt, "--title", self.title, "--scrolltext", "--textbox", f.name,
                                    str(max(7, h)), str(w)], stderr=subprocess.PIPE)
                finally:
                    os.unlink(f.name)
                return
            self._show(text if text.strip() else "(nothing)")
            self._ask("[Enter] ")
        finally:
            self.title = old

    def info(self, text: str) -> None:
        """A note that does not wait (while something works)."""
        if self.wt:
            h, w = self._size(text)
            subprocess.run([*self.wt, "--title", self.title, "--infobox", text, str(h), str(w)],
                           stderr=subprocess.DEVNULL)
            return
        self.out(text)

    def yesno(self, text: str, default: bool = True) -> bool:
        if self.wt:
            rc, _ = self._run("--yesno", text, opts=[] if default else ["--defaultno"])
            if rc == 255:
                raise Cancelled()
            return rc == 0
        self._show(text)
        while True:
            a = self._ask("[Y/n] " if default else "[y/N] ").strip().lower()
            if not a:
                return default
            if a in ("y", "yes", "j", "ja"):
                return True
            if a in ("n", "no", "nei"):
                return False

    def menu(self, text: str, items: list[tuple[str, str]], default: str | None = None,
             cancel: str = "Back") -> str | None:
        """One of the tags, or None for Back/Cancel."""
        if self.wt:
            after = [str(self._list_height(text, len(items)))]
            for tag, label in items:
                after += [tag, label]
            opts = ["--notags", "--cancel-button", cancel] + (["--default-item", default] if default else [])
            rc, got = self._run("--menu", text, after, opts, rows=len(items))
            return got if rc == 0 and got else None
        self._show(text)
        for i, (tag, label) in enumerate(items, 1):
            mark = "*" if tag == default else " "
            self.out(f" {mark}{i:2}. {label}")
        while True:
            a = self._ask(f"number (Enter = {'the one with *' if default else 'back'}, q = {cancel.lower()}): ")
            a = a.strip().lower()
            if not a:
                if default:
                    return default
                return None
            if a == "q":
                return None
            if a.isdigit() and 1 <= int(a) <= len(items):
                return items[int(a) - 1][0]

    def input(self, text: str, default: str = "") -> str | None:
        """The answer, or None for Cancel."""
        if self.wt:
            rc, got = self._run("--inputbox", text, [default])
            if rc == 255:
                raise Cancelled()
            return got if rc == 0 else None
        self._show(text)
        a = self._ask(f"[{default}]: " if default else ": ")
        return a.strip() or default

    def checklist(self, text: str, items: list[tuple[str, str, bool]]) -> list[str]:
        """The tags that are on."""
        if not items:
            return []
        if self.wt:
            after = [str(self._list_height(text, len(items)))]
            for tag, label, on in items:
                after += [tag, label, "ON" if on else "OFF"]
            rc, got = self._run("--checklist", text, after, ["--notags"], rows=len(items))
            if rc == 255:
                raise Cancelled()
            if rc != 0:
                return [t for t, _, on in items if on]
            return shlex.split(got)
        on = {t: o for t, _, o in items}
        while True:
            self._show(text)
            for i, (tag, label, _) in enumerate(items, 1):
                self.out(f"  [{'x' if on[tag] else ' '}] {i}. {label}")
            a = self._ask("numbers to switch (Enter = as shown): ").strip()
            if not a:
                return [t for t, _, _ in items if on[t]]
            for part in a.replace(",", " ").split():
                if part.isdigit() and 1 <= int(part) <= len(items):
                    t = items[int(part) - 1][0]
                    on[t] = not on[t]

    def gauge(self, text: str) -> "Gauge":
        return Gauge(self, text)


class Gauge:
    """A progress bar: with gauge.update(percent[, line]) inside `with ui.gauge(text) as gauge:`."""

    def __init__(self, ui: UI, text: str):
        self.ui, self.text, self.proc, self.shown = ui, text, None, -10

    def __enter__(self) -> "Gauge":
        if self.ui.wt:
            h, w = self.ui._size(self.text, 2)
            self.proc = subprocess.Popen([*self.ui.wt, "--title", self.ui.title, "--gauge", self.text, str(h), str(w),
                                          "0"], stdin=subprocess.PIPE, text=True)
        else:
            self.ui.out(self.text)
        return self

    def update(self, percent: int, line: str | None = None) -> None:
        percent = max(0, min(100, int(percent)))
        if self.proc and self.proc.stdin:
            try:
                if line:
                    self.proc.stdin.write(f"XXX\n{percent}\n{self.text}\n\n{line[:70]}\nXXX\n")
                else:
                    self.proc.stdin.write(f"{percent}\n")
                self.proc.stdin.flush()
            except OSError:
                pass
        elif percent >= self.shown + 10 or (percent == 100 and self.shown != 100):
            self.ui.out(f"  {percent}%" + (f"  {line}" if line else ""))
            self.shown = percent

    def __exit__(self, *exc) -> None:
        if self.proc:
            try:
                self.proc.stdin.close()
            except OSError:
                pass
            self.proc.wait()


def need_terminal() -> bool:
    return sys.stdin.isatty() and sys.stdout.isatty()
