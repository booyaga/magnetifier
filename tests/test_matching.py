import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from config import default_blacklist  # noqa: E402
from matching import (MANUAL_RULE, Blacklist, Text, Torrent, check_files, clean_routes, compile_blacklist,  # noqa: E402
                      compile_rule, evaluate, ext_matches, extension, file_wanted, first_match, human, is_padding,
                      keyword, keyword_check, normalize, parse_size, tokenize)


def T(name, files=None, h="a" * 40):
    return Torrent(h, name, files or [])


BL = compile_blacklist({"words": ["girl", "写真集", "hidden cam"], "substrings": ["sex"], "regex": [r"\b(?:18|21)\s?\+"]})
SHIPPED = compile_blacklist(default_blacklist())


class TextTests(unittest.TestCase):
    def test_normalize_folds_width_and_case(self):
        self.assertEqual(normalize("ＡＢＣ Ünïcode"), "abc ünïcode")

    def test_tokenize_splits_on_everything_but_letters_and_digits(self):
        self.assertEqual(tokenize("Blade.Runner_2049 [1080p]"), ["blade", "runner", "2049", "1080p"])
        self.assertEqual(tokenize("日本の風景 写真集"), ["日本の風景", "写真集"])

    def test_phrase_needs_contiguous_tokens(self):
        kw = keyword("blade runner")
        self.assertTrue(Text(["Blade.Runner.2049"]).has(kw))
        self.assertFalse(Text(["Blade of the Runner"]).has(kw))

    def test_substring_is_opt_in(self):
        kw = keyword("runn")
        self.assertFalse(Text(["Blade Runner"]).has(kw))
        self.assertTrue(Text(["Blade Runner"]).has(kw, substring=True))

    def test_extensions_and_patterns(self):
        self.assertEqual(extension("a/b/Photo.JPG"), "jpg")
        self.assertEqual(extension("noext"), "")
        self.assertTrue(ext_matches("set.r01", ["r[0-9][0-9]"]))
        self.assertTrue(ext_matches("x.7z.001", ["*.7z.[0-9][0-9][0-9]"]))
        self.assertFalse(ext_matches("x.rar", ["r[0-9][0-9]"]))
        self.assertTrue(ext_matches("Pic.jpg", ["jpg"]))
        self.assertFalse(ext_matches("Pic.jpg", []))

    def test_sizes(self):
        self.assertEqual(parse_size("1.5 GB"), int(1.5 * 1024 ** 3))
        self.assertEqual(parse_size("700MB"), 700 * 1024 ** 2)
        self.assertEqual(parse_size("2048"), 2048)
        self.assertEqual(parse_size(10), 10)
        with self.assertRaises(ValueError):
            parse_size("abc")
        self.assertEqual(human(500), "500 B")
        self.assertEqual(human(1536), "1.5 KB")
        self.assertEqual(human(2048), "2 KB")

    def test_padding(self):
        self.assertTrue(is_padding(".pad/65536"))
        self.assertTrue(is_padding("Pack/.pad/123"))
        self.assertTrue(is_padding("_____padding_file_0_if you see this file, please update to BitComet 0.85____"))
        self.assertFalse(is_padding("pad/x.jpg"))
        t = T("x", [("a.jpg", 10), (".pad/6", 6)])
        self.assertEqual(t.real_files(), [("a.jpg", 10)])
        self.assertEqual(t.total_size(), 10)


class BlacklistTests(unittest.TestCase):
    def test_words_hit_whole_tokens_only(self):
        self.assertEqual(BL.check(T("Nature Girl Pack")), "girl")
        self.assertEqual(BL.check(T("Girlfriends of Steel")), "")

    def test_substrings_hit_inside_words(self):
        self.assertEqual(BL.check(T("Unisex jacket catalogue")), "sex")

    def test_regex(self):
        self.assertEqual(BL.check(T("Party 18+ mix")), r"\b(?:18|21)\s?\+")
        self.assertEqual(BL.check(T("Party 2018 mix")), "")

    def test_cjk_word(self):
        self.assertEqual(BL.check(T("日本の風景 写真集")), "写真集")

    def test_phrase(self):
        self.assertEqual(BL.check(T("hidden cam footage")), "hidden cam")
        self.assertEqual(BL.check(T("hidden camera manual")), "")

    def test_scope(self):
        files = [("girl.jpg", 1)]
        self.assertEqual(compile_blacklist({"words": ["girl"], "scope": "name"}).check(T("clean", files)), "")
        self.assertEqual(compile_blacklist({"words": ["girl"], "scope": "files"}).check(T("clean", files)), "girl")
        self.assertEqual(compile_blacklist({"words": ["girl"], "scope": "both"}).check(T("clean", files)), "girl")
        self.assertEqual(compile_blacklist({"words": ["girl"], "scope": "files"}).check(T("girl", [("x.jpg", 1)])), "")

    def test_disabled(self):
        self.assertEqual(compile_blacklist({"words": ["girl"], "enabled": False}).check(T("girl")), "")
        self.assertEqual(Blacklist().check(T("anything")), "")

    def test_bad_values_refused(self):
        with self.assertRaises(ValueError):
            compile_blacklist({"regex": ["("]})
        with self.assertRaises(ValueError):
            compile_blacklist({"scope": "everywhere"})

    def test_shipped_blacklist(self):
        for name in ("Teen Beach Party", "Family Album 2019", "Dance Recital 12yo", "Site.24.11.30.Release",
                     "Best of XXX", "Girlfriend material", "日本の風景 写真集", "Sexy Nature Pack"):
            self.assertTrue(SHIPPED.check(T(name)), name)
        for name in ("ubuntu-24.04.1-desktop-amd64.iso", "DOOM Shareware v1.9", "Nature Wallpapers 4K Pack [2024]",
                     "Some.Movie.2023.1080p.WEB-DL.x264-GRP", "Old Magazine Archive Collection",
                     "Photo.Editor.Pro.2024.Cracked-GROUP"):
            self.assertEqual(SHIPPED.check(T(name)), "", name)
        self.assertTrue(SHIPPED.check(T("clean", [("set/Teen.Spirit.mp3", 1)])), "file names are checked too")


class RuleCompileTests(unittest.TestCase):
    def test_unknown_key_and_match_everything(self):
        with self.assertRaises(ValueError):
            compile_rule({"name": "x", "typo": 1, "ext_allow": ["iso"]})
        with self.assertRaises(ValueError):
            compile_rule({"name": "x", "exclude": ["beta"]})
        with self.assertRaises(ValueError):
            compile_rule({"ext_allow": ["iso"]})

    def test_bad_values(self):
        with self.assertRaises(ValueError):
            compile_rule({"name": "x", "regex": "("})
        with self.assertRaises(ValueError):
            compile_rule({"name": "x", "ext_allow": ["iso"], "move": "sideways"})
        with self.assertRaises(ValueError):
            compile_rule({"name": "x", "ext_allow": ["iso"], "scope": "title"})
        with self.assertRaises(ValueError):
            compile_rule({"name": "x", "ext_allow": ["iso"], "min_allowed_share": 1.5})
        with self.assertRaises(ValueError):
            compile_rule({"name": "x", "ext_allow": ["iso"], "size_min": "big"})
        with self.assertRaises(ValueError):
            compile_rule({"name": "x", "ext_allow": ["iso"], "action": "delete"})

    def test_values_and_defaults(self):
        r = compile_rule({"name": "x", "require_any": "ubuntu, debian", "ext_allow": ".ISO", "ext_deny": [],
                          "size_min": "500 MB", "file_size_max": 1024, "max_files": "5", "keep_structure": "",
                          "extract": "false", "routes": "iso = /data/iso", "ask": "yes"},
                         defaults={"ext_deny": ["exe"], "min_allowed_share": 0.5, "label": "d"})
        self.assertEqual([k.raw for k in r.require_any], ["ubuntu", "debian"])
        self.assertEqual(r.ext_allow, ["iso"])
        self.assertEqual(r.ext_deny, [], "an explicit empty ext_deny overrides the default")
        self.assertEqual(r.size_min, 500 * 1024 ** 2)
        self.assertEqual(r.file_size_max, 1024)
        self.assertEqual(r.max_files, 5)
        self.assertIsNone(r.keep_structure)
        self.assertIs(r.extract, False)
        self.assertEqual(r.routes, [{"types": ["iso"], "dir": "/data/iso"}])
        self.assertTrue(r.ask)
        self.assertEqual(r.min_allowed_share, 0.5)
        self.assertEqual(r.label, "d")

    def test_clean_routes(self):
        self.assertEqual(clean_routes("iso = /data/iso\n jpg, png = /data/pics\n\n"),
                         [{"types": ["iso"], "dir": "/data/iso"}, {"types": ["jpg", "png"], "dir": "/data/pics"}])
        self.assertEqual(clean_routes([{"types": ["nfo"], "dir": "/n"}]), [{"types": ["nfo"], "dir": "/n"}])
        self.assertEqual(clean_routes(""), [])
        with self.assertRaises(ValueError):
            clean_routes("iso /data")
        with self.assertRaises(ValueError):
            clean_routes("= /data")

    def test_rule_version(self):
        base = {"name": "doom", "require_any": ["Doom", "quake"], "size_min": "1G", "ext_allow": [".wad", "zip"]}
        v = compile_rule(base).version
        self.assertRegex(v, r"^[0-9a-f]{12}$")
        same = {"name": "renamed", "require_any": ["QUAKE", "doom"], "size_min": 1073741824, "ext_allow": ["zip", "wad"],
                "action": "log", "label": "games", "destination": "/games", "ask": True, "enabled": False,
                "before_download": ["python", "hooks/echo.py"]}
        self.assertEqual(compile_rule(same).version, v, "only what decides the matches counts, as compiled")
        for change in ({"require_any": ["doom"]}, {"size_min": "2G"}, {"exclude": ["beta"]}, {"scope": "name"},
                       {"files_need_keywords": True}, {"regex": "doom"}):
            self.assertNotEqual(compile_rule({**base, **change}).version, v, change)
        self.assertNotEqual(compile_rule(base, {"ext_deny": ["exe"]}).version, v, "[defaults] are part of it")
        self.assertEqual(MANUAL_RULE.version, "")


class FileFilterTests(unittest.TestCase):
    def test_types_and_sizes(self):
        r = compile_rule({"name": "x", "ext_allow": ["jpg", "png"], "ext_deny": ["exe"], "file_size_min": "200 KB",
                          "file_size_max": "10 MB"})
        self.assertTrue(file_wanted(r, "a/b.JPG", 300 * 1024))
        self.assertFalse(file_wanted(r, "a/b.txt", 300 * 1024))
        self.assertFalse(file_wanted(r, "small.jpg", 10 * 1024))
        self.assertFalse(file_wanted(r, "huge.png", 20 * 1024 ** 2))
        r2 = compile_rule({"name": "y", "require_any": ["x"], "ext_deny": ["exe"]})
        self.assertTrue(file_wanted(r2, "anything.bin", 1))
        self.assertFalse(file_wanted(r2, "setup.exe", 1))

    def test_files_need_keywords(self):
        r = compile_rule({"name": "x", "require_any": ["ubuntu"], "ext_allow": ["iso"], "files_need_keywords": True})
        self.assertTrue(file_wanted(r, "ubuntu-24.04.iso", 1))
        self.assertFalse(file_wanted(r, "debian-12.iso", 1))
        r2 = compile_rule({"name": "x", "require_all": ["ubuntu", "server"], "ext_allow": ["iso"],
                           "files_need_keywords": True})
        self.assertTrue(file_wanted(r2, "ubuntu-server.iso", 1))
        self.assertFalse(file_wanted(r2, "ubuntu-desktop.iso", 1))

    def test_files_use_blacklist(self):
        r = compile_rule({"name": "x", "require_any": ["pack"], "exclude": ["sample"], "files_use_blacklist": True})
        self.assertFalse(file_wanted(r, "set/girl.jpg", 1, BL))
        self.assertFalse(file_wanted(r, "set/sample.mkv", 1, BL))
        self.assertTrue(file_wanted(r, "set/ok.jpg", 1, BL))
        off = compile_rule({"name": "x", "require_any": ["pack"], "exclude": ["sample"]})
        self.assertTrue(file_wanted(off, "set/girl.jpg", 1, BL), "without the flag file names are not checked")

    def test_check_files_share_and_counts(self):
        r = compile_rule({"name": "x", "ext_allow": ["jpg"], "min_allowed_share": 0.9})
        files = [("w/01.jpg", 10), ("w/02.jpg", 10), ("t/theme.tar.gz", 3), (".pad/5", 5)]
        fc = check_files(r, files)
        self.assertFalse(fc.ok)
        self.assertTrue(fc.reason.startswith("allowed share 0.87"))
        self.assertEqual((fc.nfiles, fc.total_bytes, fc.wanted_bytes, fc.wanted), (3, 23, 20, [0, 1]))
        fc = check_files(compile_rule({"name": "x", "ext_allow": ["jpg"]}), files)
        self.assertTrue(fc.ok)
        self.assertEqual(fc.wanted, [0, 1])

    def test_check_files_limits(self):
        files = [("a.iso", 600), ("b.iso", 600), ("c.txt", 1)]
        self.assertEqual(check_files(compile_rule({"name": "x", "ext_allow": ["iso"], "max_files": 2}), files).reason,
                         "3 files, more than max_files 2")
        self.assertIn("below size_min", check_files(compile_rule({"name": "x", "ext_allow": ["iso"], "size_min": 2000}), files).reason)
        self.assertIn("above size_max", check_files(compile_rule({"name": "x", "ext_allow": ["iso"], "size_max": 1000}), files).reason)
        self.assertEqual(check_files(compile_rule({"name": "x", "ext_allow": ["mkv"]}), files).reason,
                         "no file passes the file filters")
        self.assertEqual(check_files(compile_rule({"name": "x", "ext_allow": ["mkv"]}), [(".pad/1", 1)]).reason, "no files")

    def test_manual_rule_wants_everything_real(self):
        fc = check_files(MANUAL_RULE, [("a.exe", 1), ("b/c.jpg", 2), (".pad/3", 3)])
        self.assertTrue(fc.ok)
        self.assertEqual(fc.wanted, [0, 1])


class MatchingTests(unittest.TestCase):
    def test_exclude_wins(self):
        r = compile_rule({"name": "x", "require_any": ["ubuntu"], "exclude": ["beta"]})
        self.assertEqual(keyword_check(r, T("ubuntu 24.04 beta")), "excluded by 'beta'")
        self.assertEqual(keyword_check(r, T("ubuntu 24.04")), "")

    def test_require_all_and_any(self):
        r = compile_rule({"name": "x", "require_all": ["doom", "shareware"]})
        self.assertEqual(keyword_check(r, T("DOOM v1.9")), "missing 'shareware'")
        self.assertEqual(keyword_check(r, T("DOOM Shareware v1.9")), "")
        r = compile_rule({"name": "x", "require_any": ["a", "b"]})
        self.assertEqual(keyword_check(r, T("c d")), "none of require_any present")

    def test_regexes(self):
        r = compile_rule({"name": "x", "regex": r"S\d\dE\d\d", "regex_exclude": r"\bsample\b"})
        self.assertEqual(keyword_check(r, T("Show.S01E02.mkv")), "")
        self.assertEqual(keyword_check(r, T("Show.1x02.mkv")), "regex not matched")
        self.assertEqual(keyword_check(r, T("Show.S01E02", [("Sample/sample.mkv", 1)])), "regex_exclude matched")

    def test_scope(self):
        name_only = compile_rule({"name": "x", "require_any": ["ubuntu"], "scope": "name"})
        files_only = compile_rule({"name": "x", "require_any": ["ubuntu"], "scope": "files"})
        both = compile_rule({"name": "x", "require_any": ["ubuntu"], "scope": "both"})
        t = T("Linux ISO pack", [("ubuntu-24.04.iso", 1)])
        self.assertNotEqual(keyword_check(name_only, t), "")
        self.assertEqual(keyword_check(files_only, t), "")
        self.assertEqual(keyword_check(both, t), "")
        t2 = T("ubuntu pack", [("disc.iso", 1)])
        self.assertNotEqual(keyword_check(files_only, t2), "")
        self.assertEqual(keyword_check(name_only, t2), "")

    def test_files_use_blacklist_moves_exclude_to_the_name(self):
        t = T("Movie.2023", [("Movie.mkv", 100), ("Sample/sample.mkv", 1)])
        strict = compile_rule({"name": "x", "require_any": ["movie"], "exclude": ["sample"]})
        self.assertEqual(evaluate(strict, t)[1], "excluded by 'sample'")
        lenient = compile_rule({"name": "x", "require_any": ["movie"], "exclude": ["sample"], "files_use_blacklist": True})
        m, reason = evaluate(lenient, t)
        self.assertEqual(reason, "")
        self.assertEqual(m.files.wanted, [0], "the sample file is left out instead")
        self.assertEqual(evaluate(lenient, T("Movie sample 2023", [("Movie.mkv", 1)]))[1], "excluded by 'sample'")

    def test_evaluate_with_unknown_files(self):
        r = compile_rule({"name": "x", "require_any": ["ubuntu"], "ext_allow": ["iso"]})
        m, reason = evaluate(r, T("ubuntu-24.04.iso"))
        self.assertIsNotNone(m)
        self.assertIsNone(m.files)
        self.assertEqual(reason, "")

    def test_blacklist_reaches_the_file_check(self):
        r = compile_rule({"name": "x", "require_any": ["pack"], "ext_allow": ["jpg"], "files_use_blacklist": True})
        m, _ = evaluate(r, T("pack", [("a.jpg", 1), ("girl.jpg", 1)]), BL)
        self.assertEqual(m.files.wanted, [0])

    def test_first_match_skips_disabled(self):
        off = compile_rule({"name": "off", "require_any": ["ubuntu"], "enabled": False})
        on = compile_rule({"name": "on", "require_any": ["ubuntu"]})
        m = first_match([off, on], T("ubuntu"))
        self.assertEqual(m.rule.name, "on")
        self.assertIsNone(first_match([off], T("ubuntu")))


if __name__ == "__main__":
    unittest.main()
