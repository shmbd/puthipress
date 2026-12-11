#!/usr/bin/env python3
"""Boot-verify a frozen PyInstaller PuthiPress executable on Windows, Linux, or macOS."""

from __future__ import annotations

import argparse
import io
import json
import subprocess
import sys
import tempfile
import time
import urllib.request
from pathlib import Path


def _build_bilingual_scan_pdf(out_path: Path, fonts_dir: Path) -> None:
    import pymupdf as fitz
    from PIL import Image

    rdoc = fitz.open()
    rp = rdoc.new_page(width=595, height=420)
    css = ""
    archive = None
    if (fonts_dir / "NotoSerifBengali-Regular.ttf").is_file():
        archive = fitz.Archive(str(fonts_dir))
        css = (
            "@font-face { font-family: 'NotoBN'; src: url('NotoSerifBengali-Regular.ttf'); }"
            "body { font-family: 'NotoBN', serif; color: #000; }"
        )
    html = (
        "<p style='font-size:20pt;line-height:1.7;'>"
        "বাংলা ভাষা ও সাহিত্য সুন্দর।"
        "</p>"
        "<p style='font-size:18pt;line-height:1.5;font-family:serif;'>"
        "The river carried fertile silt across the delta plains."
        "</p>"
    )
    rp.insert_htmlbox(fitz.Rect(48, 56, 547, 360), html, css=css, archive=archive)
    pix = rp.get_pixmap(dpi=190, alpha=False)
    buf = io.BytesIO()
    Image.frombytes("RGB", [pix.width, pix.height], pix.samples).save(buf, format="JPEG", quality=94)
    img_bytes = buf.getvalue()
    rdoc.close()

    sdoc = fitz.open()
    sp = sdoc.new_page(width=595, height=420)
    sp.insert_image(sp.rect, stream=img_bytes)
    sdoc.save(str(out_path))
    sdoc.close()


def _post_multipart(url: str, field: str, fname: str, content: bytes, ctype: str) -> dict:
    boundary = "----PuthiPressSmokeBoundary99"
    body = (
        f"--{boundary}\r\n"
        f'Content-Disposition: form-data; name="{field}"; filename="{fname}"\r\n'
        f"Content-Type: {ctype}\r\n\r\n"
    ).encode("utf-8") + content + f"\r\n--{boundary}--\r\n".encode("utf-8")
    req = urllib.request.Request(
        url,
        data=body,
        headers={"Content-Type": f"multipart/form-data; boundary={boundary}"},
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=30) as r:
        return json.loads(r.read().decode("utf-8"))


def _verify_bundled_tesseract_e2e(base: str, tmp_dir: Path, fonts_dir: Path) -> dict:
    pdf_path = tmp_dir / "smoke_scan.pdf"
    _build_bilingual_scan_pdf(pdf_path, fonts_dir)
    job = _post_multipart(f"{base}/api/upload", "file", "smoke_scan.pdf", pdf_path.read_bytes(), "application/pdf")
    jid = job["job_id"]
    payload = json.dumps({
        "title": "Bundled OCR Smoke Test",
        "mode": "tesseract",
        "language": "bn+en",
        "include_cover": False,
    }).encode("utf-8")
    req = urllib.request.Request(
        f"{base}/api/jobs/{jid}/start",
        data=payload,
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=20) as r:
        assert r.status == 200

    deadline = time.monotonic() + 90.0
    final_state = None
    while time.monotonic() < deadline:
        with urllib.request.urlopen(f"{base}/api/jobs/{jid}", timeout=10) as r:
            cur = json.loads(r.read().decode("utf-8"))
        if cur["status"] in ("completed", "error", "cancelled"):
            final_state = cur
            break
        time.sleep(0.35)

    assert final_state is not None, "Timed out waiting for bundled Tesseract OCR job"
    assert final_state["status"] == "completed", f"Bundled OCR job failed: {final_state}"
    wc = (final_state.get("result") or {}).get("word_count", 0)
    assert wc >= 4, f"Expected OCR word_count >= 4, got {wc}"

    with urllib.request.urlopen(f"{base}/api/jobs/{jid}/pages/1", timeout=10) as r:
        p1 = json.loads(r.read().decode("utf-8"))
    md = p1.get("markdown", "")
    has_bn_chars = any("\u0980" <= ch <= "\u09ff" for ch in md)
    has_en_chars = any("a" <= ch.lower() <= "z" for ch in md)
    assert has_bn_chars, f"Expected Bengali Unicode output from bundled Tesseract, got: {md!r}"
    assert has_en_chars, f"Expected English output from bundled Tesseract, got: {md!r}"

    with urllib.request.urlopen(f"{base}/api/jobs/{jid}/download", timeout=20) as r:
        epub_bytes = r.read()
    assert epub_bytes.startswith(b"PK") and len(epub_bytes) > 5_000, "Downloaded EPUB appears invalid"
    return {"word_count": wc, "epub_bytes": len(epub_bytes)}


def main() -> int:
    parser = argparse.ArgumentParser(description="Boot-verify a frozen PuthiPress executable.")
    parser.add_argument("executable", type=Path, help="Path to PuthiPress binary")
    parser.add_argument(
        "--require-bundled-tesseract",
        action="store_true",
        help="Assert bundled Tesseract (ben+eng) is detected and run an end-to-end scanned bn+en OCR job.",
    )
    args = parser.parse_args()

    exe = args.executable.resolve()
    if not exe.is_file():
        print(f"Executable not found: {exe}", file=sys.stderr)
        return 1

    repo_root = Path(__file__).resolve().parent.parent
    fonts_dir = repo_root / "puthipress" / "fonts"
    port = 18765
    base = f"http://127.0.0.1:{port}"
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
                    with urllib.request.urlopen(f"{base}/api/health", timeout=1.5) as r:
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

            with urllib.request.urlopen(f"{base}/", timeout=5) as r:
                body = r.read().decode("utf-8")
                assert r.status == 200 and "PuthiPress" in body
            with urllib.request.urlopen(f"{base}/static/styles.css", timeout=5) as r:
                assert r.status == 200
            with urllib.request.urlopen(f"{base}/fonts/NotoSerifBengali-Regular.ttf", timeout=5) as r:
                assert r.status == 200 and len(r.read()) > 100_000

            tess = health["tesseract"]
            summary = {
                "version": health["version"],
                "bundled_fonts": health["bundled_fonts"],
                "tesseract": tess["available"],
                "tesseract_bundled": tess.get("bundled"),
                "has_ben": tess.get("has_ben"),
                "has_eng": tess.get("has_eng"),
            }
            if args.require_bundled_tesseract:
                assert tess.get("available") is True, f"Tesseract unavailable: {tess}"
                assert tess.get("bundled") is True, f"Expected bundled Tesseract, got system: {tess}"
                assert tess.get("has_ben") is True, f"Bundled ben.traineddata missing: {tess}"
                assert tess.get("has_eng") is True, f"Bundled eng.traineddata missing: {tess}"
                summary["ocr_e2e"] = _verify_bundled_tesseract_e2e(base, Path(td), fonts_dir)

            print("SMOKE_TEST_OK:", json.dumps(summary))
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
