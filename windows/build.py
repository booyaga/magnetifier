"""build.py: makes the Windows setup, dist/magnetifier-<version>-setup.exe.

    python windows/build.py [--worktree] [--git GIT]

On Windows only. What goes in:
  - magnetifier as committed (git archive HEAD), or with --worktree the files
    git knows of as they are now (tracked, and new ones that are not ignored),
    without .github/;
  - Python's embeddable package (one release, pinned below) in python\\;
  - magnetifier's own Transmission (own_transmission.VERSION) in transmission\\<version>\\,
    put there by own_transmission.install as `transmission install` does, with
    its licence (COPYING, from its source, which is also put next to the setup);
  - magnetifier.exe, the tray's launcher (windows/launcher.cs, compiled with the
    C# compiler of Windows' .NET Framework 4), the icons, and bin\\magnetifier.cmd;
  - .package-files, the list of all of it (an update removes what a newer
    version no longer has).
Then Inno Setup (pinned below; put into .tools\\ in its portable mode, nothing
is installed in Windows) compiles windows/magnetifier.iss.

Downloads are checked against the sizes and hashes below and kept in
.tools/cache. The build changes nothing outside .tools\\ and dist\\.
"""
from __future__ import annotations

import argparse
import hashlib
import io
import os
import re
import shutil
import subprocess
import sys
import tarfile
import urllib.request
import zipfile
from pathlib import Path, PurePosixPath

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(HERE))

TOOLS = ROOT / ".tools"
CACHE = TOOLS / "cache"
STAGE = TOOLS / "stage"
DIST = ROOT / "dist"

PYTHON = ("https://www.python.org/ftp/python/3.14.11/python-3.14.11-embed-amd64.zip", 12_663_205,
          "52b9775fe08eb7344068fb2ea161482cd78fdccbbe921603271cd60aaaec5964")
INNO = ("https://github.com/jrsoftware/issrc/releases/download/is-7_1_1/innosetup-7.1.1-x64.exe", 14_336_568,
        "8a5a6711c3766a6e5fb74f280ba0e3551e719ce94538d901fdbd1f8f9920b3f0")
INNO_DIR = TOOLS / "innosetup-7.1.1"
LEFT_OUT = (".github/",)                # not part of the Windows copy
CSC = Path(os.environ.get("WINDIR", r"C:\Windows")) / "Microsoft.NET" / "Framework64" / "v4.0.30319" / "csc.exe"


def say(text: str) -> None:
    print(f"[build] {text}", flush=True)


def version() -> str:
    m = re.search(r'^__version__ = "([^"]+)"', (ROOT / "magnetifier.py").read_text(encoding="utf-8"), re.M)
    if not m:
        raise SystemExit("no __version__ in magnetifier.py")
    return m.group(1)


def sha256(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for block in iter(lambda: f.read(1 << 20), b""):
            h.update(block)
    return h.hexdigest()


def fetch(url: str, size: int, digest: str) -> Path:
    """The file at url, from the cache when it is there and right; checked either way."""
    CACHE.mkdir(parents=True, exist_ok=True)
    dest = CACHE / url.rsplit("/", 1)[-1]
    if not (dest.is_file() and dest.stat().st_size == size and sha256(dest) == digest):
        say(f"downloading {url}")
        tmp = dest.with_name(dest.name + ".part")
        req = urllib.request.Request(url, headers={"User-Agent": "magnetifier-build"})
        with urllib.request.urlopen(req, timeout=120) as r, open(tmp, "wb") as f:
            shutil.copyfileobj(r, f)
        if tmp.stat().st_size != size or sha256(tmp) != digest:
            tmp.unlink()
            raise SystemExit(f"{url}: not the pinned file (size or sha256 differ); not used")
        os.replace(tmp, dest)
    return dest


# --------------------------------------------------------------------------
# The pieces
# --------------------------------------------------------------------------

def git_files(git: str, worktree: bool) -> list[tuple[str, bytes]]:
    """(path, content) of magnetifier's files."""
    def run(*args: str) -> bytes:
        return subprocess.run([git, "-C", str(ROOT), *args], check=True, capture_output=True).stdout
    out = []
    if worktree:
        names = run("ls-files", "-z", "--cached", "--others", "--exclude-standard").decode("utf-8").split("\0")
        for name in sorted(set(n for n in names if n)):
            p = ROOT / name
            if p.is_file():
                out.append((name, p.read_bytes()))
    else:
        with tarfile.open(fileobj=io.BytesIO(run("archive", "--format=tar", "HEAD"))) as tar:
            for m in tar.getmembers():
                if m.isfile():
                    out.append((m.name, tar.extractfile(m).read()))
    return [(n, b) for n, b in out if not n.startswith(LEFT_OUT)]


def put_python(stage: Path) -> str:
    z = fetch(*PYTHON)
    target = stage / "python"
    with zipfile.ZipFile(z) as zf:
        zf.extractall(target)
    pth = next(target.glob("python3*._pth"))
    lines = pth.read_text(encoding="utf-8").splitlines()
    # The folder above: magnetifier's own modules (the ._pth decides sys.path on its own).
    if ".." not in lines:
        lines.insert(lines.index(".") + 1 if "." in lines else len(lines), "..")
    pth.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return pth.name


def put_transmission(stage: Path) -> Path:
    import own_transmission as ot
    cached = CACHE / "transmission" / ot.VERSION
    ot.install(home=cached, say=lambda t: say(f"transmission: {t}"))
    home = stage / "transmission" / ot.VERSION
    shutil.copytree(cached, home)
    tar = fetch(ot.SOURCE_TAR.url, ot.SOURCE_TAR.size, ot.SOURCE_TAR.sha256)
    top = f"transmission-{ot.VERSION}/"
    with tarfile.open(tar) as t:
        for m in t.getmembers():
            rel = m.name[len(top):] if m.name.startswith(top) else ""
            if m.isfile() and (rel == "COPYING" or rel.startswith("licenses/")) and ".." not in rel:
                dest = home / rel
                dest.parent.mkdir(parents=True, exist_ok=True)
                dest.write_bytes(t.extractfile(m).read())
    if not (home / "COPYING").is_file():
        raise SystemExit("Transmission's COPYING was not found in its source")
    return tar


def put_launcher(stage: Path, ver: str) -> None:
    if not CSC.is_file():
        raise SystemExit(f"no C# compiler at {CSC} (.NET Framework 4 is part of Windows 10 and 11)")
    work = TOOLS / "launcher"
    shutil.rmtree(work, ignore_errors=True)
    work.mkdir(parents=True)
    numeric = ".".join((re.findall(r"\d+", ver) + ["0"] * 4)[:4])
    (work / "version.cs").write_text(
        "using System.Reflection;\n"
        f'[assembly: AssemblyTitle("magnetifier")]\n[assembly: AssemblyProduct("magnetifier")]\n'
        f'[assembly: AssemblyVersion("{numeric}")]\n[assembly: AssemblyFileVersion("{numeric}")]\n'
        f'[assembly: AssemblyInformationalVersion("{ver}")]\n', encoding="utf-8")
    r = subprocess.run([str(CSC), "/nologo", "/target:winexe", "/optimize+", "/platform:anycpu",
                        f"/out:{stage / 'magnetifier.exe'}", f"/win32icon:{stage / 'windows' / 'icons' / 'running.ico'}",
                        "/reference:System.Windows.Forms.dll", str(HERE / "launcher.cs"), str(work / "version.cs")],
                       capture_output=True, text=True)
    if r.returncode != 0:
        raise SystemExit(f"csc failed:\n{r.stdout}{r.stderr}")


def iscc() -> Path:
    exe = INNO_DIR / "ISCC.exe"
    if not exe.is_file():
        setup = fetch(*INNO)
        say(f"putting Inno Setup into {INNO_DIR} (its portable mode: nothing is installed in Windows)")
        subprocess.run([str(setup), "/VERYSILENT", "/SUPPRESSMSGBOXES", "/NORESTART", "/SP-", "/CURRENTUSER",
                        "/PORTABLE=1", f"/DIR={INNO_DIR}", f"/LOG={TOOLS / 'innosetup-install.log'}"],
                       check=True, timeout=600)
        if not exe.is_file():
            raise SystemExit(f"Inno Setup did not put ISCC.exe into {INNO_DIR}; see {TOOLS / 'innosetup-install.log'}")
    return exe


def manifest(stage: Path) -> list[str]:
    files = sorted(str(PurePosixPath(p.relative_to(stage).as_posix())) for p in stage.rglob("*") if p.is_file())
    (stage / ".package-files").write_text("\n".join(files) + "\n", encoding="utf-8")
    return files


# --------------------------------------------------------------------------

def build(git: str, worktree: bool) -> Path:
    if os.name != "nt":
        raise SystemExit("the Windows setup is built on Windows")
    ver = version()
    shutil.rmtree(STAGE, ignore_errors=True)
    STAGE.mkdir(parents=True)
    DIST.mkdir(exist_ok=True)

    files = git_files(git, worktree)
    say(f"magnetifier {ver}: {len(files)} files ({'the working tree' if worktree else 'HEAD'})")
    for name, data in files:
        dest = STAGE / name
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(data)
    cmd = (HERE / "magnetifier.cmd").read_text(encoding="utf-8")
    (STAGE / "bin").mkdir()
    (STAGE / "bin" / "magnetifier.cmd").write_bytes(cmd.replace("\r\n", "\n").replace("\n", "\r\n").encode("ascii"))

    say(f"Python: {put_python(STAGE)}")
    source = put_transmission(STAGE)
    import make_icons
    make_icons.write_icons(STAGE / "windows" / "icons")
    put_launcher(STAGE, ver)
    listed = manifest(STAGE)
    say(f"{len(listed)} files staged in {STAGE}")

    r = subprocess.run([str(iscc()), "/Q", f"/DAppVersion={ver}", f"/DStageDir={STAGE}", f"/DOutputDir={DIST}",
                        str(HERE / "magnetifier.iss")], capture_output=True, text=True)
    if r.returncode != 0:
        raise SystemExit(f"ISCC failed:\n{r.stdout}{r.stderr}")
    setup = DIST / f"magnetifier-{ver}-setup.exe"
    shutil.copy2(source, DIST / source.name)
    for f in (setup, DIST / source.name):
        (f.with_name(f.name + ".sha256")).write_text(f"{sha256(f)}  {f.name}\n", encoding="utf-8")
    say(f"{setup} ({setup.stat().st_size:,} bytes); Transmission's source next to it: {source.name}")
    return setup


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="build.py", description="makes the Windows setup in dist/")
    ap.add_argument("--worktree", action="store_true", help="the files as they are now, not as committed")
    ap.add_argument("--git", default=os.environ.get("GIT") or shutil.which("git") or "git", help="git to use")
    args = ap.parse_args(argv)
    build(args.git, args.worktree)
    return 0


if __name__ == "__main__":
    sys.exit(main())
