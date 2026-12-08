"""rules.toml: settings, the global blacklist, rule defaults and the rules.

The file is the single source of truth. The page rewrites it (comments go);
the engine reloads it when its mtime changes.
"""
from __future__ import annotations

import json
import os
import re
import sys
from dataclasses import dataclass, field
from pathlib import Path

if sys.version_info < (3, 11):
    sys.exit("magnetifier needs Python 3.11 or newer (tomllib)")
import tomllib  # noqa: E402

from matching import (BOOL_KEYS, LIST_KEYS, RULE_KEY_ORDER, RULE_KEYS, SIZE_KEYS, Blacklist, Rule,
                      clean_routes, compile_blacklist, compile_rule)

# --------------------------------------------------------------------------
# Settings: every section with its defaults. Unknown keys are refused.
# --------------------------------------------------------------------------

MAGNETIFIER = {
    "db": "magnetifier.sqlite3",     # every torrent seen, with the decision taken
    "web": "0.0.0.0:5190",           # the page; "" turns it off
    "web_hosts": [],                 # more names the page answers to (IPs, localhost and this machine's name always work)
    "log": "",                       # JSON lines always go to stdout; a file keeps them too
    "log_all": False,                # also log torrents that match nothing
    "commit_every": 2.0,             # seconds between SQLite commits
    "history_days": 0,               # drop untried torrents older than this (0 = keep forever)
}

CRAWLER = {
    "enabled": True,                 # our own DHT crawler
    "port": 0,                       # UDP port (0 = any free port); forward it for more announces
    "max_rps": 60,                   # DHT queries per second (keep low behind a home router)
    "fetch_concurrency": 40,         # metadata fetches at once (the bottleneck; raise on a good line)
    "fetch_timeout": 20,             # seconds per peer when fetching metadata
    "fetch_peers": 6,                # peers to try per torrent
    "fetch_attempts": 2,             # how many times a torrent whose metadata failed is tried again
    "fetch_retry_hours": 6,          # ... and how long to wait between tries
    "max_fetch_queue": 1000,         # torrents waiting for a metadata fetch; more are dropped
    "bootstrap": ["router.bittorrent.com:6881", "dht.transmissionbt.com:6881",
                  "router.utorrent.com:6881", "dht.libtorrent.org:25401", "dht.aelitis.com:6881"],
    "source": "",                    # an extra feed: zmq://host:port (magnetico), jsonl:FILE, sqlite:FILE
}

TRANSMISSION = {
    "own": False,                    # run magnetifier's own Transmission (transmission install); false = one of yours at url
    "url": "http://127.0.0.1:9091/transmission/rpc",
    "user": "",
    "password": "",
    "staging_dir": "",               # where Transmission downloads to ("" = its own default; own: transmission/downloads)
    "staging_dir_local": "",         # the same folder as magnetifier sees it ("" = same path; empty with own)
    "peer_port": 51424,              # own: its port for peers, TCP and UDP
}

DOWNLOADS = {
    "poll_interval": 5,              # seconds between looks at Transmission
    "metadata_timeout": 600,         # seconds a magnet may wait for its metadata in Transmission
    "stall_hours": 48,               # a download with no progress for this long is dropped (0 = never)
    "wake": 2,                       # times a torrent that failed for want of peers is taken again when the DHT shows it again (0 = never)
    "max_active": 0,                 # downloads at once (0 = no limit); the rest wait
    "when_done": "move",             # move: move at once | seed: wait for Transmission to finish seeding
    "seed_hours": 0,                 # with when_done = seed: move anyway after this long (0 = wait)
    "destination": "",               # where finished files go ("" = leave them in Transmission)
    "move": "by_type",               # by_type: each file by its type | all: the whole torrent folder | none
    "routes": [],                    # [{types = ["iso"], dir = "/data/iso"}]: by file type
    "keep_structure": False,         # keep the torrent's folders when moving by type
    "extract": True,                 # extract archives after moving
    "extract_into_folder": True,     # ... into a folder named after the archive
    "extract_timeout": 1800,         # seconds per archive
    "delete_archives": True,         # delete the archive (all parts) after a successful extraction
    "on_collision": "rename",        # rename | skip | overwrite when the target exists
}

HOOKS = {
    "before_download": [],           # a program and its arguments, one list item each; [] = none
    "after_download": [],            # runs when the wanted files are complete, before they move
    "after_move": [],                # runs after the files moved; logged only
    "timeout": 120,                  # seconds per call; then the hook and what it started are stopped
    "on_error": "ask",               # a crash, a timeout or another exit code means: ask | skip | allow
    "dry_run": False,                # log what the hooks say, then go ahead as if they said yes
    "pass_env": [],                  # environment variables hooks get besides a minimal set (a model's key)
}

BLACKLIST_DEFAULTS = {
    "enabled": True,
    "scope": "both",                 # name | files | both
    "words": [],                     # whole words or phrases
    "substrings": [],                # anywhere inside a word
    "regex": [],
}

SECTIONS = {"magnetifier": MAGNETIFIER, "crawler": CRAWLER, "transmission": TRANSMISSION,
            "downloads": DOWNLOADS, "hooks": HOOKS, "blacklist": BLACKLIST_DEFAULTS}
CHOICES = {
    ("downloads", "when_done"): ("move", "seed"),
    ("downloads", "move"): ("by_type", "all", "none"),
    ("downloads", "on_collision"): ("rename", "skip", "overwrite"),
    ("hooks", "on_error"): ("ask", "skip", "allow"),
    ("blacklist", "scope"): ("name", "files", "both"),
}
ARGV_KEYS = {"before_download", "after_download", "after_move"}     # in [hooks] and in a rule

# The shipped global blacklist: people, ages, adult and abuse terms in several
# languages, on purpose far too broad, so that test runs stay safe for work.
# Whole words / phrases:
BLACKLIST_WORDS = [
    # people and ages (English)
    "people", "person", "persons", "man", "men", "woman", "women", "girl", "girls", "boy", "boys",
    "child", "children", "kid", "kids", "baby", "babies", "toddler", "infant", "teen", "teens",
    "teenager", "teenagers", "young", "youth", "minor", "minors", "underage", "preteen", "preteens",
    "tween", "tweens", "schoolgirl", "schoolgirls", "schoolboy", "schoolboys", "student", "students",
    "coed", "coeds", "daughter", "son", "sister", "brother", "mom", "mommy", "mother", "dad", "daddy",
    "father", "family", "wife", "husband", "girlfriend", "boyfriend", "stepmom", "stepdad", "stepsis",
    "stepsister", "stepbro", "stepbrother", "lady", "ladies", "guy", "guys", "dude", "chick", "chicks",
    "babe", "babes", "model", "models", "idol", "idols", "gravure", "cosplay", "cosplayer", "bikini",
    "lingerie", "swimsuit", "selfie", "selfies", "leak", "leaked", "leaks", "onlyfans", "patreon",
    "fansly", "dating", "escort", "escorts", "massage", "webcam", "camgirl", "camgirls", "cam", "cams",
    "stripper", "striptease", "strip", "twink", "twinks", "jock", "jocks", "femboy", "trap",
    # adult (English)
    "sex", "sexy", "sexual", "porn", "porno", "pornography", "xxx", "nude", "nudes", "nudist",
    "nudism", "naked", "erotic", "erotica", "hentai", "ecchi", "hardcore", "softcore", "fetish",
    "bdsm", "bondage", "kink", "kinky", "anal", "oral", "blowjob", "handjob", "cumshot", "creampie",
    "gangbang", "orgy", "threesome", "milf", "dilf", "gilf", "mature", "granny", "amateur", "homemade",
    "voyeur", "upskirt", "hidden cam", "spycam", "spy cam", "incest", "taboo", "rape", "raped", "forced",
    "abuse", "abused", "molest", "molested", "pedo", "pedophile", "paedophile", "loli", "lolita",
    "lolicon", "shota", "shotacon", "cp", "pthc", "ptsc", "hussyfan", "kingpass", "babyshivid",
    "childlover", "kidzilla", "qqaazz", "raygold", "r@ygold", "jailbait", "nymphet", "nymphets",
    "pedo bear", "csam", "csem", "zoophilia", "bestiality", "beastiality", "snuff", "gore", "torture",
    "necro", "lesbian", "lesbians", "gay", "shemale", "ladyboy", "tranny", "trans", "pussy", "cock",
    "dick", "tits", "boobs", "booty", "ass", "whore", "slut", "sluts", "bitch", "hooker", "nsfw",
    "uncensored", "playboy", "penthouse", "hustler", "brazzers", "bangbros",
    "naughty america", "reality kings", "pornhub", "xvideos", "xhamster", "redtube", "youporn",
    "jav", "javhd", "fc2", "caribbeancom", "1pondo", "tokyo hot", "heyzo", "s-cute", "swag",
    # Norwegian, Swedish, Danish
    "nakenbilder", "naken", "jente", "jenter", "gutt", "gutter", "barn", "kvinne", "kvinner",
    "mann", "menn", "dame", "damer", "pike", "piker", "tenåring", "tenåringer", "ungdom", "knull",
    "knulle", "pule", "pupper", "rumpe", "tjej", "tjejer", "kille", "killar", "flicka", "flickor",
    "pojke", "pojkar", "knulla", "pige", "piger", "dreng", "drenge", "kvinde", "kvinder", "kneppe",
    # German
    "mädchen", "maedchen", "junge", "jungen", "frau", "frauen", "männer", "maenner", "kinder",
    "kind", "nackt", "fick", "ficken", "geil", "reife", "hausfrau", "teenie", "teenies",
    "schulmädchen", "schulmaedchen", "schlampe",
    # Spanish, Portuguese, Italian, French
    "niña", "niñas", "niño", "niños", "chica", "chicas", "chico", "chicos", "mujer", "mujeres",
    "hombre", "hombres", "sexo", "desnuda", "desnudo", "follando", "putas", "puta", "menina",
    "meninas", "menino", "mulher", "mulheres", "homem", "novinha", "novinhas", "putaria", "pelada",
    "ragazza", "ragazze", "ragazzo", "donna", "donne", "uomo", "uomini", "sesso", "nuda", "troia",
    "fille", "filles", "garçon", "garcon", "femme", "femmes", "homme", "hommes", "nue", "nues",
    "sexe", "baise", "salope",
    # Russian, Polish, Dutch, Turkish
    "порно", "секс", "голая", "голые", "девушка", "девушки", "девочка", "девочки", "мальчик",
    "женщина", "женщины", "мужчина", "малолетка", "школьница", "ебля", "трах", "dziewczyna",
    "dziewczyny", "dziewczynka", "chłopiec", "kobieta", "kobiety", "mężczyzna", "seks", "nagie",
    "ruchanie", "meisje", "meisjes", "jongen", "jongens", "vrouw", "vrouwen", "mannen", "neuken",
    "naakt", "kız", "kızlar", "kadın", "erkek", "çocuk",
    # Arabic, Hindi, Chinese, Japanese, Korean, Thai
    "سكس", "جنس", "بنت", "بنات", "نيك", "सेक्स", "लड़की", "चुदाई",
    "女孩", "少女", "美女", "女人", "男人", "性爱", "做爱", "色情", "成人", "萝莉", "幼女", "裸体",
    "自拍", "人妻", "熟女", "情色", "巨乳", "制服", "无码", "無修正", "写真集", "グラビア", "アイドル",
    "女子高生", "女の子", "女子", "美少女", "エロ", "裸", "ヌード", "素人",
    "섹스", "야동", "소녀", "여자", "남자", "여고생", "야한", "โป๊", "เซ็กส์", "เด็ก", "สาว",
]
# Anywhere inside a word (so "sex" also hits "sexy", "unisex", "essex"):
BLACKLIST_SUBSTRINGS = [
    "sex", "porn", "xxx", "nude", "nudist", "naked", "erotic", "hentai", "fetish", "bdsm", "milf",
    "incest", "pedo", "paedo", "loli", "shota", "pthc", "ptsc", "jailbait", "nymph", "cumshot",
    "blowjob", "handjob", "creampie", "gangbang", "orgasm", "fuck", "pussy", "whore", "slut",
    "teen", "girl", "child", "lesbian", "shemale", "ladyboy", "onlyfans", "camgirl", "stepmom",
    "stepsis", "escort", "stripper", "hooker",
]
# Regular expressions (case-insensitive) on the original name and paths:
BLACKLIST_REGEX = [
    r"\b\d{1,2}\s?(?:yo|y/o|yrs?|years?[\s-]?old|jahre|ans|años|år|лет)\b",
    r"\b(?:1[0-7])\s?(?:y|yo|year|yr)\b",
    r"\bu[- ]?18\b",
    r"\bunder\s?(?:age|18|21)\b",
    r"\b(?:18|21)\s?\+",
    r"\b[a-z]+\.\d{2}\.\d{2}\.\d{2}\.",           # Site.YY.MM.DD. release names
    r"\b(?:xxx|nsfw)\b",
]


def default_blacklist() -> dict:
    return {"enabled": True, "scope": "both", "words": list(BLACKLIST_WORDS),
            "substrings": list(BLACKLIST_SUBSTRINGS), "regex": list(BLACKLIST_REGEX)}


# --------------------------------------------------------------------------
# Config
# --------------------------------------------------------------------------

@dataclass
class Config:
    path: Path
    magnetifier: dict
    crawler: dict
    transmission: dict
    downloads: dict
    blacklist: dict
    defaults: dict
    raw_rules: list[dict]          # the [[rule]] tables as written, before defaults are merged
    rules: list[Rule] = field(default_factory=list)
    bl: Blacklist = field(default_factory=Blacklist)
    mtime: float = 0.0
    hooks: dict = field(default_factory=lambda: dict(HOOKS))

    @property
    def rules_by_name(self) -> dict[str, Rule]:
        return {r.name: r for r in self.rules}

    def section(self, name: str) -> dict:
        return getattr(self, name)

    def resolve(self, p: str) -> str:
        return str((self.path.parent / p).resolve()) if p and not Path(p).is_absolute() else p


def compile_rules(raw_rules: list[dict], defaults: dict) -> list[Rule]:
    rules = [compile_rule(r, defaults) for r in raw_rules]
    names = [r.name for r in rules]
    dupes = {n for n in names if names.count(n) > 1}
    if dupes:
        raise ValueError(f"duplicate rule names: {sorted(dupes)}")
    return rules


def _coerce(section: str, key: str, value, default):
    """Coerces a value to the type of its default (the page sends strings)."""
    where = f"[{section}] {key}"
    if isinstance(default, bool):
        if isinstance(value, str):
            return value.strip().lower() in ("1", "true", "yes", "on")
        return bool(value)
    if isinstance(default, int) and not isinstance(default, bool):
        try:
            return int(float(value))
        except (TypeError, ValueError):
            raise ValueError(f"{where} must be a whole number") from None
    if isinstance(default, float):
        try:
            return float(value)
        except (TypeError, ValueError):
            raise ValueError(f"{where} must be a number") from None
    if isinstance(default, list):
        if key == "routes":
            return clean_routes(value)
        if section == "hooks" and key in ARGV_KEYS:
            return argv_list(value, where)
        if isinstance(value, str):
            value = re.split(r"[\n,]" if key == "bootstrap" else r"\n", value)
        if not isinstance(value, list):
            raise ValueError(f"{where} must be a list")
        return [str(x).strip() for x in value if str(x).strip()]
    if value is None:
        return ""
    return str(value)


def argv_list(value, where: str) -> list[str]:
    """A hook's command: a list with one item per argument. A single string is
    refused rather than split, because splitting needs quoting rules."""
    if value is None:
        return []
    if isinstance(value, str) or not isinstance(value, list):
        raise ValueError(f'{where} must be a list with one item per argument, like ["python", "hooks/echo.py"]')
    return [str(x) for x in value if str(x) != ""]


def check_section(section: str, values: dict) -> dict:
    """Validates one settings section against its defaults; returns the merged dict."""
    defaults = SECTIONS[section]
    unknown = set(values) - set(defaults)
    if unknown:
        raise ValueError(f"[{section}]: unknown keys {sorted(unknown)}")
    out = dict(defaults)
    for k, v in values.items():
        out[k] = _coerce(section, k, v, defaults[k])
    for (sec, key), choices in CHOICES.items():
        if sec == section and out[key] not in choices:
            raise ValueError(f"[{section}] {key} must be one of {', '.join(choices)}")
    if section == "blacklist":
        compile_blacklist(out)      # regex errors
    if section == "downloads":
        for k in ("poll_interval", "metadata_timeout", "extract_timeout"):
            if out[k] <= 0:
                raise ValueError(f"[downloads] {k} must be above 0")
        for k in ("stall_hours", "max_active", "seed_hours", "wake"):
            if out[k] < 0:
                raise ValueError(f"[downloads] {k} must not be negative")
    if section == "hooks" and out["timeout"] <= 0:
        raise ValueError("[hooks] timeout must be above 0")
    if section == "transmission":
        if not 1 <= out["peer_port"] <= 65535:
            raise ValueError("[transmission] peer_port must be between 1 and 65535")
        if out["own"]:
            from own_transmission import parse_url
            parse_url(out["url"])       # on this machine, with a port, ending in /rpc
            if out["staging_dir_local"]:
                raise ValueError("[transmission] staging_dir_local is for a Transmission on another machine; "
                                 "leave it empty with own = true")
    if section == "crawler":
        for k in ("max_rps", "fetch_concurrency", "fetch_timeout", "fetch_peers", "max_fetch_queue"):
            if out[k] <= 0:
                raise ValueError(f"[crawler] {k} must be above 0")
        for k in ("fetch_attempts", "fetch_retry_hours", "port"):
            if out[k] < 0:
                raise ValueError(f"[crawler] {k} must not be negative")
    return out


def load_config(path: str | Path) -> Config:
    path = Path(path)
    with open(path, "rb") as f:
        data = tomllib.load(f)
    for key in data:
        if key not in SECTIONS and key not in ("defaults", "rule"):
            raise ValueError(f"unknown section [{key}]")
    sections = {name: check_section(name, dict(data.get(name, {}))) for name in SECTIONS}
    defaults = dict(data.get("defaults", {}))
    bad = set(defaults) - (RULE_KEYS - {"name"})
    if bad:
        raise ValueError(f"[defaults]: unknown keys {sorted(bad)}")
    raw_rules = [dict(r) for r in data.get("rule", [])]
    rules = compile_rules(raw_rules, defaults)
    bl = compile_blacklist(sections["blacklist"])
    return Config(path, sections["magnetifier"], sections["crawler"], sections["transmission"],
                  sections["downloads"], sections["blacklist"], defaults, raw_rules, rules, bl,
                  os.stat(path).st_mtime, hooks=sections["hooks"])


def clean_rule(raw: dict) -> dict:
    """Keeps the known keys that have a value worth writing; lists of strings
    are stripped of blanks. Keys starting with "_" (the page's own, such as
    _matched) are ignored, any other unknown key is an error. The rest of the
    validation is compile_rule's job."""
    unknown = {k for k in raw if k not in RULE_KEYS and not str(k).startswith("_")}
    if unknown:
        raise ValueError(f"rule {raw.get('name', '?')!r}: unknown keys {sorted(unknown)}")
    out: dict = {}
    for k in RULE_KEY_ORDER:
        if k not in raw:
            continue
        v = raw[k]
        if k in LIST_KEYS:
            if isinstance(v, str):
                v = v.split(",")
            v = [str(x).strip() for x in (v or []) if str(x).strip()]
            if v or k == "ext_deny":     # an explicit empty ext_deny overrides [defaults]
                out[k] = v
        elif k in BOOL_KEYS:
            if k == "keep_structure" and v in (None, ""):
                continue
            out[k] = v.strip().lower() in ("1", "true", "yes", "on") if isinstance(v, str) else bool(v)
        elif k == "extract":
            if v in (None, ""):
                continue
            out[k] = v.strip().lower() in ("1", "true", "yes", "on") if isinstance(v, str) else bool(v)
        elif k == "max_files":
            if v not in (None, "", 0, "0"):
                out[k] = int(v)
        elif k == "min_allowed_share":
            if v not in (None, ""):
                out[k] = float(v)
        elif k in SIZE_KEYS:
            if v not in (None, "", 0, "0"):
                out[k] = v if isinstance(v, int) else str(v).strip()
        elif k == "routes":
            routes = clean_routes(v)
            if routes:
                out[k] = routes
        elif k in ARGV_KEYS:
            if v is not None:                   # an explicit [] switches the global hook off for this rule
                out[k] = argv_list(v, f"rule {raw.get('name', '?')!r}: {k}")
        else:
            if v not in (None, ""):
                out[k] = str(v)
    return out


def _toml_value(v) -> str:
    if isinstance(v, bool):
        return "true" if v else "false"
    if isinstance(v, (int, float)):
        return repr(v)
    if isinstance(v, list):
        return "[" + ", ".join(_toml_value(x) for x in v) + "]"
    if isinstance(v, dict):
        return "{ " + ", ".join(f"{k} = {_toml_value(x)}" for k, x in v.items()) + " }"
    return json.dumps(str(v), ensure_ascii=False)   # a JSON string is a valid TOML basic string


FILE_HEADER = """# magnetifier settings and rules. Paths are relative to this file.
# The web page rewrites this file, so comments outside this header do not
# survive. Sections: [magnetifier] [crawler] [transmission] [downloads]
# [blacklist] [defaults] and one [[rule]] per rule, tried in order; the first
# that matches decides.
#
# Keywords match whole words after NFKC + casefold; "blade runner" is a
# phrase; substring = true matches inside words. regex / regex_exclude run
# on the original name and paths, case-insensitively. exclude always wins.
# ext_allow / ext_deny take extensions ("jpg") or patterns ("r[0-9][0-9]").
# min_allowed_share is the share of bytes that must be in wanted files;
# size_min / size_max apply to the wanted bytes; file_size_min / _max to
# each file. files_need_keywords takes only files whose own name has the
# keywords; files_use_blacklist leaves out files with a blacklist word
# instead of rejecting the torrent. ask = true puts matches in the queue on
# the page. destination / routes / move / keep_structure / extract say where
# the files go when done (defaults in [downloads]).
"""

SECTION_HELP = {
    "magnetifier": "",
    "crawler": "# Our own DHT crawler. source adds an outside feed (magnetico zmq://, jsonl:FILE, sqlite:FILE).",
    "transmission": ("# own = true: run starts and stops magnetifier's own Transmission (python magnetifier.py transmission\n"
                     "# install puts it in place) on url, with peer_port; own = false: a Transmission of yours at url.\n"
                     "# staging_dir is where it downloads; staging_dir_local the same folder as this program sees it."),
    "downloads": "# Timers, limits and what happens to the files when a download is done.",
    "hooks": ("# Your own programs, with JSON on stdin; the exit code is the verdict: 0 yes, 10 no, 20 ask.\n"
              "# A rule may set before_download / after_download / after_move itself ([] = none for it)."),
    "blacklist": "# The global blacklist: any hit rejects the torrent before the rules see it.",
}


def dump_config(cfg: Config) -> str:
    out = [FILE_HEADER]
    for name, defaults in SECTIONS.items():
        values = cfg.section(name)
        if SECTION_HELP.get(name):
            out.append(SECTION_HELP[name])
        out.append(f"[{name}]")
        for k in defaults:
            out.append(f"{k} = {_toml_value(values.get(k, defaults[k]))}")
        out.append("")
    out += ["# Defaults for every rule; any rule key except name may go here.", "[defaults]"]
    for k in RULE_KEY_ORDER:
        if k in cfg.defaults:
            out.append(f"{k} = {_toml_value(cfg.defaults[k])}")
    for raw in cfg.raw_rules:
        out += ["", "[[rule]]"]
        for k in RULE_KEY_ORDER:
            if k in raw:
                out.append(f"{k} = {_toml_value(raw[k])}")
    return "\n".join(out) + "\n"


def save_config(cfg: Config) -> None:
    """Validates, then writes the file atomically."""
    cfg.rules = compile_rules(cfg.raw_rules, cfg.defaults)
    cfg.bl = compile_blacklist(cfg.blacklist)
    tmp = cfg.path.with_name(cfg.path.name + ".tmp")
    tmp.write_text(dump_config(cfg), encoding="utf-8")
    os.replace(tmp, cfg.path)
    cfg.mtime = os.stat(cfg.path).st_mtime


def new_config(path: str | Path) -> Config:
    """A Config with every default and the shipped blacklist, no rules."""
    sections = {name: dict(defaults) for name, defaults in SECTIONS.items()}
    sections["blacklist"] = default_blacklist()
    cfg = Config(Path(path), sections["magnetifier"], sections["crawler"], sections["transmission"],
                 sections["downloads"], sections["blacklist"], {}, [], hooks=sections["hooks"])
    cfg.bl = compile_blacklist(cfg.blacklist)
    return cfg
