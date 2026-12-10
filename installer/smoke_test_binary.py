#!/usr/bin/env python3
"""Boot-verify a frozen PyInstaller PuthiPress executable on Windows, Linux, or macOS."""

from __future__ import annotations

import json
import subprocess
import sys
import tempfile
import time
import urllib.request
from pathlib import Path


def main() -> int:
    if len(sys.argv) < 2:
        print("Usage: smoke_test_binary.py <path-to-PuthiPress-executable>", file=sys.stderr)
        return 2
    exe = Path(sys.argv[1]).resolve()
    if not exe.is_file():
        print(f"Executable not found: {exe}", file=sys.stderr)
        return 1

    port = 18765
    with tempfile.TemporaryDirectory(prefix="pp_smoke_") as td:
        proc = subprocess.Popen(
            [str(exe), "--no-browser", "--port", str(port), "--data-dir", td],
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            encoding="utf-8",
            errors="replace",
        )
        try:
            health = None
            for _ in range(100):
                if proc.poll() is not None:
                    out = proc.stdout.read() if proc.stdout else ""
                    print(f"Binary exited early (code {proc.returncode}):\n{out}", file=sys.stderr)
                    return 1
                try:
                    with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/health", timeout=1.5) as r:
                        if r.status == 200:
                            health = json.loads(r.read().decode("utf-8"))
                            break
                except Exception:
                    time.sleep(0.25)

            if not health:
                print("Timed out waiting for /api/health", file=sys.stderr)
                return 1
            assert health["status"] == "ok", health
            assert health["bundled_fonts"] == 6, f"Expected 6 bundled fonts, got {health['bundled_fonts']}"

            with urllib.request.urlopen(f"http://127.0.0.1:{port}/", timeout=5) as r:
                body = r.read().decode("utf-8")
                assert r.status == 200 and "PuthiPress" in body
            with urllib.request.urlopen(f"http://127.0.0.1:{port}/static/styles.css", timeout=5) as r:
                assert r.status == 200
            with urllib.request.urlopen(f"http://127.0.0.1:{port}/fonts/NotoSerifBengali-Regular.ttf", timeout=5) as r:
                assert r.status == 200 and len(r.read()) > 100_000

            print("SMOKE_TEST_OK:", json.dumps({
                "version": health["version"],
                "bundled_fonts": health["bundled_fonts"],
                "tesseract": health["tesseract"]["available"],
            }))
            return 0
        finally:
            proc.terminate()
            try:
                proc.wait(timeout=8)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait(timeout=5)


if __name__ == "__main__":
    raise SystemExit(main())
