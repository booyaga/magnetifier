#!/usr/bin/env python3
"""Shows the web page with fake data, no DHT and no Transmission needed.

Starts the fake Transmission (writing its "downloads" under .tmp/demo),
the engine with its page, and the fake firehose looping over the fixtures
with fresh random hashes, so the feed keeps moving, downloads keep
appearing, finishing and being moved to .tmp/demo/dest. Ctrl-C stops
everything.

    python tools/demo.py [--port 5190]
    then open http://127.0.0.1:5190/
"""
import argparse
import shutil
import subprocess
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
import config  # noqa: E402

PY = sys.executable
TR_PORT = 9192
ZMQ = "tcp://127.0.0.1:5557"


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--port", type=int, default=5190)
    ap.add_argument("--interval", type=float, default=1.5, help="seconds between fake torrents")
    ap.add_argument("--download-seconds", type=float, default=40.0, help="how long a fake download takes")
    args = ap.parse_args()

    tmp = ROOT / ".tmp" / "demo"
    if tmp.exists():
        shutil.rmtree(tmp)
    tmp.mkdir(parents=True)
    staging, dest = tmp / "staging", tmp / "dest"
    db = tmp / "demo.sqlite3"
    cfg = config.load_config(ROOT / "rules.example.toml")   # not the user's rules.toml
    cfg.path = tmp / "demo-rules.toml"
    cfg.transmission["own"] = False          # the fake, started below, stands in for a Transmission of yours
    cfg.transmission["url"] = f"http://127.0.0.1:{TR_PORT}/transmission/rpc"
    cfg.downloads.update({"destination": str(dest), "poll_interval": 1,
                          "routes": [{"types": ["iso"], "dir": str(dest / "iso")}, {"types": ["zip"], "dir": str(dest / "archives")}]})
    cfg.crawler["enabled"] = False
    for r in cfg.raw_rules:
        if r["name"] == "photo-packs":
            r["ask"] = True
    config.save_config(cfg)

    procs = []
    try:
        procs.append(subprocess.Popen([PY, str(ROOT / "tools" / "fake_transmission.py"), "--port", str(TR_PORT),
                                       "--fixture", str(ROOT / "fixtures" / "sample.jsonl"), "--metadata-delay", "3",
                                       "--download-seconds", str(args.download_seconds), "--staging", str(staging)]))
        time.sleep(1.0)
        procs.append(subprocess.Popen([PY, str(ROOT / "magnetifier.py"), "-c", str(cfg.path), "--db", str(db), "run",
                                       "--no-crawler", "--source", ZMQ, "--web", f"127.0.0.1:{args.port}"]))
        time.sleep(1.5)
        procs.append(subprocess.Popen([PY, str(ROOT / "tools" / "fake_firehose.py"),
                                       str(ROOT / "fixtures" / "sample.jsonl"), "--bind", ZMQ, "--delay", "1",
                                       "--interval", str(args.interval), "--repeat", "100000", "--randomize"]))
        print(f"\n[demo] open http://127.0.0.1:{args.port}/   files land under {dest}   (Ctrl-C to stop)\n",
              file=sys.stderr, flush=True)
        while all(p.poll() is None for p in procs):
            time.sleep(1)
        return 0
    except KeyboardInterrupt:
        return 0
    finally:
        for p in procs:
            if p.poll() is None:
                p.terminate()
                try:
                    p.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    p.kill()


if __name__ == "__main__":
    sys.exit(main())
