#!/usr/bin/env python3
"""End-to-end check with the two fakes, no DHT and no Transmission needed:

    fake_firehose (fixtures/sample.jsonl)  ->  magnetifier run --no-crawler (+ page)  ->  fake_transmission --staging

Starts all three, exercises the JSON API while the engine runs, waits for
the downloads to finish and be post-processed, then checks the files on
disk, what the fake Transmission holds, and the decisions in the store.
photo-packs is switched to "ask me first" for the run, so one match lands
in the queue and is approved through the API.

    python tools/e2e.py
"""
import json
import os
import shutil
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
import config  # noqa: E402

PY = sys.executable
TR_PORT = 9191
WEB = "127.0.0.1:5191"
ZMQ = "tcp://127.0.0.1:5556"
MASK = "••••••••"
H = lambda s: "0" * 38 + s  # noqa: E731

EXPECT_DECISIONS = {"finished": 3, "rejected": 1, "blocked": 1, "log": 1, "dismissed": 1, "none": 4}
EXPECT_POST = {"01": (1, 0), "02": (4, 1), "03": (4, 0)}   # suffix -> (files moved, archives extracted)
# An after_download hook that says no to the Debian download (08): it is removed with its data.
NO_DEBIAN = """import json, sys
d = json.load(sys.stdin)
if "debian" in d["torrent"]["name"].lower():
    print(json.dumps({"note": "e2e says no to debian"}))
    sys.exit(10)
"""

failures = []


def check(cond, msg):
    print(("  ok   " if cond else "  FAIL ") + msg, flush=True)
    if not cond:
        failures.append(msg)


def api(path, body=None):
    req = urllib.request.Request(f"http://{WEB}{path}", method="POST" if body is not None else "GET")
    data = None
    if body is not None:
        req.add_header("Content-Type", "application/json")
        req.add_header("X-Magnetifier", "1")
        data = json.dumps(body).encode("utf-8")
    try:
        with urllib.request.urlopen(req, data=data, timeout=10) as r:
            return r.status, json.loads(r.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        return e.code, json.loads(e.read().decode("utf-8"))


def wait_for(url, tries=60):
    for _ in range(tries):
        try:
            urllib.request.urlopen(url, timeout=1).read()
            return True
        except OSError:
            time.sleep(0.25)
    return False


def main() -> int:
    # A Windows console may be cp1252, and the fixture names are not: UTF-8 here
    # and in everything started from here (the fakes, the engine, the hook).
    for stream in (sys.stdout, sys.stderr):
        stream.reconfigure(encoding="utf-8", errors="replace")
    os.environ["PYTHONIOENCODING"] = "utf-8"
    try:
        import zmq  # noqa: F401
    except ImportError:
        print(f"e2e: the fake feed needs pyzmq, which {PY} does not have: pip install -r requirements.txt",
              file=sys.stderr)
        return 2
    tmp = ROOT / ".tmp" / "e2e"
    if tmp.exists():
        shutil.rmtree(tmp)
    tmp.mkdir(parents=True)
    staging, dest = tmp / "staging", tmp / "dest"
    iso_dir, zips = dest / "iso", dest / "archives"
    db = tmp / "e2e.sqlite3"

    cfg = config.load_config(ROOT / "rules.example.toml")   # not the user's rules.toml
    cfg.path = tmp / "e2e-rules.toml"
    cfg.transmission["own"] = False          # the fake, started below, stands in for a Transmission of yours
    cfg.transmission["url"] = f"http://127.0.0.1:{TR_PORT}/transmission/rpc"
    cfg.transmission["password"] = "hunter2"
    cfg.downloads.update({"destination": str(dest), "poll_interval": 1,
                          "routes": [{"types": ["iso"], "dir": str(iso_dir)}, {"types": ["zip"], "dir": str(zips)}]})
    cfg.crawler["enabled"] = False
    for r in cfg.raw_rules:
        if r["name"] == "photo-packs":
            r["ask"] = True
    (tmp / "hooks").mkdir()
    (tmp / "hooks" / "no-debian.py").write_text(NO_DEBIAN, encoding="utf-8")
    cfg.hooks["after_download"] = ["python", "hooks/no-debian.py"]
    config.save_config(cfg)

    procs = []
    try:
        procs.append(subprocess.Popen([PY, str(ROOT / "tools" / "fake_transmission.py"), "--port", str(TR_PORT),
                                       "--fixture", str(ROOT / "fixtures" / "sample.jsonl"), "--metadata-delay", "1.5",
                                       "--download-seconds", "6", "--staging", str(staging)]))
        if not wait_for(f"http://127.0.0.1:{TR_PORT}/state"):
            print("fake_transmission did not come up", file=sys.stderr)
            return 1
        engine = subprocess.Popen([PY, str(ROOT / "magnetifier.py"), "-c", str(cfg.path), "--db", str(db), "run",
                                   "--no-crawler", "--source", ZMQ, "--web", WEB, "--exit-after", "45"])
        procs.append(engine)
        if not wait_for(f"http://{WEB}/api/status"):
            print("the engine's page did not come up", file=sys.stderr)
            return 1
        fh = subprocess.Popen([PY, str(ROOT / "tools" / "fake_firehose.py"), str(ROOT / "fixtures" / "sample.jsonl"),
                               "--bind", ZMQ, "--delay", "1.0", "--interval", "0.2"])
        procs.append(fh)
        fh.wait(timeout=20)
        time.sleep(3.5)   # metadata (1.5 s) + selection ticks

        print("\n== API while running ==")
        _, s = api("/api/status")
        check(s["counts"].get("seen") == 11 and s["counts"].get("new") == 11, f"status counts seen/new: {s['counts']}")
        check(s["counts"].get("blocked") == 1, "one torrent blocked by the global blacklist")
        check(s["transmission"]["ok"], f"status transmission ok ({s['transmission']})")
        check(s["rules"] == {"total": 4, "enabled": 4, "error": ""}, f"status rules {s['rules']}")
        check(s["blacklist"]["enabled"] and s["blacklist"]["terms"] > 400, f"blacklist {s['blacklist']}")
        check(s["crawler"] is None, "no crawler in this run")

        _, q = api("/api/queue")
        check([i["infohash"][-2:] for i in q["items"]] == ["03"], f"queue holds 03 only: {[i['infohash'][-2:] for i in q['items']]}")
        code, r = api("/api/queue/" + H("03") + "/approve", {})
        check(code == 200 and r.get("decision") == "pending", f"approve 03 -> {r}")
        check(api("/api/queue")[1]["items"] == [], "queue empty afterwards")
        code, r = api("/api/queue/" + H("07") + "/dismiss", {})
        check(code == 200 and r.get("decision") == "dismissed", f"dismiss 07 -> {r}")

        _, feed = api("/api/feed")
        items = feed["items"]
        check(len(items) == 11 and items[0]["hash"].endswith("0b"), f"feed has 11 items, newest first ({len(items)})")
        hidden = [i for i in items if i["blocked"]]
        check(len(hidden) == 1 and hidden[0]["hash"].endswith("05") and hidden[0]["name"] == "",
              "the blocked torrent is in the feed without its name")

        _, m = api("/api/matches?decision=blocked")
        check(len(m["items"]) == 1 and m["items"][0]["name"] == "" and m["items"][0]["note"] == "写真集",
              f"matches filtered to blocked: {m['items']}")
        _, m = api("/api/matches")
        check(m["items"] and all(i["decision"] != "none" for i in m["items"]), f"matches hide 'none' ({len(m['items'])} items)")

        _, rl = api("/api/rules")
        check([x["name"] for x in rl["rules"]] == ["linux-iso", "doom-shareware", "photo-packs", "watch-archives"], "rules listed in order")
        check(rl["rules"][2]["ask"] is True, "photo-packs shows ask = true")
        check(rl["rules"][0]["_matched"] == 2, f"linux-iso matched twice ({rl['rules'][0]['_matched']})")
        check(rl["downloads"]["destination"] == str(dest), "rules answer carries the downloads settings")

        _, t = api("/api/rules/test", {"rule": {"name": "t", "require_any": ["ubuntu", "debian"], "ext_allow": ["iso"]}})
        check(t["count"] == 2 and t["tried"] == 2 and t["scanned"] == 11 and t["blocked"] == 1,
              f"rule test: {t['count']} of {t['scanned']}, {t['tried']} tried, {t['blocked']} blocked")

        new = [{k: v for k, v in x.items() if not k.startswith("_")} for x in rl["rules"]]
        new.append({"name": "e2e-added", "require_any": ["zzzz-nothing"], "ext_allow": ["iso"], "enabled": False,
                    "routes": "nfo = " + str(dest / "nfo"), "file_size_max": "1 GB"})
        code, r = api("/api/rules", {"rules": new})
        check(code == 200 and [x["name"] for x in r["rules"]][-1] == "e2e-added", "rule added through the API")
        text = cfg.path.read_text(encoding="utf-8")
        check('name = "e2e-added"' in text and 'routes = [{ types = ["nfo"]' in text, "rules file rewritten with the new rule and its route")
        code, r = api("/api/rules", {"rules": new + [{"name": "bad", "typo": 1}]})
        check(code == 400 and "unknown keys" in r.get("error", ""), f"invalid rule rejected with 400 ({code}: {r.get('error')})")
        _, s = api("/api/status")
        check(s["rules"]["total"] == 5 and s["rules"]["enabled"] == 4, f"status after save: {s['rules']}")

        _, st = api("/api/settings")
        check(st["transmission"]["password"] == MASK, "password masked in the settings answer")
        check(st["downloads"]["poll_interval"] == 1 and len(st["blacklist"]["words"]) > 400, "settings carry downloads and blacklist")
        code, r = api("/api/settings", {"section": "downloads", "values": {"poll_interval": "2", "on_collision": "skip"}})
        check(code == 200 and r["downloads"]["poll_interval"] == 2 and r["downloads"]["on_collision"] == "skip", f"settings saved ({code})")
        check("poll_interval = 2" in cfg.path.read_text(encoding="utf-8"), "settings written to the file")
        code, r = api("/api/settings", {"section": "downloads", "values": {"when_done": "later"}})
        check(code == 400, f"bad setting rejected with 400 ({code})")
        code, r = api("/api/settings", {"section": "transmission", "values": {"password": MASK, "user": "rpcuser"}})
        text = cfg.path.read_text(encoding="utf-8")
        check(code == 200 and 'password = "hunter2"' in text and 'user = "rpcuser"' in text, "masked password kept when the section is saved")
        api("/api/settings", {"section": "downloads", "values": {"poll_interval": "1", "on_collision": "rename"}})

        _, hp = api("/api/history/preview")
        check(hp["scanned"] == 6 and hp["per_rule"] == {"watch-archives": 1}, f"history preview: {hp}")

        _, tr = api("/api/try", {"text": "magnet:?xt=urn:btih:" + "c" * 40 + "&dn=ubuntu-24.04.2-live-server-amd64.iso"})
        check(tr["rule"] == "linux-iso" and not tr["files_known"], f"try a magnet -> rule {tr['rule']}")
        _, tr = api("/api/try", {"text": H("02")})
        check(tr["files_known"] and tr["rule"] == "doom-shareware" and tr["stored"] in ("download", "done", "finished"),
              f"try a stored hash uses its stored file list (stored={tr['stored']})")
        _, tr = api("/api/try", {"text": json.dumps({"infoHash": "d" * 40, "name": "Family Album 2019", "files": []})})
        check(tr["blocked"] == "family" and tr["rule"] is None, f"try a blacklisted name -> blocked by {tr['blocked']!r}")

        _, det = api("/api/torrent/" + H("03"))
        check([f["wanted"] for f in det["files"]] == [True, True, True, True, False, False],
              f"torrent detail wanted flags {[f['wanted'] for f in det['files']]}")
        _, det = api("/api/torrent/" + H("05"))
        check(det["decision"] == "blocked" and det["name"] == "" and det["files"] == [] and det["tried"] is False,
              "blocked torrent detail hides name and files")
        code, _ = api("/api/torrent/" + "e" * 40)
        check(code == 404, f"unknown torrent -> 404 ({code})")

        _, d = api("/api/downloads")
        check(d["ok"] and len(d["items"]) + len(d["finished"]) == 4, f"downloads: {len(d['items'])} running, {len(d['finished'])} finished")

        print("\n== waiting for the downloads to finish and be moved ==")
        deadline = time.time() + 40
        while time.time() < deadline:
            _, d = api("/api/downloads")
            _, rej = api("/api/torrent/" + H("08"))
            if len(d["finished"]) >= 3 and rej["decision"] == "rejected":
                break
            time.sleep(1)
        fin = {f["infohash"][-2:]: f for f in d["finished"]}
        check(sorted(fin) == ["01", "02", "03"], f"finished: {sorted(fin)}")
        for suffix, (moved, extracted) in EXPECT_POST.items():
            f = fin.get(suffix)
            post = (f or {}).get("post") or {}
            check(bool(f) and f["decision"] == "finished" and post.get("ok") and len(post.get("moved", [])) == moved
                  and len(post.get("extracted", [])) == extracted and post.get("removed") and post.get("cleaned")
                  and [(h["hook"], h["verdict"]) for h in post.get("hooks", [])] == [("after_download", "yes")],
                  f"…{suffix} post result: {json.dumps(post, ensure_ascii=False)[:160]}")
        check(rej["decision"] == "rejected" and rej["note"] == "hook: e2e says no to debian" and rej["post"]["removed"],
              f"the after_download hook rejected 08: {rej['decision']} {rej['note']!r}")
        _, s = api("/api/status")
        check(s["active"] == 0 and s["post_pending"] == 0 and s["counts"].get("finished") == 3, f"status at the end: active={s['active']} post_pending={s['post_pending']} counts={s['counts']}")

        print("\n== files on disk ==")
        for p in (iso_dir / "ubuntu-24.04.1-desktop-amd64.iso",
                  dest / "DOOM1.WAD", dest / "README.TXT", dest / "DOOM.EXE", zips / "doom19s" / "doom19s.txt",
                  dest / "001.jpg", dest / "002.jpg", dest / "003.JPG", dest / "004.png"):
            check(p.is_file(), f"{p.relative_to(tmp)} is there")
        for p in (zips / "doom19s.zip", dest / "DOOM Shareware v1.9", dest / "Nature Wallpapers 4K Pack [2024]",
                  iso_dir / "debian-12.8.0-amd64-netinst.iso"):
            check(not p.exists(), f"{p.relative_to(tmp)} is not there")
        # exact-case listing: on Windows dest/readme.txt would "exist" through DOOM's README.TXT
        check("readme.txt" not in {p.name for p in dest.iterdir()}, "the unwanted readme.txt of the photo pack was not moved")
        leftovers = [str(p.relative_to(staging)) for p in staging.rglob("*")]
        check(not leftovers, f"staging folder is empty ({len(leftovers)} left: {leftovers[:5]})")

        state = json.loads(urllib.request.urlopen(f"http://127.0.0.1:{TR_PORT}/state", timeout=5).read())
        check(state["torrents"] == [], f"nothing left in Transmission ({len(state['torrents'])})")
        removed = {r["hashString"][-2:]: r["delete"] for r in state["removed"]}
        check(removed == {"01": True, "02": True, "03": True, "08": True}, f"removed with delete-local-data: {removed}")

        print("\n== waiting for the engine to exit ==")
        engine.wait(timeout=90)
        out = subprocess.run([PY, str(ROOT / "magnetifier.py"), "-c", str(cfg.path), "--db", str(db), "stats"],
                             capture_output=True, text=True, encoding="utf-8")
        print(out.stdout.strip())
        counts = {}
        for line in out.stdout.splitlines():
            parts = line.split()
            if len(parts) == 2 and parts[1].isdigit() and line.startswith("  "):
                counts[parts[0]] = int(parts[1])
        check(counts == EXPECT_DECISIONS, f"decisions {counts} == {EXPECT_DECISIONS}")
        print("\nE2E", "PASSED" if not failures else f"FAILED ({len(failures)})")
        return 0 if not failures else 1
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
