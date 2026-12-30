"""Only files in the TerraRegion tile layout are cache entries."""

import os
import re
import tempfile
import time
from pathlib import Path

DEFAULT = Path(os.getenv("LOCALAPPDATA", Path.home() / ".cache")) / "TerraRegion"
PATTERN = re.compile(r"([0-9a-f]{64})(?:-(8|16|32|64|128|256|512|1024))?\.png")


def directory(value):
    path = Path(value) if value else DEFAULT
    return path if path.is_absolute() else DEFAULT


def check(path):
    path = path.resolve()
    for name in ("tiles", "geo"):
        folder = path / name
        if folder.resolve() != folder:
            raise OSError(str(folder))
        folder.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryFile(dir=folder):
            pass
    return path


def manage(base, progress, remove=(), days=0):
    base = base.resolve()
    counts = [[0, 0] for _ in range(3)]
    cutoff = time.time() - days * 86400
    for i, category in enumerate(("tiles", "geo")):
        for j in range(256):
            progress(i * 256 + j, 513)
            folder = base / category / f"{j:02x}"
            if not folder.is_dir() or folder.resolve() != folder:
                continue
            with os.scandir(folder) as entries:
                for entry in entries:
                    m = PATTERN.fullmatch(entry.name)
                    if (
                        not m
                        or not entry.name.startswith(folder.name)
                        or (m[2] is None) != (category == "geo")
                    ):
                        continue
                    if not entry.is_file(follow_symlinks=False):
                        continue
                    group = 2 if category == "geo" else int(m[2] == "1024")
                    try:
                        stat = entry.stat(follow_symlinks=False)
                        if group in remove and (not days or stat.st_mtime < cutoff):
                            Path(entry.path).unlink()
                            continue
                        counts[group][0] += 1
                        counts[group][1] += stat.st_size
                    except FileNotFoundError:
                        continue
    return counts
