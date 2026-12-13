"""make_icons.py: magnetifier's icons, drawn by code, so the repository holds no
images. A horseshoe magnet: red while magnetifier runs, grey when it is
stopped, grey with a red badge after an error.

    python windows/make_icons.py [FOLDER]          (default: windows/icons)

writes running.ico, stopped.ico and error.ico. The tray writes them itself
when they are missing; the setup build ships them (and the launcher carries
running.ico).
"""
from __future__ import annotations

import struct
import sys
import zlib
from pathlib import Path

HERE = Path(__file__).resolve().parent
SMALL = (16, 20, 24, 32, 40, 48)          # what the tray and Explorer ask for
ALL = SMALL + (64, 256)
STATES = ("running", "stopped", "error")

COLORS = {
    "running": {"body": (204, 38, 52), "edge": (120, 16, 26), "tip": (226, 230, 236), "tip_edge": (120, 126, 136)},
    "stopped": {"body": (138, 143, 152), "edge": (78, 82, 90), "tip": (214, 218, 224), "tip_edge": (110, 114, 122)},
}
COLORS["error"] = COLORS["stopped"]
BADGE, BADGE_EDGE, WHITE = (214, 40, 40), (110, 10, 10), (255, 255, 255)

# The magnet in a unit square (y grows downwards): a U whose legs point up.
CX, CY, R_OUT, R_IN, TOP, TIP = 0.5, 0.50, 0.42, 0.17, 0.06, 0.27


def _in_magnet(x: float, y: float, shrink: float = 0.0) -> str | None:
    """'tip', 'body' or None for a point; shrink pulls the outline in (for the edge)."""
    ro, ri = R_OUT - shrink, R_IN + shrink
    if y >= CY:
        d = ((x - CX) ** 2 + (y - CY) ** 2) ** 0.5
        return "body" if ri <= d <= ro else None
    if y < TOP + shrink:
        return None
    if CX - ro <= x <= CX - ri or CX + ri <= x <= CX + ro:
        return "tip" if y < TIP else "body"
    return None


def _in_badge(x: float, y: float, shrink: float = 0.0) -> bool:
    return ((x - 0.76) ** 2 + (y - 0.76) ** 2) ** 0.5 <= 0.24 - shrink


def _in_mark(x: float, y: float) -> bool:
    """The "!" on the badge."""
    if abs(x - 0.76) > 0.035:
        return False
    return 0.60 <= y <= 0.80 or 0.86 <= y <= 0.92


def _sample(state: str, x: float, y: float, edge: float) -> tuple[int, int, int, int]:
    c = COLORS[state]
    if state == "error" and _in_badge(x, y):
        if _in_mark(x, y):
            return (*WHITE, 255)
        return (*(BADGE if _in_badge(x, y, edge) else BADGE_EDGE), 255)
    part = _in_magnet(x, y)
    if part is None:
        return (0, 0, 0, 0)
    inner = _in_magnet(x, y, edge)
    if part == "tip":
        return (*(c["tip"] if inner else c["tip_edge"]), 255)
    return (*(c["body"] if inner else c["edge"]), 255)


def render(state: str, size: int) -> list[tuple[int, int, int, int]]:
    """RGBA pixels, rows from the top, 4x4 samples a pixel."""
    n = 4
    edge = max(1.0 / size, 0.035)
    out = []
    for py in range(size):
        for px in range(size):
            acc = [0, 0, 0, 0]
            for sy in range(n):
                for sx in range(n):
                    r, g, b, a = _sample(state, (px + (sx + 0.5) / n) / size, (py + (sy + 0.5) / n) / size, edge)
                    acc[0] += r * a
                    acc[1] += g * a
                    acc[2] += b * a
                    acc[3] += a
            a = acc[3]
            if a == 0:
                out.append((0, 0, 0, 0))
            else:
                out.append((acc[0] // a, acc[1] // a, acc[2] // a, a // (n * n)))
    return out


def _png(size: int, px: list[tuple[int, int, int, int]]) -> bytes:
    def chunk(kind: bytes, data: bytes) -> bytes:
        return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data) & 0xFFFFFFFF)
    raw = b"".join(b"\0" + bytes(v for p in px[y * size:(y + 1) * size] for v in p) for y in range(size))
    return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", size, size, 8, 6, 0, 0, 0))
            + chunk(b"IDAT", zlib.compress(raw, 9)) + chunk(b"IEND", b""))


def _dib(size: int, px: list[tuple[int, int, int, int]]) -> bytes:
    """A 32-bit BMP icon image: BGRA rows from the bottom, then the 1-bit AND mask."""
    header = struct.pack("<IiiHHIIiiII", 40, size, size * 2, 1, 32, 0, 0, 0, 0, 0, 0)
    rows = b"".join(bytes(v for (r, g, b, a) in px[y * size:(y + 1) * size] for v in (b, g, r, a))
                    for y in reversed(range(size)))
    stride = ((size + 31) // 32) * 4
    mask = b""
    for y in reversed(range(size)):
        bits = bytearray(stride)
        for x in range(size):
            if px[y * size + x][3] == 0:
                bits[x // 8] |= 0x80 >> (x % 8)
        mask += bytes(bits)
    return header + rows + mask


def ico_bytes(state: str, sizes: tuple[int, ...] = ALL) -> bytes:
    images = []
    for s in sizes:
        px = render(state, s)
        images.append((s, _png(s, px) if s >= 256 else _dib(s, px)))
    head = struct.pack("<HHH", 0, 1, len(images))
    offset = 6 + 16 * len(images)
    entries, data = b"", b""
    for s, img in images:
        entries += struct.pack("<BBBBHHII", s % 256, s % 256, 0, 0, 1, 32, len(img), offset + len(data))
        data += img
    return head + entries + data


def write_icons(folder: Path, sizes: tuple[int, ...] = ALL) -> list[Path]:
    folder = Path(folder)
    folder.mkdir(parents=True, exist_ok=True)
    out = []
    for state in STATES:
        p = folder / f"{state}.ico"
        tmp = p.with_name(p.name + ".tmp")
        tmp.write_bytes(ico_bytes(state, sizes))
        tmp.replace(p)
        out.append(p)
    return out


if __name__ == "__main__":
    for p in write_icons(Path(sys.argv[1]) if len(sys.argv) > 1 else HERE / "icons"):
        print(p)
