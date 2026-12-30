"""Build a single executable and run a smoke check without adjacent dependencies."""

import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

if __name__ == "__main__":
    root = Path(__file__).resolve().parent
    dest = root / "dist" / "TerraRegion.exe"
    subprocess.run(
        [
            sys.executable,
            "-m",
            "PyInstaller",
            "--noconfirm",
            "--windowed",
            "--onefile",
            "--name",
            "TerraRegion",
            "--collect-data",
            "terrapyconvert",
            "--hidden-import",
            "terra_native",
            "--exclude-module",
            "PySide6.QtWebEngineCore",
            "--exclude-module",
            "PySide6.QtWebEngineWidgets",
            "--add-data",
            str(root / "native" / "licenses") + ";licenses",
            "--workpath",
            "build/single",
            "--specpath",
            "build",
            str(root / "main.py"),
        ],
        cwd=root,
        check=True,
    )
    with tempfile.TemporaryDirectory(dir=root / "build") as directory:
        app = Path(directory) / dest.name
        shutil.copyfile(dest, app)
        subprocess.run([str(app), "--self-test"], cwd=root, check=True, timeout=120)
        if not (app.parent / "TerraRegion.json").is_file():
            raise RuntimeError("Missing portable preferences")
    print("OK", dest)
