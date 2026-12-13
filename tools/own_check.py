#!/usr/bin/env python3
"""magnetifier's own Transmission for real, briefly: `run` with own = true in a
scratch folder starts the installed daemon; while it runs, its RPC answers with
the pinned version and the settings magnetifier wrote, and the page says
"own"; after run, nothing answers and the peer port is free. Nothing is
downloaded. Needs the program first:

    python magnetifier.py transmission install
    python tools/own_check.py
"""
import json
import shutil
import subprocess
import sys
import time
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
import config  # noqa: E402
import own_transmission as ot  # noqa: E402
from transmission import Transmission, TransmissionError  # noqa: E402

PY = sys.executable
RPC_PORT = 9193
PEER_PORT = 51426
WEB = "127.0.0.1:5194"
URL = f"http://127.0.0.1:{RPC_PORT}/transmission/rpc"

failures = []


def check(cond, msg):
    print(("  ok   " if cond else "  FAIL ") + msg, flush=True)
    if not cond:
        failures.append(msg)


def main() -> int:
    for stream in (sys.stdout, sys.stderr):
        stream.reconfigure(encoding="utf-8", errors="replace")
    have = ot.installed_version()
    if have != ot.VERSION:
        print(f"own_check: magnetifier's own Transmission {ot.VERSION} is not installed ({have or 'nothing'} in "
              f"{ot.default_home()}): python magnetifier.py transmission install", file=sys.stderr)
        return 2
    tmp = ROOT / ".tmp" / "own-check"
    if tmp.exists():
        shutil.rmtree(tmp)
    tmp.mkdir(parents=True)
    cfg = config.load_config(ROOT / "rules.example.toml")      # not the user's rules.toml
    cfg.path = tmp / "rules.toml"
    cfg.transmission.update(own=True, url=URL, peer_port=PEER_PORT, staging_dir="")
    cfg.crawler["enabled"] = False
    config.save_config(cfg)

    print("== run with magnetifier's own Transmission ==")
    run = subprocess.Popen([PY, str(ROOT / "magnetifier.py"), "-c", str(cfg.path), "--db", str(tmp / "check.sqlite3"),
                            "run", "--no-crawler", "--web", WEB, "--exit-after", "25"],
                           stdout=subprocess.PIPE, text=True, encoding="utf-8", errors="replace")
    tr = Transmission(URL, timeout=5)
    s = None
    deadline = time.monotonic() + 90
    while s is None and time.monotonic() < deadline and run.poll() is None:
        try:
            s = tr.session()
        except TransmissionError:
            time.sleep(0.5)
    check(s is not None, f"its RPC answered on {URL} while run ran")
    if s is not None:
        check(str(s.get("version", "")).startswith(ot.VERSION), f"version {s.get('version')}")
        check(ot._same_path(s.get("config-dir", ""), tmp / "transmission" / "config"),
              f"its settings are in the scratch folder: {s.get('config-dir')}")
        check(ot._same_path(s.get("download-dir", ""), tmp / "transmission" / "downloads"),
              f"it downloads into transmission/downloads: {s.get('download-dir')}")
        check(s.get("peer-port") == PEER_PORT and s.get("peer-port-random-on-start") is False,
              f"the peer port is fixed at {s.get('peer-port')}")
        check(s.get("download-queue-enabled") is False and s.get("seed-queue-enabled") is False,
              "its own queues are off")
        check(s.get("dht-enabled") is True, "the DHT is on")
        # run starts the page after its Transmission answers, so the page may need a moment
        status, error = None, None
        page_deadline = time.monotonic() + 15
        while status is None and time.monotonic() < page_deadline and run.poll() is None:
            try:
                status = json.loads(urllib.request.urlopen(f"http://{WEB}/api/status", timeout=10).read())
            except OSError as e:
                error = e
                time.sleep(0.5)
        if status is not None:
            t = status["transmission"]
            check(t["ok"] and t["own"] and t["pinned"] == ot.VERSION, f"the page: {t}")
        else:
            check(False, f"the page answered ({error})")
        web = f"http://127.0.0.1:{RPC_PORT}/transmission/web/"
        try:
            page = urllib.request.urlopen(web, timeout=10).read()
            check(b"<html" in page.lower(), f"Transmission's own web interface at {web}")
        except OSError as e:
            check(False, f"Transmission's own web interface at {web} ({e})")
    out, _ = run.communicate(timeout=180)
    check(run.returncode == 0, f"run exited with {run.returncode}")
    events = []
    for line in out.splitlines():
        try:
            events.append(json.loads(line))
        except ValueError:
            pass
    by = {e.get("ev"): e for e in events}
    check("transmission-start" in by, f"transmission-start: {by.get('transmission-start')}")
    check(by.get("transmission-stop", {}).get("how") == "closed",
          f"transmission-stop, closed by session-close: {by.get('transmission-stop')}")
    try:
        tr.session()
        gone = False
    except TransmissionError:
        gone = True
    check(gone, "nothing answers after run")
    check(ot.port_free(PEER_PORT) and ot.port_free(PEER_PORT, udp=True), f"the peer port {PEER_PORT} is free again")
    check(not (tmp / "transmission" / "daemon.pid").exists(), "no pid file left")
    log = (tmp / "transmission" / "daemon.log").read_text(encoding="utf-8", errors="replace")
    check("magnetifier starts" in log, "daemon.log has the start line")
    print()
    if failures:
        print(f"own_check: {len(failures)} failed", file=sys.stderr)
        print("--- daemon.log (end)\n" + "\n".join(log.splitlines()[-30:]), file=sys.stderr)
        return 1
    print("own_check: all passed")
    return 0


if __name__ == "__main__":
    sys.exit(main())
