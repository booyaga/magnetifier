import hashlib
import json
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from bencode import (BencodeError, bdecode, bdecode_prefix, bencode, info_from_metainfo, make_magnet,  # noqa: E402
                     metainfo_from_info, summary_to_torrent, torrent_from_any, torrent_from_bytes, torrent_from_info,
                     torrent_from_magnet)
from fakes import make_metainfo  # noqa: E402


class BencodeTests(unittest.TestCase):
    def test_roundtrip(self):
        obj = {b"a": [1, b"x", {b"b": 1}], b"z": b"", b"n": -5}
        raw = bencode(obj)
        self.assertEqual(raw, b"d1:ali1e1:xd1:bi1eee1:ni-5e1:z0:e")
        value, spans = bdecode(raw)
        self.assertEqual(value, obj)
        self.assertEqual(set(spans), {b"a", b"z", b"n"})
        self.assertEqual(raw[spans[b"a"][0]:spans[b"a"][1]], b"li1e1:xd1:bi1eee")

    def test_strings_bools_and_errors(self):
        self.assertEqual(bencode({"k": "v", "t": True}), b"d1:k1:v1:ti1ee")
        with self.assertRaises(BencodeError):
            bencode(1.5)
        with self.assertRaises(BencodeError):
            bdecode(b"d3:abc")
        with self.assertRaises(BencodeError):
            bdecode(b"x")
        with self.assertRaises(BencodeError):
            bdecode(b"5:ab")

    def test_prefix_leaves_trailing_bytes(self):
        value, end, _ = bdecode_prefix(b"i5etrailing")
        self.assertEqual((value, end), (5, 3))
        value, end, _ = bdecode_prefix(b"xxd1:ai1eeyy", 2)
        self.assertEqual((value, end), ({b"a": 1}, 10))


class TorrentTests(unittest.TestCase):
    def test_metainfo_hash_name_and_files(self):
        t, raw = make_metainfo("Pack", [("a/01.jpg", 5), ("readme.txt", 2), (".pad/7", 7)])
        info_raw = info_from_metainfo(raw)
        self.assertEqual(t.infohash, hashlib.sha1(info_raw).hexdigest())
        self.assertEqual(t.name, "Pack")
        self.assertEqual(t.files, [("a/01.jpg", 5), ("readme.txt", 2), (".pad/7", 7)])
        self.assertEqual(t.real_files(), [("a/01.jpg", 5), ("readme.txt", 2)])

    def test_single_file(self):
        t, raw = make_metainfo("disc.iso", [("disc.iso", 100)])
        self.assertEqual(t.files, [("disc.iso", 100)])
        self.assertEqual(torrent_from_bytes(raw).total_size(), 100)

    def test_padding_attribute_is_marked(self):
        info = {b"name": b"P", b"piece length": 16384, b"pieces": b"",
                b"files": [{b"length": 1, b"path": [b"a.jpg"]}, {b"length": 9, b"path": [b"x", b"pad"], b"attr": b"p"}]}
        t = torrent_from_info(bencode(info))
        self.assertEqual(t.files, [("a.jpg", 1), (".pad/x/pad", 9)])
        self.assertEqual(t.total_size(), 1)

    def test_wire_info_to_metainfo(self):
        _, raw = make_metainfo("Pack", [("a.jpg", 5), ("b.jpg", 6)])
        info_raw = info_from_metainfo(raw)
        t = torrent_from_info(info_raw)
        again = metainfo_from_info(info_raw)
        self.assertEqual(torrent_from_bytes(again).infohash, t.infohash)
        top, _ = bdecode(again)
        self.assertEqual(list(top), [b"info"])

    def test_bad_metainfo(self):
        with self.assertRaises(BencodeError):
            torrent_from_bytes(bencode({b"announce": b"x"}))
        with self.assertRaises(BencodeError):
            torrent_from_info(bencode([1, 2]))


class MagnetTests(unittest.TestCase):
    def test_hex_and_base32(self):
        h = "0123456789abcdef0123456789abcdef01234567"
        t = torrent_from_magnet(f"magnet:?xt=urn:btih:{h.upper()}&dn=Some%20Name&tr=udp://x")
        self.assertEqual((t.infohash, t.name, t.files), (h, "Some Name", []))
        import base64
        b32 = base64.b32encode(bytes.fromhex(h)).decode()
        self.assertEqual(torrent_from_magnet(f"magnet:?xt=urn:btih:{b32}").infohash, h)
        with self.assertRaises(ValueError):
            torrent_from_magnet("magnet:?dn=no-hash")
        with self.assertRaises(ValueError):
            torrent_from_magnet("magnet:?xt=urn:btih:zz")

    def test_make_magnet(self):
        self.assertEqual(make_magnet("a" * 40, "A B/C"), "magnet:?xt=urn:btih:" + "a" * 40 + "&dn=A%20B/C")
        self.assertEqual(make_magnet("a" * 40), "magnet:?xt=urn:btih:" + "a" * 40)

    def test_summary(self):
        t = summary_to_torrent({"infoHash": "B" * 40, "name": "n", "files": [{"path": "a", "size": 1}, {"path": "b", "length": 2}]})
        self.assertEqual((t.infohash, t.files), ("b" * 40, [("a", 1), ("b", 2)]))
        with self.assertRaises(ValueError):
            summary_to_torrent({"infoHash": "short"})

    def test_from_any(self):
        t, meta = torrent_from_any("  " + "C" * 40 + " ")
        self.assertEqual((t.infohash, t.name, meta), ("c" * 40, "", None))
        t, meta = torrent_from_any(json.dumps({"infoHash": "d" * 40, "name": "j", "files": []}))
        self.assertEqual((t.name, meta), ("j", None))
        t, meta = torrent_from_any("magnet:?xt=urn:btih:" + "e" * 40 + "&dn=m")
        self.assertEqual((t.name, meta), ("m", None))
        with tempfile.TemporaryDirectory() as d:
            made, raw = make_metainfo("f.iso", [("f.iso", 3)])
            p = Path(d) / "f.torrent"
            p.write_bytes(raw)
            t, meta = torrent_from_any(str(p))
            self.assertEqual((t.infohash, meta), (made.infohash, raw))
        with self.assertRaises(ValueError):
            torrent_from_any("not a thing")


if __name__ == "__main__":
    unittest.main()
