import json
import math
import time
from functools import partial
from pathlib import Path

import numpy as np
from PySide6.QtCore import QEvent, Qt, QTimer
from PySide6.QtGui import QColor
from PySide6.QtWidgets import (
    QCheckBox,
    QColorDialog,
    QComboBox,
    QDialog,
    QFileDialog,
    QFormLayout,
    QHBoxLayout,
    QInputDialog,
    QLabel,
    QLineEdit,
    QListWidget,
    QMessageBox,
    QProgressDialog,
    QPushButton,
    QSlider,
    QVBoxLayout,
    QWidget,
)

import operations as op
from canvas import Map
from dimensions import datarange
from geo import OSM, terra
from preferences import valid_source
from render import state
from world import chunk, discover, header, index, occupied, unpack


def inspect_slot(p, x, z):
    try:
        with p.open("rb") as f:
            table = header(f)
            slots = tuple(map(int, np.flatnonzero(table)))
            i = (z % 32) * 32 + x % 32
            if i not in slots:
                return slots, 0
            c = chunk(f, int(table[i]), x, z)
            if "sections" not in c:
                return slots, 3
            for s in c["sections"]:
                data = s.get("block_states")
                if not data:
                    continue
                solid = np.array(
                    [
                        state(it)[0]
                        not in (
                            "minecraft:air",
                            "minecraft:cave_air",
                            "minecraft:void_air",
                        )
                        for it in data["palette"]
                    ]
                )
                if solid.any() and solid[unpack(data)].any():
                    return slots, 2
            return slots, 1
    except Exception:  # noqa: BLE001
        return locals().get("slots", ()), 3


def stop_map(m):
    m.timer.stop()
    for pool in (m.geo.pool, m.preview_pool, m.pool):
        pool.shutdown(wait=False, cancel_futures=True)


def ask(parent, text):
    return (
        QMessageBox.question(
            parent,
            "TerraRegion",
            text,
            QMessageBox.Yes | QMessageBox.No,
            QMessageBox.No,
        )
        == QMessageBox.Yes
    )


def run(owner, parent, func):
    t = owner.t
    box = QProgressDialog(
        t("Подготовка…", "Preparing…"), t("Отмена", "Cancel"), 0, 0, parent
    )
    box.setWindowTitle("TerraRegion")
    box.setMinimumDuration(0)
    box.setAutoClose(False)
    box.setAutoReset(False)
    box.setMinimumWidth(410)
    status = [(0, 0)]
    cancelled = [False]

    def progress(i, n):
        if cancelled[0]:
            raise InterruptedError(t("Отменено", "Cancelled"))
        status[0] = (i, n)

    job = owner.io.submit(func, progress)
    timer = QTimer(box)

    def tick():
        i, n = status[0]
        if n:
            box.setMaximum(n)
            box.setValue(i)
            box.setLabelText(f"{i} / {n}")
        if job.done():
            box.accept()

    timer.timeout.connect(tick)
    timer.start(70)
    box.exec()
    if not job.done():
        cancelled[0] = True
        box.setCancelButton(None)
        box.setLabelText(t("Завершение текущего шага…", "Finishing current step…"))
        box.exec()
    timer.stop()
    return job.result()


def source_dialog(win):
    t = win.t
    dialog = QDialog(win)
    dialog.setWindowTitle(t("Источники карт", "Map sources"))
    dialog.resize(600, 400)
    layout = QFormLayout(dialog)
    pick = QComboBox()
    layout.addRow(t("Сохранённые", "Saved"), pick)
    fields = {}
    for k, caption in [
        ("name", t("Название", "Name")),
        ("url", "XYZ / TMS / QuadKey / MBTiles"),
        ("min", "Min zoom"),
        ("max", "Max zoom"),
        ("size", "256 / 512"),
        ("dx", "Δ X"),
        ("dz", "Δ Z"),
        ("credit", t("Атрибуция", "Attribution")),
        ("headers", "HTTP headers (JSON)"),
    ]:
        fields[k] = QLineEdit()
        layout.addRow(caption, fields[k])
    fields["url"].setPlaceholderText(
        "https://…/{z}/{x}/{y}.png   ·   {-y}   ·   {quadkey}   ·   {s}"
    )
    layout.addRow(
        QLabel(
            t(
                "URL и заголовки хранятся локально в открытом виде.",
                "URLs and headers are stored locally in plain text.",
            )
        )
    )

    def choose(i):
        src = (
            win.sources[i]
            if 0 <= i < len(win.sources)
            else dict(OSM, name="", url="", credit="")
        )
        for k, f in fields.items():
            f.setText(
                json.dumps(src.get(k, {})) if k == "headers" else str(src.get(k, 0))
            )

    pick.addItems(
        [s["name"] for s in win.sources] + [t("Новый источник", "New source")]
    )
    pick.currentIndexChanged.connect(choose)
    pick.setCurrentIndex(win.source.currentIndex())
    choose(pick.currentIndex())
    row = QHBoxLayout()
    layout.addRow(row)

    def save():
        try:
            src = {k: f.text().strip() for k, f in fields.items()}
            for k in ["min", "max", "dx", "dz", "size"]:
                src[k] = int(src[k])
            src["headers"] = json.loads(src["headers"] or "{}")
            if (
                not isinstance(src["headers"], dict)
                or not all(isinstance(v, str) for v in src["headers"].values())
                or not src["name"]
                or not src["url"]
                or not 0 <= src["min"] <= src["max"] <= 24
                or src["size"] not in (256, 512)
            ):
                raise ValueError(t("Проверьте поля", "Check the fields"))
            i = pick.currentIndex()
            if i == len(win.sources):
                win.sources.append(src)
            else:
                win.sources[i] = src
            finish(i)
        except ValueError as exc:
            QMessageBox.warning(dialog, "TerraRegion", str(exc))

    def finish(i):

        win.source.clear()
        win.source.addItems([s["name"] for s in win.sources])
        win.source.setCurrentIndex(i)
        win.geo_config()
        dialog.accept()

    def delete():
        if pick.currentIndex() < len(win.sources) and len(win.sources) > 1:
            win.sources.pop(pick.currentIndex())
            finish(0)

    for title, callback in [
        (t("Удалить", "Delete"), delete),
        (t("Сохранить", "Save"), save),
    ]:
        btn = QPushButton(title)
        row.addWidget(btn)
        btn.clicked.connect(callback)
    dialog.exec()


def theme(win):
    t = win.t
    d = QDialog(win)
    d.setWindowTitle(t("Оттенки карты", "Map colors"))
    layout = QFormLayout(d)

    def change(i, b, checked=False):
        color = QColorDialog.getColor(QColor(win.map.palette[i]), d)
        if color.isValid():
            win.map.palette[i] = color.name()
            b.setText(color.name())
            win.map.update()
            win.persist()

    for i, label in enumerate(
        [
            t("Фон", "Background"),
            t("Нет чанка", "Missing"),
            t("Воздух", "Air"),
            t("Загрузка", "Loading"),
            t("Ошибка", "Error"),
        ]
    ):
        b = QPushButton(win.map.palette[i])
        layout.addRow(label, b)
        b.clicked.connect(partial(change, i, b))
    d.exec()


class Tools:
    def init_tools(self, side, button, check, heading):
        shades = self.prefs.data.get("shades")
        if (
            isinstance(shades, list)
            and len(shades) == 5
            and all(isinstance(s, str) and QColor.isValidColorName(s) for s in shades)
        ):
            self.map.palette = shades
        row = QHBoxLayout()
        side.addLayout(row)
        for act, ru, en in [
            ("copy", "Копия", "Copy"),
            ("zip", "ZIP", "ZIP"),
            ("move", "Перенос", "Move"),
        ]:
            button(row, ru, en, partial(self.files_action, act))
        row = QHBoxLayout()
        side.addLayout(row)
        button(row, "В корзину", "Trash", partial(self.files_action, "trash"))
        button(row, "История", "History", self.history)
        button(side, "Сравнить и восстановить", "Compare and restore", self.backup)
        heading("ГЕОКАРТА", "GEO MAP")
        sources = self.prefs.data.get("sources")
        self.sources = (
            [src for src in sources if valid_source(src)]
            if isinstance(sources, list)
            else []
        ) or [OSM]
        self.source = QComboBox()
        self.source.setMinimumContentsLength(8)
        self.source.setSizeAdjustPolicy(QComboBox.AdjustToMinimumContentsLengthWithIcon)
        self.source.addItems([s["name"] for s in self.sources])
        self.source.setCurrentIndex(
            self.prefs.number("lastSource", 0, 0, len(self.sources) - 1)
        )
        self.geo_on = check("Показать карту", "Show map", False, self.geo_config)
        side.addWidget(self.source)
        self.source.currentIndexChanged.connect(self.geo_config)
        button(side, "Источники XYZ", "XYZ sources", lambda: source_dialog(self))
        alpha = QSlider(Qt.Horizontal)
        alpha.setRange(0, 100)
        self.alpha = alpha
        alpha.setValue(50)
        alpha.valueChanged.connect(self.opacity)
        side.addWidget(alpha)
        self.below = check(
            "Под Minecraft",
            "Below Minecraft",
            False,
            lambda on: self.layer("geo_below", on),
        )
        button(side, "Широта и долгота", "Latitude and longitude", self.geo_jump)
        button(side, "Цвета карты", "Map colors", lambda: theme(self))
        self.geo_info = QLabel()
        self.geo_info.setWordWrap(True)
        side.addWidget(self.geo_info)

    def geo_config(self, *args):
        i = self.source.currentIndex()
        if i < 0:
            return

        self.map.geo.configure(self.sources[i] if self.geo_on.isChecked() else None)
        self.map.update()

    def opacity(self, v):
        self.map.geo.opacity = v / 100
        self.map.update()

    def geo_jump(self):
        value, ok = QInputDialog.getText(
            self, "TerraRegion", self.t("Широта, долгота", "Latitude, longitude")
        )
        if ok:
            self.search.setText("geo " + value)
            self.jump()

    def locate(self, value):
        try:
            lat, lon = map(float, value.replace(",", " ").split())
            x, z = terra.from_geo(lat, lon)
            src = self.sources[self.source.currentIndex()]
            x += src.get("dx", 0)
            z += src.get("dz", 0)
            if not math.isfinite(x + z):
                raise ValueError
            self.map.x, self.map.z = x, z
            self.map.zoom = max(0.8, self.map.zoom)
            self.map.update()
            self.inspect(math.floor(x), math.floor(z))
        except (ValueError, ArithmeticError, IndexError):
            QMessageBox.warning(
                self,
                "TerraRegion",
                self.t("Недопустимые координаты", "Invalid coordinates"),
            )

    def directory(self):
        p = self.dim.currentData()
        if not p:
            raise ValueError(self.t("Откройте мир", "Open a world"))
        p = p.parent if p.is_file() else p
        if p.name != "region":
            raise ValueError(
                self.t(
                    "Нужна стандартная папка region",
                    "A standard region directory is required",
                )
            )
        return p.parent.resolve()

    def files_action(self, act):
        t = self.t
        keys = set(self.map.selected)
        if not keys:
            return QMessageBox.information(
                self, "TerraRegion", t("Выберите регионы", "Select regions")
            )
        try:
            d = self.directory()
            dest = None
            if act != "trash":
                if act == "zip":
                    name, _ = QFileDialog.getSaveFileName(
                        self,
                        "ZIP",
                        str(Path(self.prefs.folder("zip")) / "TerraRegion.zip"),
                        "ZIP (*.zip)",
                    )
                    if not name:
                        return
                    dest = Path(name)
                    self.prefs.remember("zip", dest.parent)
                else:
                    name = QFileDialog.getExistingDirectory(
                        self,
                        t(
                            "Родительская папка для экспорта",
                            "Parent folder for export",
                        ),
                        self.prefs.folder(act),
                    )
                    if not name:
                        return
                    self.prefs.remember(act, name)
                    dest = Path(name) / time.strftime("TerraRegion-%Y%m%d-%H%M%S")
            title = {
                "copy": t("Копирование", "Copy"),
                "move": t("Перемещение", "Move"),
                "trash": t("Перемещение в корзину", "Trash"),
                "zip": "ZIP",
            }[act]
            msg = f"{title} · {len(keys)}\n{d}\n→ {dest or d / '.terra-history'}\nregion + entities + poi + MCC"
            if not ask(self, msg):
                return
            if act in ("move", "trash"):
                run(self, self, lambda cb: op.remove(d, keys, dest, cb))
                self.load_dim()
            else:
                run(self, self, lambda cb: op.export(d, keys, dest, act == "zip", cb))
            QMessageBox.information(
                self,
                "TerraRegion",
                t("Готово", "Done") + "\n" + str(dest or d / ".terra-history"),
            )
        except Exception as e:  # noqa: BLE001
            QMessageBox.warning(self, "TerraRegion", str(e))

    def history(self):
        d = QDialog(self)
        d.resize(750, 420)
        t = self.t
        d.setWindowTitle(t("История изменений", "Change history"))
        box = QVBoxLayout(d)
        box.addWidget(
            QLabel(
                t(
                    "Отмена переноса возвращает исходники и сохраняет экспорт.",
                    "Undo move restores the originals and keeps the export.",
                )
            )
        )
        items = QListWidget()
        box.addWidget(items)
        paths = []
        for path in sorted(op.ROOT.glob("*.json"), reverse=True):
            info = op.load(path)
            if info["state"] == "preparing":
                continue
            paths.append(path)
            items.addItem(
                f"{path.stem[:15]}   {info['action']} · {info['state']}   {info['world']}"
            )
        items.setCurrentRow(0)
        undo = QPushButton(t("Откатить выбранное изменение", "Undo selected change"))
        box.addWidget(undo)

        def revert():
            if items.currentRow() < 0:
                return
            path = paths[items.currentRow()]
            if ask(
                d,
                t("Вернуть сохранённые файлы?", "Restore previous files?")
                + "\n"
                + op.load(path)["world"],
            ):
                try:
                    run(self, d, lambda cb: op.rollback(path))
                    d.accept()
                    self.load_dim()
                except Exception as exc:  # noqa: BLE001
                    QMessageBox.warning(d, "TerraRegion", str(exc))

        undo.clicked.connect(revert)
        d.exec()

    def backup(self):
        t = self.t
        try:
            b = self.directory()
            folder = QFileDialog.getExistingDirectory(
                self,
                t(
                    "Источник A • мир или папка экспорта",
                    "Source A • world or export folder",
                ),
                self.prefs.folder("backup"),
            )
            if not folder:
                return
            self.prefs.remember("backup", folder)
            version, folders = discover(folder)
            name = next(iter(folders))
            if len(folders) > 1:
                name, ok = QInputDialog.getItem(
                    self,
                    "TerraRegion",
                    t("Измерение A", "Dimension A"),
                    list(folders),
                    0,
                    False,
                )
                if not ok:
                    return
            region = folders[name]
            a = region.parent.resolve()
            if region.name != "region" or a == b:
                raise ValueError(str(region))
            files = run(self, self, lambda cb: index(region))
            if not files:
                raise ValueError(t("Нет регионов", "No regions"))
            dialog = Backup(self, a, b, files, version)
            try:
                if dialog.exec():
                    self.load_dim()
            finally:
                dialog.clock.stop()
                for m in dialog.maps:
                    stop_map(m)
        except Exception as e:  # noqa: BLE001
            QMessageBox.warning(self, "TerraRegion", str(e))


class Backup(QDialog):
    def __init__(self, owner, a, b, files, version):
        super().__init__(owner)
        self.owner = owner
        t = owner.t
        self.a, self.b = a, b
        self.setWindowTitle(t("Восстановление A → B", "Restore A → B"))
        self.resize(1240, 780)
        layout = QVBoxLayout(self)
        self.maps = [Map(), Map()]
        self.lead = self.maps[0]
        self.last = None
        top = QHBoxLayout()
        layout.addLayout(top)
        self.chunks = QCheckBox(t("Выбирать чанки", "Select chunks"))
        self.chunks.toggled.connect(self.toggle)
        top.addWidget(self.chunks)
        self.view = QComboBox()
        self.view.addItems(
            [
                t("Рядом", "Side by side"),
                t("Наложение", "Overlay"),
                t("Шторка", "Swipe"),
            ]
        )
        self.view.currentIndexChanged.connect(self.blend)
        top.addWidget(self.view)
        self.slider = QSlider(Qt.Horizontal)
        self.slider.setRange(0, 100)
        self.slider.setValue(50)
        self.slider.valueChanged.connect(self.blend)
        top.addWidget(self.slider)
        fit = QPushButton(t("Показать A", "Fit A"))
        fit.clicked.connect(self.fit)
        top.addWidget(fit)
        clear = QPushButton(t("Снять", "Clear"))
        clear.clicked.connect(self.clear)
        top.addWidget(clear)
        self.only = QComboBox()
        self.only.addItems(
            [
                t("Все различия", "All changes"),
                t("Только A", "A only"),
                t("Только B", "B only"),
                t("Изменены", "Changed"),
            ]
        )
        self.only.currentIndexChanged.connect(self.filter_diff)
        top.addWidget(self.only)
        self.summary = QLabel()
        top.addWidget(self.summary)
        row = QHBoxLayout()
        layout.addLayout(row, 1)
        self.panes = []
        for i, (folder, table) in enumerate([(a, files), (b, owner.map.files)]):
            pane = QWidget()
            self.panes.append(pane)
            col = QVBoxLayout(pane)
            row.addWidget(pane, 1)
            label = QLabel(
                f"{'AB'[i]} · {version if i == 0 else owner.version}   {folder}"
            )
            label.setWordWrap(True)
            col.addWidget(label)
            m = self.maps[i]
            col.addWidget(m, 1)
            m.files = table
            m.sources = owner.map.sources
            m.stamp = owner.map.stamp
            m.palette = owner.map.palette
            m.select = True
            m.selected = owner.map.selected.intersection(files)
            m.x, m.z, m.zoom = owner.map.x, owner.map.z, owner.map.zoom
            m.installEventFilter(self)
        self.difference = QLabel(
            t(
                "Зелёный • только A     Красный • только B     Оранжевый • изменено",
                "Green • A only     Red • B only     Orange • changed",
            )
        )
        layout.addWidget(self.difference)
        layout.addWidget(
            QLabel(
                t(
                    "ЛКМ • выбор в A или B     Средняя кнопка • перемещение     Alt • убрать из выбора",
                    "Click or drag on A or B to select    Middle button to pan    Alt to subtract",
                )
            )
        )
        row = QHBoxLayout()
        layout.addLayout(row)
        self.mode = QComboBox()
        self.mode.addItems(
            [
                t("Объединить • заменить существующие", "Merge • overwrite existing"),
                t("Только отсутствующие", "Only missing"),
                t(
                    "Точная копия • удалять отсутствующие в A",
                    "Exact • delete if absent in A",
                ),
            ]
        )
        row.addWidget(self.mode)
        for label, callback in [
            (t("Сравнить", "Compare"), self.compare),
            (t("Восстановить A → B", "Restore A → B"), self.restore),
        ]:
            btn = QPushButton(label)
            btn.clicked.connect(callback)
            row.addWidget(btn)
        self.clock = QTimer(self)
        self.clock.timeout.connect(self.sync)
        self.clock.start(24)

    def eventFilter(self, obj, event):
        if event.type() in (QEvent.MouseButtonPress, QEvent.Wheel):
            self.lead = obj
        return False

    def fit(self):
        self.lead = self.maps[0]
        self.lead.fit(self.lead.files)

    def toggle(self, value):
        self.clear()
        for m in self.maps:
            m.chunk_mode = m.chunks = value

    def clear(self):
        for m in self.maps:
            m.selected = set()
            m.selection_coords = None
            m.slots = set()
            m.diffs = {}
            m.update()

    def filter_diff(self, i):
        for m in self.maps:
            m.diff_filter = i
            m.update()

    def sync(self):
        a, b = self.maps
        leader = self.lead
        other = b if leader == a else a
        pose = leader.x, leader.z, leader.zoom
        if pose != (other.x, other.z, other.zoom):
            other.x, other.z, other.zoom = pose
            other.update()
        if leader.selected != other.selected or leader.slots != other.slots:
            other.selected = leader.selected.copy()
            other.selection_coords = None
            other.slots = leader.slots.copy()
            other.update()
        self.summary.setText(
            self.owner.t("Выбрано ", "Selected ")
            + str(len(leader.slots if leader.chunk_mode else leader.selected))
        )
        if self.view.currentIndex() and b.cache and self.last != len(b.cache):
            self.last = len(b.cache)
            a.update()

    def blend(self, *args):
        a, b = self.maps
        a.overlay_peer = b if self.view.currentIndex() else None
        a.mix = self.slider.value() / 100
        a.wipe = self.view.currentIndex() == 2
        a.update()

    def selection(self):
        m = self.lead
        if not m.chunk_mode:
            return dict.fromkeys(m.selected)
        result = {}
        for x, z in m.slots:
            result.setdefault((x // 32, z // 32), set()).add((z % 32) * 32 + x % 32)
        return result

    def compare(self):
        select = self.selection()
        keys = set(select) or set(self.maps[0].files) | set(self.maps[1].files)
        t = self.owner.t
        if len(keys) > 200 and not ask(
            self,
            t("Прочитать все выбранные регионы?", "Read all selected regions?")
            + f" ({len(keys)})",
        ):
            return

        def worker(cb):
            result = {}
            for j, k in enumerate(sorted(keys)):
                cb(j, len(keys))
                values = bytearray(1024)
                for i, reason in op.compare(self.a, self.b, k).items():
                    if select.get(k) is None or i in select[k]:
                        values[i] = {"add": 1, "remove": 2, "change": 3}[reason]
                count = 1024 - values.count(0)
                if count:
                    result[k] = (bytes(values), count)
            return result

        try:
            diff = run(self.owner, self, worker)
            for m in self.maps:
                m.diffs = diff
                m.update()
            self.difference.setText(
                t(
                    "Зелёный • только A    Красный • только B    Оранжевый • изменено",
                    "Green • A only    Red • B only    Orange • changed",
                )
                + f"     Σ {sum(n for _, n in diff.values())}"
            )
        except Exception as exc:  # noqa: BLE001
            QMessageBox.warning(self, "TerraRegion", str(exc))

    def restore(self):
        t = self.owner.t
        selected = self.selection()
        if not selected or not set(selected).issubset(self.maps[0].files):
            QMessageBox.warning(
                self,
                "TerraRegion",
                t("Выберите регионы, имеющиеся в A", "Select regions present in A"),
            )
            return
        mode = ["merge", "missing", "exact"][self.mode.currentIndex()]
        try:

            def plan(cb):
                added = removed = replaced = 0
                for j, (k, slots) in enumerate(selected.items()):
                    cb(j, len(selected))
                    l = set(occupied(self.a / "region" / op.filename(k)))
                    target = self.b / "region" / op.filename(k)
                    r = set(occupied(target)) if target.exists() else set()
                    if slots is not None:
                        l &= slots
                        r &= slots
                    added += len(l - r)
                    if mode != "missing":
                        replaced += len(l & r)
                    if mode == "exact":
                        removed += len(r - l)
                return added, replaced, removed

            counts = run(self.owner, self, plan)
            dims = [datarange(p / "region") for p in (self.a, self.b)]
            if all(dims) and dims[0] != dims[1]:
                raise ValueError(f"Y {dims[0]} ≠ {dims[1]}")
            message = f"A   {self.a}\nB   {self.b}\n{self.mode.currentText()}\n"
            message += (
                t(
                    "Чанки • добавить / перезаписать / удалить",
                    "Chunks • add / overwrite / remove",
                )
                + "\n"
                + " / ".join(map(str, counts))
            )
            message += "\nregion + entities + poi + MCC\n" + t(
                "Оригиналы B будут сохранены. Проверьте версии, измерения и границы структур.",
                "Originals in B will be kept. Check versions, dimensions and structure boundaries.",
            )
            if ask(self, message):
                run(
                    self.owner,
                    self,
                    lambda cb: op.restore(self.a, self.b, selected, mode, cb),
                )
                self.accept()
        except Exception as exc:  # noqa: BLE001
            QMessageBox.warning(self, "TerraRegion", str(exc))
