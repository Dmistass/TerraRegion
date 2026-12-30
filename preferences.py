"""Portable preferences. Never resolve a frozen app's data relative to _MEIPASS."""

import json
import math
import os
import sys
import time
from pathlib import Path

from PySide6.QtCore import QIODevice, QSaveFile, QSettings


def location():
    program = sys.executable if getattr(sys, "frozen", False) else __file__
    return Path(program).resolve().with_name("TerraRegion.json")


def migrate():
    old = QSettings()
    data = {}
    lang = old.value("language")
    if str(lang) in ("0", "1"):
        data["language"] = ("ru", "en")[int(lang)]
    for name in ("sources", "shades"):
        try:
            data[name] = json.loads(old.value(name))
        except (TypeError, ValueError):
            pass
    if str(old.value("lastSource")).isdigit():
        data["lastSource"] = int(old.value("lastSource"))
    return data


def valid_source(src):
    return (
        isinstance(src, dict)
        and all(isinstance(src.get(k), str) and src[k] for k in ("name", "url"))
        and all(type(src.get(k)) is int for k in ("min", "max", "size"))
        and 0 <= src["min"] <= src["max"] <= 24
        and src["size"] in (256, 512)
        and all(type(src.get(k, 0)) is int for k in ("dx", "dz"))
        and type(src.get("threads", 6)) is int
        and 1 <= src.get("threads", 6) <= 32
        and isinstance(src.get("headers", {}), dict)
        and isinstance(src.get("credit", ""), str)
    )


class Preferences:
    def __init__(self, path=None):
        self.path = path
        self.data = {}
        self.previous = None
        self.error = None
        if path is None:
            return
        try:
            if not path.exists():
                self.data = migrate()
            else:
                obj = json.loads(path.read_text(encoding="utf-8-sig"))
                if not isinstance(obj, dict):
                    raise ValueError("JSON object expected")
                json.dumps(obj, allow_nan=False)
                self.data = obj
        except ValueError:
            try:
                path.rename(path.with_suffix(f".json.{time.time_ns()}.broken"))
            except OSError as e:
                self.error = str(e)
        except OSError as e:
            self.error = str(e)

    def world_name(self, root):
        aliases = self.data.get("worldAliases")
        value = (
            aliases.get(os.path.normcase(str(root)))
            if isinstance(aliases, dict)
            else None
        )
        return (
            value.strip()
            if isinstance(value, str) and value.strip()
            else root.name or str(root)
        )

    def set_alias(self, root, value):
        if not isinstance(self.data.get("worldAliases"), dict):
            self.data["worldAliases"] = {}
        aliases = self.data["worldAliases"]
        key = os.path.normcase(str(root))
        if value.strip():
            aliases[key] = value.strip()
        else:
            aliases.pop(key, None)
        self.save()

    def number(self, key, default, low, high):
        value = self.data.get(key)
        return value if type(value) is int and low <= value <= high else default

    def flag(self, key, default):
        val = self.data.get(key)
        return val if isinstance(val, bool) else default

    def string(self, key):
        val = self.data.get(key)
        return val if isinstance(val, str) else ""

    def camera(self):
        v = self.data.get("camera")
        if (
            isinstance(v, list)
            and len(v) == 3
            and all(
                type(x) in (float, int) and abs(x) < 2e9 and math.isfinite(x) for x in v
            )
            and 0.000000001 <= v[2] <= 48
        ):
            return v
        return None

    def folder(self, key, default=""):
        paths = self.data.get("folders")
        if isinstance(paths, dict) and isinstance(paths.get(key), str):
            p = Path(paths[key])
            if p.is_dir():
                return str(p)
        return str(default)

    def remember(self, key, path):
        if not isinstance(self.data.get("folders"), dict):
            self.data["folders"] = {}
        self.data["folders"][key] = str(Path(path).resolve())

    def save(self):
        if not self.path or self.error:
            return
        raw = json.dumps(
            self.data, indent=2, ensure_ascii=False, allow_nan=False
        ).encode("utf-8")
        if raw == self.previous:
            return
        out = QSaveFile(str(self.path))
        if (
            not out.open(QIODevice.WriteOnly)
            or out.write(raw) != len(raw)
            or not out.commit()
        ):
            self.error = f"{self.path}\n{out.errorString()}"
            return
        self.previous = raw
