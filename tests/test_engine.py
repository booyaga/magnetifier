import contextlib
import io
import json
import os
import sys
import tempfile
import time
import unittest
import zipfile
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import config as cfgmod  # noqa: E402
import magnetifier as mg  # noqa: E402
from fakes import (FIXTURES, ROOT, FakeTransmission, force_tick, load_fixtures, make_config, make_engine,  # noqa: E402
                   make_metainfo, tr_names)
from matching import Torrent  # noqa: E402
from post import PostWorker  # noqa: E402

ISO_RULE = {"name": "linux-iso", "require_any": ["ubuntu", "debian"], "exclude": ["beta"], "ext_allow": ["iso"],
            "label": "iso"}
DOOM_RULE = {"name": "doom-shareware", "require_all": ["doom", "shareware"], "ext_allow": ["wad", "exe", "txt", "zip"],
             "ext_deny": []}
PHOTO_RULE = {"name": "photo-packs", "require_any": ["wallpaper", "wallpapers", "nature"], "ext_allow": ["jpg", "png"],
              "min_allowed_share": 0.9}
LOG_RULE = {"name": "watch-archives", "action": "log", "require_any": ["archive", "collection"], "ext_allow": ["zip", "rar"]}
DEFAULTS = {"ext_deny": ["exe"]}
FX = load_fixtures()


def nature():
    return make_metainfo("Nature Wallpapers 4K", [("001.jpg", 5_000_000), ("002.png", 4_000_000),
                                                   ("readme.txt", 2000), (".pad/65536", 65536)])


class Recorder(mg.Log):
    """A log that keeps its events for the test to read."""

    def __init__(self):
        super().__init__(quiet=True)
        self.events: list[tuple[str, dict]] = []

    def event(self, ev: str, **kw) -> None:
        self.events.append((ev, kw))


class EngineBase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.dir = Path(self.tmp.name)

    def engine(self, rules=None, tr=None, dry=False, defaults=DEFAULTS, **sections) -> mg.Engine:
        self.cfg = make_config(self.dir, rules if rules is not None else [ISO_RULE, DOOM_RULE, PHOTO_RULE, LOG_RULE],
                               defaults, **sections)
        e = make_engine(self.cfg, tr, dry)
        self.addCleanup(e.store.close)
        return e

    def wait_decision(self, e: mg.Engine, h: str, wanted: set[str], seconds: float = 10.0) -> str:
        deadline = time.monotonic() + seconds
        while time.monotonic() < deadline:
            with e.lock:
                d = e.store.get(h).decision
            if d in wanted:
                return d
            time.sleep(0.05)
        return d


class ShippedRulesTests(EngineBase):
    def test_fixtures_through_the_shipped_rules(self):
        cfg = cfgmod.load_config(ROOT / "rules.example.toml")   # the shipped example, not the user's rules.toml
        e = make_engine(cfg, None, dry=True)
        self.addCleanup(e.store.close)
        for t in mg.source_jsonl(str(FIXTURES)):
            if t is not None:
                e.handle(t)
        self.assertEqual(e.store.stats()["by_decision"], {"dry": 4, "blocked": 1, "log": 1, "none": 5})
        by = {h: e.store.get(t.infohash) for h, t in FX.items()}
        self.assertEqual({h: by[h].rule for h in ("01", "02", "03", "08")},
                         {"01": "linux-iso", "02": "doom-shareware", "03": "photo-packs", "08": "linux-iso"})
        self.assertEqual((by["05"].decision, by["05"].note, by["05"].tried), ("blocked", "写真集", False))
        self.assertEqual((by["06"].decision, by["06"].rule, by["06"].tried), ("log", "watch-archives", False))
        self.assertFalse(by["01"].tried, "a dry run leaves everything untried")
        self.assertFalse(by["07"].tried)
        feed = {f["hash"][-2:]: f for f in e.feed}
        self.assertEqual((feed["05"]["name"], feed["05"]["blocked"]), ("", "写真集"))
        self.assertEqual(feed["01"]["name"], FX["01"].name)
        self.assertEqual(dict(e.counts), {"seen": 11, "new": 11, "blocked": 1, "matched": 5, "dry": 4, "log": 1})
        self.assertEqual(e.handle(FX["01"]), "repeat")

    def test_source_jsonl(self):
        items = [t for t in mg.source_jsonl(str(FIXTURES)) if t is not None]
        self.assertEqual(len(items), 11)
        self.assertEqual(items[0].name, "ubuntu-24.04.1-desktop-amd64.iso")


class PushTests(EngineBase):
    def test_metainfo_match_selects_files_and_starts(self):
        tr = FakeTransmission()
        e = self.engine(tr=tr)
        t, meta = nature()
        self.assertEqual(e.handle(t, meta), "download")
        self.assertEqual(tr.of_kind("add"), [("add", t.infohash, True, True, [], "")])
        self.assertEqual(tr.of_kind("set"), [("set", [1], {"files-unwanted": [2, 3]})])
        self.assertEqual(tr.of_kind("start"), [("start", [1])])
        row = e.store.get(t.infohash)
        self.assertEqual((row.decision, row.tr_id, row.rule, row.tried, row.info), ("download", 1, "photo-packs", True, meta))
        self.assertEqual(row.torrent.files, tr_names(t.name, t.files), "Transmission's file list is kept")
        self.assertEqual((e.pusher.active, e.pusher.watched[1].phase), (1, "download"))
        self.assertEqual(e.all_counts()["download"], 1)

    def test_magnet_match_waits_for_metadata(self):
        tr = FakeTransmission()
        e = self.engine(tr=tr)
        t = FX["03"]
        self.assertEqual(e.handle(t), "pending")
        self.assertEqual(tr.of_kind("add"), [("add", t.infohash, False, False, [], "")])
        self.assertEqual(e.store.get(t.infohash).decision, "pending")
        force_tick(e)
        self.assertEqual(e.pusher.watched[1].phase, "pending")
        tr.give_metadata(1, t.name, t.files)
        force_tick(e)
        self.assertEqual(e.store.get(t.infohash).decision, "download")
        self.assertEqual(tr.of_kind("set"), [("set", [1], {"files-unwanted": [4, 5]})])
        self.assertEqual(tr.of_kind("start"), [], "a magnet was added running; no start needed")

    def test_metadata_timeout(self):
        tr = FakeTransmission()
        e = self.engine(tr=tr)
        e.cfg.downloads["metadata_timeout"] = 0.01
        self.assertEqual(e.handle(FX["01"]), "pending")
        time.sleep(0.03)
        force_tick(e)
        self.assertEqual(e.store.get(FX["01"].infohash).decision, "nometa")
        self.assertEqual(tr.of_kind("remove"), [("remove", [1], True)])
        self.assertEqual(e.pusher.watched, {})
        self.assertEqual(e.all_counts()["nometa"], 1)

    def test_rejected_when_the_metadata_disappoints(self):
        tr = FakeTransmission()
        e = self.engine(rules=[ISO_RULE], tr=tr)
        t = Torrent("f" * 40, "ubuntu-24.04-live.iso", [])
        self.assertEqual(e.handle(t), "pending")
        tr.give_metadata(1, t.name, [("ubuntu-24.04-live.iso/cover.jpg", 10), ("ubuntu-24.04-live.iso/notes.txt", 5)])
        force_tick(e)
        row = e.store.get(t.infohash)
        self.assertEqual((row.decision, row.note), ("rejected", "no file passes the file filters"))
        self.assertEqual(tr.of_kind("remove"), [("remove", [1], True)])
        self.assertEqual(e.pusher.active, 0)

    def test_done_without_a_post_worker(self):
        tr = FakeTransmission()
        e = self.engine(tr=tr)
        t, meta = nature()
        e.handle(t, meta)
        tr.progress(1, 1.0)
        force_tick(e)
        row = e.store.get(t.infohash)
        self.assertEqual((row.decision, row.note), ("finished", "no post-processing worker"))
        self.assertIsNotNone(row.done_at)
        self.assertEqual(tr.of_kind("stop"), [("stop", [1])])
        self.assertEqual(e.pusher.watched, {})
        c = e.all_counts()
        self.assertEqual((c["done"], c["finished"]), (1, 1))

    def test_done_with_the_post_worker_moves_the_files(self):
        staging = self.dir / "staging"
        dest = self.dir / "dest"
        staging.mkdir()
        tr = FakeTransmission(download_dir=str(staging))
        e = self.engine(rules=[DOOM_RULE], tr=tr,
                        downloads={"destination": str(dest), "routes": [{"types": ["zip"], "dir": str(dest / "zips")}]})
        e.post = PostWorker(tr, None, e.post_done)
        e.pusher.post = e.post
        e.post.start()
        t, meta = make_metainfo("DOOM Shareware v1.9", [("doom19s.zip", 100), ("README.TXT", 10), ("DOOM1.WAD", 50),
                                                         ("DOOM.EXE", 20)])
        self.assertEqual(e.handle(t, meta), "download")
        top = staging / t.name
        top.mkdir()
        with zipfile.ZipFile(top / "doom19s.zip", "w") as zf:
            zf.writestr("doom19s.txt", "contents")
        for f in ("README.TXT", "DOOM1.WAD", "DOOM.EXE"):
            (top / f).write_text(f)
        tr.progress(1, 1.0)
        force_tick(e)
        self.assertEqual(self.wait_decision(e, t.infohash, {"finished", "post-failed"}), "finished")
        row = e.store.get(t.infohash)
        self.assertTrue(row.post["ok"], row.post)
        self.assertEqual(len(row.post["moved"]), 4)
        for f in ("README.TXT", "DOOM1.WAD", "DOOM.EXE"):
            self.assertTrue((dest / f).is_file(), f)
        self.assertTrue((dest / "zips" / "doom19s" / "doom19s.txt").is_file())
        self.assertFalse((dest / "zips" / "doom19s.zip").exists())
        self.assertFalse(top.exists())
        self.assertEqual(tr.of_kind("remove"), [("remove", [1], True)])
        self.assertEqual((e.pusher.active, e.post.pending()), (0, 0))

    def test_stall(self):
        tr = FakeTransmission()
        e = self.engine(tr=tr)
        e.cfg.downloads["stall_hours"] = 1e-7
        t, meta = nature()
        e.handle(t, meta)
        time.sleep(0.02)
        force_tick(e)
        row = e.store.get(t.infohash)
        self.assertEqual(row.decision, "stalled")
        self.assertTrue(row.note.startswith("no progress"))
        self.assertEqual(tr.of_kind("remove"), [("remove", [1], True)])

    def test_no_stall_while_transmission_queues_it(self):
        tr = FakeTransmission()
        e = self.engine(tr=tr)
        e.cfg.downloads["stall_hours"] = 1e-7
        t, meta = nature()
        e.handle(t, meta)
        rec = e.pusher.log = Recorder()
        tr.torrents[1]["queued"] = True          # status 3: held in Transmission's own download queue
        for _ in range(3):
            time.sleep(0.02)
            force_tick(e)
        self.assertEqual(e.store.get(t.infohash).decision, "download", "waiting in Transmission's queue is no stall")
        self.assertEqual([ev for ev, _ in rec.events], ["transmission-queue"], "logged once")
        tr.torrents[1]["queued"] = False
        time.sleep(0.02)
        force_tick(e)
        self.assertEqual(e.store.get(t.infohash).decision, "stalled", "the timer runs again once it may download")

    def test_seed_mode_waits_for_transmission(self):
        tr = FakeTransmission()
        e = self.engine(tr=tr, downloads={"when_done": "seed"})
        t, meta = nature()
        e.handle(t, meta)
        tr.progress(1, 1.0)
        force_tick(e)
        self.assertEqual(e.store.get(t.infohash).decision, "done")
        force_tick(e)
        self.assertEqual(e.store.get(t.infohash).decision, "done", "still seeding")
        tr.torrents[1]["finished"] = True
        force_tick(e)
        self.assertEqual(e.store.get(t.infohash).decision, "finished")

    def test_seed_hours_limit(self):
        tr = FakeTransmission()
        e = self.engine(tr=tr, downloads={"when_done": "seed"})
        e.cfg.downloads["seed_hours"] = 1e-7
        t, meta = nature()
        e.handle(t, meta)
        tr.progress(1, 1.0)
        force_tick(e)
        time.sleep(0.02)
        force_tick(e)
        self.assertEqual(e.store.get(t.infohash).decision, "finished")

    def test_gone(self):
        tr = FakeTransmission()
        e = self.engine(tr=tr)
        t, meta = nature()
        e.handle(t, meta)
        tr.torrents.clear()
        force_tick(e)
        self.assertEqual(e.store.get(t.infohash).decision, "gone")
        self.assertEqual(e.pusher.watched, {})

    def test_duplicate(self):
        tr = FakeTransmission()
        e = self.engine(tr=tr)
        t, meta = nature()
        import base64
        tr.add(metainfo_b64=base64.b64encode(meta).decode())
        self.assertEqual(e.handle(t, meta), "dup")
        self.assertEqual(e.store.get(t.infohash).decision, "dup")
        self.assertEqual(e.store.get(t.infohash).tr_id, 1)

    def test_transmission_error(self):
        tr = FakeTransmission(fail=True)
        e = self.engine(tr=tr)
        self.assertEqual(e.handle(FX["01"]), "error")
        row = e.store.get(FX["01"].infohash)
        self.assertEqual((row.decision, row.note), ("error", "fake: refused"))
        self.assertEqual(e.pusher.last_error, "fake: refused")

    def test_resume_after_a_restart(self):
        tr = FakeTransmission()
        e = self.engine(tr=tr)
        t, meta = nature()
        e.handle(t, meta)
        e2 = mg.Engine(self.cfg, e.store, e.log, mg.Pusher(tr, e.store, e.log, lambda: self.cfg))
        self.assertEqual(e2.pusher.resume(self.cfg.rules_by_name), 1)
        w = e2.pusher.watched[1]
        self.assertEqual((w.phase, w.rule.name, w.torrent.infohash), ("download", "photo-packs", t.infohash))
        tr.progress(1, 1.0)
        force_tick(e2)
        self.assertEqual(e.store.get(t.infohash).decision, "finished")


class DecisionTests(EngineBase):
    def test_dry_engine(self):
        e = self.engine(dry=True)
        self.assertTrue(e.dry)
        self.assertEqual(e.handle(FX["01"]), "dry")
        self.assertFalse(e.store.get(FX["01"].infohash).tried, "a dry decision is not a try")
        with self.assertRaises(RuntimeError):
            e.push_stored(FX["01"].infohash)

    def test_log_rule(self):
        e = self.engine(tr=FakeTransmission())
        self.assertEqual(e.handle(FX["06"]), "log")
        row = e.store.get(FX["06"].infohash)
        self.assertEqual((row.rule, row.tried), ("watch-archives", False))

    def test_ask_rule_queue_approve_dismiss(self):
        tr = FakeTransmission()
        e = self.engine(rules=[{**PHOTO_RULE, "ask": True}, ISO_RULE], tr=tr)
        t, meta = nature()
        self.assertEqual(e.handle(t, meta), "queued")
        row = e.store.get(t.infohash)
        self.assertEqual((row.tried, row.info is not None, row.pushed_at is not None), (True, True, True))
        self.assertEqual(tr.calls, [])
        self.assertEqual(e.push_stored(t.infohash), "download")
        self.assertEqual(tr.of_kind("add"), [("add", t.infohash, True, True, [], "")])
        t2 = FX["03"]
        self.assertEqual(e.handle(t2), "queued")
        e.dismiss(t2.infohash)
        self.assertEqual(e.store.get(t2.infohash).decision, "dismissed")
        with self.assertRaises(ValueError):
            e.dismiss(t.infohash)
        with self.assertRaises(ValueError):
            e.push_stored(t.infohash)
        with self.assertRaises(KeyError):
            e.push_stored("0" * 40)

    def test_manual_download_of_anything_stored(self):
        tr = FakeTransmission()
        e = self.engine(tr=tr)
        self.assertEqual(e.handle(FX["07"]), "none")
        self.assertEqual(e.push_stored(FX["07"].infohash), "pending")
        row = e.store.get(FX["07"].infohash)
        self.assertEqual((row.decision, row.rule), ("pending", "manual"))
        tr.give_metadata(1, FX["07"].name, FX["07"].files)
        force_tick(e)
        self.assertEqual(e.store.get(FX["07"].infohash).decision, "download")
        self.assertEqual(tr.of_kind("set"), [], "the manual rule wants every file")

    def test_max_active_and_promotion(self):
        tr = FakeTransmission()
        e = self.engine(rules=[ISO_RULE], tr=tr, downloads={"max_active": 1})
        t1, m1 = make_metainfo("ubuntu-24.04.iso", [("ubuntu-24.04.iso", 10)])
        t2, m2 = make_metainfo("debian-12.iso", [("debian-12.iso", 10)])
        self.assertEqual(e.handle(t1, m1), "download")
        self.assertEqual(e.handle(t2, m2), "waiting")
        self.assertEqual([r["infohash"] for r in e.store.waiting()], [t2.infohash])
        force_tick(e)
        self.assertEqual(len(tr.of_kind("add")), 1, "no slot yet")
        tr.progress(1, 1.0)
        force_tick(e)
        self.assertEqual(e.store.get(t1.infohash).decision, "finished")
        self.assertEqual(e.store.get(t2.infohash).decision, "download")
        self.assertEqual(len(tr.of_kind("add")), 2)
        self.assertEqual(e.pusher.active, 1)
        t3, m3 = make_metainfo("debian-11.iso", [("debian-11.iso", 10)])
        e.store.insert(t3, None, "none", info=m3)
        self.assertEqual(e.push_stored(t3.infohash), "waiting")

    def test_apply_history_and_reset(self):
        tr = FakeTransmission()
        e = self.engine(rules=[ISO_RULE], tr=tr)
        for t in FX.values():
            e.handle(t)
        self.assertEqual(len(tr.of_kind("add")), 2)
        pre = e.apply_history(push=False)
        self.assertEqual((pre["scanned"], pre["matched"], pre["per_rule"]), (9, 0, {}))
        e.replace_rules([ISO_RULE, DOOM_RULE, LOG_RULE])
        pre = e.apply_history(push=False)
        self.assertEqual((pre["scanned"], pre["per_rule"], pre["pushed"]), (9, {"doom-shareware": 1, "watch-archives": 1}, False))
        self.assertEqual(e.store.get(FX["02"].infohash).decision, "none", "a preview changes nothing")
        out = e.apply_history(push=True)
        self.assertEqual(out["decisions"], {"pending": 1, "log": 1})
        self.assertEqual(e.store.get(FX["02"].infohash).decision, "pending")
        self.assertEqual(e.store.get(FX["06"].infohash).decision, "log")
        self.assertEqual(len(tr.of_kind("add")), 3)
        out = e.reset_tried()
        self.assertEqual(out, {"reset": 8})
        self.assertEqual(e.store.get(FX["05"].infohash).decision, "none")
        self.assertEqual(e.store.get(FX["01"].infohash).decision, "pending", "what is in Transmission stays")
        e.apply_history(push=False)
        row = e.store.get(FX["05"].infohash)
        self.assertEqual((row.decision, row.note), ("blocked", "写真集"), "the preview re-marks blocked torrents")
        out = e.reset_tried(apply=True)
        self.assertEqual(out["reset"], 8)
        self.assertEqual(out["applied"]["decisions"], {"log": 1}, "02 is pending now, so only the log rule matches")

    def test_try_torrent(self):
        tr = FakeTransmission()
        e = self.engine(tr=tr)
        line = json.dumps({"infoHash": "d" * 40, "name": "ubuntu-24.04.2-live-server-amd64.iso",
                           "files": [{"path": "ubuntu-24.04.2-live-server-amd64.iso", "size": 3_000_000_000}]})
        out = e.try_torrent(line)
        self.assertEqual((out["rule"], out["files_known"], out["blocked"], out["stored"]), ("linux-iso", True, "", None))
        iso = [r for r in out["results"] if r["rule"] == "linux-iso"][0]
        self.assertEqual((iso["match"], iso["reason"]), (True, "wanted 1 of 1 files"))
        self.assertEqual(e.store.get("d" * 40).decision, "none", "kept for later")
        out = e.try_torrent("D" * 40)
        self.assertEqual((out["files_known"], out["stored"], out["name"]), (True, "none", "ubuntu-24.04.2-live-server-amd64.iso"))
        out = e.try_torrent("d" * 40, push="rule")
        self.assertEqual(out["decision"], "pending")
        self.assertEqual(e.store.get("d" * 40).rule, "linux-iso")
        out = e.try_torrent(json.dumps({"infoHash": "e" * 40, "name": "Family Album 2019", "files": []}))
        self.assertEqual((out["blocked"], out["rule"]), ("family", None))
        out = e.try_torrent("magnet:?xt=urn:btih:" + "b" * 40 + "&dn=debian-12.iso")
        self.assertEqual((out["rule"], out["files_known"]), ("linux-iso", False))
        self.assertIn("file list unknown", [r for r in out["results"] if r["rule"] == "linux-iso"][0]["reason"])
        movie = json.dumps({"infoHash": "c" * 40, "name": "Some.Movie.2023", "files": [{"path": "m.mkv", "size": 5}]})
        with self.assertRaises(ValueError):
            e.try_torrent(movie, push="rule")
        out = e.try_torrent(movie, push="all")
        self.assertEqual((out["decision"], e.store.get("c" * 40).rule), ("pending", "manual"))
        with self.assertRaises(RuntimeError):
            e.try_torrent("a" * 40, fetch=True)
        with self.assertRaises(ValueError):
            e.try_torrent("nonsense")


class FakeCrawler:
    """Stands in for the DHT crawler's fetch_now: answers from a dict of hash -> (Torrent, metainfo)."""

    def __init__(self, known: dict):
        self.known = known
        self.running = True
        self.asked: list[str] = []

    def fetch_now(self, hexh: str, timeout: float = 45.0):
        import concurrent.futures
        self.asked.append(hexh)
        fut: concurrent.futures.Future = concurrent.futures.Future()
        if hexh in self.known:
            fut.set_result(self.known[hexh])
        else:
            fut.set_exception(LookupError("no peers found in the DHT"))
        return fut


class InfoDictTests(EngineBase):
    """The info dict is kept only for torrents a rule took; the rest get it back from the DHT when needed."""

    def test_only_matches_keep_the_info_dict(self):
        tr = FakeTransmission()
        e = self.engine(rules=[ISO_RULE, LOG_RULE, dict(PHOTO_RULE, ask=True)], tr=tr, downloads={"max_active": 1})
        iso, m_iso = make_metainfo("ubuntu-24.04.iso", [("ubuntu-24.04.iso", 10)])
        iso2, m_iso2 = make_metainfo("debian-12.iso", [("debian-12.iso", 10)])
        nat, m_nat = nature()
        arc, m_arc = make_metainfo("Old Archive", [("a.zip", 10)])
        movie, m_movie = make_metainfo("Some.Movie.2023", [("m.mkv", 10)])
        fam, m_fam = make_metainfo("Family Album", [("a.jpg", 5_000_000)])
        got = {t.name: e.handle(t, m) for t, m in [(iso, m_iso), (iso2, m_iso2), (nat, m_nat), (arc, m_arc),
                                                    (movie, m_movie), (fam, m_fam)]}
        self.assertEqual(got, {"ubuntu-24.04.iso": "download", "debian-12.iso": "waiting", "Nature Wallpapers 4K": "queued",
                               "Old Archive": "log", "Some.Movie.2023": "none", "Family Album": "blocked"})
        kept = {t.name: e.store.get(t.infohash).info is not None for t in (iso, iso2, nat, arc, movie, fam)}
        self.assertEqual(kept, {"ubuntu-24.04.iso": True, "debian-12.iso": True, "Nature Wallpapers 4K": True,
                                "Old Archive": False, "Some.Movie.2023": False, "Family Album": False})

    def test_late_push_fetches_the_dict_again(self):
        tr = FakeTransmission()
        e = self.engine(rules=[LOG_RULE], tr=tr)
        t, meta = make_metainfo("debian-12.iso", [("debian-12.iso", 10)])
        self.assertEqual(e.handle(t, meta), "none")
        self.assertIsNone(e.store.get(t.infohash).info)
        e.crawler = FakeCrawler({t.infohash: (t, meta)})
        e.replace_rules([LOG_RULE, ISO_RULE])
        out = e.apply_history(push=True)
        self.assertEqual(out["decisions"], {"download": 1}, "pushed as metainfo: files selected at once")
        self.assertEqual(e.crawler.asked, [t.infohash])
        self.assertEqual(tr.of_kind("add"), [("add", t.infohash, True, True, ["iso"], "")])
        self.assertEqual(e.store.get(t.infohash).info, meta, "the dict is stored again")

    def test_late_push_falls_back_to_a_magnet(self):
        tr = FakeTransmission()
        e = self.engine(rules=[LOG_RULE], tr=tr)
        t, meta = make_metainfo("debian-12.iso", [("debian-12.iso", 10)])
        e.handle(t, meta)
        e.crawler = FakeCrawler({})                        # nobody serves it any more
        self.assertEqual(e.push_stored(t.infohash), "pending")              # the manual all-files rule
        self.assertEqual(tr.of_kind("add"), [("add", t.infohash, False, False, [], "")])
        self.assertEqual(e.crawler.asked, [t.infohash])
        e.crawler = None                                    # no crawler at all: straight to a magnet
        t2, m2 = make_metainfo("ubuntu-24.04.iso", [("ubuntu-24.04.iso", 10)])
        e.handle(t2, m2)
        self.assertEqual(e.push_stored(t2.infohash), "pending")
        self.assertEqual(tr.of_kind("add")[-1], ("add", t2.infohash, False, False, [], ""))

    def test_refetch_outside_the_lock_for_page_actions(self):
        tr = FakeTransmission()
        e = self.engine(rules=[LOG_RULE], tr=tr)
        t, meta = make_metainfo("debian-12.iso", [("debian-12.iso", 10)])
        e.handle(t, meta)
        locked_during_fetch = []

        class Probe(FakeCrawler):
            def fetch_now(self, hexh, timeout=45.0):
                locked_during_fetch.append(e.lock._is_owned())   # RLock: held by this thread?
                return super().fetch_now(hexh, timeout)

        e.crawler = Probe({t.infohash: (t, meta)})
        self.assertEqual(e.push_stored(t.infohash, "linux-iso"), "download")
        self.assertEqual(locked_during_fetch, [False], "the DHT wait must not block the page or the loop")


class RestartTests(EngineBase):
    """Transmission numbers its torrents per session; after it restarts, the watch list must follow the hashes."""

    def test_renumbered_torrents_are_followed_by_hash(self):
        tr = FakeTransmission()
        e = self.engine(tr=tr)
        t1, m1 = nature()
        t2 = FX["01"]
        self.assertEqual((e.handle(t1, m1), e.handle(t2)), ("download", "pending"))
        self.assertEqual(sorted(e.pusher.watched), [1, 2])
        tr.renumber({1: 2, 2: 1})       # Transmission came back with the two the other way round
        force_tick(e)
        self.assertEqual((e.pusher.watched[2].torrent.infohash, e.pusher.watched[1].torrent.infohash),
                         (t1.infohash, t2.infohash))
        self.assertEqual((e.store.get(t1.infohash).tr_id, e.store.get(t2.infohash).tr_id), (2, 1))
        self.assertEqual((e.store.get(t1.infohash).decision, e.store.get(t2.infohash).decision), ("download", "pending"))
        self.assertEqual(e.all_counts().get("gone", 0), 0)
        tr.progress(2, 1.0)             # the renumbered download finishes: Transmission is told under its new number
        force_tick(e)
        self.assertIn(e.store.get(t1.infohash).decision, ("done", "finished"))
        self.assertEqual(tr.of_kind("stop"), [("stop", [2])])

    def test_renumbering_next_to_a_torrent_someone_removed(self):
        tr = FakeTransmission()
        e = self.engine(tr=tr)
        t1, m1 = nature()
        t2, m2 = make_metainfo("debian-12.5.0-amd64-netinst.iso", [("debian-12.5.0-amd64-netinst.iso", 600_000_000)])
        self.assertEqual((e.handle(t1, m1), e.handle(t2, m2)), ("download", "download"))
        tr.remove([1])                  # removed by hand in Transmission ...
        tr.renumber({2: 1})             # ... which then restarted and gave the other one its number
        force_tick(e)
        self.assertEqual(list(e.pusher.watched), [1])
        self.assertEqual(e.pusher.watched[1].torrent.infohash, t2.infohash)
        self.assertEqual((e.store.get(t1.infohash).decision, e.store.get(t2.infohash).decision), ("gone", "download"))
        self.assertEqual(e.store.get(t2.infohash).tr_id, 1)
        self.assertEqual(e.all_counts()["gone"], 1)


class ConfigEditingTests(EngineBase):
    def test_update_settings_writes_the_file(self):
        e = self.engine(dry=True)
        merged = e.update_settings("downloads", {"poll_interval": "2", "destination": "/data"})
        self.assertEqual((merged["poll_interval"], merged["destination"]), (2, "/data"))
        text = self.cfg.path.read_text(encoding="utf-8")
        self.assertIn("poll_interval = 2", text)
        self.assertIn('destination = "/data"', text)
        self.assertEqual(e.cfg.downloads["poll_interval"], 2)
        with self.assertRaises(ValueError):
            e.update_settings("downloads", {"when_done": "later"})
        self.assertIn("poll_interval = 2", self.cfg.path.read_text(encoding="utf-8"))
        with self.assertRaises(ValueError):
            e.update_settings("nope", {})
        t = Torrent("9" * 40, "Nature Wallpapers for Teens", [("a.jpg", 5_000_000)])
        self.assertEqual(e.handle(t), "blocked")
        e.update_settings("blacklist", {"words": "one\ntwo", "enabled": "false"})
        self.assertFalse(e.cfg.bl.enabled)
        self.assertIn("enabled = false", self.cfg.path.read_text(encoding="utf-8"))
        out = e.apply_history(push=True)
        self.assertEqual(out["decisions"], {"dry": 1}, "with the blacklist off the photo rule takes it")
        self.assertEqual(e.store.get(t.infohash).decision, "dry")

    def test_replace_rules(self):
        e = self.engine(rules=[ISO_RULE], dry=True)
        e.replace_rules([ISO_RULE, {"name": "nfo", "ext_allow": ["nfo"], "routes": "nfo = /n", "ask": "true"}])
        self.assertEqual([r.name for r in e.rules], ["linux-iso", "nfo"])
        self.assertTrue(e.rules[1].ask)
        text = self.cfg.path.read_text(encoding="utf-8")
        self.assertIn('name = "nfo"', text)
        self.assertIn('routes = [{ types = ["nfo"], dir = "/n" }]', text)
        with self.assertRaises(ValueError):
            e.replace_rules([{"name": "bad"}])
        self.assertEqual(len(e.rules), 2)
        self.assertIn('name = "nfo"', self.cfg.path.read_text(encoding="utf-8"))

    def test_reload_when_the_file_changes(self):
        e = self.engine(rules=[ISO_RULE])
        other = cfgmod.load_config(self.cfg.path)
        other.raw_rules.append(DOOM_RULE)
        cfgmod.save_config(other)
        later = time.time() + 5
        os.utime(self.cfg.path, (later, later))
        e.reload_if_changed()
        self.assertEqual(len(e.rules), 2)
        self.assertEqual(e.rules_error, "")
        self.cfg.path.write_text("[typo]\nx = 1\n", encoding="utf-8")
        os.utime(self.cfg.path, (later + 5, later + 5))
        e.reload_if_changed()
        self.assertIn("unknown section", e.rules_error)
        self.assertEqual(len(e.rules), 2, "the old rules stay in force")


def renamed_nature():
    """nature()'s files under other names: a renamed re-upload, with another infohash."""
    return make_metainfo("nature wallpapers 4k REPACK", [("pics/a.jpg", 5_000_000), ("pics/b.png", 4_000_000),
                                                          ("info.txt", 2000)])


class ReuploadWakeVersionTests(EngineBase):
    def stall(self, e: mg.Engine, h: str) -> None:
        """Lets a download stall, as the pusher drops one with no progress."""
        e.cfg.downloads["stall_hours"] = 1e-7
        time.sleep(0.02)
        force_tick(e)
        e.cfg.downloads["stall_hours"] = 48
        self.assertEqual(e.store.get(h).decision, "stalled")

    def test_a_renamed_reupload_is_not_taken_again(self):
        tr = FakeTransmission()
        e = self.engine(tr=tr)
        t, meta = nature()
        self.assertEqual(e.handle(t, meta), "download")
        t2, meta2 = renamed_nature()
        self.assertEqual(e.handle(t2, meta2), "reupload")
        row = e.store.get(t2.infohash)
        self.assertEqual((row.rule, row.tried, row.note),
                         ("photo-packs", False, f"same files as 'Nature Wallpapers 4K' (download), {t.infohash}"))
        self.assertEqual(len(tr.of_kind("add")), 1, "nothing is sent for the copy")
        self.assertEqual(e.all_counts()["reupload"], 1)
        self.stall(e, t.infohash)
        out = e.apply_history(push=True)
        self.assertEqual(out["decisions"], {"pending": 1}, "the copy that was taken failed: apply takes the other")
        self.assertEqual(e.store.get(t2.infohash).decision, "pending")

    def test_a_dry_run_shows_reuploads_too(self):
        e = self.engine(dry=True)
        t, meta = nature()
        e.store.insert(t, "photo-packs", "finished")
        self.assertEqual(e.handle(*renamed_nature()), "reupload")

    def test_wake_a_stalled_download_seen_again(self):
        tr = FakeTransmission()
        e = self.engine(tr=tr)
        t, meta = nature()
        e.handle(t, meta)
        self.stall(e, t.infohash)
        e.emit("wake", t.infohash)                  # what the crawler's KnownHashes sends
        e.drain()
        row = e.store.get(t.infohash)
        self.assertEqual((row.decision, row.wakes, row.note), ("download", 1, "seen in the DHT again (wake 1 of 2)"))
        self.assertEqual(tr.of_kind("add")[-1][:3], ("add", t.infohash, True), "pushed with the info dict it kept")
        self.assertEqual(e.all_counts()["woken"], 1)
        self.assertEqual(e.wake(t.infohash), "", "only a torrent that failed is woken")
        self.stall(e, t.infohash)
        self.assertEqual(e.wake(t.infohash), "download")
        self.stall(e, t.infohash)
        self.assertEqual(e.wake(t.infohash), "", "at most [downloads] wake times")
        self.assertEqual(e.store.get(t.infohash).wakes, 2)

    def test_wake_needs_its_rule_and_no_other_copy(self):
        tr = FakeTransmission()
        e = self.engine(tr=tr)
        t, meta = nature()
        e.handle(t, meta)
        self.stall(e, t.infohash)
        e.cfg.downloads["wake"] = 0
        self.assertEqual(e.wake(t.infohash), "", "wake = 0: never")
        e.cfg.downloads["wake"] = 2
        e.replace_rules([ISO_RULE])
        self.assertEqual(e.wake(t.infohash), "", "its rule is gone")
        e.replace_rules([dict(PHOTO_RULE, ask=True)])
        t2, meta2 = renamed_nature()
        self.assertEqual(e.handle(t2, meta2), "queued", "the copy that was taken failed: the re-upload is taken")
        self.assertEqual(e.wake(t.infohash), "", "another copy was taken meanwhile")
        e.dismiss(t2.infohash)
        self.assertEqual(e.wake(t.infohash), "queued", "a fresh match of its rule: ask first asks again")
        self.assertEqual(e.store.get(t.infohash).wakes, 1)

    def test_a_dry_engine_wakes_nothing(self):
        e = self.engine(dry=True)
        t, _ = nature()
        e.store.insert(t, "photo-packs", "stalled")
        self.assertEqual(e.wake(t.infohash), "")

    def test_rule_versions_are_kept_with_what_they_decided(self):
        tr = FakeTransmission()
        e = self.engine(tr=tr)
        v1 = e.cfg.rules_by_name["photo-packs"].version
        t, meta = nature()
        e.handle(t, meta)
        e.replace_rules([ISO_RULE, DOOM_RULE, dict(PHOTO_RULE, require_any=["wallpaper", "nature", "landscape"]),
                         LOG_RULE])
        v2 = e.cfg.rules_by_name["photo-packs"].version
        self.assertNotEqual(v1, v2)
        t3, meta3 = make_metainfo("Landscape pack", [("1.jpg", 3_000_000), ("2.jpg", 3_100_000)])
        self.assertEqual(e.handle(t3, meta3), "download")
        tr.progress(1, 1.0)
        force_tick(e)
        self.assertEqual(e.store.get(t.infohash).decision, "finished")
        self.assertEqual([r["infohash"] for r in e.store.find(version=v1)], [t.infohash],
                         "a download that ends under a newer version keeps the version that took it")
        self.assertEqual([r["infohash"] for r in e.store.find(version=v2)], [t3.infohash])
        self.assertEqual([(r["version"], r["decided"]) for r in e.store.rule_versions("photo-packs")],
                         [(v1, {"finished": 1}), (v2, {"download": 1})])


class LogTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = os.path.join(self.tmp.name, "m.log")

    def lines(self, suffix: str = "") -> list[dict]:
        p = Path(self.path + suffix)
        return [json.loads(x) for x in p.read_text(encoding="utf-8").splitlines()] if p.exists() else []

    def test_rotation_keeps_every_line_whole(self):
        log = mg.Log(self.path, quiet=True, max_bytes=400, keep=2)
        for n in range(60):
            log.event("tick", n=n)
        log.close()
        self.assertFalse(os.path.exists(self.path + ".3"), "only two old files are kept")
        ns = [x["n"] for x in self.lines(".2") + self.lines(".1") + self.lines()]
        self.assertGreater(ns[0], 0, "the oldest lines went with the oldest file")
        self.assertEqual(ns, list(range(ns[0], 60)), "no line lost, doubled or split across the files kept")
        for suffix in (".1", ".2"):
            size = os.path.getsize(self.path + suffix)
            self.assertGreaterEqual(size, 400, "a file rotates after the line that crossed the limit")
            self.assertLess(size, 500)

    def test_a_file_that_cannot_be_renamed_keeps_its_lines(self):
        log = mg.Log(self.path, quiet=True, max_bytes=200, keep=2)
        self.addCleanup(log.close)
        tried = []

        def refuse(src, dst):
            tried.append(src)
            raise PermissionError("another program holds it open")

        err = io.StringIO()
        with mock.patch.object(mg.os, "replace", refuse), contextlib.redirect_stderr(err):
            for n in range(10):
                log.event("tick", n=n)
        self.assertEqual([x["n"] for x in self.lines()], list(range(10)), "writing went on in the same file")
        self.assertEqual(tried, [self.path], "one try, then not again before another MiB")
        self.assertIn("could not rotate", err.getvalue())
        self.assertFalse(os.path.exists(self.path + ".1"))
        self.assertGreater(log.rotate_at, os.path.getsize(self.path))


if __name__ == "__main__":
    unittest.main()
