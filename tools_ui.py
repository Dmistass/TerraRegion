import json
import math
import time
from functools import partial
from pathlib import Path

import numpy as np
from PySide6.QtCore import QEvent, Qt, QTimer
from PySide6.QtGui import QColor
from PySide6.QtWidgets import (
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
    QSpinBox,
    QTabWidget,
    QTreeWidget,
    QTreeWidgetItem,
    QVBoxLayout,
    QWidget,
)

import cache_store
import operations as op
from canvas import Map
from dimensions import datarange
from geo import OSM, terra
from preferences import valid_source
from render import state
from selection import FULL
from world import chunk, discover, header, index, occupied, unpack


def world_root(path):
    path = Path(path).resolve()
    if path.is_file():
        path = path.parent
    if path.name == "region":
        path = path.parent
    return op.root(path)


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
    threads = QSpinBox()
    threads.setRange(1, 32)
    layout.addRow(t("Потоки загрузки", "Download threads"), threads)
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
        threads.setValue(src.get("threads", 6))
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
            src["threads"] = threads.value()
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


def settings(win):
    t = win.t
    d = QDialog(win)
    d.setWindowTitle(t("Настройки", "Settings"))
    d.setMinimumWidth(530)
    box = QVBoxLayout(d)
    tabs = QTabWidget()
    box.addWidget(tabs)
    colors = QWidget()
    tabs.addTab(colors, t("Цвета", "Colors"))
    layout = QFormLayout(colors)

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
    textures = QWidget()
    tabs.addTab(textures, t("Текстуры", "Textures"))
    column = QVBoxLayout(textures)
    pack = QLabel()
    pack.setWordWrap(True)
    pack.setTextFormat(Qt.PlainText)
    pack.setTextInteractionFlags(Qt.TextSelectableByMouse)
    column.addWidget(pack)

    def refresh_pack():
        mode = (
            t("Выбрано вручную", "Custom")
            if win.custom_pack
            else t("Автоматически", "Automatic")
        )
        pack.setText(
            mode
            + "\n"
            + (
                "\n".join(map(str, win.map.sources))
                or t("Встроенная палитра", "Built-in palette")
            )
        )

    refresh_pack()

    def button(row, text, fn):
        b = QPushButton(text)
        row.addWidget(b)
        b.clicked.connect(lambda: fn())
        return b

    button(
        column,
        t("Выбрать JAR / ZIP", "Choose JAR / ZIP"),
        lambda: (win.resources(), refresh_pack()),
    )
    button(
        column,
        t("Автоподбор", "Automatic"),
        lambda: (win.set_sources(None), refresh_pack()),
    )
    column.addStretch()

    cache = QWidget()
    tabs.addTab(cache, t("Кэш", "Cache"))
    column = QVBoxLayout(cache)
    path = QLabel(str(win.cache_dir))
    path.setWordWrap(True)
    path.setTextFormat(Qt.PlainText)
    path.setTextInteractionFlags(Qt.TextSelectableByMouse)
    column.addWidget(path)
    row = QHBoxLayout()
    column.addLayout(row)
    labels = []
    titles = [
        t("Регионы Minecraft", "Minecraft regions"),
        t("Детальные текстуры", "Detailed textures"),
        t("Геокарта XYZ", "XYZ tiles"),
    ]

    def manage(remove=()):
        days = age.currentData()
        if remove:
            names = ", ".join(titles[i] for i in remove)
            if not ask(
                d,
                t("Очистить кэш?", "Clear cache?")
                + "\n"
                + names
                + " · "
                + age.currentText()
                + "\n"
                + str(win.cache_dir),
            ):
                return
        try:
            counts = run(
                win, d, lambda cb: cache_store.manage(win.cache_dir, cb, remove, days)
            )
            for label, (n, size) in zip(labels, counts):
                label.setText(f"{n:,}   ·   {size / 1048576:.1f} MiB")
            if 2 in remove:
                win.map.geo.reset_cache()
            if 0 in remove or 1 in remove:
                win.map.invalidate()
        except OSError as exc:
            QMessageBox.warning(d, "TerraRegion", str(exc))

    def folder(default=False):
        selected = (
            cache_store.DEFAULT
            if default
            else QFileDialog.getExistingDirectory(
                d, t("Папка кэша", "Cache directory"), str(win.cache_dir)
            )
        )
        if not selected:
            return
        try:
            win.cache_dir = cache_store.check(Path(selected))
        except OSError as exc:
            QMessageBox.warning(d, "TerraRegion", str(exc))
            return
        path.setText(str(win.cache_dir))
        win.prefs.data["cacheDir"] = "" if default else str(win.cache_dir)
        win.map.tile_dir = win.cache_dir / "tiles"
        win.map.invalidate()
        win.geo_config()
        win.map.geo.reset_cache()
        win.persist()
        manage()

    button(row, t("Выбрать папку", "Choose folder"), folder)
    button(row, t("По умолчанию", "Default"), lambda: folder(True))
    age = QComboBox()
    for days in (0, 7, 30, 90):
        age.addItem(
            t(f"Старше {days} дней", f"Older than {days} days")
            if days
            else t("За всё время", "All time"),
            days,
        )
    column.addWidget(age)
    for i, title in enumerate(titles):
        row = QHBoxLayout()
        column.addLayout(row)
        row.addWidget(QLabel(title))
        row.addStretch()
        label = QLabel("…")
        labels.append(label)
        row.addWidget(label)
        button(row, t("Очистить", "Clear"), partial(manage, (i,)))
    row = QHBoxLayout()
    column.addLayout(row)
    button(row, t("Обновить размер", "Refresh sizes"), manage)
    button(row, t("Очистить весь кэш", "Clear all caches"), lambda: manage((0, 1, 2)))
    info = QLabel(
        t(
            "Смена папки не переносит старый кэш. Открытая карта может заново создать видимые тайлы. История не удаляется.",
            "Changing folders leaves existing files in place. Visible tiles may be cached again. History is preserved.",
        )
    )
    info.setWordWrap(True)
    info.setObjectName("muted")
    column.addWidget(info)
    tabs.currentChanged.connect(lambda i: manage() if i == 2 else None)
    button(box, t("Закрыть", "Close"), d.accept)
    d.exec()
    d.deleteLater()


class Tools:
    def init_tools(self, side, button, check, heading):
        shades = self.prefs.data.get("shades")
        if (
            isinstance(shades, list)
            and len(shades) == 5
            and all(isinstance(s, str) and QColor.isValidColorName(s) for s in shades)
        ):
            self.map.palette = shades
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
        self.geo_info = QLabel()
        self.geo_info.setWordWrap(True)
        side.addWidget(self.geo_info)

    def right_panel(self, body, button, tr, label):
        pane = QWidget()
        pane.setFixedWidth(202)
        body.addWidget(pane)
        panel = QVBoxLayout(pane)
        panel.setContentsMargins(8, 0, 0, 4)
        panel.setSpacing(8)
        self.workflow = 0
        tr(label(panel, "", "heading"), "РЕЖИМ", "MODE")
        self.tabs = []
        for i, name in enumerate(["Finder", "Remover", "Merge"]):
            b = button(panel, name, name, partial(self.switch_mode, i))
            b.setCheckable(i != 2)
            self.tabs.append(b)
        tr(label(panel, "", "heading"), "ВЫДЕЛЕНИЕ", "SELECTION")
        self.selection = label(panel, "", "status")
        row = QHBoxLayout()
        panel.addLayout(row)
        button(row, "Показать", "Fit", self.fit_selection)
        button(row, "Снять", "Clear", lambda: self.choose(set()))
        tr(label(panel, "", "heading"), "ДЕЙСТВИЯ", "ACTIONS")
        self.find_buttons = [
            button(
                panel,
                "Копировать в папку",
                "Copy to folder",
                partial(self.files_action, "copy"),
            )
        ]
        self.find_buttons.append(
            button(
                panel,
                "Создать архив",
                "Create archive",
                partial(self.files_action, "archive"),
            )
        )
        self.remove_buttons = [
            button(
                panel,
                "Перенести в папку",
                "Move to folder",
                partial(self.files_action, "move"),
            ),
            button(
                panel,
                "Удалить навсегда",
                "Delete permanently",
                partial(self.files_action, "erase"),
            ),
        ]
        self.remove_buttons[1].setObjectName("danger")
        self.file_buttons = self.find_buttons + self.remove_buttons
        self.merge_target = None
        panel.addStretch()
        button(panel, "История", "History", self.history)
        self.help = label(panel, "", "muted")
        self.help.setWordWrap(True)
        self.tabs[0].setChecked(True)
        self.action_labels()

    def fit_selection(self):
        keys = self.map.pick.keys()
        if keys:
            self.map.fit(keys)

    def switch_mode(self, i):
        if i != 0 and self.folder and op.busy(self.world_path):
            self.action_labels()
            QMessageBox.warning(
                self,
                "TerraRegion",
                self.t(
                    "Мир занят. Доступен только Finder. Остановите сервер для редактирования.",
                    "World in use. Only Finder is available. Stop the server to edit.",
                ),
            )
            return
        if i == 2:
            self.backup()
            return
        if i != self.workflow:
            # Do not silently widen a partial selection in a destructive mode.
            if i == 1 and self.map.pick.parts or i == 0 and self.map.pick.counts()[2]:
                self.choose(set())
            self.workflow = i
        self.action_labels()
        self.tool.setChecked(True)
        self.tool_change()

    def action_labels(self):
        for i, b in enumerate(self.tabs):
            b.setChecked(i == self.workflow)
        for i, group in enumerate(
            [
                self.find_buttons,
                self.remove_buttons,
            ]
        ):
            for b in group:
                b.setVisible(i == self.workflow)
        unit = self.map.unit
        self.unit.blockSignals(True)
        self.unit.clear()
        labels = [
            self.t("Регионы", "Regions"),
            self.t("Чанки", "Chunks"),
            self.t("Блоки", "Blocks"),
        ]
        for n in range([2, 1, 3][self.workflow]):
            self.unit.addItem(labels[n], (512, 16, 1)[n])
        self.unit.setCurrentIndex(max(0, self.unit.findData(unit)))
        self.unit.blockSignals(False)
        self.unit_changed()

    def unit_changed(self, *args):
        if self.map.unit != self.unit.currentData():
            self.map.cancel_polygon()
        self.map.unit = self.unit.currentData()
        self.unit.setToolTip(
            self.t("Блоки выбираются по всей высоте", "Blocks include all heights")
            if self.map.unit == 1
            else self.unit.currentText()
        )
        self.map.update()

    def change_unit(self, *args):
        self.tool.setChecked(True)
        self.tool_change()

    def geo_config(self, *args):
        i = self.source.currentIndex()
        if i < 0:
            return

        self.map.geo.configure(
            dict(self.sources[i], _cache_dir=self.cache_dir / "geo")
            if self.geo_on.isChecked()
            else None
        )
        self.map.update()

    def opacity(self, v):
        self.map.geo.opacity = v / 100
        self.map.update()

    def edit_alias(self, root, parent):
        name, ok = QInputDialog.getText(
            parent,
            self.t("Псевдоним мира", "World alias"),
            str(root)
            + "\n"
            + self.t(
                "Оставьте пустым для имени папки", "Leave blank to use folder name"
            ),
            text=self.prefs.world_name(root),
        )
        if ok:
            self.prefs.set_alias(root, name)
            self.refresh()

    def selection_details(self):
        t = self.t
        pick = self.map.pick
        dialog = QDialog(self)
        dialog.setWindowTitle(t("Всё выделение", "Selection details"))
        dialog.resize(740, 520)
        layout = QVBoxLayout(dialog)
        tree = QTreeWidget()
        tree.setHeaderLabels(
            [t("Область", "Area"), "X", "Z", t("Столбцы", "Columns"), "MCA (MB)"]
        )
        tree.setColumnWidth(0, 200)
        layout.addWidget(tree)

        def add(parent, title, x, z, width, count, size="", children=None):
            def span(v):
                return str(v) if width == 1 else f"{v} … {v + width - 1}"

            item = QTreeWidgetItem(parent, [title, span(x), span(z), str(count), size])
            item.setData(0, Qt.UserRole, (x, z, width))
            if children is not None:
                item.children_data = children
                item.setChildIndicatorPolicy(QTreeWidgetItem.ShowIndicator)

        for k in sorted(pick.keys()):
            parts = pick.parts.get(k)
            count = sum(v.bit_count() for v in parts.values()) if parts else 512**2
            add(
                tree,
                op.filename(k),
                k[0] * 512,
                k[1] * 512,
                512,
                count,
                f"{self.map.files[k][1] / 1048576:.2f}",
                parts,
            )

        def expand(item):
            if item.childCount() or not hasattr(item, "children_data"):
                return
            x, z, width = item.data(0, Qt.UserRole)
            data = item.children_data
            if width == 512:
                for slot, v in sorted(data.items()):
                    cx, cz = x // 16 + slot % 32, z // 16 + slot // 32
                    add(
                        item,
                        f"{t('Чанк', 'Chunk')} {cx} {cz}",
                        cx * 16,
                        cz * 16,
                        16,
                        v.bit_count(),
                        children=v if v != FULL else None,
                    )
            else:
                for i in range(256):
                    if data & (1 << i):
                        add(item, "XZ", x + i % 16, z + i // 16, 1, 1)

        tree.itemExpanded.connect(expand)

        def focus():
            item = tree.currentItem()
            if item:
                x, z, width = item.data(0, Qt.UserRole)
                m = self.map
                m.x, m.z = x + width / 2, z + width / 2
                m.zoom = min(32, min(m.width(), m.height()) * 0.85 / width)
                m.update()
                dialog.accept()

        btn = QPushButton(t("Показать на карте", "Show on map"))
        btn.clicked.connect(focus)
        layout.addWidget(btn)
        dialog.exec()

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
        keys = self.map.pick.plan()
        if act in ("move", "erase") and (self.workflow != 1 or self.map.pick.parts):
            return
        if act in ("copy", "archive") and (
            self.workflow != 0 or self.map.pick.counts()[2]
        ):
            return
        if not keys:
            return QMessageBox.information(
                self, "TerraRegion", t("Выберите регионы", "Select regions")
            )
        try:
            d = self.directory()
            running = op.busy(d)
            if running and act not in ("copy", "archive"):
                raise RuntimeError(
                    t(
                        "Мир занят. Остановите сервер для редактирования.",
                        "World in use. Stop the server to edit.",
                    )
                )
            live = running
            dest = None
            fmt = ""
            if act == "archive":
                formats = ["zip", "rar", "tar.gz"]
                filters = [f"{ext.upper()} (*.{ext})" for ext in formats]
                name, selected = QFileDialog.getSaveFileName(
                    self,
                    t("Создать архив", "Create archive"),
                    str(Path(self.prefs.folder("archive")) / "TerraRegion"),
                    ";;".join(filters),
                    filters[self.prefs.number("archive", 0, 0, 2)],
                )
                if not name:
                    return
                idx = filters.index(selected) if selected in filters else 0
                fmt = formats[idx]
                for ext in formats:
                    if name.lower().endswith("." + ext):
                        name = name[: -(len(ext) + 1)]
                        break
                else:
                    if fmt == "tar.gz" and name.lower().endswith(".gz"):
                        name = name[:-3]
                dest = Path(name + "." + fmt)
                self.prefs.data["archive"] = idx
                self.prefs.remember("archive", dest.parent)
            elif act != "erase":
                name = QFileDialog.getExistingDirectory(
                    self,
                    t("Папка назначения", "Destination folder"),
                    self.prefs.folder(act),
                )
                if not name:
                    return
                self.prefs.remember(act, name)
                dest = Path(name) / time.strftime("TerraRegion-%Y%m%d-%H%M%S")
            title = {
                "copy": t("Копирование", "Copy"),
                "move": t("Перемещение", "Move"),
                "archive": fmt.upper(),
                "erase": t("Безвозвратное удаление", "Permanent deletion"),
            }[act]
            msg = f"{title} · {len(keys)}\n{d}\nregion + entities + poi + MCC"
            if dest:
                msg += f"\n→ {dest}"
            else:
                msg += "\n\n" + t(
                    "Действие безвозвратно. Эти регионы и связанные данные нельзя будет восстановить через историю. Удалить?",
                    "This cannot be undone. Selected regions and related data will be permanently deleted. Continue?",
                )
            if live:
                msg += "\n\n" + t(
                    "Мир занят. Finder скопирует сохранённые на диске данные и проверит каждый регион. Последние изменения в памяти сервера могут отсутствовать. Это не единый снимок мира.",
                    "World in use. Finder copies saved data and checks each region. Unsaved changes may be missing. This is not a point-in-time snapshot.",
                )
            if not ask(self, msg):
                return
            if act in ("move", "erase"):
                run(
                    self,
                    self,
                    lambda cb: (
                        op.remove(d, keys, dest, cb) if dest else op.erase(d, keys, cb)
                    ),
                )
                self.load_dim()
            else:
                run(
                    self,
                    self,
                    lambda cb: op.export(
                        d, keys, dest, fmt if act == "archive" else False, cb, live=live
                    ),
                )
            QMessageBox.information(
                self,
                "TerraRegion",
                t("Готово", "Done") + "\n" + str(dest or d),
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
            if info["state"] in ("preparing", "deleted", "erasing"):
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

    def merge_choice(self):
        t = self.t
        dlg = QDialog(self)
        dlg.setWindowTitle("Merge")
        layout = QVBoxLayout(dlg)
        layout.addWidget(QLabel(t("Что открыть справа?", "Open on the right")))
        for code, title in [
            (1, t("Папка мира", "World folder")),
            (2, t("Файл региона MCA", "Region file (MCA)")),
        ]:
            button = QPushButton(title)
            button.setMinimumWidth(270)
            button.clicked.connect(lambda checked=False, value=code: dlg.done(value))
            layout.addWidget(button)
        return dlg.exec()

    def choose_second(self, b):
        t = self.t
        choice = self.merge_choice()
        if not choice:
            return None
        if choice == 2:
            folder, _ = QFileDialog.getOpenFileName(
                self,
                t("Регион для Merge", "Region for Merge"),
                self.prefs.folder("mergeMca", self.prefs.folder("backup")),
                "Minecraft (r.*.*.mca)",
            )
        else:
            folder = QFileDialog.getExistingDirectory(
                self, t("Второй мир", "Second world"), self.prefs.folder("backup")
            )
        if not folder:
            return None
        folder = Path(folder).resolve()
        _, folders = discover(folder)
        name = next(iter(folders))
        if len(folders) > 1:
            name, ok = QInputDialog.getItem(
                self,
                "Merge",
                t("Измерение второго мира", "Second world dimension"),
                list(folders),
                0,
                False,
            )
            if not ok:
                return None
        region = folders[name]
        if choice == 1 and region.name != "region":
            raise ValueError(
                t("Нужна папка мира или region", "Select a world or region folder")
            )
        self.merge_sides(region, b)
        if choice == 2:
            self.prefs.remember("mergeMca", folder.parent)
        else:
            self.prefs.remember("backup", folder)
        return b, folder, name

    def merge_sides(self, region, b):
        a = region.resolve() if region.is_file() else region.parent.resolve()
        try:
            op.merge_pair(a, b)
        except ValueError as exc:
            raise ValueError(
                self.t(
                    "Выберите разные миры. Для двух файлов MCA нужны одинаковые координаты и разные папки с рельефом.",
                    "Choose different worlds. Two MCA files must have matching coordinates and separate terrain directories.",
                )
            ) from exc
        return a

    def backup(self):
        try:
            if self.job:
                raise ValueError(
                    self.t("Дождитесь индексации мира", "Wait for indexing to finish")
                )
            main = self.dim.currentData()
            b = main.resolve() if main and main.is_file() else self.directory()
            with op.locked(op.MergeSide(b).base):
                pass
            target = self.merge_target
            if not target or target[0] != b or not target[1].exists():
                target = self.choose_second(b)
            while target:
                _, folder, name = target
                version, folders = discover(folder)
                region = folders.get(name)
                if not region or not region.exists():
                    self.merge_target = None
                    target = self.choose_second(b)
                    continue
                a = self.merge_sides(region, b)
                with op.locked(op.MergeSide(a).base):
                    pass
                main_key = op.MergeSide(b).key
                scan = region
                if main_key is not None and region.is_dir():
                    scan = region / op.filename(main_key)
                files = run(
                    self,
                    self,
                    lambda cb, scan=scan: index(scan) if scan.exists() else {},
                )
                self.merge_target = target
                dialog = Backup(
                    self,
                    a,
                    b,
                    files,
                    version,
                    second_root=world_root(folder),
                )
                try:
                    result = dialog.exec()
                    if result == QDialog.Accepted:
                        camera = (dialog.lead.x, dialog.lead.z, dialog.lead.zoom)
                        self.load_dim()
                        self.saved_camera = camera
                finally:
                    dialog.clock.stop()
                    for m in dialog.maps:
                        stop_map(m)
                    dialog.deleteLater()
                if result != 2:
                    break
                target = dialog.next_target
        except Exception as e:  # noqa: BLE001
            self.merge_target = None
            QMessageBox.warning(self, "TerraRegion", str(e))


class Backup(QDialog):
    def __init__(self, owner, a, b, files, version, second_root=None):
        super().__init__(owner)
        self.owner = owner
        t = owner.t
        self.a, self.b = a, b
        left, right, self.kinds = op.merge_pair(a, b)
        self.sides = [left, right]
        self.scope = left.key or right.key
        self.setWindowTitle("Merge")
        self.resize(1240, 780)
        layout = QVBoxLayout(self)
        self.maps = [Map(), Map()]
        self.lead = self.maps[1]
        self.last = None
        top = QHBoxLayout()
        layout.addLayout(top)
        self.unit = QComboBox()
        self.unit.addItems(
            [
                t("Регионы", "Regions"),
                t("Чанки", "Chunks"),
                t("Блоки • весь Y", "Blocks • all Y"),
            ]
        )
        self.unit.setCurrentIndex([512, 16, 1].index(owner.map.unit))
        self.unit.currentIndexChanged.connect(self.toggle)
        top.addWidget(self.unit)
        self.poly = QPushButton(t("Полигон", "Polygon"))
        self.poly.setCheckable(True)
        self.poly.setChecked(owner.map.polygon_mode)
        self.poly.toggled.connect(self.polygon_change)
        top.addWidget(self.poly)
        change = QPushButton(t("Мир / MCA", "World / MCA"))
        change.clicked.connect(self.change_world)
        top.addWidget(change)
        self.pick = owner.map.pick.copy()
        main_files = owner.map.files
        if self.scope is not None:
            self.pick.regions.intersection_update({self.scope})
            self.pick.parts = {
                k: v for k, v in self.pick.parts.items() if k == self.scope
            }
            main_files = (
                {self.scope: main_files[self.scope]} if self.scope in main_files else {}
            )
            files = {self.scope: files[self.scope]} if self.scope in files else {}
            QTimer.singleShot(0, self, self.fit)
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
        self.slider.setEnabled(False)
        self.slider.valueChanged.connect(self.blend)
        top.addWidget(self.slider)
        fit = QPushButton(
            t("Регион", "Fit region")
            if self.scope is not None
            else t("Весь мир", "Fit world")
        )
        fit.clicked.connect(self.fit)
        top.addWidget(fit)
        clear = QPushButton(t("Снять", "Clear"))
        clear.clicked.connect(self.clear)
        top.addWidget(clear)
        self.only = QComboBox()
        self.only.addItems(
            [
                t("Все различия", "All changes"),
                "",
                "",
                t("Изменены", "Changed"),
            ]
        )
        self.only.currentIndexChanged.connect(self.filter_diff)
        self.only.setMinimumContentsLength(15)
        self.only.setSizeAdjustPolicy(QComboBox.AdjustToMinimumContentsLengthWithIcon)
        top.addWidget(self.only)
        self.summary = QLabel()
        top.addWidget(self.summary)
        row = QHBoxLayout()
        layout.addLayout(row, 1)
        self.panes = []
        self.roots = [
            second_root or world_root(a),
            getattr(owner, "world_path", None) or world_root(b),
        ]
        self.headers = []
        self.total_diff = None
        for i, (folder, table) in enumerate([(a, files), (b, main_files)]):
            pane = QWidget()
            self.panes.append(pane)
            col = QVBoxLayout(pane)
            # Keep source/destination indices independent of the visual order.
            row.insertWidget(0, pane, 1)
            header = QHBoxLayout()
            col.addLayout(header)
            label = QLabel()
            label.setObjectName("brand")
            label.setTextFormat(Qt.PlainText)
            label.setMinimumWidth(0)
            label.setWordWrap(True)
            self.headers.append(label)
            header.addWidget(label, 1)
            rename = QPushButton(t("Псевдоним", "Alias"))
            rename.clicked.connect(
                lambda checked=False, index=i: self.rename_world(index)
            )
            header.addWidget(rename)
            path_label = QLabel(f"{version if i == 0 else owner.version}   {folder}")
            path_label.setObjectName("muted")
            path_label.setTextFormat(Qt.PlainText)
            path_label.setWordWrap(True)
            path_label.setTextInteractionFlags(Qt.TextSelectableByMouse)
            col.addWidget(path_label)
            m = self.maps[i]
            col.addWidget(m, 1)
            m.files = table
            m.options = owner.map.options
            m.detail = owner.map.detail
            m.labels = owner.map.labels
            m.tile_dir = owner.map.tile_dir
            m.sources = owner.map.sources
            m.stamp = owner.map.stamp
            m.palette = owner.map.palette
            m.grid, m.chunks, m.blocks = (
                owner.map.grid,
                owner.map.chunks,
                owner.map.blocks,
            )
            m.select = True
            m.pick = self.pick
            m.unit = owner.map.unit
            m.polygon_mode = self.poly.isChecked()
            m.customContextMenuRequested.connect(
                lambda point, view=m: owner.context_menu(point, view)
            )
            m.changed.connect(self.selection_changed)
            m.x, m.z, m.zoom = owner.map.x, owner.map.z, owner.map.zoom
            m.installEventFilter(self)
        self.difference = QLabel()
        self.difference.setTextFormat(Qt.PlainText)
        self.difference.setWordWrap(True)
        layout.addWidget(self.difference)
        self.hint = QLabel()
        self.hint.setWordWrap(True)
        layout.addWidget(self.hint)
        self.polygon_change(self.poly.isChecked())
        row = QHBoxLayout()
        layout.addLayout(row)
        notice = QLabel(t("Полная замена выделения", "Replace entire selection"))
        notice.setToolTip(
            t(
                "Воздух и отсутствующие чанки очищают соответствующую часть назначения.",
                "Air and missing chunks clear the matching destination area.",
            )
        )
        row.addWidget(notice)
        compare = QPushButton(t("Сравнить", "Compare"))
        compare.clicked.connect(self.compare)
        row.addWidget(compare)
        self.transfers = [QPushButton(), QPushButton()]
        for i in (1, 0):
            btn = self.transfers[i]
            btn.setObjectName("primary")
            btn.setMinimumWidth(170)
            btn.setSizePolicy(
                btn.sizePolicy().Policy.Ignored, btn.sizePolicy().Policy.Fixed
            )
            btn.setAutoDefault(False)
            btn.clicked.connect(
                lambda checked=False, direction=i: self.restore(direction)
            )
            row.addWidget(btn, 1)
        for btn in self.findChildren(QPushButton):
            btn.setAutoDefault(False)
        self.update_names()
        self.clock = QTimer(self)
        self.clock.timeout.connect(self.sync)
        self.clock.start(24)
        self.selection_changed()

    def change_world(self):
        try:
            self.next_target = self.owner.choose_second(self.b)
            if self.next_target:
                self.done(2)
        except Exception as exc:  # noqa: BLE001
            QMessageBox.warning(self, "TerraRegion", str(exc))

    def rename_world(self, index):
        self.owner.edit_alias(self.roots[index], self)
        self.update_names()

    def update_names(self, *args):
        t = self.owner.t
        names = [self.owner.prefs.world_name(root) for root in self.roots]
        for i, side in enumerate(self.sides):
            if side.key is not None:
                names[i] = f"{names[i]} · {side.path.name}"
        if names[0].casefold() == names[1].casefold():
            names[0] += t(" (справа)", " (right)")
            names[1] += t(" (слева)", " (left)")
        for i, name in enumerate(names):
            self.headers[i].setText(name)
            self.only.setItemText(i + 1, t(f"Только {name}", f"{name} only"))
        self.names = names
        for i in range(2):
            btn = self.transfers[i]
            btn.setToolTip(f"{names[i]} → {names[1 - i]}")
            short = [n if len(n) <= 16 else n[:13] + "…" for n in names]
            btn.setText(f"{short[i]} → {short[1 - i]}".replace("&", "&&"))
        a, b = names
        legend = t(
            f"Зелёный • только {a}     Красный • только {b}     Оранжевый • изменено",
            f"Green • {a} only     Red • {b} only     Orange • changed",
        )
        if self.total_diff is not None:
            legend += f"     Σ {self.total_diff}"
        self.difference.setText(legend)

    def polygon_change(self, on):
        for m in self.maps:
            m.cancel_polygon()
            m.polygon_mode = on
        self.hint.setText(
            self.owner.t(
                "ЛКМ • вершина    Enter или двойной клик • замкнуть    Backspace • назад    Esc • отменить    Alt • вычесть"
                if on
                else "ЛКМ • выделить    ПКМ рамкой • снять    Средняя кнопка • двигать карту",
                "Click for vertices    Enter or double-click to close    Backspace to undo    Esc to cancel    Alt to subtract"
                if on
                else "Left drag to select    Right drag to subtract    Middle drag to pan",
            )
        )

    def eventFilter(self, obj, event):
        if event.type() in (QEvent.MouseButtonPress, QEvent.Wheel):
            self.lead = obj
        return False

    def fit(self):
        self.lead = self.maps[1]
        self.lead.fit([self.scope] if self.scope is not None else self.lead.files)
        self.sync()

    def selection_changed(self):
        for m in self.maps:
            m.selection_coords = None
            m.update()
        r, c, b = self.pick.counts()
        self.summary.setText(f"R {r}   C {c}   XZ {b}")
        keys = self.pick.keys()
        for i, btn in enumerate(self.transfers):
            btn.setEnabled(bool(keys) and all(k in self.maps[i].files for k in keys))

    def toggle(self, value):
        for m in self.maps:
            m.cancel_polygon()
            m.unit = (512, 16, 1)[value]
            m.update()

    def clear(self):
        self.pick.clear()
        for m in self.maps:
            m.cancel_polygon()
            m.diffs = {}
        self.selection_changed()

    def filter_diff(self, i):
        for m in self.maps:
            m.diff_filter = i
            m.update()

    def sync(self):
        b, a = self.maps
        for m in self.maps:
            if m.options != self.owner.map.options:
                m.options = self.owner.map.options
                m.invalidate()
        leader = self.lead
        other = b if leader == a else a
        pose = leader.x, leader.z, leader.zoom
        if pose != (other.x, other.z, other.zoom):
            other.x, other.z, other.zoom = pose
            other.update()
        if self.view.currentIndex() and b.cache and self.last != len(b.cache):
            self.last = len(b.cache)
            a.update()

    def blend(self, *args):
        b, a = self.maps
        self.slider.setEnabled(bool(self.view.currentIndex()))
        a.overlay_peer = b if self.view.currentIndex() else None
        a.mix = self.slider.value() / 100
        a.wipe = self.view.currentIndex() == 2
        a.update()

    def selection(self):
        return self.pick.plan()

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
                for i, reason in op.compare_region(*self.sides, self.kinds, k).items():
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
            self.total_diff = sum(n for _, n in diff.values())
            self.update_names()
        except Exception as exc:  # noqa: BLE001
            QMessageBox.warning(self, "TerraRegion", str(exc))

    def restore(self, direction):
        t = self.owner.t
        selected = self.selection()
        src, dest = (self.b, self.a) if direction else (self.a, self.b)
        masks = self.pick.columns()
        if not selected or not set(selected).issubset(self.maps[direction].files):
            QMessageBox.warning(
                self,
                "TerraRegion",
                t(
                    "Выберите регионы, имеющиеся в источнике",
                    "Select regions present in the source",
                ),
            )
            return
        source, target_side = self.sides[direction], self.sides[1 - direction]
        try:

            def plan(cb):
                added = removed = replaced = 0
                for j, (k, slots) in enumerate(selected.items()):
                    cb(j, len(selected))
                    l = set(occupied(source.file(k)))
                    target = target_side.file(k)
                    r = set(occupied(target)) if target.exists() else set()
                    if slots is not None:
                        l &= slots
                        r &= slots
                    added += len(l - r)
                    replaced += len(l & r)
                    removed += len((r - l) - masks.get(k, {}).keys())
                    replaced += len((r - l) & masks.get(k, {}).keys())
                return added, replaced, removed

            counts = run(self.owner, self, plan)
            dims = [datarange(side.terrain) for side in self.sides]
            if all(dims) and dims[0] != dims[1]:
                raise ValueError(f"Y {dims[0]} ≠ {dims[1]}")
            message = f"{self.names[direction]} → {self.names[1 - direction]}\n{src}\n→ {dest}\n"
            message += (
                t(
                    "Полная замена. Воздух и отсутствующие чанки очистят соответствующую часть выделения.",
                    "Full replacement. Air and missing chunks will clear the corresponding part of the selection.",
                )
                + "\n"
            )
            message += (
                t(
                    "Чанки • добавить / перезаписать / удалить",
                    "Chunks • add / overwrite / remove",
                )
                + "\n"
                + " / ".join(map(str, counts))
            )
            if self.kinds == op.KINDS:
                message += "\nregion + entities + poi + MCC\n"
            else:
                message += (
                    "\n"
                    + t(
                        "Отдельный MCA • только рельеф и MCC. Файлы entities и poi не изменятся.",
                        "Standalone MCA • terrain and MCC only. No changes to entities and POI files.",
                    )
                    + "\n"
                )
            message += t(
                "Оригиналы назначения будут сохранены. Проверьте версии, измерения и границы структур.",
                "Originals in the destination will be kept. Check versions, dimensions and structure boundaries.",
            )
            if self.pick.counts()[2]:
                message += f"\nXZ × {self.pick.counts()[2]}"
                message += "\n" + t(
                    "Столбцы X/Z переносятся по всей высоте вместе с воздухом. Мобы и биомы неполных чанков остаются на месте.",
                    "All heights, including air, will be copied. Partial chunks keep their mobs and biomes.",
                )
            if ask(self, message):
                run(
                    self.owner,
                    self,
                    lambda cb: op.restore(src, dest, selected, "exact", cb, masks),
                )
                self.accept()
        except Exception as exc:  # noqa: BLE001
            QMessageBox.warning(self, "TerraRegion", str(exc))
