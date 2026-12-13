"""Stands in for `magnetifier.py run` in the tray's tests: prints "ready", then
waits for Ctrl+Break (Windows) or SIGINT and writes "stopped in order" into the
file it was given. --ignore ignores them (so it has to be killed); --exit N
ends by itself with code N after a moment."""
import os
import signal
import sys
import time
from pathlib import Path

marker = Path(sys.argv[1])
ignore = "--ignore" in sys.argv
exit_code = int(sys.argv[sys.argv.index("--exit") + 1]) if "--exit" in sys.argv else None


def stop(*_):
    raise KeyboardInterrupt


for name in ("SIGBREAK",) if os.name == "nt" else ("SIGINT", "SIGTERM"):
    signal.signal(getattr(signal, name), signal.SIG_IGN if ignore else stop)
print("ready", flush=True)
try:
    t0 = time.monotonic()
    while True:
        time.sleep(0.05)
        if exit_code is not None and time.monotonic() - t0 > 0.5:
            print(f"leaving with {exit_code}", flush=True)
            sys.exit(exit_code)
except KeyboardInterrupt:
    marker.write_text("stopped in order", encoding="utf-8")
    print("bye", flush=True)
    sys.exit(0)
