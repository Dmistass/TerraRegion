import math
import multiprocessing
import re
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
    QMessageBox,
    QPushButton,
    QScrollArea,
    QSpinBox,
    QVBoxLayout,
    QWidget,
)

from canvas import Map
from dimensions import scan_dimension
from geo import terra
from preferences import Preferences, location
from render import terra_native
from textures import MC, automatic
from tools_ui import Tools, inspect_slot, stop_map
from world import discover, occupied

STYLE = """
QScrollBar:vertical{background:#121820;width:10px;} QScrollBar::handle:vertical{background:#40526a;min-height:36px;border-radius:4px;} QScrollBar::add-line:vertical,QScrollBar::sub-line:vertical{height:0;}
QWidget{background:#181d25;color:#e4eaf3;font:10pt "Segoe UI";}
QLabel#brand{color:#8fbaff;font:bold 15pt "Segoe UI";}
QLabel#heading{font:bold 9pt "Segoe UI";color:#92a6c1;padding-top:10px;}
QLabel#muted{color:#adbbcf;}
QPushButton,QComboBox,QSpinBox,QLineEdit{background:#232c39;border:1px solid #354153;border-radius:6px;padding:7px 10px;}
QPushButton:hover,QComboBox:hover{background:#303e53;}
QPushButton:checked,QPushButton#primary{background:#3267c6;color:white;border:1px solid #487feb;}
QPushButton#primary:hover{background:#427cdb;}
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
        panel.setFixedWidth(238)
        side = QVBoxLayout(panel)
        side.setContentsMargins(0, 0, 12, 0)
        side.setSpacing(6)
        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QScrollArea.NoFrame)
        scroll.setFixedWidth(256)
        scroll.setWidget(panel)
        body.addWidget(scroll)
        m.setContextMenuPolicy(Qt.CustomContextMenu)
        m.customContextMenuRequested.connect(self.chunk_list)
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
        top.addSpacing(15)
        button(top, "Открыть мир", "Open world", self.open_folder).setObjectName(
            "primary"
        )
        button(top, "Файл MCA", "MCA file", self.open_file)
        self.tool = button(top, "Выбор регионов", "Select regions", self.tool_change)
        self.tool.setCheckable(True)
        button(top, "Весь мир", "Fit world", lambda: m.fit(m.files))
        self.search = QLineEdit()
        self.search.setPlaceholderText("X Z   /   r.0.0.mca")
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
        self.dim = QComboBox()
        self.dim.setMinimumContentsLength(8)
        self.dim.setSizeAdjustPolicy(QComboBox.AdjustToMinimumContentsLengthWithIcon)
        self.dim.currentIndexChanged.connect(self.load_dim)
        side.addWidget(self.dim)
        self.groups = []
        self.sites = QComboBox()
        self.sites.setVisible(False)
        self.sites.setToolTip("Группы регионов / Region groups")
        self.sites.activated.connect(lambda i: m.fit(self.groups[i]))
        side.addWidget(self.sites)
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
            ("Подписи", "Labels", "labels"),
            ("Текстуры вблизи", "Close-up textures", "detail"),
        ]:
            self.layers[attr] = check(
                ru, en, getattr(m, attr), lambda on, a=attr: self.layer(a, on)
            )
        self.pack = label(side, "", "muted")
        self.pack.setWordWrap(True)
        row = QHBoxLayout()
        side.addLayout(row)
        button(row, "JAR / ZIP", "JAR / ZIP", self.resources)
        button(row, "Авто", "Auto", lambda: self.set_sources(None))
        heading("ИНСПЕКТОР", "INSPECTOR")
        self.inspector = label(side, "", "status")
        self.inspector.setWordWrap(True)
        heading("ВЫДЕЛЕНИЕ", "SELECTION")
        self.selection = label(side)
        row = QHBoxLayout()
        side.addLayout(row)
        button(row, "Показать", "Fit", lambda: m.fit(m.selected))
        button(row, "Снять", "Clear", lambda: self.choose(set()))
        self.init_tools(side, button, check, heading)
        button(
            top,
            "Карты",
            "Maps",
            lambda: scroll.ensureWidgetVisible(self.geo_on, 0, 180),
        )
        button(top, "Бекап", "Backup", self.backup)
        side.addStretch()
        self.help = label(side, "", "muted")
        self.help.setWordWrap(True)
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
            ("F", lambda: m.fit(m.selected)),
            ("Esc", lambda: self.tool.setChecked(False) or self.tool_change()),
            ("F5", self.load_dim),
            ("Ctrl+E", lambda: self.files_action("copy")),
            (
                "Delete",
                lambda: None if self.search.hasFocus() else self.files_action("trash"),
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
        self.tool_change()
        self.refresh()

    def tool_change(self):
        self.map.select = self.tool.isChecked()
        self.help.setText(
            self.t(
                "Клик или рамка • Alt убирает\nСредняя кнопка двигает карту",
                "Click or drag • Alt subtracts\nMiddle button pans",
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
        self.map.selected = positions
        self.map.selection_coords = None
        self.map.update()
        self.refresh()

    def jump(self):
        text = self.search.text().strip()
        if text.lower().startswith("geo "):
            return self.locate(text[4:])
        if "," in text and "." in text:
            return self.locate(text)
        match = re.fullmatch(r"r\.(-?\d+)\.(-?\d+)(?:\.mca)?", text)
        if len(text) > 80:
            return self.search.selectAll()
        if match:
            x, z = [int(v) * 512 + 256 for v in match.groups()]
        else:
            parts = text.replace(",", " ").split()
            if len(parts) not in (2, 3) or not all(
                re.fullmatch(r"-?\d{1,9}(?:\.\d+)?", v) for v in parts
            ):
                return self.search.selectAll()
            x, z = float(parts[0]), float(parts[-1])
        if max(abs(x), abs(z)) > 1000000000:
            return self.search.selectAll()
        self.map.x, self.map.z = x, z
        self.map.zoom = max(self.map.zoom, 0.8)
        self.map.update()
        self.inspect(floor(x), floor(z))
        self.map.setFocus()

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
        self.folder = Path(path).resolve()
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
            self.groups = []
            self.map.files = {}
            self.map.bounds = None
            self.choose(set())
            self.map.invalidate()
            self.info = None
            self.inspect_job = None
            self.sites.hide()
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
        self.name.setText(
            f"{self.folder.name}  ·  {self.version}"
            if self.folder
            else self.t("Откройте мир Java Edition", "Open a Java Edition world")
        )
        self.pack.setText(
            m.sources[0].name
            if m.sources
            else self.t("Встроенная палитра", "Built-in palette")
        )
        engine = "C++" if terra_native else "Python"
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
            self.t("Регионов  ", "Regions  ")
            + str(len(m.files))
            + "   ·   "
            + engine
            + height
        )
        size = sum(m.files[k][1] for k in m.selected)
        self.selection.setText(f"{len(m.selected)}    /    {size / 1048576:.2f} MB")
        self.display()

    def poll(self):
        m = self.map
        if self.job and self.job.done():
            job, self.job = self.job, None
            try:
                m.files, self.groups, m.bounds, m.configured = job.result()
                self.loaded = True
                m.coords = None
                self.height_input.setRange(
                    *(m.bounds if m.configured else (-16000000, 15999999))
                )
            except Exception as e:  # noqa: BLE001 - display errors at the UI boundary
                QMessageBox.warning(self, "TerraRegion", str(e))
            self.sites.clear()
            for group in self.groups:
                x, z = group[0]
                self.sites.addItem(f"r.{x}.{z}    ({len(group)})")
            self.sites.setVisible(len(self.groups) > 1)
            if self.loaded and self.saved_camera:
                m.x, m.z, m.zoom = self.saved_camera
                self.saved_camera = None
                self.inspect(floor(m.x), floor(m.z))
                m.update()
            else:
                m.fit(m.files)
                if m.zoom * 512 < 24 and self.groups:
                    m.fit(self.groups[0])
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
