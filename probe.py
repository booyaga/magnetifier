"""What a probe costs: fetching only the small files of a torrent first.

BitTorrent moves whole pieces, so a file costs every piece it touches: from
floor(offset / P) to floor((offset + size - 1) / P), where P is the piece
length and offset counts every file before it, padding files included. A
small file that shares a piece with a big neighbour pulls part of that
neighbour along (Transmission keeps it in a .part file). Torrents with BEP 47
padding files start their files on piece boundaries, so there a small file
costs only its own pieces.

plan_probe takes the probe files (at most max_file_size, optionally only
some types, never padding), counts the distinct pieces they need and what
that downloads; with a budget it keeps the cheapest files until the budget
is spent. It reads the info dict only; nothing is fetched. The probe-first
download (PLAN.md section 4) is to choose its files with it.
"""
from __future__ import annotations

from typing import Callable, Iterable

from bencode import BencodeError, bdecode, files_from_info
from matching import extension, is_padding


def info_dict(raw: bytes) -> dict:
    """The decoded info dict of a .torrent file, or of a bare info dict."""
    top, _ = bdecode(raw)
    if isinstance(top, dict) and isinstance(top.get(b"info"), dict):
        top = top[b"info"]
    if not isinstance(top, dict):
        raise BencodeError("not a torrent")
    return top


def layout(info: dict) -> tuple[int, int, list[dict]]:
    """(piece length, total bytes, the files with their offset and first and
    last piece). An empty file touches no piece (last < first)."""
    plen = info.get(b"piece length")
    if not isinstance(plen, int) or plen <= 0:
        raise BencodeError("no piece length")
    if b"files" not in info and b"length" not in info:
        raise BencodeError("a v2-only torrent (file tree): not supported yet")
    _, files = files_from_info(info)
    out, offset = [], 0
    for i, (path, size) in enumerate(files):
        first = offset // plen
        last = (offset + size - 1) // plen if size > 0 else first - 1
        out.append({"index": i, "path": path, "size": size, "offset": offset, "first": first, "last": last})
        offset += size
    return plen, offset, out


def plan_probe(info: dict, max_file_size: int, types: Iterable[str] = (), budget: int | None = None,
               skip: Callable[[str], bool] | None = None) -> dict:
    """The probe for one torrent. Per file: its pieces, what they download, and
    how much of that is other files' data ("along"). In all: the distinct
    pieces, the download, and its share of the whole torrent."""
    plen, total, files = layout(info)

    def piece_bytes(k: int) -> int:
        return min((k + 1) * plen, total) - k * plen

    pad_in: dict[int, int] = {}          # padding bytes per piece: known zeros, not another file's data
    for f in files:
        if is_padding(f["path"]):
            for k in range(f["first"], f["last"] + 1):
                end = min(f["offset"] + f["size"], (k + 1) * plen)
                pad_in[k] = pad_in.get(k, 0) + end - max(f["offset"], k * plen)

    want = {t.lower().lstrip(".") for t in types if t}
    cands = []
    for f in files:
        if is_padding(f["path"]) or not 0 < f["size"] <= max_file_size:
            continue
        if want and extension(f["path"]) not in want:
            continue
        if skip is not None and skip(f["path"]):
            continue
        own = range(f["first"], f["last"] + 1)
        dl = sum(piece_bytes(k) for k in own)
        cands.append({**f, "pieces": len(own), "download": dl,
                      "along": dl - f["size"] - sum(pad_in.get(k, 0) for k in own)})

    # With a budget the cheapest files go first; a file whose pieces are
    # already in costs only the pieces it adds.
    order = sorted(cands, key=lambda c: (c["download"], c["index"])) if budget is not None else cands
    chosen, over, have, spent = [], [], set(), 0
    for c in order:
        new = [k for k in range(c["first"], c["last"] + 1) if k not in have]
        cost = sum(piece_bytes(k) for k in new)
        if budget is not None and spent + cost > budget:
            over.append(c)
            continue
        have.update(new)
        spent += cost
        chosen.append(c)
    chosen.sort(key=lambda c: c["index"])
    over.sort(key=lambda c: c["index"])

    real = sum(f["size"] for f in files if not is_padding(f["path"]))
    wanted = sum(c["size"] for c in chosen)
    return {
        "piece_length": plen,
        "pieces": -(-total // plen),
        "size": real,
        "padded": any(is_padding(f["path"]) for f in files),
        "max_file_size": max_file_size,
        "types": sorted(want),
        "budget": budget,
        "probe": {"files": len(chosen), "bytes": wanted, "pieces": len(have), "download": spent,
                  "along": spent - wanted - sum(pad_in.get(k, 0) for k in have),
                  "share": round(spent / real, 4) if real else 0.0},
        "files": [{k: c[k] for k in ("index", "path", "size", "pieces", "download", "along")} for c in chosen],
        "over_budget": [{k: c[k] for k in ("index", "path", "size", "download")} for c in over],
    }
