"""BTE to Web Mercator resampling, entirely outside the Qt paint thread."""

import hashlib
import io
import math
import os
import sqlite3
import threading
import time
import urllib.error
import urllib.request
from collections import OrderedDict
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from functools import lru_cache
from pathlib import Path

import numpy as np
import terrapyconvert as terra
from PIL import Image
from PySide6.QtCore import QRectF
from PySide6.QtGui import QImage

CACHE = Path(os.getenv("LOCALAPPDATA", Path.home() / ".cache")) / "TerraRegion" / "geo"
OSM = {
    "name": "OpenStreetMap",
    "url": "https://tile.openstreetmap.org/{z}/{x}/{y}.png",
    "min": 0,
    "max": 19,
    "credit": "© OpenStreetMap contributors · openstreetmap.org/copyright",
    "size": 256,
}
locks = [threading.Lock() for _ in range(257)]
decoded = OrderedDict()
memory_lock = threading.Lock()


def remember(key, im, expiry):
    with memory_lock:
        decoded[key] = (im, expiry)
        decoded.move_to_end(key)
        while len(decoded) > 96:
            decoded.popitem(last=False)
    return im


negative = {}


def tile_url(template, z, x, y):
    quad = "".join(str(((x >> i) & 1) + 2 * ((y >> i) & 1)) for i in reversed(range(z)))
    return (
        template.replace("{z}", str(z))
        .replace("{x}", str(x))
        .replace("{y}", str(y))
        .replace("{-y}", str((1 << z) - 1 - y))
        .replace("{s}", "abc"[(x + y) % 3])
        .replace("{quadkey}", quad)
    )


def fetch(src, z, x, y):
    url = src["url"]
    if url.lower().endswith(".mbtiles"):
        with closing(
            sqlite3.connect(Path(url).resolve().as_uri() + "?mode=ro", uri=True)
        ) as db:
            row = db.execute(
                "SELECT tile_data FROM tiles WHERE zoom_level=? AND tile_column=? AND tile_row=?",
                (z, x, (1 << z) - 1 - y),
            ).fetchone()
            if row:
                return row[0]
            raise FileNotFoundError
    location = tile_url(url, z, x, y)
    if location.startswith(("https://", "http://")):
        req = urllib.request.Request(
            location,
            headers={
                "User-Agent": "TerraRegion/1.0 (desktop BTE map viewer)",
                **src.get("headers", {}),
            },
        )
        with urllib.request.urlopen(req, timeout=4) as response:
            return response.read(8 << 20)
    return Path(location).read_bytes()


def image(raw):
    with Image.open(io.BytesIO(raw)) as im:
        if im.width != im.height or im.width > 2048:
            raise ValueError("tile size")
        return im.convert("RGBA")


def get(src, z, x, y, cached=False):
    key = hashlib.sha256(
        repr((src["url"], src.get("headers"), z, x, y)).encode()
    ).hexdigest()
    p = src.get("_cache_dir", CACHE) / key[:2] / (key + ".png")
    with locks[int(key[:2], 16) % len(locks)]:
        now = time.time()
        with memory_lock:
            if key in decoded:
                im, expires = decoded[key]
                if expires > now:
                    decoded.move_to_end(key)
                    return im
                del decoded[key]
        previous = None
        if p.exists():
            try:
                previous = image(p.read_bytes())
                if now - p.stat().st_mtime < 7 * 86400:
                    return remember(key, previous, now + 300)
            except (OSError, ValueError):
                pass
        if cached or negative.get(key, 0) > now:
            return previous
        try:
            data = fetch(src, z, x, y)
            result = image(data)
            try:
                p.parent.mkdir(parents=True, exist_ok=True)
                temp = p.with_suffix(f".{os.getpid()}.tmp")
                temp.write_bytes(data)
                temp.replace(p)
            except OSError:
                pass
            return remember(key, result, now + 300)
        except (OSError, ValueError, sqlite3.Error) as e:
            negative[key] = now + (
                600
                if isinstance(e, FileNotFoundError)
                or getattr(e, "code", 0) in (404, 410)
                else 30
            )
            return previous


def fallback(src, z, x, y):
    # Reuse an already cached higher-resolution mosaic without additional requests.
    if z < src["max"] and get(src, z, x, y, True) is None:
        children = [
            get(src, z + 1, x * 2 + i % 2, y * 2 + i // 2, True) for i in range(4)
        ]
        if all(children):
            n = src["size"]
            merged = Image.new("RGBA", (2 * n, 2 * n))
            for i, child in enumerate(children):
                merged.paste(child.resize((n, n)), (i % 2 * n, i // 2 * n))
            return merged
    for level in range(z, src["min"] - 1, -1):
        scale = 1 << (z - level)
        im = get(src, level, x // scale, y // scale)
        if im is None:
            continue
        if scale == 1:
            return im
        unit = im.width / scale
        l, t = x % scale * unit, y % scale * unit
        return im.transform(
            im.size,
            Image.Transform.EXTENT,
            (l, t, l + unit, t + unit),
            Image.Resampling.BILINEAR,
        )
    return None


@lru_cache(32768)
def mercator(x, z):
    try:
        lat, lon = terra.to_geo(x, z)
        if math.isfinite(lon) and abs(lat) < 85.051129:
            return (lon + 180) / 360, (
                1 - math.asinh(math.tan(math.radians(lat))) / math.pi
            ) / 2
    except (ValueError, ArithmeticError, IndexError):
        pass
    return math.nan, math.nan


def warp(src, bx, bz, power):
    # World-aligned 256 px squares. Subdivide nonlinear cells, leave projection cuts clear.
    span = 256 * 2.0**power
    left, top = bx * span - src.get("dx", 0), bz * span - src.get("dz", 0)
    uv = np.full((256, 256, 2), np.nan)

    def point(i, j):
        return np.array(mercator(left + i * span / 256, top + j * span / 256))

    def fill(i, j, n):
        a, b, c, d = point(i, j), point(i + n, j), point(i, j + n), point(i + n, j + n)
        mid = point(i + n / 2, j + n / 2)
        if not np.isfinite([a, b, c, d, mid]).any():
            return
        err = np.max(abs(mid - (a + b + c + d) / 4))
        if (
            not math.isfinite(err)
            or err > span / 256 / 40000000 * 0.6
            or np.max(abs(a - d)) > 0.25
        ):
            if n > 4:
                for u in (0, n // 2):
                    for v in (0, n // 2):
                        fill(i + u, j + v, n // 2)
            return
        t = ((np.arange(n) + 0.5) / n)[:, None]
        uv[j : j + n, i : i + n] = (a + (b - a) * t)[None, :, :] * (
            1 - t[:, None, :]
        ) + (c + (d - c) * t)[None, :, :] * t[:, None, :]

    fill(0, 0, 256)
    out = np.zeros((256, 256, 4), np.uint8)
    valid = np.isfinite(uv).all(axis=2)
    if not valid.any():
        return out
    delta = np.abs(np.diff(uv, axis=1)).max(axis=2)
    scales = delta[np.isfinite(delta) & (delta > 0)]
    if not scales.size:
        return out
    level = max(
        src["min"], min(src["max"], round(-math.log2(np.median(scales) * src["size"])))
    )
    n = 1 << level
    coord = uv[valid] * n
    ij = np.floor(coord).astype(np.int64)
    keys = ij[:, 1] * n + ij[:, 0]
    values = np.zeros((len(keys), 4), np.uint8)
    for k in np.unique(keys)[:24]:
        y, x = divmod(int(k), n)
        if not 0 <= y < n:
            continue
        im = fallback(src, level, x, y)
        if im is None:
            continue
        mask = keys == k
        col, row = ((coord[mask] - ij[mask]) * im.width).astype(int).T
        values[mask] = np.asarray(im)[row, col]
    out[valid] = values
    return out


class Geo:
    def __init__(self):
        self.workers = 6
        self.pool = ThreadPoolExecutor(self.workers)
        self.jobs = {}
        self.tiles = OrderedDict()
        self.source = None
        self.opacity = 0.5
        self.error = ""
        self.generation = 0

    def reset_cache(self):
        with memory_lock:
            decoded.clear()
            negative.clear()
        self.configure(self.source)

    def configure(self, src):
        self.generation += 1
        for f in list(self.jobs):
            f.cancel()
        workers = (src or {}).get("threads", 6)
        if type(workers) != int or not 1 <= workers <= 32:
            workers = 6
        if workers != self.workers:
            self.pool.shutdown(wait=False, cancel_futures=True)
            self.workers = workers
            self.pool = ThreadPoolExecutor(workers)
        self.source = src
        self.tiles.clear()
        self.error = ""

    def draw(self, p, m):
        if not self.source:
            return
        power = round(-math.log2(m.zoom))
        span = 256 * 2.0**power
        size = span * m.zoom
        left = m.x - m.width() / (2 * m.zoom)
        top = m.z - m.height() / (2 * m.zoom)
        todo = []
        p.save()
        p.setOpacity(self.opacity)
        for i in range(
            math.floor(left / span), math.ceil(left / span + m.width() / size)
        ):
            for j in range(
                math.floor(top / span), math.ceil(top / span + m.height() / size)
            ):
                k = i, j, power
                rect = QRectF(
                    (i * span - left) * m.zoom, (j * span - top) * m.zoom, size, size
                )
                if k in self.tiles:
                    im, t = self.tiles[k]
                    p.drawImage(rect, im)
                    self.tiles.move_to_end(k)
                    if time.monotonic() - t < 120:
                        continue
                elif (i // 2, j // 2, power + 1) in self.tiles:
                    parent = self.tiles[i // 2, j // 2, power + 1][0]
                    p.drawImage(
                        rect, parent, QRectF(i % 2 * 128, j % 2 * 128, 128, 128)
                    )
                todo.append(
                    (
                        (rect.center().x() - m.width() / 2) ** 2
                        + (rect.center().y() - m.height() / 2) ** 2,
                        k,
                    )
                )
        p.restore()
        needed = {k for _, k in todo}
        for f, (generation, k) in list(self.jobs.items()):
            if (generation != self.generation or k not in needed) and f.cancel():
                del self.jobs[f]
        for _, k in sorted(todo):
            if len(self.jobs) >= self.workers * 2:
                break
            if (self.generation, k) not in self.jobs.values():
                self.jobs[self.pool.submit(warp, self.source, *k)] = (
                    self.generation,
                    k,
                )

    def poll(self):
        changed = False
        for f, (generation, k) in list(self.jobs.items()):
            if not f.done():
                continue
            del self.jobs[f]
            if generation != self.generation:
                continue
            if f.cancelled():
                continue
            if f.exception():
                self.error = str(f.exception())
                data = np.zeros((256, 256, 4), np.uint8)
            else:
                data = f.result()
            self.tiles[k] = (
                QImage(data.data, 256, 256, QImage.Format_RGBA8888).copy(),
                time.monotonic(),
            )
            if len(self.tiles) > 256:
                self.tiles.popitem(last=False)
            changed = True
        return changed
