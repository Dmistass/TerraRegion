"""Launch using this checkout's Python environment on Windows."""

import subprocess
import sys
from pathlib import Path

if __name__ == "__main__":
    root = Path(__file__).resolve().parent
    python = root / ".venv" / "Scripts" / "pythonw.exe"
    subprocess.Popen(
        [
            str(python) if python.exists() else sys.executable,
            str(root / "main.py"),
            *sys.argv[1:],
        ],
        cwd=root,
    )
