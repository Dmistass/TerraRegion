"""Build the extension for this interpreter (MSVC 2019+ on Windows)."""

import subprocess
import sys
from pathlib import Path

root = Path(__file__).resolve().parent


def run(*args):
    subprocess.run(["cmake", *args], cwd=root, check=True)


if __name__ == "__main__":
    run(
        "-S",
        "native",
        "-B",
        "build",
        f"-DPython_EXECUTABLE={sys.executable}",
        "-DCMAKE_BUILD_TYPE=Release",
    )
    run("--build", "build", "--config", "Release", "--parallel", "6")
    run(
        "--install",
        "build",
        "--config",
        "Release",
        "--prefix",
        str(root),
        "--component",
        "terra",
    )
