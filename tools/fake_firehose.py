#!/usr/bin/env python3
"""Pretends to be magnetico's ZeroMQ firehose: publishes the lines of a
JSON-lines file (magnetico's export shape) on a PUB socket.

    python tools/fake_firehose.py fixtures/sample.jsonl --bind tcp://127.0.0.1:5555 --interval 0.3

Needs pyzmq. The subscriber must be connected before the lines go out
(PUB drops what nobody is listening to), hence --delay.
"""
import argparse
import json
import secrets
import sys
import time

try:
    import zmq
except ImportError:
    sys.exit("fake_firehose needs pyzmq: pip install pyzmq")


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("file")
    ap.add_argument("--bind", default="tcp://127.0.0.1:5555")
    ap.add_argument("--interval", type=float, default=0.3, help="seconds between messages")
    ap.add_argument("--delay", type=float, default=2.0, help="seconds to wait before the first message")
    ap.add_argument("--repeat", type=int, default=1, help="how many times to send the file")
    ap.add_argument("--randomize", action="store_true", help="give every message a fresh random infohash")
    args = ap.parse_args()

    with open(args.file, "r", encoding="utf-8") as f:
        lines = [ln.strip() for ln in f if ln.strip()]
    sock = zmq.Context.instance().socket(zmq.PUB)
    sock.bind(args.bind)
    print(f"[fake_firehose] bound {args.bind}, {len(lines)} line(s), starting in {args.delay}s", file=sys.stderr)
    time.sleep(args.delay)
    sent = 0
    for _ in range(args.repeat):
        for line in lines:
            if args.randomize:
                d = json.loads(line)
                d["infoHash"] = secrets.token_hex(20)
                line = json.dumps(d, ensure_ascii=False)
            sock.send(line.encode("utf-8"))
            sent += 1
            time.sleep(args.interval)
    time.sleep(0.5)
    print(f"[fake_firehose] sent {sent} message(s)", file=sys.stderr)
    return 0


if __name__ == "__main__":
    sys.exit(main())
