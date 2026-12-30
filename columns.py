"""Merge selected X/Z columns across the union of saved sections."""

import copy
import io
import time
import zlib

import nbtlib as n
import numpy as np

from render import state
from world import inflate, unpack

AIR = ("minecraft:air", ())


def read(rec):
    if not rec:
        return None
    _, raw, ext = rec
    return n.File.parse(
        io.BytesIO(inflate(ext if ext is not None else raw[5:], raw[4] & 127))
    )


def write(data):
    buf = io.BytesIO()
    data.write(buf)
    compressed = zlib.compress(buf.getvalue(), 2)
    if len(compressed) + 5 > 255 * 4096:
        raw = b"\x82"
        ext = compressed
    else:
        raw = b"\x02" + compressed
        ext = None
    return int(time.time()).to_bytes(4, "big"), len(raw).to_bytes(4, "big") + raw, ext


def tag(key, strings):
    name, props = key
    if strings == "mixed":
        if not props:
            return n.Compound({"": n.String(name)})
        return n.Compound(
            id=n.String(name), properties=n.Compound({k: n.String(v) for k, v in props})
        )
    if strings:
        suffix = "[" + ",".join(f"{k}={v}" for k, v in props) + "]" if props else ""
        return n.String(name + suffix)
    obj = n.Compound(Name=n.String(name))
    if props:
        obj["Properties"] = n.Compound({k: n.String(v) for k, v in props})
    return obj


def combine(a, b, mask, strings):
    values = []

    def decode(container):
        if not container:
            return np.zeros(4096, dtype=np.int32)
        start = len(values)
        values.extend(state(it) for it in container["palette"])
        indices = unpack(container)
        if indices.max() >= len(container["palette"]):
            raise ValueError("Block palette")
        return indices + start

    values.append(AIR)
    left, right = decode(a), decode(b)
    right.reshape(16, 256)[:, mask] = left.reshape(16, 256)[:, mask]
    ids = {}
    mapping = np.array(
        [ids.setdefault(item, len(ids)) for item in values], dtype=np.int32
    )
    present, packed = np.unique(mapping[right], return_inverse=True)
    keys = list(ids)
    if any(
        not isinstance(it, str) and ("id" in it or "" in it)
        for container in (a, b)
        if container
        for it in container["palette"]
    ):
        strings = "mixed"
    palette = n.List[n.String if strings is True else n.Compound](
        [tag(keys[i], strings) for i in present]
    )
    result = n.Compound(palette=palette)
    if len(palette) > 1:
        width = max(4, (len(palette) - 1).bit_length())
        per = 64 // width
        padded = np.pad(packed.astype(np.uint64), (0, (-4096) % per))
        words = np.bitwise_or.reduce(
            padded.reshape(-1, per) << (np.arange(per, dtype=np.uint64) * width), axis=1
        )
        result["data"] = n.LongArray(words.view(np.int64))
    return result


def selected(obj, mask):
    if "pos" in obj:
        x, _, z = obj["pos"]
    else:
        x, z = obj["x"], obj["z"]
    return bool(mask[(int(z) % 16) * 16 + int(x) % 16])


def splice(a, b, key, mask):
    values = [v for v in b.get(key, []) if not selected(v, mask)]
    values.extend(v for v in a.get(key, []) if selected(v, mask))
    if values or key in b:
        b[key] = n.List[n.Compound](values)


def merge(source, dest, bits, kind):
    if kind == "entities":
        return dest
    if not source and not dest:
        return None
    mask = np.array([bool(bits & (1 << i)) for i in range(256)])
    a = read(source)
    b = read(dest)
    if a is not None and b is not None and a.get("DataVersion") != b.get("DataVersion"):
        raise ValueError(
            "Разные DataVersion • Column merge requires matching DataVersion"
        )
    if b is None:
        b = copy.deepcopy(a)
        if kind == "poi":
            b["Sections"] = n.Compound()
        else:
            for k in (
                "block_entities",
                "block_ticks",
                "fluid_ticks",
                "entities",
                "PostProcessing",
                "structures",
            ):
                b.pop(k, None)
            b["structures"] = n.Compound(starts=n.Compound(), References=n.Compound())
            for s in b["sections"]:
                s.pop("block_states", None)
    if a is None:
        a = {}
    if kind == "poi":
        targets = b.setdefault("Sections", n.Compound())
        left = a.get("Sections", {})
        for y in set(targets) | set(left):
            out = targets.setdefault(y, n.Compound())
            splice(left.get(y, {}), out, "Records", mask)
            out["Valid"] = n.Byte(0)
        return write(b)
    left = {int(s["Y"]): s for s in a.get("sections", [])}
    targets = {int(s["Y"]): s for s in b["sections"]}
    for y in sorted(set(left) | set(targets)):
        src = left.get(y, {})
        if y not in targets:
            if "block_states" not in src:
                continue
            targets[y] = n.Compound(Y=src["Y"])
            if "biomes" in src:
                targets[y]["biomes"] = src["biomes"]
        out = targets[y]
        for light in ("BlockLight", "SkyLight"):
            out.pop(light, None)
        if "block_states" in src or "block_states" in out:
            out["block_states"] = combine(
                src.get("block_states"),
                out.get("block_states"),
                mask,
                isinstance(
                    (out.get("block_states") or src["block_states"])["palette"][0], str
                ),
            )
    b["sections"] = n.List[n.Compound]([targets[y] for y in sorted(targets)])
    for key in ("block_entities", "block_ticks", "fluid_ticks"):
        splice(a, b, key, mask)
    b["Heightmaps"] = n.Compound()
    b["isLightOn"] = n.Byte(0)
    return write(b)
