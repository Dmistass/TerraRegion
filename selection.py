"""Sparse X/Z selection. Full regions are stored only once."""

from math import floor

from PySide6.QtCore import QRectF
from PySide6.QtGui import QPainterPath

FULL = (1 << 256) - 1


class Selection:
    def __init__(self):
        self.regions = set()
        self.parts = {}

    def clear(self):
        self.regions.clear()
        self.parts.clear()

    def copy(self):
        result = Selection()
        result.regions = self.regions.copy()
        result.parts = {k: v.copy() for k, v in self.parts.items()}
        return result

    def keys(self):
        return self.regions | self.parts.keys()

    def plan(self):
        return {
            **dict.fromkeys(self.regions),
            **{k: set(v) for k, v in self.parts.items()},
        }

    def columns(self):
        return {
            k: {i: mask for i, mask in v.items() if mask != FULL}
            for k, v in self.parts.items()
        }

    def counts(self):
        chunks = blocks = 0
        for items in self.parts.values():
            for mask in items.values():
                if mask == FULL:
                    chunks += 1
                else:
                    blocks += mask.bit_count()
        return len(self.regions), chunks, blocks

    def apply(self, files, start, end, unit, operation):
        # Rectangle inclusive at the chosen resolution.
        x0, x1 = sorted((floor(start[0] / unit), floor(end[0] / unit)))
        z0, z1 = sorted((floor(start[1] / unit), floor(end[1] / unit)))
        if operation == "toggle" and (x0, z0) != (x1, z1):
            operation = "add"
        x0, z0, x1, z1 = x0 * unit, z0 * unit, (x1 + 1) * unit - 1, (z1 + 1) * unit - 1
        rx0, rz0, rx1, rz1 = x0 // 512, z0 // 512, x1 // 512, z1 // 512
        keys = (
            files
            if len(files) < (rx1 - rx0 + 1) * (rz1 - rz0 + 1)
            else (
                (u, v)
                for u in range(rx0, rx1 + 1)
                for v in range(rz0, rz1 + 1)
                if (u, v) in files
            )
        )
        for k in keys:
            rx, rz = k
            if not (rx0 <= rx <= rx1 and rz0 <= rz <= rz1):
                continue
            l, r = max(0, x0 - rx * 512), min(511, x1 - rx * 512)
            t, b = max(0, z0 - rz * 512), min(511, z1 - rz * 512)
            if (l, t, r, b) == (0, 0, 511, 511):
                self.parts.pop(k, None)
                if operation == "remove" or (
                    operation == "toggle" and k in self.regions
                ):
                    self.regions.discard(k)
                else:
                    self.regions.add(k)
                continue
            if k in self.regions:
                if operation == "add":
                    continue
                self.regions.remove(k)
                self.parts[k] = dict.fromkeys(range(1024), FULL)
            items = self.parts.setdefault(k, {})
            for cz in range(t // 16, b // 16 + 1):
                for cx in range(l // 16, r // 16 + 1):
                    i = cz * 32 + cx
                    first, last = max(0, l - 16 * cx), min(15, r - 16 * cx)
                    row = ((1 << (last - first + 1)) - 1) << first
                    mask = sum(
                        row << (16 * j)
                        for j in range(max(0, t - 16 * cz), min(15, b - 16 * cz) + 1)
                    )
                    original = items.get(i, 0)
                    erase = operation == "remove" or (
                        operation == "toggle" and (original & mask) == mask
                    )
                    new = original & ~mask if erase else original | mask
                    if new:
                        items[i] = new
                    else:
                        items.pop(i, None)
            if not items:
                self.parts.pop(k)
            elif len(items) == 1024 and all(v == FULL for v in items.values()):
                self.parts.pop(k)
                self.regions.add(k)

    def polygon(self, files, vertices, unit, operation):
        """Subdivide only boundary regions. A shared edge alone has zero area."""
        if len(set(vertices)) < 3:
            return
        path = QPainterPath()
        path.moveTo(*vertices[0])
        for point in vertices[1:]:
            path.lineTo(*point)
        path.closeSubpath()
        path = path.simplified()
        bounds = path.boundingRect()
        if bounds.isEmpty():
            return

        def visit(x, z, size):
            rect = QRectF(x, z, size, size)
            if not path.intersects(rect):
                return
            if not path.contains(rect):
                if size > unit:
                    half = size // 2
                    for dx in (0, half):
                        for dz in (0, half):
                            visit(x + dx, z + dz, half)
                    return
                cell = QPainterPath()
                cell.addRect(rect)
                if path.intersected(cell).simplified().isEmpty():
                    return
            self.apply(region, (x, z), (x + size - 1, z + size - 1), unit, operation)

        for key in files:
            x, z = key[0] * 512, key[1] * 512
            if bounds.intersects(QRectF(x, z, 512, 512)):
                region = (key,)
                visit(x, z, 512)
