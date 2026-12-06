"""Bencode, .torrent files, bare info dicts, magnets and magnetico's JSON shape."""
from __future__ import annotations

import base64
import hashlib
import json
import re
import urllib.parse
from pathlib import Path

from matching import Torrent, is_padding

_HEX40 = re.compile(r"[0-9a-f]{40}")


class BencodeError(ValueError):
    pass


def bencode(obj) -> bytes:
    if isinstance(obj, bool):
        obj = int(obj)
    if isinstance(obj, int):
        return b"i%de" % obj
    if isinstance(obj, bytes):
        return b"%d:%s" % (len(obj), obj)
    if isinstance(obj, str):
        return bencode(obj.encode("utf-8"))
    if isinstance(obj, (list, tuple)):
        return b"l" + b"".join(bencode(x) for x in obj) + b"e"
    if isinstance(obj, dict):
        items = sorted((k if isinstance(k, bytes) else str(k).encode("utf-8"), v) for k, v in obj.items())
        return b"d" + b"".join(bencode(k) + bencode(v) for k, v in items) + b"e"
    raise BencodeError(f"cannot bencode {type(obj).__name__}")


def bdecode_prefix(data: bytes, start: int = 0) -> tuple[object, int, dict[bytes, tuple[int, int]]]:
    """Decodes one value starting at `start`. Returns (value, end, spans): end is
    the index after the value (trailing bytes are left alone), spans maps each
    top-level dict key to the byte span of its value, so an info dict can be
    hashed exactly as it was sent."""
    spans: dict[bytes, tuple[int, int]] = {}

    def parse(i: int, depth: int):
        c = data[i:i + 1]
        if c == b"i":
            j = data.index(b"e", i)
            return int(data[i + 1:j]), j + 1
        if c == b"l":
            i += 1
            out = []
            while data[i:i + 1] != b"e":
                if i >= len(data):
                    raise BencodeError("list runs past the end")
                v, i = parse(i, depth + 1)
                out.append(v)
            return out, i + 1
        if c == b"d":
            i += 1
            out = {}
            while data[i:i + 1] != b"e":
                if i >= len(data):
                    raise BencodeError("dict runs past the end")
                k, i = parse(i, depth + 1)
                s = i
                v, i = parse(i, depth + 1)
                out[k] = v
                if depth == 0:
                    spans[k] = (s, i)
            return out, i + 1
        if c.isdigit():
            j = data.index(b":", i)
            n = int(data[i:j])
            if j + 1 + n > len(data):
                raise BencodeError("string runs past the end")
            return data[j + 1:j + 1 + n], j + 1 + n
        raise BencodeError(f"bad bencode at byte {i}")

    try:
        value, end = parse(start, 0)
    except (ValueError, IndexError) as e:
        raise BencodeError(str(e)) from None
    return value, end, spans


def bdecode(data: bytes) -> tuple[object, dict[bytes, tuple[int, int]]]:
    value, _, spans = bdecode_prefix(data)
    return value, spans


def _bytes_to_str(b) -> str:
    if isinstance(b, bytes):
        return b.decode("utf-8", "replace")
    return str(b)


def files_from_info(info: dict) -> tuple[str, list[tuple[str, int]]]:
    """(name, [(path, size)]) from a decoded info dict; padding files get the
    .pad/ prefix so is_padding() sees them."""
    if not isinstance(info, dict):
        raise BencodeError("info is not a dict")
    name = _bytes_to_str(info.get(b"name.utf-8") or info.get(b"name") or b"")
    files: list[tuple[str, int]] = []
    if b"files" in info:
        if not isinstance(info[b"files"], list):
            raise BencodeError("files is not a list")
        for f in info[b"files"]:
            if not isinstance(f, dict):
                raise BencodeError("file entry is not a dict")
            comps = f.get(b"path.utf-8") or f.get(b"path") or []
            p = "/".join(_bytes_to_str(c) for c in comps)
            attr = f.get(b"attr", b"")
            if isinstance(attr, bytes) and b"p" in attr and not is_padding(p):
                p = ".pad/" + p
            files.append((p, int(f.get(b"length", 0))))
    else:
        files.append((name, int(info.get(b"length", 0))))
    return name, files


def torrent_from_bytes(raw: bytes) -> Torrent:
    """From a whole .torrent file (metainfo)."""
    top, spans = bdecode(raw)
    if not isinstance(top, dict) or b"info" not in top:
        raise BencodeError("no info dict")
    s, e = spans[b"info"]
    name, files = files_from_info(top[b"info"])
    return Torrent(hashlib.sha1(raw[s:e]).hexdigest(), name, files)


def info_from_metainfo(raw: bytes) -> bytes:
    """The exact bytes of the info dict inside a .torrent file."""
    top, spans = bdecode(raw)
    if not isinstance(top, dict) or b"info" not in top:
        raise BencodeError("no info dict")
    s, e = spans[b"info"]
    return raw[s:e]


def torrent_from_info(info_raw: bytes) -> Torrent:
    """From a bare info dict as fetched over the wire (BEP 9)."""
    info, _, _ = bdecode_prefix(info_raw)
    name, files = files_from_info(info)
    return Torrent(hashlib.sha1(info_raw).hexdigest(), name, files)


def metainfo_from_info(info_raw: bytes) -> bytes:
    """A minimal .torrent around a raw info dict; the infohash is unchanged."""
    return b"d4:info" + info_raw + b"e"


def torrent_from_file(path: str) -> tuple[Torrent, bytes]:
    raw = Path(path).read_bytes()
    return torrent_from_bytes(raw), raw


def torrent_from_magnet(uri: str) -> Torrent:
    q = urllib.parse.parse_qs(urllib.parse.urlsplit(uri).query)
    xt = next((x for x in q.get("xt", []) if x.lower().startswith("urn:btih:")), None)
    if not xt:
        raise ValueError("magnet has no urn:btih")
    h = xt[len("urn:btih:"):]
    if len(h) == 32:
        try:
            h = base64.b32decode(h.upper()).hex()
        except ValueError:
            raise ValueError("bad infohash in magnet") from None
    h = h.lower()
    if not _HEX40.fullmatch(h):
        raise ValueError("bad infohash in magnet")
    return Torrent(h, q.get("dn", [""])[0], [])


def make_magnet(infohash: str, name: str = "") -> str:
    m = f"magnet:?xt=urn:btih:{infohash}"
    if name:
        m += "&dn=" + urllib.parse.quote(name)
    return m


def summary_to_torrent(d: dict) -> Torrent:
    """magnetico's SimpleTorrentSummary: {"infoHash": hex, "name": str, "files": [{"size", "path"}]}."""
    h = str(d.get("infoHash") or d.get("infohash") or d.get("hash") or "").lower()
    if not _HEX40.fullmatch(h):
        raise ValueError("bad infoHash")
    files = []
    for f in d.get("files") or []:
        files.append((str(f.get("path", "")), int(f.get("size") or f.get("length") or 0)))
    return Torrent(h, str(d.get("name") or ""), files)


def torrent_from_any(spec: str) -> tuple[Torrent, bytes | None]:
    """A magnet link, a bare infohash, a .torrent file path or a JSON line.
    Returns (torrent, metainfo bytes or None)."""
    s = spec.strip()
    if s.lower().startswith("magnet:"):
        return torrent_from_magnet(s), None
    if _HEX40.fullmatch(s.lower()):
        return Torrent(s.lower(), "", []), None
    if s.startswith("{"):
        return summary_to_torrent(json.loads(s)), None
    if Path(s).is_file():
        return torrent_from_file(s)
    raise ValueError("give a magnet link, an infohash, a .torrent file or a JSON line")
