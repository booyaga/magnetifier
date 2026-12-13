"""Drives traycore.Runner the way the tray does, from a process without a
console (the tests start it detached, as pythonw would be): starts the stand-in
run, waits for its first line, stops it, and writes what happened to
result.json.

    python tray_driver.py WORK_DIR ordered|ignore|exit STOP_TIMEOUT
"""
import json
import sys
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent / "windows"))
import traycore  # noqa: E402

work, mode, timeout = Path(sys.argv[1]), sys.argv[2], float(sys.argv[3])
cmd = [sys.executable, "-u", str(HERE / "tray_fake_run.py"), str(work / "child.txt")]
if mode == "ignore":
    cmd.append("--ignore")
elif mode == "exit":
    cmd += ["--exit", "7"]
runner = traycore.Runner(cmd, work, work / "run.log", stop_timeout=timeout)
result = {}
try:
    runner.start()
    deadline = time.monotonic() + 30
    while "ready" not in runner.tail and time.monotonic() < deadline:
        time.sleep(0.05)
    result["ready"] = "ready" in runner.tail
    if mode == "exit":
        while runner.alive() and time.monotonic() < deadline:
            time.sleep(0.05)
        result["alive"] = runner.alive()
        result["stopping"] = runner.stopping
        result["how"] = runner.stop()
    else:
        t0 = time.monotonic()
        result["how"] = runner.stop()
        result["seconds"] = round(time.monotonic() - t0, 2)
    result["code"] = runner.returncode
    result["tail"] = list(runner.tail)
except Exception as e:      # noqa: BLE001  (reported to the test)
    result["error"] = repr(e)
(work / "result.json").write_text(json.dumps(result), encoding="utf-8")
