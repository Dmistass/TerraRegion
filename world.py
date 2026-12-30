"""Read-only Java Anvil access. Coordinates always use floor division."""

import io
import os
import re
import zlib
from pathlib import Path

import lz4.block
import nbtlib
import numpy as np

MCA = re.compile(r"r\.(-?\d+)\.(-?\d+)\.mca$")
LIMIT = 32 << 20


def discover(path):
    path = Path(path)
    root = next((p for p in (path, *path.parents) if (p / "level.dat").is_file()), path)
    version = "?"
    if (root / "level.dat").is_file():
        data = nbtlib.load(root / "level.dat")["Data"]
        version = str(data.get("Version", {}).get("Name", data.get("DataVersion", "?")))
    if path.is_file():
        if not MCA.fullmatch(path.name):
            raise ValueError(path.name)
        return version, {path.name: path}
    folders = {}
    for d in [path, path / "DIM-1", path / "DIM1"]:
        if (d / "region").is_dir():
            folders[
                "minecraft:overworld"
                if d == path
                else "minecraft:the_nether"
                if d.name == "DIM-1"
                else "minecraft:the_end"
            ] = d / "region"
    for d in sorted((path / "dimensions").glob("**/region")):
        if d.is_dir() and ".terra-history" not in d.parts:
            folders[d.parent.relative_to(path / "dimensions").as_posix()] = d
    if not folders or path.name == "region":
        folders = {path.name: path}
    return version, dict(
        sorted(folders.items(), key=lambda item: item[0] != "minecraft/overworld")
    )


def clusters(files):
    """Keep disconnected build sites reachable even across millions of blocks."""
    remaining = set(files)
    groups = []
    while remaining:
        todo = [remaining.pop()]
        group = []
        while todo:
            x, z = todo.pop()
            group.append((x, z))
            for a in range(x - 1, x + 2):
                for b in range(z - 1, z + 2):
                    if (a, b) in remaining:
                        remaining.remove((a, b))
                        todo.append((a, b))
        groups.append(sorted(group))
    return sorted(groups, key=lambda g: (-len(g), g[0]))


def scan(folder):
    files = index(folder)
    return files, clusters(files)


def index(folder):
    files = {}
    single = folder.is_file()
    base = folder.parent if single else folder
    external = {}
    # Include external chunk edits in the render cache key.
    with os.scandir(base) as entries:
        for entry in entries:
            if not entry.name.endswith((".mca", ".mcc")):
                continue
            if single and entry.name != folder.name and not entry.name.endswith(".mcc"):
                continue
            try:
                if not entry.is_file():
                    continue
                st = entry.stat()
            except FileNotFoundError:
                continue
            if m := MCA.fullmatch(entry.name):
                files[tuple(map(int, m.groups()))] = (
                    base / entry.name,
                    st.st_size,
                    st.st_mtime_ns,
                )
            elif m := re.fullmatch(r"c\.(-?\d+)\.(-?\d+)\.mcc", entry.name):
                key = tuple(int(x) // 32 for x in m.groups())
                external.setdefault(key, []).append(
                    (entry.name, st.st_size, st.st_mtime_ns)
                )
    for k in external.keys() & files.keys():
        path, size, stamp = files[k]
        files[k] = (path, size, (stamp, tuple(sorted(external[k]))))
    return files


def header(f):
    b = f.read(8192)
    if len(b) != 8192:
        raise ValueError("MCA header")
    return np.frombuffer(b, dtype=">u4", count=1024)


def occupied(p):
    with p.open("rb") as f:
        return tuple(map(int, np.flatnonzero(header(f))))


def inflate(data, kind):
    if kind in (1, 2):
        decoder = zlib.decompressobj(31 if kind == 1 else 15)
        result = decoder.decompress(data, LIMIT)
        if not decoder.eof:
            raise ValueError("compressed chunk")
        return result
    if kind == 3:
        return data
    if kind != 4:
        raise ValueError(f"codec {kind}")
    result = bytearray()
    while data:
        if data[:8] != b"LZ4Block" or len(data) < 21:
            raise ValueError("LZ4")
        n = int.from_bytes(data[9:13], "little")
        size = int.from_bytes(data[13:17], "little")
        if not size:
            break
        if size + len(result) > LIMIT or n + 21 > len(data):
            raise ValueError("LZ4 size")
        block = data[21 : 21 + n]
        result.extend(
            block
            if data[8] & 240 == 16
            else lz4.block.decompress(block, uncompressed_size=size)
        )
        data = data[21 + n :]
    return bytes(result)


def chunk(f, entry, x, z):
    offset = entry >> 8
    if offset < 2:
        raise ValueError("sector")
    f.seek(offset * 4096)
    length = int.from_bytes(f.read(4), "big")
    kind = f.read(1)[0]
    if not 1 <= length <= (entry & 255) * 4096 - 4:
        raise ValueError("length")
    if kind & 128:
        with Path(f.name).with_name(f"c.{x}.{z}.mcc").open("rb") as external:
            data = external.read(LIMIT + 1)
        if len(data) > LIMIT:
            raise ValueError("MCC")
    else:
        data = f.read(length - 1)
    return nbtlib.File.parse(io.BytesIO(inflate(data, kind & 127)))


def unpack(container, n=4096):
    count = len(container["palette"])
    if count == 1:
        return np.zeros(n, dtype=np.int32)
    width = max(4 if n == 4096 else 1, (count - 1).bit_length())
    per = 64 // width
    words = np.asarray(container["data"]).astype(np.uint64)
    shifts = np.arange(per, dtype=np.uint64) * width
    return (
        ((words[:, None] >> shifts) & ((1 << width) - 1)).ravel()[:n].astype(np.int32)
    )
