"""Stands in for whiptail in tests/test_tui.py. The file in $FAKE_WHIPTAIL
holds {"answers": [[exit code, what it prints on stderr], ...], "calls": []}:
each question (yesno, menu, inputbox, checklist) takes the next answer; the
other boxes answer 0. Every call's arguments (and a gauge's input, a
textbox's file) are added to "calls"."""
import json
import os
import sys
from pathlib import Path

state = Path(os.environ["FAKE_WHIPTAIL"])
data = json.loads(state.read_text(encoding="utf-8"))
argv = sys.argv[1:]
call = {"argv": argv}
if "--gauge" in argv:
    call["stdin"] = sys.stdin.read()
if "--textbox" in argv:
    call["file"] = Path(argv[argv.index("--textbox") + 1]).read_text(encoding="utf-8")
asks = any(box in argv for box in ("--yesno", "--menu", "--inputbox", "--checklist"))
code, out = data["answers"].pop(0) if asks else (0, "")
data["calls"].append(call)
state.write_text(json.dumps(data), encoding="utf-8")
sys.stderr.write(out)
sys.exit(code)
