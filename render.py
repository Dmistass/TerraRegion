import hashlib
import os
import threading
from concurrent.futures import ThreadPoolExecutor
from functools import partial
from pathlib import Path

import numpy as np
from PIL import Image

from textures import material, tile
from world import MCA, chunk, header, unpack

try:
    if os.getenv("TERRA_PYTHON") == "1":
        raise ImportError
    import terra_native
except ImportError:
    terra_native = None
_last_stamp = None


CACHE = (
    Path(os.getenv("LOCALAPPDATA", Path.home() / ".cache")) / "TerraRegion" / "tiles"
)
EMPTY = {
    "minecraft:" + k
    for k in ("air", "void_air", "cave_air", "light", "structure_void", "barrier")
}


def state(p):
    if isinstance(p, str):
        name, _, rest = p.partition("[")
        props = [
            tuple(pair.split("=", 1))
            for pair in rest.rstrip("]").split(",")
            if "=" in pair
        ]
        return name, tuple(sorted(props))
    if "" in p:
        return state(p[""])
    return str(p.get("Name") or p.get("id") or p["name"]), tuple(
        sorted(p.get("Properties", p.get("properties", {})).items())
    )


def surface(data, sources, detail, mode, limit):
    if "sections" not in data:
        raise ValueError("No sections")
    heights = np.full(256, -100000, dtype=np.int32)
    depth = np.zeros(256, dtype=np.int32)
    scale = 16 if detail else 1
    colors = np.zeros((256, scale, scale, 4), dtype=np.uint8)
    for section in sorted(data["sections"], key=lambda s: -int(s["Y"])):
        base = 16 * int(section["Y"])
        if base > limit or "block_states" not in section:
            continue
        states = section["block_states"]
        names = [state(p)[0] for p in states["palette"]]
        visible = np.array(
            [
                n not in EMPTY
                and not (mode == 1 and n.endswith("_leaves"))
                and not (mode == 2 and n == "minecraft:water")
                for n in names
            ]
        )
        if not visible.any():
            continue
        blocks = unpack(states).reshape(16, 256)[: limit - base + 1][::-1]
        mask = visible[blocks]
        cols = np.flatnonzero((heights == -100000) & mask.any(0))
        if not len(cols):
            continue
        rows = mask[:, cols].argmax(0)
        ids = blocks[rows, cols]
        y = len(blocks) - 1 - rows
        heights[cols] = base + y
        if "minecraft:water" in names:
            water = np.array([name == "minecraft:water" for name in names])[
                blocks[:, cols]
            ]
            above = np.arange(len(blocks))[:, None] < rows
            depth[cols] = (above | water).cumprod(axis=0).sum(axis=0) - rows
        biomes = section.get("biomes")
        b = (
            unpack(biomes, 64)[(y // 4) * 16 + (cols // 64) * 4 + (cols % 16) // 4]
            if biomes
            else np.zeros(len(cols), int)
        )
        combined = ids * 64 + b
        for key in np.unique(combined):
            i, bi = divmod(int(key), 64)
            biome = state(biomes["palette"][bi])[0] if biomes else ""
            props = state(states["palette"][i])[1]
            idx = cols[combined == key]
            colors[idx, :, :, :3] = material(sources, names[i], props, biome, detail)
            colors[idx, :, :, 3] = 255
        if (heights != -100000).all():
            break
    return (
        colors.reshape(16, 16, scale, scale, 4)
        .transpose(0, 2, 1, 3, 4)
        .reshape(16 * scale, 16 * scale, 4),
        heights.reshape(16, 16),
        depth.reshape(16, 16),
    )


def python_render(p, sources, options, part, lod):
    mode, limit, shade = options
    rx, rz = map(int, MCA.fullmatch(p.name).groups())
    sx, sz, n, scale = (*part, 4, 16) if part is not None else (0, 0, 32, 1)
    w = n * 16
    pixels = np.zeros((w * scale, w * scale, 4), np.uint8)
    height = np.full((w, w), -100000, dtype=np.int32)
    water = np.zeros_like(height)
    errors = 0
    with p.open("rb") as f:
        table = header(f)
        for z in range(sz, sz + n):
            for x in range(sx, sx + n):
                entry = int(table[z * 32 + x])
                if not entry:
                    continue
                a, b = (z - sz) * 16, (x - sx) * 16
                try:
                    data = chunk(f, entry, rx * 32 + x, rz * 32 + z)
                    rgb, h, d = surface(data, sources, part is not None, mode, limit)
                    pixels[
                        a * scale : (a + 16) * scale, b * scale : (b + 16) * scale
                    ] = rgb
                    height[a : a + 16, b : b + 16] = h
                    water[a : a + 16, b : b + 16] = d
                except Exception:  # noqa: BLE001 - keep other chunks visible
                    errors += 1
                    pixels[
                        a * scale : (a + 16) * scale, b * scale : (b + 16) * scale
                    ] = [180, 56, 69, 180]
    if shade:
        delta = np.diff(height, axis=0, prepend=height[:1])
        delta[abs(delta) > 500] = 0
        light = 1 + np.clip(delta, -3, 3) * 0.07 - np.minimum(water, 12) * 0.024
        pixels[:, :, :3] = np.clip(
            pixels[:, :, :3] * light.repeat(scale, 0).repeat(scale, 1)[:, :, None],
            0,
            255,
        )
    picture = Image.fromarray(pixels)

    if lod != picture.width:
        picture = picture.resize((lod, lod), Image.Resampling.BOX)
    return np.asarray(picture), errors


def colors(sources, detail, keys):
    return np.asarray(
        [
            material(sources, name, tuple(sorted(props.items())), biome, detail)
            for (name, props), biome in keys
        ],
        dtype=np.uint8,
    )


def native_render(p, sources, options, part, lod):
    rx, rz = map(int, MCA.fullmatch(p.name).groups())
    pixels, errors = terra_native.render(
        p,
        rx,
        rz,
        *(part or (0, 0)),
        *options,
        max(32, lod),
        partial(colors, sources, part is not None),
    )
    if lod < 32:
        pixels = np.asarray(
            Image.fromarray(pixels).resize((lod, lod), Image.Resampling.BOX)
        )
    return pixels, errors


_writer = ThreadPoolExecutor(2, thread_name_prefix="TileCache")
_slots = threading.BoundedSemaphore(16)


def save(pixels, target):
    tmp = target.with_suffix(f".{os.getpid()}.{threading.get_ident()}.tmp")
    try:
        target.parent.mkdir(exist_ok=True, parents=True)
        Image.fromarray(pixels).save(tmp, "PNG", compress_level=1)
        tmp.replace(target)
    except OSError:
        tmp.unlink(missing_ok=True)
    finally:
        _slots.release()


def render(info, sources, stamp, options, part, lod, cache=None):
    global _last_stamp
    if stamp != _last_stamp:
        material.cache_clear()
        tile.cache_clear()
        _last_stamp = stamp
    key = hashlib.sha256(
        repr((11, info, sources, stamp, options, part, bool(terra_native))).encode()
    ).hexdigest()
    target = (cache or CACHE) / key[:2] / f"{key}-{lod}.png"
    try:
        with Image.open(target) as im:
            if im.size == (lod, lod):
                return np.asarray(im.convert("RGBA")), 0
    except OSError:
        pass
    engine = native_render if terra_native else python_render
    pixels, errors = engine(info[0], sources, options, part, lod)
    if not errors and _slots.acquire(False):
        _writer.submit(save, pixels, target)
    return pixels, errors


def preview(path):
    with path.open("rb") as f:
        mask = header(f).reshape(32, 32) != 0
    image = np.zeros((32, 32, 4), np.uint8)
    image[mask] = (52, 85, 110, 255)
    return image, 0
