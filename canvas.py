import os
from collections import OrderedDict
from concurrent.futures import ProcessPoolExecutor, ThreadPoolExecutor
from math import ceil, floor, log2
from time import monotonic

import numpy as np
from PySide6.QtCore import QPointF, QRectF, Qt, QTimer, Signal
from PySide6.QtGui import QColor, QImage, QPainter, QPen, QPolygonF
from PySide6.QtWidgets import QWidget

from geo import Geo
from render import preview, render, terra_native
from selection import FULL, Selection


def render_job(info, sources, stamp, options, part, lod, cache=None):
    pixels, errors = render(info, sources, stamp, options, part, lod, cache)
    mask = preview(info[0])[0][:, :, 3].copy() if part is None else None
    return pixels, errors, mask


class Map(QWidget):
    changed = Signal()
    hover = Signal(int, int)

    def __init__(self):
        super().__init__()
        self.setMouseTracking(True)
        self.setMinimumSize(380, 320)
        self.files = {}
        self.geo = Geo()
        self.tile_dir = None
        self.geo_below = False

        self.diffs = {}
        self.diff_filter = 0
        self.palette = ["#101419", "#171C23", "#29313C", "#202D3A", "#562834"]
        self.masks = OrderedDict()
        self.overlay_peer = None
        self.mix = 0
        self.wipe = False
        self.pick = Selection()
        self.unit = 512
        self.x = self.z = 0.0
        self.zoom = 0.5
        self.drag = None
        self.select = False
        self.polygon_mode = False
        self.vertices = []
        self.tip = None
        self.subtract = False
        self.setFocusPolicy(Qt.StrongFocus)
        self.setContextMenuPolicy(Qt.PreventContextMenu)
        self.grid = self.labels = self.detail = True
        self.blocks = self.chunks = False
        self.sources = ()
        self.stamp = ()
        self.options = (0, 16000000, True)
        self.workers = (
            min(12, max(1, (os.cpu_count() or 4) // 2)) if terra_native else 4
        )
        self.pool = (
            ThreadPoolExecutor(self.workers)
            if terra_native
            else ProcessPoolExecutor(self.workers)
        )
        self.preview_pool = ThreadPoolExecutor(2)
        self.previews = []
        self.previewing = {}
        self.overview = OrderedDict()
        self.coords = None
        self.selection_coords = None
        self.bounds = None
        self.configured = False
        self.pending = {}
        self.memory = 0
        self.cache = OrderedDict()
        self.failed = {}
        self.generation = 0
        self.queue = []
        self.hint = ""
        self.timer = QTimer(self)
        self.timer.timeout.connect(self.tick)
        self.timer.start(12)

    @property
    def selected(self):
        return self.pick.regions

    @selected.setter
    def selected(self, value):
        self.pick.clear()
        self.pick.regions = set(value)
        self.selection_coords = None

    def invalidate(self):
        self.generation += 1
        self.cache.clear()
        self.previews = []
        self.overview.clear()
        self.masks.clear()
        self.coords = None
        self.selection_coords = None
        self.memory = 0
        self.failed.clear()
        self.queue = []
        self.update()

    def tick(self):
        dirty = self.geo.poll()
        for future, (version, pos) in list(self.previewing.items()):
            if not future.done():
                continue
            del self.previewing[future]
            if version == self.generation and not future.exception():
                if len(self.overview) >= 4096:
                    self.overview.popitem(last=False)
                pixels, _ = future.result()
                self.overview[pos] = QImage(
                    pixels.data, 32, 32, QImage.Format_RGBA8888
                ).copy()
                dirty = True
        while self.previews and len(self.previewing) < 16:
            pos = self.previews.pop()
            if (
                pos not in self.files
                or pos in self.overview
                or (self.generation, pos) in self.previewing.values()
            ):
                continue
            self.previewing[self.preview_pool.submit(preview, self.files[pos][0])] = (
                self.generation,
                pos,
            )
        for job, (generation, key) in list(self.pending.items()):
            if not job.done():
                continue
            del self.pending[job]
            if generation != self.generation:
                continue
            try:
                pixels, errors, mask = job.result()
                image = QImage(
                    pixels.data,
                    pixels.shape[1],
                    pixels.shape[0],
                    QImage.Format_RGBA8888,
                ).copy()
                if image.isNull():
                    raise ValueError("RGBA")
                if errors:
                    self.failed[key] = str(errors)
                if key[1] is None and key[0] not in self.masks:
                    self.masks[key[0]] = mask
                    if len(self.masks) > 4096:
                        self.masks.popitem(last=False)
                self.cache[key] = image
                self.memory += image.sizeInBytes()
                while self.memory > 240 * 1024**2:
                    self.memory -= self.cache.popitem(last=False)[1].sizeInBytes()
            except Exception as exc:  # noqa: BLE001 - isolate failed worker jobs
                self.failed[key] = str(exc)
            dirty = True
        if dirty:
            self.update()
        while self.queue and len(self.pending) < self.workers * 2:
            key = self.queue.pop()
            if (
                key in self.cache
                or key in self.failed
                or (self.generation, key) in self.pending.values()
            ):
                continue
            pos, part, lod = key
            if pos not in self.files:
                continue
            job = self.pool.submit(
                render_job,
                self.files[pos],
                self.sources,
                self.stamp,
                self.options,
                part,
                lod,
                self.tile_dir,
            )
            self.pending[job] = (self.generation, key)

    def fit(self, positions):
        if not positions:
            return
        xs, zs = zip(*positions)
        self.x = (min(xs) + max(xs) + 1) * 256
        self.z = (min(zs) + max(zs) + 1) * 256
        self.zoom = (
            min(
                self.width() / (max(xs) - min(xs) + 1),
                self.height() / (max(zs) - min(zs) + 1),
            )
            * 0.9
            / 512
        )
        self.update()
        self.hover.emit(floor(self.x), floor(self.z))
        self.changed.emit()

    def world(self, p):
        return self.x + (p.x() - self.width() / 2) / self.zoom, self.z + (
            p.y() - self.height() / 2
        ) / self.zoom

    def scale(self, factor, p=None):
        if p is None:
            p = QPointF(self.rect().center())
        x, z = self.world(p)
        self.zoom = max(0.000001, min(48, self.zoom * factor))
        a, b = self.world(p)
        self.x += x - a
        self.z += z - b
        self.update()
        self.hover.emit(floor(x), floor(z))
        self.changed.emit()

    def wheelEvent(self, e):
        self.scale(1.25 ** (e.angleDelta().y() / 120), e.position())

    def cancel_polygon(self):
        self.vertices.clear()
        self.tip = None
        self.update()

    def finish_polygon(self):
        if len(self.vertices) < 3:
            return
        self.pick.polygon(
            self.files, self.vertices, self.unit, "remove" if self.subtract else "add"
        )
        self.cancel_polygon()
        self.selection_coords = None
        self.changed.emit()

    def keyPressEvent(self, e):
        if self.vertices:
            if e.key() in (Qt.Key_Return, Qt.Key_Enter):
                self.finish_polygon()
                return
            if e.key() == Qt.Key_Backspace:
                self.vertices.pop()
                self.update()
                return
            if e.key() == Qt.Key_Escape:
                self.cancel_polygon()
                return
        super().keyPressEvent(e)

    def mouseDoubleClickEvent(self, e):
        if self.polygon_mode and self.select and e.button() == Qt.LeftButton:
            self.finish_polygon()
        else:
            super().mouseDoubleClickEvent(e)

    def mousePressEvent(self, e):
        if (
            e.button() not in (Qt.LeftButton, Qt.MiddleButton, Qt.RightButton)
            or self.drag is not None
        ):
            return
        self.setFocus()
        if self.polygon_mode and self.select and e.button() == Qt.LeftButton:
            point = self.world(e.position())
            if not self.vertices:
                self.subtract = bool(e.modifiers() & Qt.AltModifier)
            if (
                len(self.vertices) >= 3
                and sum((a - b) ** 2 for a, b in zip(point, self.vertices[0]))
                * self.zoom**2
                <= 49
            ):
                self.finish_polygon()
            elif not self.vertices or point != self.vertices[-1]:
                self.vertices.append(point)
                self.tip = point
                self.update()
            return
        self.pressed_at = monotonic()
        self.pressed_button = e.button()
        self.right_drag = False
        self.drag = e.position()
        self.end = self.drag
        self.box = e.button() == Qt.RightButton or (
            self.select and e.button() == Qt.LeftButton
        )
        self.setCursor(Qt.CrossCursor if self.box else Qt.ClosedHandCursor)

    def mouseMoveEvent(self, e):
        p = e.position()
        if self.vertices:
            self.tip = self.world(p)
            self.update()
        if self.drag is not None:
            if (
                self.pressed_button == Qt.RightButton
                and (p - self.drag).manhattanLength() >= 5
            ):
                self.right_drag = True
            if not self.box:
                self.x -= (p.x() - self.end.x()) / self.zoom
                self.z -= (p.y() - self.end.y()) / self.zoom
            self.end = p
            self.update()
        x, z = self.world(p)
        self.hover.emit(floor(x), floor(z))

    def mouseReleaseEvent(self, e):
        if self.drag is None or e.button() != self.pressed_button:
            return
        right = e.button() == Qt.RightButton
        if (
            right
            and not self.right_drag
            and (e.position() - self.drag).manhattanLength() < 5
            and monotonic() - self.pressed_at < 0.35
        ):
            self.drag = None
            self.unsetCursor()
            self.update()
            self.customContextMenuRequested.emit(e.position().toPoint())
            return
        if (
            not self.box
            and self.zoom * 512 < max(6, (self.width() * self.height() / 3000) ** 0.5)
            and self.files
            and (self.drag - e.position()).manhattanLength() < 4
        ):
            x, z = self.world(e.position())

            def distance(k):
                return ((k[0] + 0.5) * 512 - x) ** 2 + ((k[1] + 0.5) * 512 - z) ** 2

            nearest = min(self.files, key=distance)
            if distance(nearest) * self.zoom**2 < 144:
                self.fit([nearest])
                self.changed.emit()
        if self.box:
            x, z = self.world(self.drag)
            a, b = self.world(e.position())
            action = (
                "remove"
                if right or e.modifiers() & Qt.AltModifier
                else "add"
                if e.modifiers() & Qt.ShiftModifier
                else "toggle"
            )
            self.pick.apply(
                self.pick.keys() if right else self.files,
                (x, z),
                (a, b),
                self.unit,
                action,
            )
            self.selection_coords = None
            self.changed.emit()
        self.drag = None
        self.unsetCursor()
        self.update()

    def markers(self, p, left, top, s, w, h, selected_only=False):
        # Aggregate distant regions into screen cells, no region content I/O.
        if self.coords is None:
            self.coords = (
                np.asarray(list(self.files), dtype=np.float64).reshape(-1, 2) + 0.5
            )
        if self.selection_coords is None:
            self.selection_coords = (
                np.asarray(list(self.selected), dtype=np.float64).reshape(-1, 2) + 0.5
            )
        cell = max(3, round(s))
        width, height = ceil(w / cell), ceil(h / cell)
        pixels = np.zeros((height, width, 4), np.uint8)
        for points, color in (
            (self.coords, (117, 186, 255, 255)),
            (self.selection_coords, (255, 191, 105, 255)),
        ):
            if selected_only and points is self.coords:
                continue
            a = (points[:, 0] - left / 512) * s / cell
            b = (points[:, 1] - top / 512) * s / cell
            inside = (a >= 0) & (a < width) & (b >= 0) & (b < height)
            pixels[b[inside].astype(int), a[inside].astype(int)] = color
        p.drawImage(
            QRectF(0, 0, width * cell, height * cell),
            QImage(pixels.data, width, height, QImage.Format_RGBA8888),
        )

    def paintEvent(self, event):
        with QPainter(self) as painter:
            self.draw(painter)

    def draw(self, p):
        p.fillRect(self.rect(), QColor(self.palette[0]))
        if self.geo_below:
            self.geo.draw(p, self)
        w, h = self.width(), self.height()
        s = self.zoom * 512
        left, top = self.world(QPointF())
        x0, z0 = floor(left / 512), floor(top / 512)
        x1, z1 = ceil(left / 512 + w / s), ceil(top / 512 + h / s)
        lod = 2 ** max(3, min(9, ceil(log2(s))))
        requests = []
        previews = []
        if s < max(6, (w * h / 3000) ** 0.5):
            self.markers(p, left, top, s, w, h)
            positions = ()
        elif (x1 - x0) * (z1 - z0) < len(self.files):
            positions = (
                (x, z)
                for x in range(x0, x1)
                for z in range(z0, z1)
                if (x, z) in self.files
            )
        else:
            positions = (k for k in self.files if x0 <= k[0] < x1 and z0 <= k[1] < z1)
        for pos in positions:
            x, z = pos
            a, b = (x - left / 512) * s, (z - top / 512) * s
            rect = QRectF(a, b, s, s)
            dist = (a + s / 2 - w / 2) ** 2 + (b + s / 2 - h / 2) ** 2
            key = (pos, None, lod)
            if key not in self.cache:
                requests.append((dist, key))
                alt = next(
                    (
                        (pos, None, res)
                        for res in (512, 256, 128, 64, 32, 16, 8)
                        if (pos, None, res) in self.cache
                    ),
                    None,
                )
            else:
                alt = key
            if alt:
                if not (self.geo_below and self.geo.source):
                    p.fillRect(rect, QColor(self.palette[1]))
                if pos in self.masks:
                    base = np.zeros((32, 32, 4), np.uint8)
                    base[self.masks[pos] > 0] = QColor(self.palette[2]).getRgb()
                    p.drawImage(rect, QImage(base.data, 32, 32, QImage.Format_RGBA8888))
                p.drawImage(rect, self.cache[alt])
                self.cache.move_to_end(alt)
            else:
                if pos in self.overview and key not in self.failed:
                    p.drawImage(rect, self.overview[pos])
                else:
                    if key not in self.failed:
                        previews.append(pos)
                    p.fillRect(
                        rect,
                        QColor(
                            self.palette[4] if key in self.failed else self.palette[3]
                        ),
                    )
            if self.detail and self.zoom >= max(4, w / 384, h / 384) and self.sources:
                for i in range(8):
                    for j in range(8):
                        r = QRectF(a + s * i / 8, b + s * j / 8, s / 8, s / 8)
                        if not r.intersects(QRectF(self.rect())):
                            continue
                        k = (pos, (i * 4, j * 4), 1024)
                        if k in self.cache:
                            p.drawImage(r, self.cache[k])
                            self.cache.move_to_end(k)
                        else:
                            requests.append(
                                (
                                    (r.center().x() - w / 2) ** 2
                                    + (r.center().y() - h / 2) ** 2,
                                    k,
                                )
                            )
            if self.overlay_peer is not None:
                other = self.overlay_peer.cache.get(key)
                if other is not None:
                    p.save()
                    if self.wipe:
                        p.setClipRect(QRectF(0, 0, w * self.mix, h))
                    else:
                        p.setOpacity(self.mix)
                    p.drawImage(rect, other)
                    p.restore()
            if self.labels and 112 < s < 2500:
                label = f"r.{x}.{z}"
                box = QRectF(0, 0, p.fontMetrics().horizontalAdvance(label) + 16, 24)
                box.moveCenter(rect.center())
                p.fillRect(box, QColor(13, 17, 26, 195))
                p.setPen(QColor("#edf3ff"))
                p.drawText(box, Qt.AlignCenter, label)
        self.previews = previews
        self.queue = [
            k
            for _, k in sorted(requests, key=lambda t: t[0], reverse=True)
            if k not in self.failed
        ]
        if not self.geo_below:
            self.geo.draw(p, self)
        if self.diffs:
            shades = [0, 0x9941C98A, 0x99E26374, 0x99F7A94B]
            if self.diff_filter:
                shades = [
                    c if i == self.diff_filter else 0 for i, c in enumerate(shades)
                ]
            visible = (
                ((x, z) for x in range(x0, x1) for z in range(z0, z1))
                if (x1 - x0) * (z1 - z0) < len(self.diffs)
                else self.diffs
            )
            for k in visible:
                if k not in self.diffs:
                    continue
                x, z = k
                if x0 <= x < x1 and z0 <= z < z1:
                    mask = QImage(self.diffs[k][0], 32, 32, 32, QImage.Format_Indexed8)
                    mask.setColorTable(shades)
                    p.drawImage(
                        QRectF((x - left / 512) * s, (z - top / 512) * s, s, s), mask
                    )

        # Always draw the selection last, including at 100% geographic opacity.
        def highlight(x, z, span):
            rect = QRectF(
                (x - left) * self.zoom,
                (z - top) * self.zoom,
                max(2, span * self.zoom),
                max(2, span * self.zoom),
            )
            if rect.intersects(QRectF(self.rect())):
                p.fillRect(rect, QColor(35, 128, 255, 108))
                p.setPen(QPen(QColor("#071c3b"), 3))
                p.drawRect(rect)
                p.setPen(QPen(QColor("#8fd6ff"), 1.5))
                p.drawRect(rect)

        if s < max(6, (w * h / 3000) ** 0.5):
            if self.selected:
                self.markers(p, left, top, s, w, h, True)
        else:
            visible = (
                ((x, z) for x in range(x0, x1) for z in range(z0, z1))
                if (x1 - x0) * (z1 - z0) < len(self.selected)
                else self.selected
            )
            for k in visible:
                if k in self.selected and x0 <= k[0] < x1 and z0 <= k[1] < z1:
                    highlight(k[0] * 512, k[1] * 512, 512)
        for (rx, rz), items in self.pick.parts.items():
            if not (x0 <= rx < x1 and z0 <= rz < z1):
                continue
            if s < 32:
                highlight(rx * 512, rz * 512, 512)
                continue
            for slot, mask in items.items():
                bx, bz = rx * 512 + slot % 32 * 16, rz * 512 + slot // 32 * 16
                if mask == FULL or self.zoom < 0.5:
                    highlight(bx, bz, 16)
                else:
                    while mask:
                        bit = mask & -mask
                        i = bit.bit_length() - 1
                        highlight(bx + i % 16, bz + i // 16, 1)
                        mask -= bit
        if self.geo.source:
            p.setPen(QColor("#ffffff"))
            p.fillRect(QRectF(0, h - 24, w, 24), QColor("#c0101419"))
            p.drawText(
                8, h - 7, self.geo.source.get("credit", "") + "  " + self.geo.error
            )
        for enabled, unit, color in [
            (self.chunks or (self.select and self.unit <= 16), s / 32, "#667087a4"),
            (self.blocks or (self.select and self.unit == 1), self.zoom, "#507087a4"),
            (self.grid, s, "#908ca5c3"),
        ]:
            if not enabled or unit < 10:
                continue
            p.setPen(QColor(color))
            for i in range(ceil(w / unit) + 1):
                u = round((-left * self.zoom) % unit + unit * i)
                p.drawLine(u, 0, u, h)
            for i in range(ceil(h / unit) + 1):
                v = round((-top * self.zoom) % unit + unit * i)
                p.drawLine(0, v, w, v)
        if not self.files and not self.geo.source:
            p.fillRect(self.rect(), QColor(16, 20, 25, 200))
            p.setPen(QColor("#a9c2e5"))
            p.drawText(self.rect(), Qt.AlignCenter, self.hint)
        if self.drag is not None and self.box:
            erase = self.pressed_button == Qt.RightButton
            p.setPen(QColor("#ff887c" if erase else "#61a2ff"))
            p.setBrush(QColor(255, 80, 70, 50) if erase else QColor(80, 154, 255, 45))
            p.drawRect(QRectF(self.drag, self.end).normalized())

        if self.vertices:
            points = QPolygonF(
                [
                    QPointF((x - left) * self.zoom, (z - top) * self.zoom)
                    for x, z in self.vertices
                ]
            )
            color = QColor("#ff887c" if self.subtract else "#79baff")
            p.setRenderHint(QPainter.Antialiasing)
            p.setPen(QPen(color, 2))
            fill = QColor(color)
            fill.setAlpha(45)
            p.setBrush(fill)
            preview_points = QPolygonF(points)
            if self.tip:
                x, z = self.tip
                preview_points.append(
                    QPointF((x - left) * self.zoom, (z - top) * self.zoom)
                )
            p.drawPolygon(preview_points)
            p.setBrush(color)
            for i, point in enumerate(points):
                radius = 5 if i == 0 else 3
                p.drawEllipse(point, radius, radius)
