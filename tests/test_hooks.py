"""Hooks: the contract (exit codes, stdout JSON, a timeout that stops the
whole process tree, a small environment), the engine's "judging" step, the
two hooks in post-processing, and the hook command."""
import contextlib
import io
import json
import os
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import config  # noqa: E402
import hookrun  # noqa: E402
import magnetifier as mg  # noqa: E402
from fakes import FakeTransmission, make_config, make_engine, make_metainfo  # noqa: E402
from matching import compile_rule  # noqa: E402
from post import PostJob, run_job  # noqa: E402

# One fake hook, its behaviour chosen by its arguments.
FAKE_HOOK = r'''
import json, os, subprocess, sys, time
mode = sys.argv[1]
data = json.loads(sys.stdin.read() or "{}")
if mode == "exit":                      # exit CODE [STDOUT]
    if len(sys.argv) > 3:
        print(sys.argv[3])
    sys.exit(int(sys.argv[2]))
if mode == "chatty":                    # log lines first, the JSON last
    print("thinking ...")
    print(json.dumps({"note": "last line counts"}))
    sys.exit(0)
if mode == "record":                    # record FILE CODE [STDOUT]: keeps what it got
    with open(sys.argv[2], "a", encoding="utf-8") as f:
        f.write(json.dumps(data) + "\n")
    if len(sys.argv) > 4:
        print(sys.argv[4])
    sys.exit(int(sys.argv[3]))
if mode == "sleep":                     # sleep SECONDS CODE
    time.sleep(float(sys.argv[2]))
    sys.exit(int(sys.argv[3]) if len(sys.argv) > 3 else 0)
if mode == "spawn":                     # spawn PIDFILE: starts a child, then hangs
    child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(120)"])
    with open(sys.argv[2], "w") as f:
        f.write(str(child.pid))
    time.sleep(120)
if mode == "crash":
    raise RuntimeError("boom")
if mode == "env":
    names = sorted(k for k in os.environ if k.upper().startswith(("MAGNETIFIER_", "HOOKTEST_")))
    print(json.dumps({"note": ",".join(names)}))
'''

ISO_RULE = {"name": "linux-iso", "require_any": ["ubuntu", "debian"], "ext_allow": ["iso"]}
PHOTO_RULE = {"name": "photo-packs", "require_any": ["wallpapers"], "ext_allow": ["jpg", "png"]}


def alive(pid: int) -> bool:
    if os.name == "nt":
        out = subprocess.run(["tasklist", "/FI", f"PID eq {pid}", "/NH", "/FO", "CSV"],
                             capture_output=True, text=True).stdout
        return f'"{pid}"' in out
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    try:
        with open(f"/proc/{pid}/stat") as f:      # a zombie waiting to be reaped is gone for our purposes
            return f.read().rsplit(")", 1)[1].split()[0] != "Z"
    except OSError:
        return True


class HookBase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.dir = Path(self.tmp.name)
        (self.dir / "fake_hook.py").write_text(FAKE_HOOK, encoding="utf-8")

    def argv(self, *a) -> list[str]:
        return ["python", "fake_hook.py", *a]       # python and the relative path are resolved by run_hook


class RunHookTests(HookBase):
    def run_(self, *a, timeout=30.0, on_error="ask", pass_env=(), dry=False):
        return hookrun.run_hook("before_download", self.argv(*a), {"hook": "before_download"}, timeout, self.dir,
                                on_error, pass_env, dry)

    def test_the_three_verdicts(self):
        for code, verdict in ((0, "yes"), (10, "no"), (20, "ask")):
            r = self.run_("exit", str(code))
            self.assertEqual((r.code, r.verdict, r.acted, r.error), (code, verdict, verdict, ""), code)

    def test_other_codes_crashes_and_missing_programs_go_to_on_error(self):
        r = self.run_("exit", "1")
        self.assertEqual((r.code, r.verdict), (1, "ask"))
        self.assertEqual(r.error, "exit code 1 (0 yes, 10 no, 20 ask)")
        r = self.run_("crash", on_error="skip")
        self.assertEqual((r.code, r.verdict), (1, "no"), "a Python crash exits with 1, which is not a verdict")
        self.assertIn("boom", r.stderr)
        self.assertEqual(self.run_("exit", "2", on_error="allow").verdict, "yes")
        r = hookrun.run_hook("before_download", ["no-such-program-anywhere"], {}, 5, self.dir)
        self.assertEqual((r.code, r.verdict), (None, "ask"))
        self.assertIn("did not start", r.error)

    def test_stdout(self):
        r = self.run_("exit", "0", json.dumps({"note": " fine ", "wanted": [2, 0, 2]}))
        self.assertEqual((r.note, r.wanted, r.problem), ("fine", [0, 2], ""))
        r = self.run_("chatty")
        self.assertEqual((r.verdict, r.note), ("yes", "last line counts"))
        r = self.run_("exit", "10", "this is not JSON")
        self.assertEqual((r.verdict, r.note), ("no", ""), "the exit code still decides")
        self.assertIn("not a JSON object", r.problem)
        r = self.run_("exit", "0", json.dumps({"wanted": "all"}))
        self.assertIsNone(r.wanted)
        self.assertIn("wanted", r.problem)

    def test_a_timeout_stops_the_hook_and_what_it_started(self):
        pidfile = self.dir / "child.pid"
        t0 = time.monotonic()
        r = self.run_("spawn", str(pidfile), timeout=4)
        self.assertLess(time.monotonic() - t0, 40)
        self.assertEqual((r.code, r.verdict), (None, "ask"))
        self.assertIn("no answer within 4 s", r.error)
        pid = int(pidfile.read_text())
        deadline = time.monotonic() + 15
        while alive(pid) and time.monotonic() < deadline:
            time.sleep(0.2)
        self.assertFalse(alive(pid), "the child of the hook was stopped too")

    def test_a_small_environment(self):
        os.environ["HOOKTEST_SECRET"] = "x"
        self.addCleanup(os.environ.pop, "HOOKTEST_SECRET", None)
        self.assertEqual(self.run_("env").note, "MAGNETIFIER_CONFIG_DIR,MAGNETIFIER_HOOK")
        self.assertEqual(self.run_("env", pass_env=["HOOKTEST_SECRET"]).note,
                         "HOOKTEST_SECRET,MAGNETIFIER_CONFIG_DIR,MAGNETIFIER_HOOK")

    def test_dry_run(self):
        r = self.run_("exit", "10", dry=True)
        self.assertEqual((r.verdict, r.acted), ("no", "yes"))

    def test_argv(self):
        self.assertEqual(hookrun.resolve_argv(["python3", "x.py"], "/d")[0], sys.executable)
        self.assertEqual(Path(hookrun.resolve_argv(["hooks/x.sh"], "/d")[0]), Path("/d/hooks/x.sh"))
        self.assertEqual(hookrun.resolve_argv(["ls", "-l"], "/d"), ["ls", "-l"])
        hooks = {"before_download": ["a"]}
        rules = [None, compile_rule({"name": "x", "require_any": ["y"]}),
                 compile_rule({"name": "x", "require_any": ["y"], "before_download": []}),
                 compile_rule({"name": "x", "require_any": ["y"], "before_download": ["b", "c"]})]
        self.assertEqual([hookrun.hook_argv("before_download", r, hooks) for r in rules], [["a"], ["a"], [], ["b", "c"]])
        with self.assertRaises(ValueError):
            compile_rule({"name": "x", "require_any": ["y"], "before_download": "python x.py"})
        with self.assertRaises(ValueError):
            config.check_section("hooks", {"before_download": "python x.py"})
        with self.assertRaises(ValueError):
            config.check_section("hooks", {"on_error": "maybe"})


class JudgingTests(HookBase):
    """before_download in the engine: the torrent waits in "judging" while the hook runs off the lock."""

    def engine(self, *hook_args, rules=None, **hooks) -> mg.Engine:
        hooks.setdefault("before_download", self.argv(*hook_args) if hook_args else [])
        self.cfg = make_config(self.dir, rules or [ISO_RULE, PHOTO_RULE], hooks=hooks)
        self.tr = FakeTransmission()
        e = make_engine(self.cfg, self.tr)
        self.addCleanup(e.store.close)
        return e

    def iso(self):
        return make_metainfo("ubuntu-24.04.1-desktop-amd64.iso", [("ubuntu-24.04.1-desktop-amd64.iso", 6_000_000_000)])

    def judged(self, e, h) -> mg.Stored:
        self.assertTrue(e.wait_hooks(60))
        return e.store.get(h)

    def test_yes_sends_it(self):
        e = self.engine("exit", "0", json.dumps({"note": "looks right"}))
        t, meta = self.iso()
        self.assertEqual(e.handle(t, meta), "judging")
        self.assertEqual(e.store.get(t.infohash).info, meta, "the info dict is kept while judging")
        row = self.judged(e, t.infohash)
        self.assertEqual((row.decision, row.note, row.tried), ("download", "hook: looks right", True))
        self.assertEqual(len(self.tr.of_kind("add")), 1)

    def test_no_rejects_it(self):
        e = self.engine("exit", "10", json.dumps({"note": "a fake"}))
        t, meta = self.iso()
        e.handle(t, meta)
        row = self.judged(e, t.infohash)
        self.assertEqual((row.decision, row.note, row.tried), ("rejected", "hook: a fake", True))
        self.assertEqual(self.tr.calls, [], "nothing went to Transmission")
        self.assertEqual(e.apply_history(push=False)["matched"], 0, "and no rule takes it again")

    def test_ask_and_errors_queue_it(self):
        e = self.engine("exit", "20", json.dumps({"note": "not sure"}))
        t, meta = self.iso()
        e.handle(t, meta)
        self.assertEqual(self.judged(e, t.infohash).decision, "queued")
        e2 = self.engine("crash")
        t2, meta2 = make_metainfo("debian-12.iso", [("debian-12.iso", 600_000_000)])
        e2.handle(t2, meta2)
        row = self.judged(e2, t2.infohash)
        self.assertEqual(row.decision, "queued", "on_error = ask by default")
        self.assertTrue(row.note.startswith("hook: exit code 1"), row.note)

    def test_on_error_skip(self):
        e = self.engine("crash", on_error="skip")
        t, meta = self.iso()
        e.handle(t, meta)
        self.assertEqual(self.judged(e, t.infohash).decision, "rejected")

    def test_the_lock_is_free_while_a_hook_runs(self):
        e = self.engine("sleep", "2", "0")
        t, meta = self.iso()
        e.handle(t, meta)
        got = []

        def probe():                    # another thread, as the page's would be
            ok = e.lock.acquire(timeout=0.5)
            got.append(ok)
            if ok:
                e.lock.release()
        th = threading.Thread(target=probe)
        th.start()
        th.join()
        self.assertEqual(got, [True])
        self.assertEqual(e.store.get(t.infohash).decision, "judging")
        self.assertEqual(self.judged(e, t.infohash).decision, "download")

    def test_wanted_narrows_the_selection(self):
        files = [("001.jpg", 5_000_000), ("002.png", 4_000_000), ("readme.txt", 2000), (".pad/65536", 65536)]
        e = self.engine("exit", "0", json.dumps({"wanted": [0]}))
        t, meta = make_metainfo("Nature Wallpapers 4K", files)
        e.handle(t, meta)
        self.assertEqual(self.judged(e, t.infohash).decision, "download")
        self.assertEqual(self.tr.of_kind("set"), [("set", [1], {"files-unwanted": [1, 2, 3]})])
        e2 = self.engine("exit", "0", json.dumps({"wanted": [2]}))
        t2, meta2 = make_metainfo("Wallpapers again", files)
        e2.handle(t2, meta2)
        row = self.judged(e2, t2.infohash)
        self.assertEqual((row.decision, row.note), ("rejected", "hook: the hook wanted none of the files the rule takes"))

    def test_dry_run_takes_it_anyway(self):
        e = self.engine("exit", "10", json.dumps({"note": "a fake"}), dry_run=True)
        t, meta = self.iso()
        e.handle(t, meta)
        row = self.judged(e, t.infohash)
        self.assertEqual(row.decision, "download")
        self.assertEqual(row.note, "hook said no (dry run, taken anyway): a fake")

    def test_a_rule_can_switch_the_hook_off_or_use_its_own(self):
        rec = self.dir / "rec.jsonl"
        own = {**PHOTO_RULE, "before_download": self.argv("record", str(rec), "20")}
        off = {**ISO_RULE, "before_download": []}
        e = self.engine("exit", "10", rules=[off, own])
        t, meta = self.iso()
        self.assertEqual(e.handle(t, meta), "download", "no hook for this rule")
        w, wmeta = make_metainfo("Nature Wallpapers 4K", [("001.jpg", 5_000_000), ("readme.txt", 2000)])
        self.assertEqual(e.handle(w, wmeta), "judging")
        self.assertEqual(self.judged(e, w.infohash).decision, "queued", "its own hook said ask")
        got = json.loads(rec.read_text(encoding="utf-8").splitlines()[0])
        self.assertEqual((got["hook"], got["rule"]["name"], got["torrent"]["name"]),
                         ("before_download", "photo-packs", "Nature Wallpapers 4K"))
        self.assertEqual(got["torrent"]["files"][0], {"index": 0, "path": "001.jpg", "size": 5_000_000, "type": "jpg",
                                                      "wanted": True})
        self.assertEqual((got["match"]["wanted"], got["magnetifier"]["version"]), ([0], mg.__version__))

    def test_ask_first_rules_still_ask_after_a_yes(self):
        e = self.engine("exit", "0", rules=[{**ISO_RULE, "ask": True}])
        t, meta = self.iso()
        e.handle(t, meta)
        self.assertEqual(self.judged(e, t.infohash).decision, "queued")

    def test_decided_meanwhile(self):
        e = self.engine("sleep", "1.5", "0")
        t, meta = self.iso()
        e.handle(t, meta)
        e.dismiss(t.infohash)
        self.assertEqual(self.judged(e, t.infohash).decision, "dismissed", "the hook's late yes changes nothing")

    def test_resume_judges_again(self):
        e = self.engine("exit", "10")
        t, meta = self.iso()
        e.store.insert(t, "linux-iso", "judging", info=meta)
        self.assertEqual(e.resume_judging(), 1)
        self.assertEqual(self.judged(e, t.infohash).decision, "rejected")

    def test_apply_history_judges_too(self):
        e = self.engine("exit", "10")
        t, meta = self.iso()
        e.store.insert(t, None, "none")
        out = e.apply_history(push=True)
        self.assertEqual(out["decisions"], {"judging": 1})
        self.assertEqual(self.judged(e, t.infohash).decision, "rejected")

    def test_a_dry_engine_runs_no_hooks(self):
        self.cfg = make_config(self.dir, [ISO_RULE], hooks={"before_download": self.argv("exit", "10")})
        e = make_engine(self.cfg, None, dry=True)
        self.addCleanup(e.store.close)
        t, meta = self.iso()
        self.assertEqual(e.handle(t, meta), "dry")


class PostHookTests(HookBase):
    def job(self) -> tuple[PostJob, Path, Path, FakeTransmission]:
        staging, dest = self.dir / "staging", self.dir / "dest"
        (staging / "Pack").mkdir(parents=True)
        (staging / "Pack" / "a.iso").write_text("a")
        (staging / "Pack" / "b.txt").write_text("b")
        tr = FakeTransmission(download_dir=str(staging))
        job = PostJob("a" * 40, "Pack", 1, None, [("Pack/a.iso", 1), ("Pack/b.txt", 1)], [0], str(staging))
        return job, staging, dest, tr

    def run_job(self, job, dest, tr, hooks):
        downloads = {**config.DOWNLOADS, "destination": str(dest)}
        return run_job(job, downloads, {"staging_dir": "", "staging_dir_local": ""}, tr, None,
                       {**config.HOOKS, **hooks}, str(self.dir), "9.9")

    def test_after_download_no_removes_it_with_its_data(self):
        job, staging, dest, tr = self.job()
        res = self.run_job(job, dest, tr, {"after_download": self.argv("exit", "10", json.dumps({"note": "corrupt"}))})
        self.assertEqual((res["rejected"], res["removed"], res["note"], res["moved"]), (True, True, "hook: corrupt", []))
        self.assertEqual(tr.calls, [("remove", [1], True)])
        self.assertFalse(dest.exists())

    def test_after_download_yes_then_after_move_with_the_paths(self):
        job, staging, dest, tr = self.job()
        rec = self.dir / "rec.jsonl"
        res = self.run_job(job, dest, tr, {"after_download": self.argv("record", str(rec), "0"),
                                           "after_move": self.argv("record", str(rec), "10")})
        self.assertTrue(res["ok"])
        self.assertTrue((dest / "a.iso").is_file())
        after_dl, after_mv = [json.loads(x) for x in rec.read_text(encoding="utf-8").splitlines()]
        self.assertEqual(after_dl["paths"], {"staging": str(staging), "files": [str(staging / "Pack/a.iso")]})
        self.assertEqual((after_dl["magnetifier"]["version"], after_dl["match"]["wanted"]), ("9.9", [0]))
        self.assertEqual(after_mv["paths"]["moved"], [str(dest / "a.iso")])
        self.assertEqual([(h["hook"], h["verdict"]) for h in res["hooks"]], [("after_download", "yes"), ("after_move", "no")],
                         "after_move is only logged: its no changes nothing")

    def test_after_download_unsure_keeps_the_files(self):
        job, staging, dest, tr = self.job()
        res = self.run_job(job, dest, tr, {"after_download": self.argv("exit", "20", json.dumps({"note": "hm"}))})
        self.assertTrue(res["ok"] and (dest / "a.iso").is_file())
        self.assertEqual(res["note"], "hook unsure, kept: hm")

    def test_in_the_engine_a_no_after_download_is_a_rejection(self):
        tr = FakeTransmission()
        cfg = make_config(self.dir, [ISO_RULE], hooks={"after_download": self.argv("exit", "10")})
        e = make_engine(cfg, tr)
        self.addCleanup(e.store.close)
        t, meta = make_metainfo("ubuntu.iso", [("ubuntu.iso", 10)])
        e.handle(t, meta)
        job = PostJob(t.infohash, t.name, 1, cfg.rules[0], [("ubuntu.iso", 10)], [0], str(self.dir))
        e.post_done(job, {"ok": False, "rejected": True, "note": "hook: no", "errors": []})
        self.assertEqual(e.store.get(t.infohash).decision, "rejected")


class HookCommandTests(HookBase):
    def test_hook_command(self):
        cfg = make_config(self.dir, [ISO_RULE], hooks={"before_download": self.argv("exit", "20", json.dumps({"note": "hm"}))})
        db = str(self.dir / "s.sqlite3")

        def run(*argv):
            out, err = io.StringIO(), io.StringIO()
            with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                code = mg.main(["-c", str(cfg.path), "--db", db, *argv])
            return code, out.getvalue(), err.getvalue()

        magnet = "magnet:?xt=urn:btih:" + "c" * 40 + "&dn=debian-12.iso"
        code, out, _ = run("hook", "before_download", magnet)
        self.assertEqual(code, 20)
        r = json.loads(out)
        self.assertEqual((r["verdict"], r["note"], r["acted"]), ("ask", "hm", "ask"))
        code, out, _ = run("hook", "before_download", magnet, "--payload")
        self.assertEqual((code, json.loads(out)["rule"]["name"]), (0, "linux-iso"))
        code, _, err = run("hook", "after_move", magnet)
        self.assertEqual(code, 2)
        self.assertIn("no after_move hook", err)
        code, _, err = run("hook", "before_download", "magnet:?xt=urn:btih:" + "d" * 40 + "&dn=naked")
        self.assertEqual(code, 2)
        self.assertIn("blacklist", err)


if __name__ == "__main__":
    unittest.main()
