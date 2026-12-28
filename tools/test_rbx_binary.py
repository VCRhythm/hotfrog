"""Offline tests for rbx_binary.py: python -m unittest discover -s tools -p "test_*.py" """

from __future__ import annotations

import struct
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import rbx_binary as rb  # noqa: E402


def text(value: bytes) -> bytes:
    return struct.pack("<I", len(value)) + value


def refs(values: list[int]) -> bytes:
    deltas = [b - a for a, b in zip([0, *values], values)]
    words = [(((d << 1) ^ (d >> 31)) & 0xFFFFFFFF).to_bytes(4, "big") for d in deltas]
    return bytes(word[i] for i in range(4) for word in words)


def chunk(name: bytes, payload: bytes, pack: str) -> bytes:
    data = {"raw": lambda: payload, "zstd": lambda: rb._codec("zstd").ZstdCompressor().compress(payload),
            "lz4": lambda: rb._codec("lz4").compress(payload, store_size=False)}[pack]()
    return rb.CHUNK.pack(name, 0 if pack == "raw" else len(data), len(payload), 0) + data


def place(second: bytes = b"B", pack: str = "zstd", extra: bytes = b"") -> bytes:
    """RS (a service) > Shared > modules A and SECOND; Shared > Script Main; an opaque property on the modules."""
    classes = [(b"RS", [7]), (b"Folder", [2]), (b"ModuleScript", [5, 3]), (b"Script", [4])]
    names = [[b"Replicated Storage"], [b"Shared"], [b"A", second], [b"Main"]]
    out = b"<roblox!" + bytes(24)
    for i, (cls, ids) in enumerate(classes):
        out += chunk(b"INST", struct.pack("<I", i) + text(cls) + b"\0" + struct.pack("<I", len(ids)) + refs(ids), pack)
    for i, values in enumerate(names):
        out += chunk(b"PROP", struct.pack("<I", i) + text(b"Name") + b"\1" + b"".join(map(text, values)), pack)
    out += chunk(b"PROP", struct.pack("<I", 2) + text(b"Source") + b"\1" + text(b"return 1") + text(b"return 2"), pack)
    out += chunk(b"PROP", struct.pack("<I", 2) + text(b"Unknown") + b"\x63\xff\x00\xfe", pack)
    out += chunk(b"PROP", struct.pack("<I", 3) + text(b"Source") + b"\1" + text(b"print('other')"), pack)
    out += extra
    out += chunk(b"PRNT", b"\0" + struct.pack("<I", 5) + refs([2, 5, 3, 4, 7]) + refs([7, 2, 2, 2, -1]), pack)
    return out + chunk(b"END", b"</roblox>", "raw")


PLACE_FILE = place()
A, B, MAIN = ((b"RS", b"Shared", name) for name in (b"A", b"B", b"Main"))


class Patch(unittest.TestCase):
    def test_reads_paths_classes_and_sources(self):
        self.assertEqual([(s.path, s.cls, s.source) for s in rb.scripts(PLACE_FILE)], [
            (A, "ModuleScript", b"return 1"), (B, "ModuleScript", b"return 2"), (MAIN, "Script", b"print('other')")])

    def test_only_the_wanted_source_chunk_changes(self):
        for pack in ("raw", "zstd", "lz4"):
            old = place(pack=pack)
            new = rb.replace_sources(old, {B: b"return 'longer \xc3\xa9'\n" * 50})
            (head, before), (new_head, after) = rb.split(old), rb.split(new)
            self.assertEqual((new_head, len(after)), (head, len(before)))
            self.assertEqual([i for i, (x, y) in enumerate(zip(before, after)) if x.raw != y.raw], [8])
            self.assertEqual([s.source for s in rb.scripts(new)],
                             [b"return 1", b"return 'longer \xc3\xa9'\n" * 50, b"print('other')"])
        self.assertEqual(rb.replace_sources(PLACE_FILE, {}), PLACE_FILE)

    def test_missing_and_duplicate_paths_refuse(self):
        with self.assertRaisesRegex(rb.RbxError, "0 scripts"):
            rb.replace_sources(PLACE_FILE, {(b"RS", b"Shared", b"C"): b""})
        with self.assertRaisesRegex(rb.RbxError, "2 scripts"):
            rb.replace_sources(place(second=b"A"), {A: b""})

    def test_unexpected_files_refuse(self):
        for blob in (b"<roblox xml", PLACE_FILE[:-5], PLACE_FILE + b"x" * 20, PLACE_FILE[:-25],
                     place(extra=chunk(b"SIGN", b"abc", "raw")),
                     place(extra=chunk(b"PROP", struct.pack("<I", 3) + text(b"Source") + b"\1" + text(b""), "raw"))):
            with self.assertRaises(rb.RbxError):
                rb.replace_sources(blob, {A: b"x"})

    def test_the_check_catches_any_other_change(self):
        new = rb.replace_sources(PLACE_FILE, {A: b"x"})
        rb.check_patch(PLACE_FILE, new, {A: b"x"})
        header, chunks = rb.split(new)
        opaque = chunks[9].with_payload(chunks[9].payload() + b"!")
        for bad, wanted in ((new, {A: b"y"}), (new, {B: b"x"}), (b"<roblox!" + b"\1" * 24 + new[32:], {A: b"x"}),
                            (header + b"".join(c.raw for c in [*chunks[:9], opaque, *chunks[10:]]), {A: b"x"}),
                            (header + b"".join(c.raw for c in [*chunks[:9], *chunks[10:]]), {A: b"x"})):
            with self.assertRaises(rb.RbxError):
                rb.check_patch(PLACE_FILE, bad, wanted)


if __name__ == "__main__":
    unittest.main()
