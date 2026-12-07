#!/usr/bin/env python3
"""The smallest hook: shows what magnetifier sends and answers with a fixed verdict.

    [hooks]
    before_download = ["python", "hooks/echo.py", "yes"]                 # or no, ask
    before_download = ["python", "hooks/echo.py", "ask", "look first"]    # with a note

A summary of what it got goes to stderr, the note to stdout as JSON. Try it
on one torrent without sending anything:

    python magnetifier.py hook before_download <magnet | infohash | file.torrent>

Exit codes, as for every hook: 0 yes, 10 no, 20 ask.
"""
import json
import sys

CODES = {"yes": 0, "no": 10, "ask": 20}


def main(argv: list[str]) -> int:
    verdict = argv[1] if len(argv) > 1 else "yes"
    code = CODES[verdict] if verdict in CODES else int(verdict)
    note = argv[2] if len(argv) > 2 else ""
    data = json.load(sys.stdin)
    t = data.get("torrent") or {}
    rule = (data.get("rule") or {}).get("name")
    wanted = sum(1 for f in t.get("files") or [] if f.get("wanted"))
    print(f"{data.get('hook')}: {t.get('name')!r}, {len(t.get('files') or [])} files ({wanted} wanted), "
          f"rule {rule!r}, paths {data.get('paths')}", file=sys.stderr)
    if note:
        print(json.dumps({"note": note}))
    return code


if __name__ == "__main__":
    sys.exit(main(sys.argv))
