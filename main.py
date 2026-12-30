import math
import multiprocessing
import sys
from concurrent.futures import ThreadPoolExecutor
from math import floor
from pathlib import Path

from PySide6.QtCore import Qt, QTimer
from PySide6.QtGui import QShortcut
from PySide6.QtWidgets import (
    QApplication,
    QCheckBox,
    QComboBox,
    QDialog,
    QFileDialog,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QListWidget,
    QMenu,
    QMessageBox,
    QPushButton,
    QScrollArea,
    QSpinBox,
    QVBoxLayout,
    QWidget,
)

import cache_store
from canvas import Map
from coordinates import parse
from dimensions import scan_dimension
from geo import terra
from preferences import Preferences, location
from render import surface, terra_native
from textures import MC, automatic
from tools_ui import Tools, inspect_slot, settings, stop_map, world_root
from world import chunk, discover, header, occupied

STYLE = """
QPushButton#danger{background:#562834;color:#ffb5bd;border:1px solid #924459;}
QPushButton#danger:hover{background:#793142;}
QTabWidget::pane{border:1px solid #354153;border-radius:6px;}
QTabBar::tab{background:#232c39;color:#adbbcf;padding:8px 18px;margin-right:4px;border-top-left-radius:5px;border-top-right-radius:5px;}
QTabBar::tab:selected{background:#3267c6;color:white;}
QMenu{background:#202937;border:1px solid #40526a;padding:5px;}
QMenu::item{padding:9px 16px;} QMenu::item:selected{background:#3267c6;}
QScrollBar:vertical{background:#121820;width:10px;} QScrollBar::handle:vertical{background:#40526a;min-height:36px;border-radius:4px;} QScrollBar::add-line:vertical,QScrollBar::sub-line:vertical{height:0;}
QWidget{background:#181d25;color:#e4eaf3;font:10pt "Segoe UI";}
QLabel#brand{color:#8fbaff;font:bold 15pt "Segoe UI";}
QLabel#heading{font:bold 9pt "Segoe UI";color:#92a6c1;padding-top:10px;}
QLabel#muted{color:#adbbcf;}
QPushButton,QComboBox,QSpinBox,QLineEdit{background:#232c39;border:1px solid #354153;border-radius:6px;padding:7px 10px;}
QPushButton:hover,QComboBox:hover{background:#303e53;}
QPushButton:checked,QPushButton#primary{background:#3267c6;color:white;border:1px solid #487feb;}
QPushButton#primary:hover{background:#427cdb;}
QPushButton#primary:disabled{background:#242d3b;color:#8795aa;border-color:#374251;}
QCheckBox{spacing:9px;padding:4px;}
QCheckBox::indicator{width:14px;height:14px;border:1px solid #526480;border-radius:4px;}
QCheckBox::indicator:checked{background:#669fff;border:1px solid #95c1ff;}
QLabel#status{font:10pt "Consolas";color:#bbcee9;}
"""


class Window(Tools, QWidget):
    def __init__(self, lang, prefs=None):
        super().__init__()
        self.prefs = prefs or Preferences()
        self.saved_camera = None
        self.reported = False
        self.custom_pack = None
        self.loaded = False
        self.lang = lang
        self.setWindowTitle("TerraRegion")
        self.resize(
            self.prefs.number("width", 1280, 500, 16000),
            self.prefs.number("height", 800, 350, 10000),
        )
        self.map = m = Map()
        self.cache_dir = cache_store.directory(self.prefs.string("cacheDir"))
        m.tile_dir = self.cache_dir / "tiles"
        self.io = ThreadPoolExecutor(2)
        self.job = None
        self.folder = None
        self.version = "?"
        self.info = None
        self.inspect_job = None
        self.texts = []
        layout = QVBoxLayout(self)
        layout.setContentsMargins(16, 12, 16, 10)
        layout.setSpacing(12)
        top = QHBoxLayout()
        layout.addLayout(top)
        body = QHBoxLayout()
        layout.addLayout(body, 1)
        panel = QWidget()
        panel.setFixedWidth(213)
        side = QVBoxLayout(panel)
        side.setContentsMargins(0, 0, 12, 0)
        side.setSpacing(6)
        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QScrollArea.NoFrame)
        scroll.setFixedWidth(230)
        scroll.setWidget(panel)
        left = QVBoxLayout()
        body.addLayout(left)
        left.addWidget(scroll, 1)
        m.customContextMenuRequested.connect(self.context_menu)
        body.addWidget(m, 1)
        bottom = QHBoxLayout()
        layout.addLayout(bottom)

        def label(row, text="", style=""):
            l = QLabel(text)
            l.setObjectName(style)
            row.addWidget(l)
            return l

        def tr(widget, ru, en):
            self.texts.append((widget, ru, en))
            return widget

        def button(row, ru, en, action):
            b = tr(QPushButton(), ru, en)
            b.clicked.connect(lambda: action())
            row.addWidget(b)
            return b

        def check(ru, en, value, action):
            b = tr(QCheckBox(), ru, en)
            b.setChecked(value)
            b.toggled.connect(action)
            side.addWidget(b)
            return b

        def heading(ru, en):
            tr(label(side, "", "heading"), ru, en)

        label(top, "TerraRegion", "brand")

        button(top, "Открыть мир", "Open world", self.open_folder).setObjectName(
            "primary"
        )
        button(top, "Файл MCA", "MCA file", self.open_file)
        self.tool = button(top, "Выделение", "Select", self.tool_change)
        self.tool.setCheckable(True)
        self.poly = button(top, "Полигон", "Polygon", self.polygon_change)
        self.poly.setCheckable(True)
        self.unit = QComboBox()
        self.unit.setMinimumWidth(108)
        self.unit.activated.connect(self.change_unit)
        self.unit.currentIndexChanged.connect(self.unit_changed)
        top.addWidget(self.unit)
        button(top, "Весь мир", "Fit world", lambda: m.fit(m.files))
        self.search_kind = QComboBox()
        self.search_kind.addItems([""] * 5)
        top.addWidget(self.search_kind)
        self.search = QLineEdit()
        self.search.setPlaceholderText("X Z   /   r.0.0   /   55.75, 37.61")
        self.search.returnPressed.connect(self.jump)
        top.addWidget(self.search, 1)
        button(top, "Перейти", "Go", self.jump)
        self.language = QComboBox()
        self.language.addItems(["Русский", "English"])
        self.language.setCurrentIndex(lang)
        self.language.currentIndexChanged.connect(self.translate)
        top.addWidget(self.language)
        heading("МИР", "WORLD")
        self.name = label(side)
        self.name.setWordWrap(True)
        self.name.setTextFormat(Qt.PlainText)
        self.rename = button(
            side,
            "Псевдоним мира",
            "World alias",
            lambda: self.edit_alias(self.world_path, self),
        )
        self.dim = QComboBox()
        self.dim.setMinimumContentsLength(8)
        self.dim.setSizeAdjustPolicy(QComboBox.AdjustToMinimumContentsLengthWithIcon)
        self.dim.currentIndexChanged.connect(self.load_dim)
        side.addWidget(self.dim)
        self.count = label(side, "", "muted")
        heading("ПОВЕРХНОСТЬ", "SURFACE")
        self.mode = QComboBox()
        self.mode.addItems([""] * 4)
        side.addWidget(self.mode)
        self.height_input = QSpinBox()
        self.height_input.setRange(-16000000, 15999999)
        self.height_input.setValue(64)
        self.height_input.setPrefix("Y   ")
        self.height_input.hide()
        side.addWidget(self.height_input)
        self.shade = check("Тени рельефа", "Terrain shading", True, self.options)
        self.mode.currentIndexChanged.connect(self.options)
        self.height_input.valueChanged.connect(self.options)
        self.layers = {}
        for ru, en, attr in [
            ("Сетка регионов", "Region grid", "grid"),
            ("Сетка чанков", "Chunk grid", "chunks"),
            ("Сетка блоков", "Block grid", "blocks"),
            ("Подписи", "Labels", "labels"),
        ]:
            self.layers[attr] = check(
                ru, en, getattr(m, attr), lambda on, a=attr: self.layer(a, on)
            )
        self.layers["detail"] = check(
            "Текстуры вблизи",
            "Close-up textures",
            m.detail,
            lambda on: self.layer("detail", on),
        )
        heading("ИНСПЕКТОР", "INSPECTOR")
        self.inspector = label(side, "", "status")
        self.inspector.setWordWrap(True)
        self.totals = label(side, "", "status")
        self.totals.setWordWrap(True)
        self.details = button(
            side, "Всё выделение", "Selection details", self.selection_details
        )
        self.init_tools(side, button, check, heading)
        self.settings_button = button(
            left, "Настройки", "Settings", lambda: settings(self)
        )
        self.right_panel(body, button, tr, label)
        side.addStretch()
        self.status = label(bottom, "", "status")
        bottom.addStretch()
        self.progress = label(bottom, "", "muted")
        button(bottom, "−", "−", lambda: m.scale(0.8))
        button(bottom, "+", "+", lambda: m.scale(1.25))
        self.coords = (0, 0)
        m.hover.connect(self.inspect)
        m.changed.connect(self.refresh)
        for key, action in [
            ("Ctrl+O", self.open_folder),
            ("Ctrl+G", self.search.setFocus),
            ("Ctrl+A", lambda: self.choose(set(m.files))),
            ("Ctrl+D", lambda: self.choose(set())),
            ("Home", lambda: m.fit(m.files)),
            ("F", self.fit_selection),
            ("Esc", self.escape_selection),
            ("F5", self.load_dim),
            (
                "Ctrl+E",
                lambda: self.files_action("copy") if self.workflow == 0 else None,
            ),
            (
                "Delete",
                lambda: (
                    self.files_action("erase")
                    if self.workflow == 1 and not self.search.hasFocus()
                    else None
                ),
            ),
            ("Ctrl+Z", self.history),
            ("Ctrl+I", lambda: self.choose(set(m.files) - m.selected)),
            ("Ctrl+B", self.backup),
        ]:
            shortcut = QShortcut(key, self)
            shortcut.activated.connect(action)
        self.translate(lang)
        self.timer = QTimer(self)
        self.timer.timeout.connect(self.poll)
        self.timer.start(100)
        self.setAcceptDrops(True)
        self.restore_preferences()
        self.saver = QTimer(self)
        self.saver.timeout.connect(self.persist)
        self.saver.start(1200)

    def restore_preferences(self):
        prefs = self.prefs
        self.mode.setCurrentIndex(prefs.number("mode", 0, 0, 3))
        self.height_input.setValue(prefs.number("cutY", 64, -16000000, 15999999))
        self.shade.setChecked(prefs.flag("shade", True))
        for attr, box in self.layers.items():
            box.setChecked(prefs.flag(attr, box.isChecked()))
        self.alpha.setValue(prefs.number("opacity", 50, 0, 100))
        self.below.setChecked(prefs.flag("geoBelow", False))
        self.geo_on.setChecked(prefs.flag("geoEnabled", False))
        pack = prefs.string("resourcePack")
        if pack and Path(pack).is_file():
            self.set_sources(Path(pack))

    def persist(self):
        m = self.map
        d = self.prefs.data
        d.update(
            language=("ru", "en")[self.lang],
            mode=self.mode.currentIndex(),
            cutY=self.height_input.value(),
            shade=self.shade.isChecked(),
            geoEnabled=self.geo_on.isChecked(),
            geoBelow=self.below.isChecked(),
            opacity=self.alpha.value(),
            shades=m.palette,
            sources=self.sources,
            lastSource=self.source.currentIndex(),
            resourcePack=str(self.custom_pack or ""),
        )
        for attr, box in self.layers.items():
            d[attr] = box.isChecked()
        if not self.isMinimized():
            d["maximized"] = self.isMaximized()
            if not self.isMaximized():
                d.update(width=self.width(), height=self.height())
        if self.folder and not self.job and self.loaded:
            d.update(
                world=str(self.folder),
                dimension=self.dim.currentText(),
                camera=[m.x, m.z, m.zoom],
            )
        self.prefs.save()
        if self.prefs.error and not self.reported:
            self.reported = True
            QMessageBox.warning(
                self,
                "TerraRegion",
                self.t(
                    "Не удалось сохранить настройки. Перенесите программу в доступную для записи папку.",
                    "Cannot save settings. Move the app to a writable folder.",
                )
                + "\n"
                + self.prefs.error,
            )

    def resume(self, path=None):
        if self.prefs.flag("maximized", False):
            self.showMaximized()
        else:
            self.show()
        last = self.prefs.string("world")
        if path:
            self.open_world(path)
        elif last and Path(last).exists():
            self.open_world(last, restore=True)
        self.persist()

    def dragEnterEvent(self, event):
        if event.mimeData().hasUrls() and event.mimeData().urls()[0].isLocalFile():
            event.acceptProposedAction()

    def dropEvent(self, event):
        self.open_world(event.mimeData().urls()[0].toLocalFile())
        event.acceptProposedAction()

    def t(self, ru, en):
        return (ru, en)[self.lang]

    def translate(self, lang):
        self.lang = lang

        for w, ru, en in self.texts:
            w.setText(self.t(ru, en))
        for i, pair in enumerate(
            [
                ("Поверхность", "Surface"),
                ("Без листвы", "Hide leaves"),
                ("Без воды", "Hide water"),
                ("Срез по Y", "Y cutaway"),
            ]
        ):
            self.mode.setItemText(i, self.t(*pair))
        for i, pair in enumerate(
            [
                ("Авто", "Auto"),
                ("Регион", "Region"),
                ("Блок", "Block"),
                ("Гео", "Geo"),
                ("Чанк", "Chunk"),
            ]
        ):
            self.search_kind.setItemText(i, self.t(*pair))
        self.search.setToolTip(
            self.t(
                "При неоднозначности выберите формат слева.",
                "Choose a format on the left for ambiguous input.",
            )
            + "\nr.-12.3.mca   |   region -12 3   |   X: -55 Z: 643   |   /tp 10 64 25\n55.75, 37.61   |   55°45′N 37°36′E"
        )
        self.action_labels()
        self.tool_change()
        self.refresh()

    def escape_selection(self):
        if self.map.vertices:
            self.map.cancel_polygon()
        else:
            self.tool.setChecked(False)
            self.tool_change()

    def polygon_change(self):
        self.tool.setChecked(True)
        self.tool_change()

    def tool_change(self):
        self.map.select = self.tool.isChecked()
        if not self.map.select:
            self.poly.setChecked(False)
        self.map.polygon_mode = self.poly.isChecked()
        if not self.map.polygon_mode:
            self.map.cancel_polygon()
        self.poly.setToolTip(
            self.t(
                "ЛКМ • вершина, двойной клик или Enter • замкнуть, Backspace • назад, Alt • вычесть",
                "Click for vertices, double-click or Enter to close, Backspace to undo, Alt to subtract",
            )
        )
        self.help.setText(
            self.t(
                "ЛКМ • вершина\nEnter • замкнуть\nEsc • отменить",
                "Click for vertices\nEnter to close\nEsc to cancel",
            )
            if self.map.polygon_mode
            else self.t(
                "ЛКМ • выбор, ПКМ рамкой • снять\nСредняя кнопка двигает карту",
                "Left to select, right drag to subtract\nMiddle button pans",
            )
            if self.map.select
            else self.t(
                "Тяните карту мышью\nКолесо меняет масштаб",
                "Drag to pan\nScroll to zoom",
            )
        )

    def layer(self, attr, on):
        setattr(self.map, attr, on)
        self.map.update()

    def options(self):
        mode = self.mode.currentIndex()
        self.height_input.setVisible(mode == 3)
        self.map.options = (
            mode,
            self.height_input.value() if mode == 3 else 16000000,
            self.shade.isChecked(),
        )
        self.map.invalidate()

    def choose(self, positions):
        self.map.cancel_polygon()
        self.map.selected = positions
        self.map.selection_coords = None
        self.map.update()
        self.refresh()

    def jump(self):
        try:
            kind, (x, z) = parse(
                self.search.text(),
                ["auto", "region", "mc", "geo", "chunk"][
                    self.search_kind.currentIndex()
                ],
                (self.map.x, self.map.z),
            )
            if kind == "geo":
                return self.locate(f"{x:.12f} {z:.12f}")
            step = {"region": 512, "chunk": 16, "mc": 1}[kind]
            if step > 1:
                x, z = x * step + step // 2, z * step + step // 2
            if max(abs(x), abs(z)) > 1000000000:
                raise ValueError
        except (ValueError, OverflowError, KeyError):
            self.search.selectAll()
            from PySide6.QtWidgets import QToolTip

            QToolTip.showText(
                self.search.mapToGlobal(self.search.rect().bottomLeft()),
                self.t("Проверьте координаты", "Check coordinates"),
                self.search,
            )
            return
        self.map.x, self.map.z = x, z
        self.map.zoom = (
            min(self.map.height(), self.map.width()) * 0.9 / 512
            if kind == "region"
            else max(self.map.zoom, 4 if kind == "chunk" else 0.8)
        )
        self.map.update()
        self.inspect(floor(x), floor(z))
        self.map.setFocus()

    def context_menu(self, point, view=None):
        m = view or self.map
        x, z = map(floor, m.world(point))
        src = self.sources[self.source.currentIndex()]
        menu = QMenu(self)

        def entry(title, value):
            a = menu.addAction(title + "    " + value)
            a.triggered.connect(
                lambda checked=False: QApplication.clipboard().setText(value)
            )

        entry(self.t("Копировать регион", "Copy region"), f"{x // 512}.{z // 512}")
        entry(self.t("Файл региона", "Region file"), f"r.{x // 512}.{z // 512}.mca")
        entry(self.t("Блок X Z", "Block X Z"), f"{x} {z}")
        k = x // 512, z // 512
        if k in m.files:

            def copy_xyz():
                def read_height(cb):
                    with m.files[k][0].open("rb") as f:
                        slot = (z // 16 % 32) * 32 + x // 16 % 32
                        loc = int(header(f)[slot])
                        if not loc:
                            return None
                        data = chunk(f, loc, x // 16, z // 16)
                        _, h, _ = surface(data, (), False, *m.options[:2])
                        return int(h[z % 16, x % 16])

                try:
                    from tools_ui import run

                    y = run(self, menu.parentWidget(), read_height)
                    if y is None or y == -100000:
                        raise ValueError(
                            self.t("Нет видимого блока", "No visible block")
                        )
                    QApplication.clipboard().setText(f"{x} {y} {z}")
                except (ValueError, RuntimeError, KeyError, OSError) as exc:
                    QMessageBox.warning(self, "TerraRegion", str(exc))

            menu.addAction(
                self.t("Скопировать блок X Y Z", "Copy block X Y Z"), copy_xyz
            )
        entry(self.t("Чанк", "Chunk"), f"{x // 16} {z // 16}")
        try:
            lat, lon = terra.to_geo(x - src.get("dx", 0), z - src.get("dz", 0))
            if not math.isfinite(lat + lon):
                raise ValueError
            entry(
                self.t("Широта, долгота", "Latitude, longitude"),
                f"{lat:.8f}, {lon:.8f}",
            )
        except (ValueError, ArithmeticError, IndexError):
            menu.addAction(
                self.t("Вне проекции BTE", "Outside BTE projection")
            ).setEnabled(False)
        if m is self.map and (x // 512, z // 512) in m.files:
            menu.addSeparator()
            menu.addAction(
                self.t("Список чанков…", "Chunk list…"), lambda: self.chunk_list(point)
            )
        menu.exec(m.mapToGlobal(point))
        menu.deleteLater()

    def open_folder(self):
        path = QFileDialog.getExistingDirectory(
            self,
            self.t("Мир или папка region", "World or region directory"),
            self.prefs.folder("world", MC / "saves"),
        )
        if path:
            self.open_world(path)

    def open_file(self):
        path, _ = QFileDialog.getOpenFileName(
            self, "Anvil", self.prefs.folder("mca", MC / "saves"), "Anvil (*.mca)"
        )
        if path:
            self.open_world(path)

    def open_world(self, path, restore=False):
        try:
            version, folders = discover(path)
        except Exception as e:  # noqa: BLE001 - display errors at the UI boundary
            return QMessageBox.warning(self, "TerraRegion", str(e))
        self.merge_target = None
        self.folder = Path(path).resolve()
        self.world_path = world_root(self.folder)
        self.prefs.remember(
            "mca" if self.folder.is_file() else "world", self.folder.parent
        )
        self.version = version
        self.dim.blockSignals(True)
        self.dim.clear()
        for name, p in folders.items():
            self.dim.addItem(name, p)
        idx = self.dim.findText(self.prefs.string("dimension")) if restore else -1
        if idx >= 0:
            self.dim.setCurrentIndex(idx)
        self.dim.blockSignals(False)
        self.set_sources(self.custom_pack)
        self.load_dim()
        if idx >= 0:
            self.saved_camera = self.prefs.camera()

    def load_dim(self):
        path = self.dim.currentData()
        if path:
            self.loaded = False
            self.saved_camera = None
            self.map.files = {}
            self.map.bounds = None
            self.choose(set())
            self.map.invalidate()
            self.info = None
            self.inspect_job = None
            self.job = self.io.submit(scan_dimension, path)
            self.refresh()

    def resources(self):
        path, _ = QFileDialog.getOpenFileName(
            self, "Minecraft", self.prefs.folder("resources"), "Minecraft (*.jar *.zip)"
        )
        if path:
            self.prefs.remember("resources", Path(path).parent)
            self.set_sources(Path(path))

    def set_sources(self, pack):
        self.custom_pack = pack = pack if pack and pack.is_file() else None
        jar = automatic(self.version)
        sources = tuple(dict.fromkeys(p for p in (pack, jar) if p))
        if sources != self.map.sources:
            self.map.sources = sources
        self.map.stamp = tuple(p.stat().st_mtime_ns for p in sources)
        self.map.invalidate()
        self.refresh()

    def chunk_list(self, point):
        m = self.map
        x, z = m.world(point)
        rx, rz = floor(x / 512), floor(z / 512)
        if (rx, rz) not in m.files:
            return
        path = m.files[rx, rz][0]
        try:
            entries = occupied(path)
        except (OSError, ValueError) as error:
            QMessageBox.warning(self, "TerraRegion", str(error))
            return
        dialog = QDialog(self)
        dialog.setWindowTitle(path.name)
        dialog.resize(420, 490)
        layout = QVBoxLayout(dialog)
        layout.addWidget(
            QLabel(
                self.t(
                    "Чанки • двойной клик для перехода",
                    "Chunks • double-click to locate",
                )
                + f"    {len(entries)} / 1024"
            )
        )
        listing = QListWidget()
        layout.addWidget(listing)
        target = None
        coords = []
        for i in entries:
            cx, cz = rx * 32 + i % 32, rz * 32 + i // 32
            if (cx, cz) == (floor(x / 16), floor(z / 16)):
                target = len(coords)
            coords.append((cx * 16 + 8, cz * 16 + 8))
            listing.addItem(f"C   {cx}, {cz}       X {cx * 16}   Z {cz * 16}")
        if target is not None:
            listing.setCurrentRow(target)
        listing.itemActivated.connect(lambda item: dialog.accept())
        if dialog.exec() and listing.currentRow() >= 0:
            m.x, m.z = coords[listing.currentRow()]
            m.zoom = max(m.zoom, 8)
            self.inspect(m.x, m.z)
            m.update()

    def inspect(self, x, z):
        self.coords = x, z
        try:
            src = self.sources[self.source.currentIndex()]
            lat, lon = terra.to_geo(x - src.get("dx", 0), z - src.get("dz", 0))
            self.geo_info.setText(
                f"{lat:.6f}, {lon:.6f}" if math.isfinite(lat + lon) else "—"
            )
        except (ValueError, ArithmeticError, IndexError):
            self.geo_info.setText("—")
        self.display()

    def display(self):
        x, z = self.coords
        k = x // 512, z // 512
        self.status.setText(
            f"X {x}   Z {z}    |    C {x // 16}, {z // 16}    |    {self.map.zoom:.3g} px / 1"
        )
        text = f"r.{k[0]}.{k[1]}.mca"
        if k in self.map.files:
            p, size, _ = self.map.files[k]
            text += f"   {size / 1048576:.2f} MB"
            if self.info and self.info[0] == (p, x // 16, z // 16):
                slots, kind = self.info[1]
                desc = [
                    self.t("Нет чанка", "Missing"),
                    self.t("Воздух", "Air"),
                    self.t("Блоки", "Blocks"),
                    self.t("Ошибка", "Error"),
                ][kind]
                text += f"\n{len(slots)} / 1024   {desc}"
            else:
                text += "\n…"
        else:
            text += "\n" + self.t("Нет региона", "No region")
        self.inspector.setText(text)

    def refresh(self):
        m = self.map
        m.hint = (
            self.t(
                "Откройте папку мира или файл MCA   ·   Ctrl + O",
                "Open a world folder or MCA file   ·   Ctrl + O",
            )
            if not self.folder
            else self.t("Индексация…", "Indexing…")
            if self.job
            else self.t("Регионы не найдены", "No regions found")
        )
        if not m.files:
            m.update()
        self.rename.setEnabled(bool(self.folder))
        self.name.setToolTip(str(self.folder or ""))
        self.name.setText(
            f"{self.prefs.world_name(self.world_path)}  ·  {self.version}"
            if self.folder
            else self.t("Откройте мир Java Edition", "Open a Java Edition world")
        )
        height = ""
        if m.bounds:
            low, high = m.bounds
            source = (
                self.t("Датапак", "Data pack")
                if m.configured
                else self.t("Секции", "Sections")
            )
            height = f"\n{source}   Y {low} … {high}"
        self.count.setText(
            self.t("Регионов  ", "Regions  ") + str(len(m.files)) + height
        )
        regions, chunks, blocks = m.pick.counts()
        self.selection.setText(
            self.t(
                f"Регионов   {regions}\nЧанков   {chunks}\nСтолбцов   {blocks}",
                f"Regions   {regions}\nChunks   {chunks}\nColumns   {blocks}",
            )
        )
        keys = m.pick.keys()
        self.details.setVisible(bool(keys))
        self.totals.setVisible(bool(keys))
        if keys:
            touched = regions * 1024 + sum(map(len, m.pick.parts.values()))
            area = (regions * 1024 + chunks) * 256 + blocks
            size = sum(m.files[k][1] for k in keys if k in m.files)
            self.totals.setText(
                self.t("Выделено", "Selection")
                + "\n"
                + self.t(
                    f"Регионов затронуто  {len(keys)}\nЧанков затронуто  {touched}\nПлощадь XZ  {area:,}\nФайлы MCA  {size / 1048576:.2f} MB",
                    f"Regions touched  {len(keys)}\nChunks touched  {touched}\nXZ area  {area:,}\nMCA files  {size / 1048576:.2f} MB",
                )
            )
            self.totals.setToolTip(
                self.t(
                    "Размер целых файлов рельефа, включая невыбранные части",
                    "Entire terrain files, including unselected parts",
                )
            )
        for btn in self.file_buttons:
            btn.setEnabled(bool(regions or chunks))
        self.display()

    def poll(self):
        m = self.map
        if self.job and self.job.done():
            job, self.job = self.job, None
            try:
                m.files, m.bounds, m.configured = job.result()
                self.loaded = True
                m.coords = None
                self.height_input.setRange(
                    *(m.bounds if m.configured else (-16000000, 15999999))
                )
            except Exception as e:  # noqa: BLE001 - display errors at the UI boundary
                QMessageBox.warning(self, "TerraRegion", str(e))
            if self.loaded and self.saved_camera:
                m.x, m.z, m.zoom = self.saved_camera
                self.saved_camera = None
                self.inspect(floor(m.x), floor(m.z))
                m.update()
            else:
                m.fit(m.files)
            self.refresh()
        if self.inspect_job and self.inspect_job[1].done():
            p, f = self.inspect_job
            self.info = (p, ((), 3) if f.exception() else f.result())
            self.inspect_job = None
            self.display()
        k = tuple(c // 512 for c in self.coords)
        if k in m.files and not self.inspect_job:
            path = m.files[k][0]
            slot = (path, self.coords[0] // 16, self.coords[1] // 16)
            if not self.info or slot != self.info[0]:
                self.inspect_job = (slot, self.io.submit(inspect_slot, *slot))
        msg = (
            self.t("Индексация", "Indexing")
            if self.job
            else self.t("Рендер", "Rendering")
            if m.pending or m.queue
            else self.t("Готово", "Ready")
        )
        if m.failed:
            msg += self.t("   Ошибки ", "   Errors ") + str(len(m.failed))
        self.progress.setText(msg)
        self.progress.setToolTip(
            "\n".join(f"{key}: {value}" for key, value in list(m.failed.items())[:10])
        )

    def closeEvent(self, event):
        self.saver.stop()
        self.persist()
        self.timer.stop()
        stop_map(self.map)
        self.io.shutdown(wait=False, cancel_futures=True)
        event.accept()


def main():
    app = QApplication(sys.argv)
    app.setOrganizationName("TerraRegion")
    app.setApplicationName("TerraRegion")
    app.setStyle("Fusion")
    app.setStyleSheet(STYLE)
    if "--self-test" in sys.argv:
        app.setOrganizationName("TerraRegionTest")
        app.setApplicationName("Distribution")
        target = location()
        win = Window(1, Preferences(target) if not target.exists() else Preferences())
        win.setAttribute(Qt.WA_DontShowOnScreen)
        win.show()
        win.locate("55.75, 37.61")
        app.processEvents()
        if terra_native is None or abs(win.map.x - 5555011.6667) > 1:
            raise RuntimeError("Distribution check")
        win.close()
        if win.prefs.path and Preferences(target).string("language") != "en":
            raise RuntimeError("Portable preferences check")
        return
    prefs = Preferences(location())
    lang = {"ru": 0, "en": 1}.get(prefs.string("language"), -1)
    if lang not in (0, 1):
        dialog = QDialog()
        dialog.setWindowTitle("TerraRegion")
        layout = QVBoxLayout(dialog)
        layout.addWidget(QLabel("Выберите язык   /   Select language"))
        for i, name in enumerate(("Русский", "English")):
            button = QPushButton(name)
            button.clicked.connect(lambda checked=False, n=i: dialog.done(n + 1))
            layout.addWidget(button)
        lang = dialog.exec() - 1
        if lang < 0:
            return
    window = Window(lang, prefs)
    from operations import unresolved

    if any(unresolved()):
        QMessageBox.warning(
            window,
            "TerraRegion",
            window.t(
                "В истории есть незавершённые операции. Выполните откат перед открытием игры.",
                "Unfinished changes in History. Roll them back before starting the game.",
            ),
        )
        window.history()
    window.resume(sys.argv[1] if len(sys.argv) > 1 else None)
    sys.exit(app.exec())


if __name__ == "__main__":
    multiprocessing.freeze_support()
    main()
