#!/usr/bin/env python3
"""Freeze PuthiPress into a native standalone bundle for the current OS using PyInstaller.

Usage:
    pip install pyinstaller
    python build_desktop_exe.py
"""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent
SEP = ";" if os.name == "nt" else ":"
ICO = ROOT / "puthipress" / "static" / "icon.ico"

cmd = [
    sys.executable,
    "-m",
    "PyInstaller",
    "--noconfirm",
    "--clean",
    "--onedir",
    "--name",
    "PuthiPress",
    "--add-data",
    f"{ROOT / 'puthipress' / 'static'}{SEP}puthipress/static",
    "--add-data",
    f"{ROOT / 'puthipress' / 'fonts'}{SEP}puthipress/fonts",
    "--collect-submodules",
    "uvicorn",
    "--collect-submodules",
    "starlette",
    "--collect-submodules",
    "anyio",
    "--hidden-import",
    "multipart",
    "--hidden-import",
    "python_multipart",
    "--hidden-import",
    "email.mime.multipart",
    "--hidden-import",
    "email.mime.text",
]

if os.name == "nt" and ICO.is_file():
    cmd.extend(["--icon", str(ICO)])

cmd.append(str(ROOT / "run.py"))

print("Running:", " ".join(cmd))
subprocess.run(cmd, check=True, cwd=str(ROOT))
print(f"\nBuilt standalone bundle at: {ROOT / 'dist' / 'PuthiPress'}")
