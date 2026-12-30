import io
import json
import os
import re
import threading
import zipfile
from functools import lru_cache
from pathlib import Path

import numpy as np
from PIL import Image

MC = Path(os.getenv("APPDATA", Path.home())) / ".minecraft"


def automatic(version):
    jars = [
        p
        for p in (MC / "versions").glob("*/*.jar")
        if re.fullmatch(r"\d+\.\d+(?:\.\d+)?", p.stem)
    ]
    return max(
        jars,
        key=lambda p: (p.stem == version, tuple(map(int, p.stem.split(".")))),
        default=None,
    )


def asset(name, kind, ext):
    ns, _, path = name.rpartition(":")
    return f"assets/{ns or 'minecraft'}/{kind}/{path}.{ext}"


_zip_lock = threading.Lock()


def archive(path, mtime):
    # Avoid concurrent first reads rebuilding the same large ZIP central directory.
    with _zip_lock:
        return _archive(path, mtime)


@lru_cache(4)
def _archive(path, mtime):
    return zipfile.ZipFile(path)


def read(sources, key):
    for path in sources:
        try:
            if path.is_dir():
                p = (path / key).resolve()
                if p.is_relative_to(path.resolve()):
                    return p.read_bytes()
            else:
                return archive(path, path.stat().st_mtime_ns).read(key)
        except (KeyError, OSError, zipfile.BadZipFile):
            pass
    raise KeyError(key)


def model_top(sources, name, props):
    states = json.loads(read(sources, asset(name, "blockstates", "json")))
    for condition, value in states["variants"].items():
        if condition and not all(
            props.get(k) == v for k, v in (s.split("=") for s in condition.split(","))
        ):
            continue
        choice = value[0] if isinstance(value, list) else value
        model = choice["model"]
        textures = {}
        faces = None
        for _ in range(12):
            definition = json.loads(read(sources, asset(model, "models", "json")))
            textures = {**definition.get("textures", {}), **textures}
            if faces is None and definition.get("elements"):
                faces = max(definition["elements"], key=lambda x: x["to"][1])["faces"]
            if "parent" not in definition:
                break
            model = definition["parent"]
        face = {0: "up", 90: "south", 180: "down", 270: "north"}.get(
            choice.get("x", 0), "up"
        )
        ref = faces[face]["texture"]
        for _ in range(12):
            if not ref.startswith("#"):
                return ref
            ref = textures[ref[1:]]
    raise KeyError(name)


COLORS = {
    "water": "426ad2",
    "lava": "fa601c",
    "grass": "79ad52",
    "leaves": "548439",
    "dirt": "866043",
    "sandstone": "d6bc84",
    "sand": "e4d59b",
    "snow": "f4faff",
    "ice": "94b8ed",
    "spruce": "715339",
    "log": "865f3a",
    "planks": "b68c58",
    "wood": "916d46",
    "stone": "888886",
    "deepslate": "494950",
    "netherrack": "813d3d",
    "brick": "a15846",
    "clay": "a2a7b6",
    "bedrock": "4c4a49",
    "gravel": "918785",
    "glass": "aad3e0",
    "terracotta": "b56d50",
    "black": "24242a",
    "white": "ecebea",
    "red": "ae4136",
    "blue": "3851ad",
    "green": "508537",
    "yellow": "eabd37",
}


@lru_cache(8192)
def tile(sources, name, properties):
    short = name.split(":")[-1]
    direct = name.replace(":", ":block/")
    if short in ("water", "lava"):
        direct += "_still"
    candidates = [direct + "_top", direct]
    if sources:
        try:
            candidates.insert(0, model_top(sources, name, dict(properties)))
        except (ValueError, TypeError, KeyError, IndexError):
            pass
        for ref in candidates:
            try:
                with Image.open(
                    io.BytesIO(read(sources, asset(ref, "textures", "png")))
                ) as im:
                    rgba = (
                        im.convert("RGBA")
                        .crop((0, 0, im.width, im.width))
                        .resize((16, 16))
                    )
                    pixels = np.array(rgba)
                    valid = pixels[:, :, 3] > 20
                    if valid.any():
                        rgb = pixels[:, :, :3].copy()
                        rgb[~valid] = rgb[valid].mean(0)
                        return rgb
            except (KeyError, OSError, ValueError):
                pass
    color = next((v for k, v in COLORS.items() if k in short), "a087a8")
    return np.full((16, 16, 3), list(bytes.fromhex(color)), dtype=np.uint8)


@lru_cache(16384)
def material(sources, name, properties, biome, detail):
    color = tile(sources, name, properties)
    if not detail:
        color = color.mean((0, 1))
    short = name.split(":")[-1]
    if short in (
        "grass_block",
        "grass",
        "short_grass",
        "tall_grass",
        "fern",
        "water",
    ) or short.endswith("_leaves"):
        if short == "water":
            tint = (
                "617b64"
                if "swamp" in biome
                else "44aff5"
                if "warm" in biome
                else "3f76e4"
            )
        elif "swamp" in biome:
            tint = "6a7039"
        elif "jungle" in biome:
            tint = "59c93c"
        elif "savanna" in biome or "desert" in biome:
            tint = "bfb755"
        elif "taiga" in biome or "snow" in biome:
            tint = "86b783"
        else:
            tint = "78b64b" if short.endswith("leaves") else "91bd59"
        base = np.array(list(bytes.fromhex(tint)))
        color = (
            color * base / 180
            if sources
            and color.max() > 0
            and np.abs(color.astype(float)[..., 0] - color[..., 1]).mean() < 12
            else np.broadcast_to(base, color.shape)
        )
    return np.clip(color, 0, 255).astype(np.uint8)
