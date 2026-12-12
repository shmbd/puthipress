#!/usr/bin/env python3
"""Headless CLI for batch converting Bangla & English PDFs to EPUB 3 using PuthiPress."""

from __future__ import annotations

import argparse
import os
import shutil
import sys
import tempfile
import time
from pathlib import Path

from puthipress.job_manager import JobManager
from puthipress.models import ConvertOptions


def main() -> int:
    parser = argparse.ArgumentParser(description="Convert a Bangla or English PDF to EPUB 3.")
    parser.add_argument("input_pdf", type=Path, help="Path to source PDF file")
    parser.add_argument("-o", "--output", type=Path, default=None, help="Output .epub path")
    parser.add_argument("--title", default="", help="Override book title")
    parser.add_argument("--author", default="", help="Book author")
    parser.add_argument("--publisher", default="", help="Publisher name")
    parser.add_argument("--date", default="", help="Publication year or YYYY-MM-DD")
    parser.add_argument("--isbn", default="", help="ISBN-10 or ISBN-13")
    parser.add_argument("--lang", choices=["auto", "bn", "en", "bn+en"], default="auto", help="Document language")
    parser.add_argument("--mode", choices=["auto", "text", "gemini", "tesseract"], default="auto", help="Extraction mode")
    parser.add_argument("--gemini-key", default=os.environ.get("GEMINI_API_KEY", ""), help="Gemini API key (or set GEMINI_API_KEY)")
    parser.add_argument("--model", default="gemini-3.5-flash-lite", help="Gemini model ID (default: gemini-3.5-flash-lite)")
    parser.add_argument("--thinking", choices=["minimal", "low", "medium"], default="minimal", help="Thinking level (auto-mapped minimal->low on Gemini 4)")
    parser.add_argument("--media-res", choices=["low", "medium", "high"], default="medium", help="Gemini image resolution: low (~280 tok/p), medium (~560), high (~1120)")
    parser.add_argument("--batch-size", type=int, default=5, help="Scanned pages per Gemini API request (1-10, default: 5)")
    parser.add_argument("--max-rpm", type=int, default=0, help="Max Gemini requests per minute (0=unlimited; e.g. 5 for Free tier)")
    parser.add_argument("--fallback-model", default="", help="Optional fallback model ID if daily quota is hit (e.g. gemini-3.5-flash-lite)")
    parser.add_argument("--pages", default="", help="Page range, e.g. '1-20' or '1-5,10-15'")
    parser.add_argument("--workers", type=int, default=3, help="Parallel OCR workers (1-6)")
    parser.add_argument("--no-cover", action="store_true", help="Do not embed page 1 as cover")
    parser.add_argument("--no-crop-cover", action="store_true", help="Disable cover white-margin auto-crop")
    parser.add_argument("--no-fonts", action="store_true", help="Do not embed bundled Noto Serif fonts")
    parser.add_argument("--crosscheck", action="store_true", help="Cross-check Gemini output against offline Tesseract")
    args = parser.parse_args()

    if not args.input_pdf.is_file():
        print(f"Error: File not found: {args.input_pdf}", file=sys.stderr)
        return 1

    with tempfile.TemporaryDirectory(prefix="puthipress_cli_") as tmp:
        tmp_path = Path(tmp)
        work_pdf = tmp_path / args.input_pdf.name
        shutil.copy2(args.input_pdf, work_pdf)
        mgr = JobManager(tmp_path / "data")
        job = mgr.create_job_from_pdf(work_pdf, args.input_pdf.name)
        an = job["analysis"]
        print(f"Analyzed: {args.input_pdf.name} — {an['total_pages']} pages, type={an['doc_type']}, lang={an['detected_language']}")

        opts = ConvertOptions(
            title=args.title or an["suggested_title"],
            author=args.author or an["suggested_author"],
            publisher=args.publisher,
            date=args.date or an["suggested_date"],
            isbn=args.isbn,
            language=args.lang,
            mode=args.mode,
            gemini_api_key=args.gemini_key,
            gemini_model=args.model,
            thinking_level=args.thinking,
            media_resolution=args.media_res,
            batch_size=max(1, min(10, args.batch_size)),
            max_rpm=max(0, min(60, args.max_rpm)),
            fallback_model=args.fallback_model,
            concurrency=max(1, min(6, args.workers)),
            page_range=args.pages,
            include_cover=not args.no_cover,
            auto_crop_cover=not args.no_crop_cover,
            embed_fonts=not args.no_fonts,
            crosscheck_tesseract=args.crosscheck,
        )
        mgr.start_job(job["job_id"], opts)
        last_done = -1
        while True:
            st = mgr.get_job(job["job_id"])
            if st["completed_pages"] != last_done:
                last_done = st["completed_pages"]
                print(f"  [{last_done}/{st['total_selected_pages']}] {st['message']}", flush=True)
            if st["status"] in ("completed", "error", "cancelled"):
                break
            time.sleep(0.35)

        if st["status"] != "completed":
            print(f"Conversion failed: {st.get('error') or st.get('message')}", file=sys.stderr)
            return 2

        epub_src, default_name = mgr.get_epub_path(job["job_id"])
        dest = args.output or (args.input_pdf.parent / default_name)
        dest.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(epub_src, dest)
        res = st["result"]
        print(
            f"Saved: {dest} ({res['file_size_bytes'] / (1024 * 1024):.2f} MB) | "
            f"{res['chapter_count']} chapters | {res['word_count']:,} words | "
            f"{res['footnote_count']} footnotes | {res['figure_count']} figures"
        )
        ec = res.get("epubcheck") or {}
        if ec.get("ran"):
            print(f"EPUBCheck: {'PASS' if ec['valid'] else 'FAIL'} ({ec['errors']} errors, {ec['warnings']} warnings)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
