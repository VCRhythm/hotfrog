"""rbx_binary.py: replace script sources inside a binary Roblox place (.rbxl) and touch nothing else.

`replace_sources` rewrites only the "Source" property chunks that hold a wanted script; the header, the
chunk order and every other chunk stay byte-identical, so data this file does not understand survives.
It re-reads its own output and refuses (RbxError) on anything unexpected. Used by publish_place.py.

Format: a 32 byte header, then chunks of name[4], compressed length, length, reserved, data. INST lists a
class's instances, PROP one property of one class for all its instances, PRNT the parents.
"""

from __future__ import annotations

import struct
from dataclasses import dataclass
from typing import Mapping

HEADER = 32
CHUNK = struct.Struct("<4sIII")
ZSTD_MAGIC = b"\x28\xb5\x2f\xfd"
STRING = 1  # property type id
SCRIPT_CLASSES = (b"Script", b"LocalScript", b"ModuleScript")
KNOWN = (b"META", b"SSTR", b"INST", b"PROP", b"PRNT", b"END")

Path = tuple[bytes, ...]  # names from the service down; a service goes by its class name


class RbxError(Exception):
    pass


def _codec(name: str):
    try:
        if name == "zstd":
            import zstandard

            return zstandard
        import lz4.block

        return lz4.block
    except ImportError as exc:
        raise RbxError(f"this place uses {name}: pip install -r tools/requirements.txt") from exc


@dataclass(frozen=True)
class Chunk:
    name: bytes
    raw: bytes  # header and data as found in the file

    def payload(self) -> bytes:
        _, packed, size, _ = CHUNK.unpack_from(self.raw)
        data = self.raw[CHUNK.size:]
        if packed and data.startswith(ZSTD_MAGIC):
            data = _codec("zstd").ZstdDecompressor().decompress(data, max_output_size=size)
        elif packed:
            data = _codec("lz4").decompress(data, uncompressed_size=size)
        if len(data) != size:
            raise RbxError(f"{self.name.decode()} chunk unpacks to {len(data)} bytes, not {size}")
        return data

    def with_payload(self, payload: bytes) -> Chunk:
        """The same chunk with other content, packed the way this one is."""
        name, packed, _, reserved = CHUNK.unpack_from(self.raw)
        data = payload
        if packed and self.raw.startswith(ZSTD_MAGIC, CHUNK.size):
            data = _codec("zstd").ZstdCompressor().compress(payload)
        elif packed:
            data = _codec("lz4").compress(payload, store_size=False)
        return Chunk(self.name, CHUNK.pack(name, len(data) if packed else 0, len(payload), reserved) + data)


@dataclass(frozen=True)
class Script:
    path: Path
    cls: str
    source: bytes
    chunk: int  # index of its Source chunk
    slot: int  # position among that chunk's values


class _Reader:
    def __init__(self, data: bytes) -> None:
        self.data, self.pos = data, 0

    def take(self, n: int) -> bytes:
        if self.pos + n > len(self.data):
            raise RbxError("a chunk ends too early")
        self.pos += n
        return self.data[self.pos - n:self.pos]

    def u32(self) -> int:
        return struct.unpack("<I", self.take(4))[0]

    def string(self) -> bytes:
        return self.take(self.u32())

    def referents(self, count: int) -> list[int]:
        """Interleaved big-endian zigzag deltas."""
        raw, out, total = self.take(4 * count), [], 0
        for i in range(count):
            n = int.from_bytes(raw[i::count], "big")
            total += (n >> 1) ^ -(n & 1)
            out.append(total)
        return out


def split(blob: bytes) -> tuple[bytes, list[Chunk]]:
    if not blob.startswith(b"<roblox!") or len(blob) < HEADER:
        raise RbxError("not a binary Roblox file")
    chunks, pos = [], HEADER
    while pos < len(blob):
        if pos + CHUNK.size > len(blob):
            raise RbxError("truncated chunk header")
        name, packed, size, _ = CHUNK.unpack_from(blob, pos)
        name, end = name.rstrip(b"\0"), pos + CHUNK.size + (packed or size)
        if name not in KNOWN:
            raise RbxError(f"unknown chunk {name!r} (a signature would no longer match)")
        if end > len(blob):
            raise RbxError(f"truncated {name.decode()} chunk")
        chunks.append(Chunk(name, blob[pos:end]))
        pos = end
    if not chunks or [i for i, c in enumerate(chunks) if c.name == b"END"] != [len(chunks) - 1]:
        raise RbxError("the END chunk is missing or not last")
    return blob[:HEADER], chunks


def _strings(chunk: Chunk, refs: list[int], what: str) -> list[bytes]:
    r = _Reader(chunk.payload())
    r.u32(), r.string()
    if (kind := r.take(1)[0]) != STRING:
        raise RbxError(f"{what} has property type {kind}, not string")
    values = [r.string() for _ in refs]
    if r.pos != len(r.data):
        raise RbxError(f"{what} has unread data after its values")
    return values


def _scripts(chunks: list[Chunk]) -> list[Script]:
    classes: dict[int, tuple[bytes, list[int]]] = {}
    names: dict[int, bytes] = {}
    parents: dict[int, int] = {}
    sources: dict[int, tuple[int, list[bytes]]] = {}
    for chunk in chunks:
        if chunk.name == b"INST":
            r = _Reader(chunk.payload())
            class_id, cls = r.u32(), r.string()
            r.take(1)  # service flag
            classes[class_id] = cls, r.referents(r.u32())
    for index, chunk in enumerate(chunks):
        if chunk.name == b"PRNT":
            r = _Reader(chunk.payload())
            r.take(1)  # version
            count = r.u32()
            parents.update(zip(r.referents(count), r.referents(count)))
        elif chunk.name == b"PROP":
            r = _Reader(chunk.payload())
            class_id, prop = r.u32(), r.string()
            if class_id not in classes:
                raise RbxError(f"property {prop!r} of an unlisted class")
            cls, refs = classes[class_id]
            if prop == b"Name":
                names.update(zip(refs, _strings(chunk, refs, f"{cls.decode()}.Name")))
            elif prop == b"Source" and cls in SCRIPT_CLASSES:
                if class_id in sources:
                    raise RbxError(f"two Source chunks for {cls.decode()}")
                sources[class_id] = index, _strings(chunk, refs, f"{cls.decode()}.Source")
    class_of = {ref: cls for cls, refs in classes.values() for ref in refs}

    def path(ref: int) -> Path:
        out: list[bytes] = []
        while ref != -1:
            if ref not in class_of or ref not in parents or len(out) > 1000:
                raise RbxError("broken parent links")
            out.append(class_of[ref] if parents[ref] == -1 else names.get(ref, class_of[ref]))
            ref = parents[ref]
        return tuple(reversed(out))

    return [Script(path(ref), classes[class_id][0].decode(), source, index, slot)
            for class_id, (index, values) in sources.items()
            for slot, (ref, source) in enumerate(zip(classes[class_id][1], values))]


def scripts(blob: bytes) -> list[Script]:
    return _scripts(split(blob)[1])


def replace_sources(blob: bytes, wanted: Mapping[Path, bytes]) -> bytes:
    """BLOB with the Source of each script in WANTED replaced. Every path must name exactly one script."""
    header, chunks = split(blob)
    old = _scripts(chunks)
    for path in wanted:
        if (hits := sum(s.path == path for s in old)) != 1:
            raise RbxError(f"{b'/'.join(path).decode(errors='replace')}: {hits} scripts have this path, need one")
    touched = {s.chunk for s in old if s.path in wanted}
    out = list(chunks)
    for index in touched:
        values = [wanted.get(s.path, s.source) for s in old if s.chunk == index]  # in slot order
        r = _Reader(chunks[index].payload())
        r.u32(), r.string(), r.take(1)
        out[index] = chunks[index].with_payload(
            r.data[:r.pos] + b"".join(struct.pack("<I", len(v)) + v for v in values))
    result = header + b"".join(c.raw for c in out)
    check_patch(blob, result, wanted)
    return result


def check_patch(old: bytes, new: bytes, wanted: Mapping[Path, bytes]) -> None:
    """Raise unless NEW is OLD with exactly the WANTED sources changed, read back from the bytes."""
    (old_header, old_chunks), (new_header, new_chunks) = split(old), split(new)
    before, after = _scripts(old_chunks), _scripts(new_chunks)
    if old_header != new_header or [c.name for c in old_chunks] != [c.name for c in new_chunks]:
        raise RbxError("patch check: the header or the chunk list changed")
    allowed = {s.chunk for s in before if s.path in wanted}
    if any(a.raw != b.raw for i, (a, b) in enumerate(zip(old_chunks, new_chunks)) if i not in allowed):
        raise RbxError("patch check: a chunk without a wanted script changed")
    if after != [Script(s.path, s.cls, wanted.get(s.path, s.source), s.chunk, s.slot) for s in before]:
        raise RbxError("patch check: the scripts are not the old ones with the wanted sources")
