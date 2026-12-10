#!/usr/bin/env python3
"""Launch PuthiPress local web studio and automatically open it in your default browser."""

from __future__ import annotations

import argparse
import os
import platform
import socket
import sys
import threading
import time
import urllib.request
import webbrowser
from pathlib import Path

import uvicorn

from puthipress.server import create_app


def default_user_data_dir() -> Path:
    sys_name = platform.system()
    if sys_name == "Windows":
        base = Path(os.environ.get("LOCALAPPDATA") or (Path.home() / "AppData" / "Local"))
        return base / "PuthiPress"
    if sys_name == "Darwin":
        return Path.home() / "Library" / "Application Support" / "PuthiPress"
    base = Path(os.environ.get("XDG_DATA_HOME") or (Path.home() / ".local" / "share"))
    return base / "puthipress"


def find_free_port(host: str, preferred: int) -> int:
    for port in range(preferred, preferred + 40):
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
            s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            try:
                s.bind((host, port))
                return port
            except OSError:
                continue
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind((host, 0))
        return int(s.getsockname()[1])


def open_when_ready(url: str) -> None:
    health_url = f"{url}/api/health"
    for _ in range(80):
        time.sleep(0.15)
        try:
            with urllib.request.urlopen(health_url, timeout=1.0) as r:
                if r.status == 200:
                    webbrowser.open(url)
                    return
        except Exception:
            continue


def main() -> None:
    parser = argparse.ArgumentParser(description="PuthiPress — Bangla & English PDF to EPUB 3 Studio")
    parser.add_argument("--host", default="127.0.0.1", help="Bind host (default: 127.0.0.1)")
    parser.add_argument("--port", type=int, default=8765, help="Preferred port (default: 8765)")
    parser.add_argument("--no-browser", action="store_true", help="Do not launch the web browser automatically")
    parser.add_argument("--data-dir", type=Path, default=None, help="Directory for job cache and output EPUBs")
    args = parser.parse_args()

    # Keep UTF-8 console banners safe on legacy Windows codepages
    if hasattr(sys.stdout, "reconfigure"):
        try:
            sys.stdout.reconfigure(encoding="utf-8", errors="replace")
        except Exception:
            pass

    port = find_free_port(args.host, args.port)
    url = f"http://{args.host}:{port}"
    base_dir = Path(getattr(sys, "_MEIPASS", Path(__file__).resolve().parent))
    data_dir = args.data_dir or (default_user_data_dir() if getattr(sys, "frozen", False) else base_dir / "data")
    data_dir.mkdir(parents=True, exist_ok=True)

    print("=" * 56)
    print("  PuthiPress (PDF -> EPUB 3 Studio)")
    print(f"  Running locally at: {url}")
    print(f"  Output folder:      {data_dir / 'output'}")
    print("  Keep this window open while converting books.")
    print("  Press Ctrl+C to stop.")
    print("=" * 56)

    if not args.no_browser:
        threading.Thread(target=open_when_ready, args=(url,), daemon=True).start()

    application = create_app(data_dir=data_dir)
    uvicorn.run(application, host=args.host, port=port, log_level="warning")


if __name__ == "__main__":
    main()
