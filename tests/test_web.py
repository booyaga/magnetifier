import contextlib
import io
import json
import sys
import tempfile
import unittest
import urllib.error
import urllib.request
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import webui  # noqa: E402
from fakes import FakeTransmission, load_fixtures, make_config, make_engine, make_metainfo  # noqa: E402

ISO_RULE = {"name": "linux-iso", "require_any": ["ubuntu", "debian"], "exclude": ["beta"], "ext_allow": ["iso"]}
PHOTO_RULE = {"name": "photo-packs", "require_any": ["wallpaper", "wallpapers", "nature"], "ext_allow": ["jpg", "png"],
              "min_allowed_share": 0.9, "ask": True}
LOG_RULE = {"name": "watch-archives", "action": "log", "require_any": ["archive", "collection"], "ext_allow": ["zip", "rar"]}
FX = load_fixtures()
H = lambda s: "0" * 38 + s  # noqa: E731


class WebBase(unittest.TestCase):
    dry = False

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.cfg = make_config(self.tmp.name, [ISO_RULE, PHOTO_RULE, LOG_RULE], {"ext_deny": ["exe"]},
                               transmission={"password": "secret"})
        self.tr = None if self.dry else FakeTransmission()
        self.e = make_engine(self.cfg, self.tr, dry=self.dry)
        self.addCleanup(self.e.store.close)
        self.iso, meta = make_metainfo("ubuntu-24.04.1-desktop-amd64.iso", [("ubuntu-24.04.1-desktop-amd64.iso", 6_000_000_000)])
        self.e.handle(self.iso, meta)             # download (dry: "dry")
        self.e.handle(FX["03"])                   # queued
        self.e.handle(FX["05"])                   # blocked
        self.e.handle(FX["06"])                   # log
        self.e.handle(FX["07"])                   # none
        if self.tr:
            self.tr.progress(1, 0.5)
        with contextlib.redirect_stderr(io.StringIO()):
            self.server = webui.start(self.e, "127.0.0.1:0")
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)
        self.base = f"http://127.0.0.1:{self.server.server_address[1]}"

    def api(self, path, body=None, headers=None, marker=True):
        req = urllib.request.Request(self.base + path, method="POST" if body is not None else "GET")
        data = None
        if body is not None:
            req.add_header("Content-Type", "application/json")
            if marker:
                req.add_header("X-Magnetifier", "1")
            data = json.dumps(body).encode("utf-8")
        for k, v in (headers or {}).items():
            req.add_header(k, v)
        try:
            with urllib.request.urlopen(req, data=data, timeout=10) as r:
                return r.status, json.loads(r.read().decode("utf-8"))
        except urllib.error.HTTPError as e:
            return e.code, json.loads(e.read().decode("utf-8"))


class ApiTests(WebBase):
    def test_status(self):
        code, s = self.api("/api/status")
        self.assertEqual(code, 200)
        self.assertEqual(s["counts"]["seen"], 5)
        self.assertEqual((s["active"], s["queued"], s["waiting"], s["dry"]), (1, 1, 0, False))
        self.assertTrue(s["transmission"]["ok"])
        self.assertEqual(s["rules"], {"total": 3, "enabled": 3, "error": ""})
        self.assertGreater(s["blacklist"]["terms"], 400)
        self.assertEqual(s["store"]["total"], 5)
        self.assertIsNone(s["crawler"])

    def test_rules(self):
        code, r = self.api("/api/rules")
        self.assertEqual([x["name"] for x in r["rules"]], ["linux-iso", "photo-packs", "watch-archives"])
        self.assertEqual(r["rules"][0]["_matched"], 1)
        self.assertTrue(r["rules"][1]["ask"])
        self.assertEqual(r["defaults"], {"ext_deny": ["exe"]})
        new = [{k: v for k, v in x.items() if not k.startswith("_")} for x in r["rules"]]
        new.append({"name": "added", "require_any": ["zzz"], "ext_allow": ["iso"], "enabled": False, "routes": "iso = /i"})
        code, r = self.api("/api/rules", {"rules": new})
        self.assertEqual(code, 200)
        self.assertEqual(r["rules"][-1]["name"], "added")
        text = self.cfg.path.read_text(encoding="utf-8")
        self.assertIn('name = "added"', text)
        self.assertIn('routes = [{ types = ["iso"], dir = "/i" }]', text)
        code, r = self.api("/api/rules", {"rules": new + [{"name": "bad", "typo": 1}]})
        self.assertEqual(code, 400)
        self.assertIn("unknown keys", r["error"])
        code, r = self.api("/api/rules", {"rules": "nope"})
        self.assertEqual(code, 400)
        code, s = self.api("/api/status")
        self.assertEqual(s["rules"], {"total": 4, "enabled": 3, "error": ""})

    def test_rule_test(self):
        code, t = self.api("/api/rules/test", {"rule": {"name": "t", "require_any": ["ubuntu"], "ext_allow": ["iso"]}})
        self.assertEqual(code, 200)
        self.assertEqual((t["scanned"], t["count"], t["tried"], t["blocked"]), (5, 1, 1, 1))
        self.assertEqual(t["matches"][0]["hash"], self.iso.infohash)
        code, t = self.api("/api/rules/test", {"rule": {"name": "t"}})
        self.assertEqual(code, 400)

    def test_settings(self):
        code, s = self.api("/api/settings")
        self.assertEqual(code, 200)
        self.assertEqual(s["transmission"]["password"], webui.MASK)
        self.assertEqual(s["downloads"]["poll_interval"], 5)
        self.assertIn("7z", s["_tools"])
        self.assertFalse(s["_crawler_running"])
        code, s = self.api("/api/settings", {"section": "downloads", "values": {"poll_interval": "2", "on_collision": "skip"}})
        self.assertEqual(code, 200)
        self.assertEqual((s["downloads"]["poll_interval"], s["downloads"]["on_collision"]), (2, "skip"))
        self.assertIn("poll_interval = 2", self.cfg.path.read_text(encoding="utf-8"))
        code, s = self.api("/api/settings", {"section": "downloads", "values": {"when_done": "later"}})
        self.assertEqual(code, 400)
        code, s = self.api("/api/settings", {"section": "transmission", "values": {"password": webui.MASK, "user": "rpcuser"}})
        self.assertEqual(code, 200)
        text = self.cfg.path.read_text(encoding="utf-8")
        self.assertIn('password = "secret"', text)
        self.assertIn('user = "rpcuser"', text)
        code, s = self.api("/api/settings", {"section": "transmission", "values": {"password": "new"}})
        self.assertIn('password = "new"', self.cfg.path.read_text(encoding="utf-8"))
        code, s = self.api("/api/settings", {"section": "nope", "values": {}})
        self.assertEqual(code, 400)
        code, s = self.api("/api/settings", {"section": "crawler", "values": "x"})
        self.assertEqual(code, 400)

    def test_history(self):
        code, h = self.api("/api/history/preview")
        self.assertEqual(code, 200)
        self.assertEqual((h["scanned"], h["per_rule"], h["pushed"]), (3, {"watch-archives": 1}, False))
        code, r = self.api("/api/history/reset", {})
        self.assertEqual(code, 400)
        code, r = self.api("/api/history/reset", {"confirm": "reset"})
        self.assertEqual((code, r), (200, {"reset": 4}))
        self.assertEqual(self.e.store.get(self.iso.infohash).decision, "download")
        code, r = self.api("/api/history/prune", {"days": 0})
        self.assertEqual(code, 400)
        code, r = self.api("/api/history/prune", {"days": 30})
        self.assertEqual((code, r), (200, {"pruned": 0}))
        code, r = self.api("/api/history/apply", {})
        self.assertEqual(code, 200)
        self.assertEqual(r["decisions"], {"queued": 1, "log": 1})
        code, r = self.api("/api/history/nope", {})
        self.assertEqual(code, 404)

    def test_matches_and_feed(self):
        code, m = self.api("/api/matches")
        self.assertEqual(sorted(i["decision"] for i in m["items"]), ["blocked", "download", "log", "queued"])
        self.assertIn("finished", m["decisions"])
        code, m = self.api("/api/matches?decision=blocked")
        self.assertEqual(len(m["items"]), 1)
        self.assertEqual((m["items"][0]["name"], m["items"][0]["note"]), ("", "写真集"))
        code, f = self.api("/api/feed")
        self.assertEqual([i["hash"][-2:] for i in f["items"]], ["07", "06", "05", "03", self.iso.infohash[-2:]])
        hidden = [i for i in f["items"] if i["blocked"]]
        self.assertEqual((len(hidden), hidden[0]["name"]), (1, ""))

    def test_queue(self):
        code, q = self.api("/api/queue")
        self.assertEqual(([i["infohash"] for i in q["items"]], q["waiting"]), ([H("03")], []))
        code, r = self.api("/api/queue/" + H("03") + "/approve", {})
        self.assertEqual((code, r), (200, {"decision": "pending"}))
        self.assertEqual(self.api("/api/queue")[1]["items"], [])
        code, r = self.api("/api/queue/" + H("07") + "/dismiss", {})
        self.assertEqual((code, r), (200, {"decision": "dismissed"}))
        code, r = self.api("/api/queue/" + "e" * 40 + "/approve", {})
        self.assertEqual(code, 404)
        code, r = self.api("/api/queue/" + self.iso.infohash + "/approve", {})
        self.assertEqual(code, 400)
        self.assertIn("already in Transmission", r["error"])

    def test_torrent_detail_and_download(self):
        code, d = self.api("/api/torrent/" + self.iso.infohash.upper())
        self.assertEqual(code, 200)
        self.assertEqual((d["decision"], d["rule"], d["has_metainfo"], d["tr_id"]), ("download", "linux-iso", True, 1))
        self.assertEqual([f["wanted"] for f in d["files"]], [True])
        self.assertTrue(d["magnet"].startswith("magnet:?xt=urn:btih:" + self.iso.infohash))
        code, d = self.api("/api/torrent/" + H("05"))
        self.assertEqual((d["decision"], d["name"], d["files"], d["note"]), ("blocked", "", [], "写真集"))
        self.assertNotIn("dn=", d["magnet"])
        code, d = self.api("/api/torrent/" + H("03"))
        self.assertEqual([f["wanted"] for f in d["files"]], [True, True, True, True, False, False])
        self.assertTrue(d["files"][5]["padding"])
        code, d = self.api("/api/torrent/" + "e" * 40)
        self.assertEqual(code, 404)
        code, r = self.api("/api/torrent/" + H("07") + "/download", {})
        self.assertEqual((code, r), (200, {"decision": "pending"}))
        self.assertEqual(self.e.store.get(H("07")).rule, "manual")

    def test_labels(self):
        code, r = self.api("/api/torrent/" + self.iso.infohash + "/label", {"label": "relevant"})
        self.assertEqual((code, r["labels"]), (200, [{"rule": "linux-iso", "label": "relevant", "note": None}]))
        self.assertEqual(self.api("/api/torrent/" + self.iso.infohash)[1]["labels"][0]["label"], "relevant")
        code, r = self.api("/api/torrent/" + H("07") + "/label", {"label": "relevant", "rule": "linux-iso", "note": "a miss"})
        self.assertEqual(code, 200)
        code, t = self.api("/api/rules/test", {"rule": {"name": "linux-iso", "require_any": ["ubuntu"], "ext_allow": ["iso"]}})
        self.assertEqual((t["labels"]["relevant"], t["labels"]["relevant_taken"], t["labels"]["recall"]), (2, 1, 0.5))
        self.assertEqual([m["hash"] for m in t["labels"]["missed"]], [H("07")])
        self.assertEqual(self.api("/api/torrent/" + self.iso.infohash + "/label", {"label": "maybe"})[0], 400)
        self.assertEqual(self.api("/api/torrent/" + "e" * 40 + "/label", {"label": "relevant"})[0], 404)
        code, r = self.api("/api/torrent/" + self.iso.infohash + "/label", {"label": "clear"})
        self.assertEqual(r["labels"], [])

    def test_downloads(self):
        code, d = self.api("/api/downloads")
        self.assertEqual(code, 200)
        self.assertTrue(d["ok"])
        self.assertEqual(len(d["items"]), 1)
        item = d["items"][0]
        self.assertEqual((item["hash"], item["percentDone"], item["decision"], item["gone"]), (self.iso.infohash, 0.5, "download", False))
        self.assertEqual((d["finished"], d["waiting"]), ([], []))

    def test_try(self):
        code, t = self.api("/api/try", {"text": "magnet:?xt=urn:btih:" + "c" * 40 + "&dn=debian-12.iso"})
        self.assertEqual((code, t["rule"], t["files_known"]), (200, "linux-iso", False))
        code, t = self.api("/api/try", {"text": ""})
        self.assertEqual(code, 400)
        code, t = self.api("/api/try", {"text": "c" * 40, "push": "sideways"})
        self.assertEqual(code, 400)
        code, t = self.api("/api/try", {"text": "garbage"})
        self.assertEqual(code, 400)

    def test_page_and_404(self):
        with urllib.request.urlopen(self.base + "/", timeout=10) as r:
            body = r.read().decode("utf-8")
            self.assertEqual(r.status, 200)
            self.assertIn("text/html", r.headers["Content-Type"])
        self.assertIn("<html", body)
        self.assertIn("magnetifier", body)
        self.assertEqual(self.api("/nope")[0], 404)
        self.assertEqual(self.api("/api/nope")[0], 404)
        self.assertEqual(self.api("/api/nope", {})[0], 404)


class GuardTests(WebBase):
    """Other web pages open in a browser must not be able to use the API."""

    def test_a_post_needs_the_marker_header(self):
        code, r = self.api("/api/queue/" + H("07") + "/dismiss", {}, marker=False)
        self.assertEqual(code, 403)
        self.assertIn("X-Magnetifier", r["error"])
        for _ in range(60):     # without reading the body first, some of these were reset on Windows
            self.assertEqual(self.api("/api/rules", {"rules": []}, marker=False)[0], 403)
        self.assertEqual(self.e.store.get(H("07")).decision, "none", "nothing happened")
        self.assertEqual(self.api("/api/status")[0], 200, "a GET needs no header")

    def test_a_post_from_another_origin_is_refused(self):
        for origin in ("http://evil.example", "null", "http://127.0.0.1:1"):
            code, r = self.api("/api/queue/" + H("07") + "/dismiss", {}, headers={"Origin": origin})
            self.assertEqual(code, 403, origin)
        self.assertEqual(self.e.store.get(H("07")).decision, "none")
        code, r = self.api("/api/queue/" + H("07") + "/dismiss", {}, headers={"Origin": self.base})
        self.assertEqual((code, r), (200, {"decision": "dismissed"}))

    def test_unknown_host_names_are_refused(self):
        port = self.server.server_address[1]
        for host in (f"rebound.example:{port}", "rebound.example"):
            code, r = self.api("/api/status", headers={"Host": host})
            self.assertEqual(code, 403, host)
            self.assertIn("web_hosts", r["error"])
            self.assertEqual(self.api("/", headers={"Host": host})[0], 403, "the page itself too")
        for host in (f"localhost:{port}", f"[::1]:{port}", f"192.168.1.20:{port}", "127.0.0.1", "app.localhost"):
            self.assertEqual(self.api("/api/status", headers={"Host": host})[0], 200, host)
        self.e.cfg.magnetifier["web_hosts"] = ["Box.Home.Arpa."]
        self.assertEqual(self.api("/api/status", headers={"Host": f"box.home.arpa:{port}"})[0], 200)
        self.assertEqual(self.api("/api/status", headers={"Host": "rebound.example"})[0], 403)
        self.e.cfg.magnetifier["web_hosts"] = ["*"]
        self.assertEqual(self.api("/api/status", headers={"Host": "rebound.example"})[0], 200)

    def test_host_names(self):
        self.assertEqual(webui.host_name("Example.COM:5190"), "example.com")
        self.assertEqual(webui.host_name("[::1]:5190"), "::1")
        self.assertEqual(webui.host_name("fe80::1"), "fe80::1")
        self.assertEqual(webui.host_name("box."), "box")
        self.assertTrue(webui.host_allowed(None))
        self.assertTrue(webui.host_allowed(webui.socket.gethostname() + ":80"))
        self.assertFalse(webui.host_allowed("localhost.example.com"))

    def test_the_page_may_not_be_framed(self):
        with urllib.request.urlopen(self.base + "/", timeout=10) as r:
            self.assertEqual(r.headers["X-Frame-Options"], "DENY")
            self.assertIn("frame-ancestors 'none'", r.headers["Content-Security-Policy"])


class DryApiTests(WebBase):
    dry = True

    def test_dry_run_refuses_to_send(self):
        code, s = self.api("/api/status")
        self.assertTrue(s["dry"])
        self.assertFalse(s["transmission"]["ok"])
        code, r = self.api("/api/queue/" + H("03") + "/approve", {})
        self.assertEqual(code, 409)
        code, r = self.api("/api/history/apply", {})
        self.assertEqual(code, 409)
        code, d = self.api("/api/downloads")
        self.assertEqual((d["ok"], d["error"]), (False, "dry run"))
        code, r = self.api("/api/history/reset", {"confirm": "reset", "apply": True})
        self.assertEqual(code, 200)
        self.assertNotIn("applied", r, "apply is ignored in a dry run")


if __name__ == "__main__":
    unittest.main()
