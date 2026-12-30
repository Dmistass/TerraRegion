"""Dimension metadata is advisory. Rendering always uses each chunk's actual Y tags."""

import json
from itertools import islice
from zipfile import BadZipFile, ZipFile

import nbtlib

from world import MCA, chunk, occupied, scan


def resource(pack, rel):
    if any(p in ("", "..", ".") or ":" in p or "\\" in p for p in rel.split("/")):
        return None
    try:
        if pack.is_dir():
            path = (pack / rel).resolve()
            if not path.is_relative_to(pack.resolve()) or path.stat().st_size > 2097152:
                return None
            raw = path.read_bytes()
        else:
            with ZipFile(pack) as z:
                if z.getinfo(rel).file_size > 2097152:
                    return None
                raw = z.read(rel)
        result = json.loads(raw)
        return result if isinstance(result, dict) else None
    except (OSError, ValueError, RuntimeError, KeyError, BadZipFile):
        return None


def dimension_id(root, d):
    if d.name == "DIM-1":
        return "minecraft:the_nether"
    if d.name == "DIM1":
        return "minecraft:the_end"
    if d.is_relative_to(root / "dimensions"):
        return d.relative_to(root / "dimensions").as_posix().replace("/", ":", 1)
    return "minecraft:overworld"


def bounds(definition):
    if not isinstance(definition, dict):
        return None
    low = definition.get("min_y")
    height = definition.get("height")
    if (
        type(low) == type(height) == int
        and -16000000 <= low
        and height > 0
        and low + height <= 16000000
    ):
        return low, low + height - 1
    return None


def datarange(folder):
    root = next((p for p in folder.parents if (p / "level.dat").is_file()), None)
    if not root:
        return None
    data = nbtlib.load(root / "level.dat")["Data"]
    dim = dimension_id(root, folder.parent)
    setting = data.get("WorldGenSettings", {}).get("dimensions", {}).get(dim, {})
    packs = []
    for ident in reversed(data.get("DataPacks", {}).get("Enabled", [])):
        name = str(ident)
        if name.startswith("file/"):
            pack = (root / "datapacks" / name[5:]).resolve()
            if pack.parent == (root / "datapacks").resolve():
                packs.append(pack)

    def lookup(kind, identifier):
        ns, _, path = identifier.rpartition(":")
        for pack in packs:
            obj = resource(pack, f"data/{ns or 'minecraft'}/{kind}/{path}.json")
            if obj is not None:
                return obj
        return {}

    kind = lookup("dimension", dim).get("type", setting.get("type", dim))
    if isinstance(kind, str):
        return bounds(lookup("dimension_type", str(kind)))
    return bounds(kind)


def sample(files):
    # A standalone MCA may not have a level.dat. Ignore light-only padding sections.
    for path, _, _ in islice(files.values(), 6):
        try:
            x, z = map(int, MCA.fullmatch(path.name).groups())
            slots = occupied(path)
            if not slots:
                continue
            with path.open("rb") as f:
                i = slots[len(slots) // 2]
                f.seek(i * 4)
                c = chunk(
                    f,
                    int.from_bytes(f.read(4), "big"),
                    32 * x + i % 32,
                    32 * z + i // 32,
                )
                ys = [
                    int(s["Y"])
                    for s in c["sections"]
                    if "block_states" in s or "biomes" in s
                ]
                if not ys:
                    continue
                base = int(c.get("yPos", min(ys)))
                sections = [int(s["Y"]) for s in c["sections"]]
                if min(sections) == base:
                    ys = sections
                return min(base, min(ys)) * 16, max(ys) * 16 + 15
        except (
            ValueError,
            KeyError,
            IndexError,
            OSError,
            EOFError,
            RuntimeError,
            TypeError,
        ):
            continue
    return None


def scan_dimension(path):
    files, groups = scan(path)
    folder = path.parent if path.is_file() else path
    try:
        configured = datarange(folder)
    except (ValueError, TypeError, KeyError, OSError, AttributeError):
        configured = None
    return files, groups, configured or sample(files), bool(configured)
