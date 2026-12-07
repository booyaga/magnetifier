import sys
import tempfile
import tomllib
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import config  # noqa: E402
from config import (SECTIONS, check_section, clean_rule, default_blacklist, dump_config, load_config,  # noqa: E402
                    new_config, save_config)


class ConfigFileTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = Path(self.tmp.name) / "rules.toml"

    def test_new_config_has_every_default_and_the_shipped_blacklist(self):
        cfg = new_config(self.path)
        for name, defaults in SECTIONS.items():
            if name != "blacklist":
                self.assertEqual(cfg.section(name), defaults)
        self.assertEqual(cfg.blacklist, default_blacklist())
        self.assertGreater(len(cfg.bl.words), 400)
        self.assertEqual(cfg.rules, [])

    def test_roundtrip(self):
        cfg = new_config(self.path)
        cfg.defaults = {"ext_deny": ["exe"], "min_allowed_share": 0.5}
        cfg.raw_rules = [
            {"name": "iso", "require_any": ["ubuntu"], "ext_allow": ["iso"], "size_min": "500 MB", "size_max": 8 * 1024 ** 3,
             "ask": True, "routes": [{"types": ["iso"], "dir": "C:\\data\\iso"}], "destination": "/data/x",
             "move": "all", "keep_structure": False, "extract": True, "files_use_blacklist": True, "label": "iso"},
            {"name": "log-it", "action": "log", "regex": r"S\d\dE\d\d", "ext_deny": []},
        ]
        cfg.downloads.update({"destination": "/data", "routes": [{"types": ["jpg", "png"], "dir": "/pics"}],
                              "max_active": 2, "when_done": "seed"})
        cfg.transmission["password"] = "p\"q"
        cfg.blacklist["words"] = ["one", "two words"]
        save_config(cfg)
        text = self.path.read_text(encoding="utf-8")
        self.assertIn('routes = [{ types = ["jpg", "png"], dir = "/pics" }]', text)
        self.assertIn('password = "p\\"q"', text)
        tomllib.loads(text)
        back = load_config(self.path)
        self.assertEqual(back.raw_rules, cfg.raw_rules)
        self.assertEqual(back.defaults, cfg.defaults)
        self.assertEqual(back.downloads, cfg.downloads)
        self.assertEqual(back.transmission["password"], 'p"q')
        self.assertEqual(back.blacklist["words"], ["one", "two words"])
        self.assertEqual([r.name for r in back.rules], ["iso", "log-it"])
        iso = back.rules_by_name["iso"]
        self.assertEqual(iso.size_min, 500 * 1024 ** 2)
        self.assertEqual(iso.routes, [{"types": ["iso"], "dir": "C:\\data\\iso"}])
        self.assertEqual(iso.ext_deny, ["exe"])
        self.assertEqual(back.rules_by_name["log-it"].ext_deny, [])
        self.assertEqual(back.mtime, self.path.stat().st_mtime)

    def test_dump_is_valid_toml(self):
        cfg = new_config(self.path)
        cfg.raw_rules = [{"name": "x", "ext_allow": ["iso"]}]
        data = tomllib.loads(dump_config(cfg))
        self.assertEqual(set(data), set(SECTIONS) | {"defaults", "rule"})
        self.assertEqual(data["rule"][0]["name"], "x")

    def test_unknown_things_are_refused(self):
        self.path.write_text('[magnetifier]\nweb = ""\n[typo]\nx = 1\n', encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "unknown section"):
            load_config(self.path)
        self.path.write_text('[downloads]\nspeed = 1\n', encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "unknown keys"):
            load_config(self.path)
        self.path.write_text('[defaults]\nname = "x"\n', encoding="utf-8")
        with self.assertRaisesRegex(ValueError, r"\[defaults\]"):
            load_config(self.path)
        self.path.write_text('[[rule]]\nname = "a"\next_allow = ["iso"]\n[[rule]]\nname = "a"\next_allow = ["iso"]\n',
                             encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "duplicate"):
            load_config(self.path)
        self.path.write_text('[[rule]]\nname = "a"\n', encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "match everything"):
            load_config(self.path)

    def test_missing_sections_get_defaults(self):
        self.path.write_text('[[rule]]\nname = "a"\next_allow = ["iso"]\n', encoding="utf-8")
        cfg = load_config(self.path)
        self.assertEqual(cfg.downloads, SECTIONS["downloads"])
        self.assertEqual(cfg.blacklist["words"], [], "a file without [blacklist] has no terms; new_config() ships them")

    def test_resolve(self):
        cfg = new_config(self.path)
        self.assertEqual(cfg.resolve("db.sqlite3"), str((self.path.parent / "db.sqlite3").resolve()))
        self.assertEqual(cfg.resolve(""), "")
        absolute = str(Path(self.tmp.name).resolve() / "x")
        self.assertEqual(cfg.resolve(absolute), absolute)


class SectionTests(unittest.TestCase):
    def test_coercion_from_page_strings(self):
        out = check_section("downloads", {"poll_interval": "3", "extract": "false", "keep_structure": "on",
                                          "routes": "iso = /x\nzip, rar = /y", "when_done": "seed",
                                          "destination": None})
        self.assertEqual(out["poll_interval"], 3)
        self.assertIs(out["extract"], False)
        self.assertIs(out["keep_structure"], True)
        self.assertEqual(out["routes"], [{"types": ["iso"], "dir": "/x"}, {"types": ["zip", "rar"], "dir": "/y"}])
        self.assertEqual(out["when_done"], "seed")
        self.assertEqual(out["destination"], "")
        self.assertEqual(out["stall_hours"], 48, "untouched keys keep their defaults")

    def test_lists(self):
        out = check_section("crawler", {"bootstrap": "a:1, b:2\nc:3", "max_rps": "20.0"})
        self.assertEqual(out["bootstrap"], ["a:1", "b:2", "c:3"])
        self.assertEqual(out["max_rps"], 20)
        out = check_section("blacklist", {"words": "one\ntwo words\n", "substrings": ["a", " ", "b"]})
        self.assertEqual(out["words"], ["one", "two words"])
        self.assertEqual(out["substrings"], ["a", "b"])

    def test_refusals(self):
        with self.assertRaisesRegex(ValueError, "when_done"):
            check_section("downloads", {"when_done": "later"})
        with self.assertRaisesRegex(ValueError, "above 0"):
            check_section("downloads", {"poll_interval": "0"})
        with self.assertRaisesRegex(ValueError, "negative"):
            check_section("downloads", {"max_active": -1})
        with self.assertRaisesRegex(ValueError, r"\[downloads\] wake must not be negative"):
            check_section("downloads", {"wake": "-1"})
        self.assertEqual(check_section("downloads", {"wake": "0"})["wake"], 0, "0: never")
        with self.assertRaisesRegex(ValueError, "whole number"):
            check_section("crawler", {"max_rps": "fast"})
        with self.assertRaisesRegex(ValueError, "unknown keys"):
            check_section("transmission", {"host": "x"})
        with self.assertRaisesRegex(ValueError, "regex"):
            check_section("blacklist", {"regex": ["("]})
        with self.assertRaisesRegex(ValueError, "scope"):
            check_section("blacklist", {"scope": "nowhere"})


class CleanRuleTests(unittest.TestCase):
    def test_clean_rule(self):
        out = clean_rule({"name": "x", "ext_deny": "", "keep_structure": "", "extract": "", "max_files": "0",
                          "size_min": "", "size_max": "2 GB", "min_allowed_share": "0.5", "require_any": "a, b",
                          "routes": "zip = /z", "enabled": "false", "ask": True, "label": "", "_matched": 3,
                          "files_need_keywords": "yes", "move": "", "destination": "/d"})
        self.assertEqual(out, {"name": "x", "enabled": False, "ask": True, "require_any": ["a", "b"], "ext_deny": [],
                               "min_allowed_share": 0.5, "size_max": "2 GB", "files_need_keywords": True,
                               "destination": "/d", "routes": [{"types": ["zip"], "dir": "/z"}]})
        with self.assertRaisesRegex(ValueError, "unknown keys"):
            clean_rule({"name": "x", "typo": 1})

    def test_explicit_false_overrides_survive(self):
        out = clean_rule({"name": "x", "keep_structure": False, "extract": False, "ext_allow": ["iso"]})
        self.assertIs(out["keep_structure"], False)
        self.assertIs(out["extract"], False)
        compiled = config.compile_rules([out], {"keep_structure": True})[0]
        self.assertIs(compiled.keep_structure, False)


if __name__ == "__main__":
    unittest.main()
