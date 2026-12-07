"""Torrents, rules, the global blacklist and matching. Pure functions, no I/O.

A rule decides whether a whole torrent is wanted (keywords on the name and/or
the file list, blacklist words, regexes) and then which of its files are
wanted (types, per-file sizes, optional per-file keyword checks). The global
blacklist is checked before any rule and rejects the whole torrent.
"""
from __future__ import annotations

import fnmatch
import hashlib
import json
import re
import unicodedata
from dataclasses import dataclass, field
from typing import Iterable

# --------------------------------------------------------------------------
# Text: normalisation, tokens, extensions, sizes
# --------------------------------------------------------------------------

_SPLIT = re.compile(r"[\W_]+")


def normalize(text: str) -> str:
    """NFKC + casefold: fullwidth and composed forms fold together, case goes."""
    return unicodedata.normalize("NFKC", text).casefold()


def tokenize(text: str) -> list[str]:
    """Runs of letters and digits in the normalised text. Everything else separates."""
    return [t for t in _SPLIT.split(normalize(text)) if t]


def phrase_in(phrase: tuple[str, ...], toks: list[str], tokset: set[str]) -> bool:
    """True when the phrase (a tuple of tokens) occurs as contiguous tokens."""
    if not phrase:
        return False
    if len(phrase) == 1:
        return phrase[0] in tokset
    n = len(phrase)
    first = phrase[0]
    for i, t in enumerate(toks):
        if t == first and tuple(toks[i:i + n]) == phrase:
            return True
    return False


def is_padding(path: str) -> bool:
    """BEP 47 padding files (.pad/N) and the old BitComet padding convention."""
    last = path.rsplit("/", 1)[-1]
    return "/.pad/" in f"/{path}" or last.startswith("_____padding_file")


def extension(path: str) -> str:
    last = normalize(path.rsplit("/", 1)[-1])
    if "." not in last:
        return ""
    return last.rsplit(".", 1)[1]


def ext_matches(path: str, patterns: Iterable[str]) -> bool:
    """A plain entry ("jpg") equals the extension. An entry with a wildcard or a
    dot ("r[0-9][0-9]", "*.7z.[0-9][0-9][0-9]") is an fnmatch pattern tried
    against the extension and against the whole file name."""
    patterns = list(patterns or [])
    if not patterns:
        return False
    ext = extension(path)
    fname = normalize(path.rsplit("/", 1)[-1])
    for p in patterns:
        if any(c in p for c in "*?[") or "." in p:
            if fnmatch.fnmatchcase(ext, p) or fnmatch.fnmatchcase(fname, p):
                return True
        elif ext == p:
            return True
    return False


_SIZE = re.compile(r"^\s*(\d+(?:\.\d+)?)\s*([kmgt]?)i?b?\s*$", re.I)


def parse_size(value) -> int:
    """"1.5 GB", "700MB", "2048" -> bytes. k/m/g/t are powers of 1024."""
    if isinstance(value, bool):
        raise ValueError(f"bad size: {value!r}")
    if isinstance(value, (int, float)):
        return int(value)
    m = _SIZE.match(str(value))
    if not m:
        raise ValueError(f"bad size: {value!r}")
    mult = {"": 1, "k": 1024, "m": 1024 ** 2, "g": 1024 ** 3, "t": 1024 ** 4}[m.group(2).lower()]
    return int(float(m.group(1)) * mult)


def human(n: int) -> str:
    x = float(n)
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if x < 1024 or unit == "TB":
            if unit == "B" or x == int(x):
                return f"{int(x)} {unit}"
            return f"{x:.1f} {unit}"
        x /= 1024
    return f"{n} B"


# --------------------------------------------------------------------------
# Torrents and keywords
# --------------------------------------------------------------------------

@dataclass
class Torrent:
    infohash: str                      # 40 lowercase hex characters
    name: str
    files: list[tuple[str, int]]       # (path, size); empty when the file list is unknown

    @property
    def files_known(self) -> bool:
        return bool(self.files)

    def real_files(self) -> list[tuple[str, int]]:
        return [(p, s) for p, s in self.files if not is_padding(p)]

    def total_size(self) -> int:
        return sum(s for _, s in self.real_files())


@dataclass(frozen=True)
class Keyword:
    raw: str
    norm: str
    phrase: tuple[str, ...]


def keyword(raw: str) -> Keyword:
    return Keyword(raw, normalize(raw), tuple(tokenize(raw)))


class Text:
    """The texts of a torrent (name and/or paths), tokenised once."""

    def __init__(self, originals: list[str]):
        self.originals = originals
        self.joined = "\n".join(normalize(t) for t in originals)
        self.toks = tokenize(self.joined)
        self.tokset = set(self.toks)

    def has(self, kw: Keyword, substring: bool = False) -> bool:
        if substring:
            return bool(kw.norm) and kw.norm in self.joined
        return phrase_in(kw.phrase, self.toks, self.tokset)

    def has_regex(self, rx: re.Pattern) -> bool:
        return any(rx.search(t) for t in self.originals)


def scoped_texts(torrent: Torrent, scope: str) -> list[str]:
    if scope == "name":
        return [torrent.name]
    paths = [p for p, _ in torrent.real_files()]
    if scope == "files":
        return paths
    return [torrent.name, *paths]


# --------------------------------------------------------------------------
# The global blacklist
# --------------------------------------------------------------------------

@dataclass
class Blacklist:
    enabled: bool = True
    scope: str = "both"
    words: list[Keyword] = field(default_factory=list)
    substrings: list[str] = field(default_factory=list)     # normalised
    regex: list[re.Pattern] = field(default_factory=list)

    def check_text(self, text: Text) -> str:
        """The first term that hits, or ""."""
        if not self.enabled:
            return ""
        for kw in self.words:
            if text.has(kw):
                return kw.raw
        for s in self.substrings:
            if s and s in text.joined:
                return s
        for rx in self.regex:
            if text.has_regex(rx):
                return rx.pattern
        return ""

    def check(self, torrent: Torrent) -> str:
        if not self.enabled:
            return ""
        return self.check_text(Text(scoped_texts(torrent, self.scope)))


def compile_blacklist(raw: dict | None) -> Blacklist:
    raw = raw or {}
    scope = str(raw.get("scope", "both"))
    if scope not in ("name", "files", "both"):
        raise ValueError(f"[blacklist]: scope must be name, files or both, not {scope!r}")
    regex = []
    for r in raw.get("regex") or []:
        try:
            regex.append(re.compile(str(r), re.I))
        except re.error as e:
            raise ValueError(f"[blacklist]: bad regex {r!r}: {e}") from None
    return Blacklist(
        enabled=bool(raw.get("enabled", True)),
        scope=scope,
        words=[keyword(str(w)) for w in raw.get("words") or [] if str(w).strip()],
        substrings=[normalize(str(s)).strip() for s in raw.get("substrings") or [] if str(s).strip()],
        regex=regex,
    )


# --------------------------------------------------------------------------
# Rules
# --------------------------------------------------------------------------

# Key order when the rules file is written; also the set of known keys.
RULE_KEY_ORDER = [
    "name", "enabled", "action", "ask",
    "require_any", "require_all", "exclude", "substring", "regex", "regex_exclude", "scope",
    "ext_allow", "ext_deny", "min_allowed_share", "size_min", "size_max",
    "file_size_min", "file_size_max", "max_files", "files_need_keywords", "files_use_blacklist",
    "label", "destination", "move", "keep_structure", "extract", "routes",
    "before_download", "after_download", "after_move",
]
RULE_KEYS = set(RULE_KEY_ORDER)
# The keys that decide what a rule matches and which files it takes: its version (rule_version).
MATCH_KEYS = ["require_any", "require_all", "exclude", "substring", "regex", "regex_exclude", "scope",
              "ext_allow", "ext_deny", "min_allowed_share", "size_min", "size_max", "file_size_min",
              "file_size_max", "max_files", "files_need_keywords", "files_use_blacklist"]
LIST_KEYS = {"require_any", "require_all", "exclude", "ext_allow", "ext_deny"}
BOOL_KEYS = {"enabled", "ask", "substring", "files_need_keywords", "files_use_blacklist", "keep_structure"}
SIZE_KEYS = {"size_min", "size_max", "file_size_min", "file_size_max"}
MOVE_MODES = ("by_type", "all", "none")


@dataclass
class Rule:
    name: str
    require_any: list[Keyword] = field(default_factory=list)
    require_all: list[Keyword] = field(default_factory=list)
    exclude: list[Keyword] = field(default_factory=list)
    substring: bool = False
    regex: re.Pattern | None = None
    regex_exclude: re.Pattern | None = None
    scope: str = "both"                # name | files | both
    ext_allow: list[str] = field(default_factory=list)
    ext_deny: list[str] = field(default_factory=list)
    min_allowed_share: float = 0.0
    size_min: int | None = None        # on the wanted bytes of the torrent
    size_max: int | None = None
    file_size_min: int | None = None   # per file: smaller files are not taken
    file_size_max: int | None = None
    max_files: int | None = None
    files_need_keywords: bool = False  # a file is taken only if its own name has the keywords
    files_use_blacklist: bool = False  # a file with a blacklist word is left out instead of rejecting the torrent
    action: str = "download"           # download | log
    label: str = ""
    destination: str = ""              # where the files go when done ("" = the global destination)
    move: str = ""                     # by_type | all | none ("" = global default by_type)
    keep_structure: bool | None = None
    extract: bool | None = None        # None = the global setting
    routes: list[dict] = field(default_factory=list)   # [{"types": [...], "dir": "..."}]
    enabled: bool = True
    ask: bool = False                  # "ask me first": matches wait in the queue for a click
    before_download: list[str] | None = None   # hooks of the rule's own (None = [hooks]; [] = none)
    after_download: list[str] | None = None
    after_move: list[str] | None = None
    version: str = ""                  # rule_version(): set by compile_rule


def rule_definition(rule: Rule) -> dict:
    """What decides a rule's matches, as compiled: "1G" and 1073741824 are the
    same, keyword case and list order are not part of it."""
    out = {}
    for k in MATCH_KEYS:
        v = getattr(rule, k)
        if isinstance(v, list):
            v = sorted(x.norm if isinstance(x, Keyword) else x for x in v)
        elif isinstance(v, re.Pattern):
            v = v.pattern
        out[k] = v
    return out


def rule_version(rule: Rule) -> str:
    """12 hex characters that change when what the rule matches can change.
    Its name, action, label, hooks and where its files go are not part of it."""
    text = json.dumps(rule_definition(rule), sort_keys=True, ensure_ascii=False)
    return hashlib.sha1(text.encode("utf-8")).hexdigest()[:12]


def _ext_list(values) -> list[str]:
    if isinstance(values, str):
        values = values.split(",")
    out = []
    for v in values or []:
        v = normalize(str(v)).strip()
        if v.startswith(".") and not any(c in v for c in "*?["):
            v = v[1:]
        if v:
            out.append(v)
    return out


def _kw_list(values) -> list[Keyword]:
    if isinstance(values, str):
        values = values.split(",")
    return [keyword(str(v).strip()) for v in values or [] if str(v).strip()]


def _bool(v) -> bool:
    if isinstance(v, str):
        return v.strip().lower() in ("1", "true", "yes", "on")
    return bool(v)


def _opt_bool(v) -> bool | None:
    if v is None or (isinstance(v, str) and v.strip() == ""):
        return None
    return _bool(v)


def clean_routes(values) -> list[dict]:
    """[{"types": [...], "dir": "..."}] from dicts or from text lines "jpg, png = /folder"."""
    if values in (None, ""):
        return []
    if isinstance(values, str):
        values = [ln for ln in values.splitlines()]
    out = []
    for v in values:
        if isinstance(v, str):
            if not v.strip():
                continue
            if "=" not in v:
                raise ValueError(f"bad route {v!r}: use  types = folder")
            types, _, d = v.partition("=")
            v = {"types": types, "dir": d}
        if not isinstance(v, dict):
            raise ValueError(f"bad route {v!r}")
        types = _ext_list(v.get("types"))
        d = str(v.get("dir") or "").strip()
        if not types or not d:
            raise ValueError(f"bad route {v!r}: needs types and a folder")
        out.append({"types": types, "dir": d})
    return out


def compile_rule(raw: dict, defaults: dict | None = None) -> Rule:
    merged = {**(defaults or {}), **raw}
    unknown = set(merged) - RULE_KEYS
    if unknown:
        raise ValueError(f"rule {raw.get('name', '?')!r}: unknown keys {sorted(unknown)}")
    name = str(merged.get("name") or "").strip()
    if not name:
        raise ValueError("a rule has no name")
    action = str(merged.get("action") or "download")
    if action not in ("download", "log"):
        raise ValueError(f"rule {name!r}: action must be download or log, not {action!r}")
    scope = str(merged.get("scope") or "both")
    if scope not in ("name", "files", "both"):
        raise ValueError(f"rule {name!r}: scope must be name, files or both, not {scope!r}")
    try:
        share = float(merged.get("min_allowed_share") or 0.0)
    except (TypeError, ValueError):
        raise ValueError(f"rule {name!r}: min_allowed_share must be a number") from None
    if not 0.0 <= share <= 1.0:
        raise ValueError(f"rule {name!r}: min_allowed_share must be between 0 and 1")
    move = str(merged.get("move") or "")
    if move and move not in MOVE_MODES:
        raise ValueError(f"rule {name!r}: move must be by_type, all or none, not {move!r}")

    def rx(key):
        v = merged.get(key)
        if not v:
            return None
        try:
            return re.compile(str(v), re.I)
        except re.error as e:
            raise ValueError(f"rule {name!r}: bad {key} {v!r}: {e}") from None

    def size(key):
        v = merged.get(key)
        if v in (None, "", 0, "0"):
            return None
        try:
            return parse_size(v)
        except ValueError:
            raise ValueError(f"rule {name!r}: bad {key} {v!r}") from None

    def argv(key):
        v = merged.get(key)
        if v is None:
            return None
        if isinstance(v, str) or not isinstance(v, list):
            raise ValueError(f'rule {name!r}: {key} must be a list with one item per argument, '
                             f'like ["python", "hooks/echo.py"]')
        return [str(x) for x in v if str(x) != ""]

    max_files = merged.get("max_files")
    try:
        max_files = int(max_files) if max_files not in (None, "", 0, "0") else None
    except (TypeError, ValueError):
        raise ValueError(f"rule {name!r}: max_files must be a number") from None
    rule = Rule(
        name=name,
        require_any=_kw_list(merged.get("require_any")),
        require_all=_kw_list(merged.get("require_all")),
        exclude=_kw_list(merged.get("exclude")),
        substring=_bool(merged.get("substring", False)),
        regex=rx("regex"),
        regex_exclude=rx("regex_exclude"),
        scope=scope,
        ext_allow=_ext_list(merged.get("ext_allow")),
        ext_deny=_ext_list(merged.get("ext_deny")),
        min_allowed_share=share,
        size_min=size("size_min"),
        size_max=size("size_max"),
        file_size_min=size("file_size_min"),
        file_size_max=size("file_size_max"),
        max_files=max_files,
        files_need_keywords=_bool(merged.get("files_need_keywords", False)),
        files_use_blacklist=_bool(merged.get("files_use_blacklist", False)),
        action=action,
        label=str(merged.get("label") or ""),
        destination=str(merged.get("destination") or ""),
        move=move,
        keep_structure=_opt_bool(merged.get("keep_structure")),
        extract=_opt_bool(merged.get("extract")),
        routes=clean_routes(merged.get("routes")),
        enabled=_bool(merged.get("enabled", True)),
        ask=_bool(merged.get("ask", False)),
        before_download=argv("before_download"),
        after_download=argv("after_download"),
        after_move=argv("after_move"),
    )
    if not (rule.require_any or rule.require_all or rule.regex or rule.ext_allow):
        raise ValueError(f"rule {name!r} would match everything: give it require_any, "
                         "require_all, regex or ext_allow")
    rule.version = rule_version(rule)
    return rule


# --------------------------------------------------------------------------
# Matching
# --------------------------------------------------------------------------

@dataclass
class FileCheck:
    ok: bool
    reason: str
    wanted: list[int]          # indices into the file list that the rule wants
    wanted_bytes: int
    total_bytes: int           # bytes of real (non-padding) files
    nfiles: int                # count of real files


def file_wanted(rule: Rule, path: str, size: int, blacklist: Blacklist | None = None) -> bool:
    """The per-file part of a rule: types, per-file size, optional keyword checks."""
    if ext_matches(path, rule.ext_deny):
        return False
    if rule.ext_allow and not ext_matches(path, rule.ext_allow):
        return False
    if rule.file_size_min is not None and size < rule.file_size_min:
        return False
    if rule.file_size_max is not None and size > rule.file_size_max:
        return False
    if rule.files_need_keywords or rule.files_use_blacklist:
        text = Text([path])
        if rule.files_need_keywords:
            if rule.require_all and not all(text.has(kw, rule.substring) for kw in rule.require_all):
                return False
            if rule.require_any and not any(text.has(kw, rule.substring) for kw in rule.require_any):
                return False
        if rule.files_use_blacklist:
            if any(text.has(kw, rule.substring) for kw in rule.exclude):
                return False
            if rule.regex_exclude and text.has_regex(rule.regex_exclude):
                return False
            if blacklist and blacklist.check_text(text):
                return False
    return True


def check_files(rule: Rule, files: list[tuple[str, int]], blacklist: Blacklist | None = None) -> FileCheck:
    """Applies the file part of a rule to a file list. Pure: the same function
    runs on the crawler's list and again on Transmission's list."""
    wanted: list[int] = []
    wb = total = n = 0
    for i, (path, size) in enumerate(files):
        if is_padding(path):
            continue
        n += 1
        total += size
        if not file_wanted(rule, path, size, blacklist):
            continue
        wanted.append(i)
        wb += size

    def fail(reason):
        return FileCheck(False, reason, wanted, wb, total, n)

    if n == 0:
        return fail("no files")
    if not wanted:
        return fail("no file passes the file filters")
    share = wb / total if total else 1.0
    if share < rule.min_allowed_share:
        return fail(f"allowed share {share:.2f} below {rule.min_allowed_share:.2f}")
    if rule.max_files is not None and n > rule.max_files:
        return fail(f"{n} files, more than max_files {rule.max_files}")
    if rule.size_min is not None and wb < rule.size_min:
        return fail(f"wanted {human(wb)} below size_min {human(rule.size_min)}")
    if rule.size_max is not None and wb > rule.size_max:
        return fail(f"wanted {human(wb)} above size_max {human(rule.size_max)}")
    return FileCheck(True, "", wanted, wb, total, n)


@dataclass
class Match:
    rule: Rule
    files: FileCheck | None    # None when the file list was unknown (bare magnet)
    only: frozenset[str] | None = None   # a hook narrowed the selection to these paths (torrent.files names)


def keyword_check(rule: Rule, torrent: Torrent) -> str:
    """Returns "" when the keyword part of the rule passes, else the reason."""
    text = Text(scoped_texts(torrent, rule.scope))
    if rule.files_use_blacklist:
        # blacklist words in file names drop those files instead of the torrent
        excl = Text([torrent.name]) if rule.scope != "files" else Text([])
    else:
        excl = text
    for kw in rule.exclude:
        if excl.has(kw, rule.substring):
            return f"excluded by {kw.raw!r}"
    for kw in rule.require_all:
        if not text.has(kw, rule.substring):
            return f"missing {kw.raw!r}"
    if rule.require_any and not any(text.has(kw, rule.substring) for kw in rule.require_any):
        return "none of require_any present"
    if rule.regex and not text.has_regex(rule.regex):
        return "regex not matched"
    if rule.regex_exclude and excl.has_regex(rule.regex_exclude):
        return "regex_exclude matched"
    return ""


def evaluate(rule: Rule, torrent: Torrent, blacklist: Blacklist | None = None) -> tuple[Match | None, str]:
    reason = keyword_check(rule, torrent)
    if reason:
        return None, reason
    if torrent.files_known:
        fc = check_files(rule, torrent.files, blacklist)
        if not fc.ok:
            return None, fc.reason
        return Match(rule, fc), ""
    return Match(rule, None), ""


def first_match(rules: Iterable[Rule], torrent: Torrent, blacklist: Blacklist | None = None) -> Match | None:
    for rule in rules:
        if not rule.enabled:
            continue
        m, _ = evaluate(rule, torrent, blacklist)
        if m:
            return m
    return None


# A rule that wants every file; used for "download anyway" from the page.
MANUAL_RULE = Rule(name="manual")
