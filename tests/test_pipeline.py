#!/usr/bin/env python3
"""End-to-end automated verification suite for PuthiPress."""

from __future__ import annotations

import io
import json
import subprocess
import sys
import tempfile
import time
import urllib.parse
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import pymupdf as fitz
from PIL import Image, ImageDraw

from puthipress.job_manager import JobManager, safe_epub_filename
from puthipress.models import ConvertOptions, parse_page_range
from puthipress.ocr_gemini import (
    DailyQuotaExceededError,
    RequestRateLimiter,
    _is_gemini_3_or_newer,
    _is_gemini_4,
    build_generation_config,
    resolve_effective_thinking_level,
    split_batch_response,
    validate_ocr_model_id,
)
from puthipress.ocr_tesseract import _looks_like_heading, choose_tess_lang
from puthipress.pdf_analyzer import has_legacy_bengali_encoding, is_blank_scan_image
from puthipress.text_extractor import CHAPTER_TEXT_RE


def make_english_digital_pdf(path: Path) -> None:
    doc = fitz.open()
    # Page 1: Chapter 1
    p1 = doc.new_page(width=595, height=842)
    p1.insert_text((240, 48), "Sample Monograph", fontsize=9)
    p1.insert_text((210, 140), "Chapter 1", fontsize=18, fontname="hebo")
    p1.insert_text((170, 172), "The River and the Delta", fontsize=16, fontname="hebo")
    p1.insert_textbox(
        fitz.Rect(72, 220, 520, 290),
        "    Every monsoon reshaped the eastern plains across centuries of alluvial drift.\n"
        "Historical cartographers noted major shifts in river channels with extraordi-\n"
        "nary detail across successive surveys and archival revenue chronicles.",
        fontsize=11,
        fontname="helv",
        lineheight=1.2,
    )
    p1.insert_text(
        (96, 300),
        "This paragraph stays unfinished at the bottom so the reader tests cross-page",
        fontsize=11,
        fontname="helv",
    )
    p1.insert_text((292, 804), "1", fontsize=9)

    # Page 2: continuation + emphasis
    p2 = doc.new_page(width=595, height=842)
    p2.insert_text((240, 48), "Sample Monograph", fontsize=9)
    p2.insert_text(
        (72, 110),
        "paragraph joining smoothly with zero awkward breaks between facing leaves.",
        fontsize=11,
        fontname="helv",
    )
    p2.insert_text((96, 150), "Italicized reference text in surveys.", fontsize=11, fontname="heit")
    p2.insert_text((292, 804), "2", fontsize=9)

    # Page 3: Chapter 2
    p3 = doc.new_page(width=595, height=842)
    p3.insert_text((240, 48), "Sample Monograph", fontsize=9)
    p3.insert_text((210, 140), "Chapter 2", fontsize=18, fontname="hebo")
    p3.insert_text((178, 172), "Trade Ports and Memory", fontsize=16, fontname="hebo")
    p3.insert_text(
        (96, 230),
        "Maritime merchants recorded rice exports linking Bengal ports to Southeast Asia.",
        fontsize=11,
        fontname="helv",
    )
    p3.insert_text((292, 804), "3", fontsize=9)
    doc.set_metadata({"title": "The River and the Delta", "author": "Test Author"})
    doc.save(str(path))
    doc.close()


def make_bengali_digital_pdf(path: Path) -> None:
    doc = fitz.open()
    for pno, heading, body in [
        (
            "১",
            "প্রথম অধ্যায়",
            "বাংলা ভাষা ও সাহিত্যের ইতিহাসে নদীর ভূমিকা অত্যন্ত গভীর। Orientalism এবং আধুনিক সমাজবিজ্ঞানের আলোকে এই আলোচনা বিস্তৃত হয়েছে।",
        ),
        (
            "২",
            "দ্বিতীয় অধ্যায়",
            "পূর্ববাংলার পাললিক ব-দ্বীপে কৃষিভিত্তিক জনপদের বিস্তার ঘটেছে কয়েক শতাব্দী জুড়ে। ঐতিহাসিক নথিপত্রে তার স্পষ্ট প্রমাণ মেলে।",
        ),
    ]:
        page = doc.new_page(width=595, height=842)
        page.insert_htmlbox(
            fitz.Rect(72, 90, 523, 740),
            f"<h1 style='font-size:19pt;text-align:center;'>{heading}</h1>"
            f"<p style='font-size:12pt;line-height:1.6;'>{body}</p>",
        )
        page.insert_htmlbox(
            fitz.Rect(250, 785, 345, 820),
            f"<p style='font-size:10pt;text-align:center;'>{pno}</p>",
        )
    doc.save(str(path))
    doc.close()


def make_scanned_pdf(path: Path, page_files: list[Path]) -> None:
    doc = fitz.open()
    for img_path in page_files:
        im = Image.open(img_path)
        w, h = im.size
        page = doc.new_page(width=w * 0.6, height=h * 0.6)
        page.insert_image(page.rect, filename=str(img_path))
    doc.save(str(path))
    doc.close()


def wait_job(mgr: JobManager, job_id: str, timeout: float = 90.0) -> dict:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        st = mgr.get_job(job_id)
        if st["status"] in ("completed", "error", "cancelled"):
            return st
        time.sleep(0.15)
    raise TimeoutError(f"Job {job_id} timed out")


def assert_epub_ok(epub_path: Path, res: dict, label: str) -> None:
    assert epub_path.is_file(), f"[{label}] EPUB missing"
    assert res["xml_valid"], f"[{label}] XML errors: {res['xml_errors']}"
    ec = res.get("epubcheck") or {}
    if ec.get("ran"):
        assert ec["valid"], f"[{label}] EPUBCheck failed: {ec['messages']}"
        assert ec["warnings"] == 0, f"[{label}] EPUBCheck warnings: {ec['messages']}"
    with zipfile.ZipFile(epub_path) as zf:
        assert zf.namelist()[0] == "mimetype"
        assert zf.getinfo("mimetype").compress_type == zipfile.ZIP_STORED
    print(
        f"  [PASS] {label}: {res['file_size_bytes']/1024:.0f} KB | "
        f"{res['chapter_count']} ch | {res['word_count']} words | "
        f"{res['footnote_count']} fn | {res['figure_count']} fig | "
        f"epubcheck={'PASS(0E/0W)' if ec.get('ran') else 'n/a'}"
    )


def run_tests() -> None:
    print("1. Unit checks...")
    assert parse_page_range("", 10) == list(range(1, 11))
    assert parse_page_range("১-৩, 5, 9-10", 10) == [1, 2, 3, 5, 9, 10]
    assert parse_page_range("8-6", 10) == [6, 7, 8]
    try:
        parse_page_range("abc", 10)
        raise AssertionError("Expected ValueError")
    except ValueError:
        pass
    assert safe_epub_filename('বাঙালি/মুসলমান: "প্রশ্ন"?') == "বাঙালি_মুসলমান_প্রশ্ন.epub"
    # Bijoy pattern check on mock page without fonts
    dummy = fitz.open()
    dp = dummy.new_page()
    assert has_legacy_bengali_encoding(dp, "evsjv Avgv‡`i †`k Avwg K‡i n‡q‡Q gvbyl")
    assert not has_legacy_bengali_encoding(dp, "বাংলা আমাদের দেশ এবং আমরা বাংলায় কথা বলি।")
    dummy.close()
    print("  [PASS] Unit helpers")

    with tempfile.TemporaryDirectory(prefix="puthipress_test_") as td:
        tmp = Path(td)
        mgr = JobManager(tmp / "data")

        # 2. Digital English PDF
        print("2. Digital English PDF -> EPUB 3...")
        en_pdf = tmp / "sample_en.pdf"
        make_english_digital_pdf(en_pdf)
        job_en = mgr.create_job_from_pdf(en_pdf, "sample_en.pdf")
        assert job_en["analysis"]["doc_type"] == "digital_text"
        assert job_en["analysis"]["detected_language"] == "en"
        mgr.start_job(job_en["job_id"], ConvertOptions(title="The River and the Delta", author="Test Author", mode="auto"))
        done_en = wait_job(mgr, job_en["job_id"])
        assert done_en["status"] == "completed", done_en
        assert done_en["result"]["chapter_count"] >= 2
        epub_en, _ = mgr.get_epub_path(job_en["job_id"])
        with zipfile.ZipFile(epub_en) as zf:
            ch1_html = zf.read("OEBPS/text/sec_001.xhtml").decode("utf-8")
            assert "extraordinary detail" in ch1_html, "Soft wrap hyphen not rejoined"
            assert "cross-page" in ch1_html and "paragraph joining smoothly" in ch1_html
            assert "Sample Monograph" not in ch1_html, "Running header was not stripped"
            assert "OEBPS/fonts/NotoSerif-Regular.ttf" in zf.namelist()
        assert_epub_ok(epub_en, done_en["result"], "Digital English")

        # 3. Digital Bengali + English Unicode PDF
        print("3. Digital Bengali+English Unicode PDF -> EPUB 3...")
        bn_pdf = tmp / "sample_bn.pdf"
        make_bengali_digital_pdf(bn_pdf)
        job_bn = mgr.create_job_from_pdf(bn_pdf, "বাংলা_বই.pdf")
        assert job_bn["analysis"]["doc_type"] == "digital_text"
        assert job_bn["analysis"]["detected_language"] in ("bn", "bn+en")
        mgr.start_job(job_bn["job_id"], ConvertOptions(title="বাংলার নদী ও সমাজ", author="পরীক্ষা লেখক", language="bn", mode="auto"))
        done_bn = wait_job(mgr, job_bn["job_id"])
        assert done_bn["status"] == "completed", done_bn
        epub_bn, bn_dl = mgr.get_epub_path(job_bn["job_id"])
        assert bn_dl == "বাংলার_নদী_ও_সমাজ.epub"
        with zipfile.ZipFile(epub_bn) as zf:
            all_html = "".join(zf.read(n).decode("utf-8") for n in zf.namelist() if n.endswith("xhtml") and "sec_" in n)
            assert "বাংলা" in all_html and "Orientalism" in all_html
            assert "OEBPS/fonts/NotoSerifBengali-Regular.ttf" in zf.namelist()
        assert_epub_ok(epub_bn, done_bn["result"], "Digital Bengali+English")

        for h in ["লেখকের কথা", "অবতরণিকা", "ভূমিকা", "গ্রন্থপঞ্জী", "নির্ঘণ্ট", "প্রথম অধ্যায়", "Chapter 1: Dawn"]:
            assert _looks_like_heading(h) == 1, f"Tesseract heading missed: {h}"
            assert CHAPTER_TEXT_RE.match(h), f"Text extractor heading missed: {h}"
        assert _looks_like_heading("লেখকের কথাবার্তা এখানে চলতে থাকে") is None

        # Build reusable self-contained synthetic raster pages (cover with white scanner border + rendered text + figure)
        cov_img = Image.new("RGB", (900, 1300), (255, 255, 255))
        cd = ImageDraw.Draw(cov_img)
        cd.rectangle([90, 60, 810, 1240], fill=(152, 54, 31))
        cd.rectangle([150, 180, 750, 1120], fill=(246, 240, 229))
        cov_path = tmp / "syn_cover.jpg"
        cov_img.save(cov_path, "JPEG", quality=92)

        def rasterize_html_page(html_snippet: str, out_jpg: Path, draw_box: bool = False) -> None:
            rdoc = fitz.open()
            rp = rdoc.new_page(width=595, height=842)
            rp.insert_htmlbox(fitz.Rect(68, 72, 527, 420), html_snippet)
            if draw_box:
                rp.draw_rect(fitz.Rect(150, 400, 445, 700), color=(0, 0, 0), width=2)
                rp.draw_circle(fitz.Point(297, 550), 75, color=(0.2, 0.2, 0.2), width=2)
            pix = rp.get_pixmap(dpi=170, alpha=False)
            Image.frombytes("RGB", [pix.width, pix.height], pix.samples).save(out_jpg, "JPEG", quality=92)
            rdoc.close()

        scan_p2 = tmp / "syn_p2.jpg"
        scan_p3 = tmp / "syn_p3.jpg"
        rasterize_html_page(
            "<h2 style='text-align:center;font-size:18pt;'>Chapter 1</h2>"
            "<p style='font-size:13pt;line-height:1.6;'>The quick river carried fertile silt eastward across the delta plains "
            "during every annual monsoon season. Travelers documented bustling grain markets along the coast.</p>",
            scan_p2,
            draw_box=True,
        )
        rasterize_html_page(
            "<p style='font-size:13pt;line-height:1.6;'>বাংলা ভাষা ও সাহিত্যের ইতিহাসে নদীমাতৃক জনপদের প্রভাব গভীর। "
            "প্রাচীন মানচিত্র এবং ভ্রমণবৃত্তান্তে বাণিজ্য বন্দরের বিবরণ পাওয়া যায়।</p>",
            scan_p3,
        )

        # 4. Synthetic scanned PDF -> Offline Tesseract fallback (no Gemini key)
        print("4. Synthetic scanned PDF -> Offline Tesseract fallback...")
        scan_pdf = tmp / "scanned_syn.pdf"
        make_scanned_pdf(scan_pdf, [cov_path, scan_p2, scan_p3])
        job_sc = mgr.create_job_from_pdf(scan_pdf, "sample_scan.pdf")
        assert job_sc["analysis"]["doc_type"] == "scanned"
        assert job_sc["analysis"]["cover_was_trimmed"], "Expected white scanner border trim on cover"
        mgr.start_job(job_sc["job_id"], ConvertOptions(title="Sample Scanned Book", mode="auto", language="bn+en"))
        done_sc = wait_job(mgr, job_sc["job_id"])
        assert done_sc["status"] == "completed", done_sc
        assert done_sc["page_info"]["1"]["method"] == "cover_skip"
        assert done_sc["page_info"]["2"]["method"] == "tesseract"
        assert done_sc["result"]["word_count"] >= 20
        epub_sc, _ = mgr.get_epub_path(job_sc["job_id"])
        assert_epub_ok(epub_sc, done_sc["result"], "Scanned PDF (Tesseract)")

        # 5. Mocked Gemini Vision OCR with auto-cropped diagram, footnotes, CONT footnote, table, formula, index links, crosscheck
        print("5. Mocked Gemini Vision OCR (figure auto-crop + footnotes + tables + index links + crosscheck)...")
        call_count = [0]

        def fake_gemini(image_bytes: bytes, prompt: str, api_key: str, model: str, mime_type: str = "image/jpeg") -> str:
            call_count[0] += 1
            assert api_key == "TEST_SECRET_KEY_NEVER_PERSIST"
            if "page 2 " in prompt:
                return """```markdown
<!-- PDF_PAGE: 002 | BOOK_PAGE: ৯১ -->

# চতুর্থ অধ্যায়

# নদীর গতিপথ ও জনপদ[^১]

নদীমাতৃক বাংলায় পলিমাটির বিস্তার দীর্ঘকাল ধরে জনপদের রূপরেখা বদলে দিয়েছে। *এই উদ্ধৃতি পরের*

[[FIGURE: 470,245,838,755 | চিত্র : নমুনা নদীতীর ডায়াগ্রাম]]

গবেষকদের বর্ণনায় দেখা যায় এপার-

---FOOTNOTES---
[^১]: এটি প্রথম টীকা এবং সূত্র `[(৮\\*৮)+(৬৪\\*৬৪)]`। এটি পরের পাতায় চলবে
```"""
            if "page 3 " in prompt:
                return """<!-- PDF_PAGE: 003 | BOOK_PAGE: ৯২ -->

{{CONT}} ওপার দুই তীরেই *বাণিজ্য বন্দর গড়ে উঠেছিল*।

| অঞ্চল | ১৬০০ | ১৬৫০ |
| :--- | :---: | :---: |
| উত্তর-পূর্ব | ১০,২০০ | ২৪,৫০০ |

:::poem
নদীর কূলে নৌকা বাঁধা, পাল তোলা ওই দূরে,
হাওয়ার সাথে ভাসে মাঝি চেনা ভাটিয়াল সুরে।
:::

---FOOTNOTES---
[^CONT]: এবং এখানে নির্বিঘ্নে শেষ হয়েছে।
"""
            return """<!-- PDF_PAGE: 004 | BOOK_PAGE: ১৭৩ -->

# নির্ঘণ্ট

## ব

বাণিজ্য বন্দর – ৯১, ৯২
"""

        gmgr = JobManager(tmp / "gdata", gemini_transport=fake_gemini)
        gpdf = tmp / "gemini_syn.pdf"
        make_scanned_pdf(gpdf, [cov_path, scan_p2, scan_p3, scan_p3])
        jg = gmgr.create_job_from_pdf(gpdf, "gemini_book.pdf")
        gmgr.start_job(
            jg["job_id"],
            ConvertOptions(
                title="ভিশন ওসিআর পরীক্ষা",
                author="নমুনা লেখক",
                isbn="978-0-306-40615-7",
                mode="gemini",
                gemini_api_key="TEST_SECRET_KEY_NEVER_PERSIST",
                crosscheck_tesseract=True,
                concurrency=2,
            ),
        )
        dg = wait_job(gmgr, jg["job_id"])
        assert dg["status"] == "completed", dg
        meta_raw = (tmp / "gdata" / "jobs" / jg["job_id"] / "meta.json").read_text(encoding="utf-8")
        assert "TEST_SECRET_KEY_NEVER_PERSIST" not in meta_raw, "API key leaked to disk!"
        assert dg["result"]["figure_count"] == 1
        assert dg["result"]["footnote_count"] == 1
        assert dg["result"]["table_count"] == 1
        assert dg["page_info"]["2"]["similarity"] is not None
        epub_g, _ = gmgr.get_epub_path(jg["job_id"])
        with zipfile.ZipFile(epub_g) as zf:
            sec1 = zf.read("OEBPS/text/sec_001.xhtml").decode("utf-8")
            sec2 = zf.read("OEBPS/text/sec_002.xhtml").decode("utf-8")
            assert "fig_p002_1.jpg" in sec1
            assert "OEBPS/images/fig_p002_1.jpg" in zf.namelist()
            assert "এপার-" in sec1 and "ওপার" in sec1
            assert "[(৮*৮)+(৬৪*৬৪)]" in sec1
            assert "এবং এখানে নির্বিঘ্নে শেষ হয়েছে।" in sec1
            assert 'href="sec_001.xhtml#page-91"' in sec2
            assert 'href="sec_001.xhtml#page-92"' in sec2
        assert_epub_ok(epub_g, dg["result"], "Gemini Vision Mock + Figure Auto-Crop")

        # Verify cached resume doesn't re-call Gemini
        prev_calls = call_count[0]
        gmgr.start_job(jg["job_id"], ConvertOptions(title="ভিশন ওসিআর পরীক্ষা", mode="gemini", gemini_api_key="TEST_SECRET_KEY_NEVER_PERSIST"))
        dg2 = wait_job(gmgr, jg["job_id"])
        assert dg2["status"] == "completed"
        assert call_count[0] == prev_calls, f"Expected cached resume (0 calls), got {call_count[0] - prev_calls}"
        print("  [PASS] Resumable cache skipped already-OCR'd pages (0 duplicate calls)")

        # 5b. v1.0.1 checks: strict Bengali Tesseract refusal, Gemini 3+/4 detection, batch OCR & omission recovery
        print("5b. Strict Bengali Tesseract check, Gemini 3+/4 & multi-page batch OCR recovery...")
        eng_only_status = {"available": True, "languages": ["eng"], "has_ben": False, "has_eng": True}
        for req_lang, strict_bn in [("bn", False), ("bn+en", False), ("auto", True)]:
            try:
                choose_tess_lang(req_lang, eng_only_status, strict_auto_bn=strict_bn)
                raise AssertionError(f"Expected RuntimeError for {req_lang} (strict={strict_bn}) without ben")
            except RuntimeError as e:
                assert "ben.traineddata" in str(e), str(e)
        assert choose_tess_lang("en", eng_only_status) == "eng"
        assert choose_tess_lang("auto", {"available": True, "languages": ["ben", "eng"], "has_ben": True, "has_eng": True}) == "ben+eng"

        for modern in ["gemini-3.5-flash-lite", "gemini-3.6-flash", "gemini-3.8-flash", "gemini-3.1-flash-lite", "gemini-4-hydrogen", "gemini-4-carbon"]:
            assert _is_gemini_3_or_newer(modern), f"Expected modern: {modern}"
        for legacy in ["gemini-2.5-flash", "gemini-2.0-flash", "gemini-1.5-pro"]:
            assert not _is_gemini_3_or_newer(legacy), f"Expected legacy: {legacy}"

        parsed_delim = split_batch_response(
            "<<<PUTHIPRESS_PAGE:2>>>\n<!-- PDF_PAGE: 002 | BOOK_PAGE: ১ -->\nকথা এক।\n\n"
            "<<<PUTHIPRESS_PAGE:3>>>\n<!-- PDF_PAGE: 003 | BOOK_PAGE: ২ -->\nকথা দুই।",
            [2, 3],
        )
        assert set(parsed_delim.keys()) == {2, 3} and "কথা এক" in parsed_delim[2] and "কথা দুই" in parsed_delim[3]
        parsed_fallback = split_batch_response(
            "<!-- PDF_PAGE: 002 | BOOK_PAGE: ১ -->\nঅংশ এক।\n\n<!-- PDF_PAGE: 003 | BOOK_PAGE: ২ -->\nঅংশ দুই।",
            [2, 3],
        )
        assert set(parsed_fallback.keys()) == {2, 3}

        batch_calls: list[tuple[list[int], str]] = []
        single_recoveries: list[str] = []

        def fake_gemini_batch(page_images, prompt: str, api_key: str, model: str, thinking_level: str = "minimal") -> str:
            pnos = [p for p, _, _ in page_images]
            batch_calls.append((pnos, thinking_level))
            assert model == "gemini-3.5-flash-lite"
            assert thinking_level == "low"
            # Intentionally omit page 4 so automatic single-page recovery is exercised!
            return (
                "<<<PUTHIPRESS_PAGE:2>>>\n"
                "<!-- PDF_PAGE: 002 | BOOK_PAGE: ১ -->\n\n"
                "# প্রথম অধ্যায়\n\n"
                "ব্যাচ রিকোয়েস্টের প্রথম পাতার পরিষ্কার বাংলা অনুচ্ছেদ।\n\n"
                "<<<PUTHIPRESS_PAGE:3>>>\n"
                "<!-- PDF_PAGE: 003 | BOOK_PAGE: ২ -->\n\n"
                "ব্যাচ রিকোয়েস্টের দ্বিতীয় পাতার অনুচ্ছেদ।\n"
            )

        def fake_gemini_recovery(image_bytes: bytes, prompt: str, api_key: str, model: str, mime_type: str = "image/jpeg") -> str:
            single_recoveries.append(prompt)
            return (
                "<!-- PDF_PAGE: 004 | BOOK_PAGE: ৩ -->\n\n"
                "স্বয়ংক্রিয় রিকভারি হওয়া চতুর্থ পাতার সম্পূর্ণ বাংলা লেখা।\n"
            )

        bmgr = JobManager(
            tmp / "bdata",
            gemini_transport=fake_gemini_recovery,
            gemini_batch_transport=fake_gemini_batch,
        )
        bpdf = tmp / "batch_syn.pdf"
        make_scanned_pdf(bpdf, [cov_path, scan_p2, scan_p3, scan_p3])
        jb = bmgr.create_job_from_pdf(bpdf, "batch_book.pdf")
        bmgr.start_job(
            jb["job_id"],
            ConvertOptions(
                title="ব্যাচ ওসিআর পরীক্ষা",
                mode="gemini",
                gemini_api_key="TEST_BATCH_SECRET",
                gemini_model="gemini-3.5-flash-lite",
                thinking_level="low",
                batch_size=3,
                concurrency=2,
            ),
        )
        db = wait_job(bmgr, jb["job_id"])
        assert db["status"] == "completed", db
        assert len(batch_calls) == 1 and batch_calls[0] == ([2, 3, 4], "low"), f"Unexpected batch calls: {batch_calls}"
        assert len(single_recoveries) == 1 and "page 4 " in single_recoveries[0], "Expected automatic single-page recovery for omitted page 4"
        epub_b, _ = bmgr.get_epub_path(jb["job_id"])
        with zipfile.ZipFile(epub_b) as zf:
            all_b = "".join(zf.read(n).decode("utf-8") for n in zf.namelist() if n.endswith(".xhtml") and "sec_" in n)
            assert "প্রথম পাতার" in all_b and "দ্বিতীয় পাতার" in all_b and "রিকভারি হওয়া চতুর্থ পাতার" in all_b
        assert_epub_ok(epub_b, db["result"], "Gemini Batch OCR + Omission Recovery")

        # 5c. v1.0.3 checks: Gemini 4 minimal->low fix, mediaResolution, Live/TTS guard, blank-scan skip, RPM limiter & quota fallback
        print("5c. Gemini 4 thinking/config fix, Live/TTS guard, blank-scan skip, RPM pacer & daily-quota fallback...")
        assert _is_gemini_4("gemini-4-hydrogen") and _is_gemini_4("gemini-4-neon") and _is_gemini_4("gemini-4-carbon")
        assert not _is_gemini_4("gemini-3.5-flash-lite") and not _is_gemini_4("gemini-3.8-flash")
        assert resolve_effective_thinking_level("gemini-4-hydrogen", "minimal") == "low"
        assert resolve_effective_thinking_level("gemini-4-neon", "minimal") == "low"
        assert resolve_effective_thinking_level("gemini-3.5-flash-lite", "minimal") == "minimal"

        g4_cfg = build_generation_config("gemini-4-hydrogen", 6, thinking_level="minimal", media_resolution="low")
        assert g4_cfg["thinkingConfig"] == {"thinkingLevel": "low"}, g4_cfg
        assert g4_cfg["maxOutputTokens"] >= 32768, g4_cfg
        assert g4_cfg["mediaResolution"] == "MEDIA_RESOLUTION_LOW", g4_cfg
        g3_cfg = build_generation_config("gemini-3.5-flash-lite", 1, thinking_level="minimal", media_resolution="medium")
        assert g3_cfg["thinkingConfig"] == {"thinkingLevel": "minimal"}, g3_cfg
        assert g3_cfg["mediaResolution"] == "MEDIA_RESOLUTION_MEDIUM", g3_cfg

        for bad_model in ["gemini-4-live", "gemini-2.5-flash-preview-tts", "text-embedding-004"]:
            try:
                validate_ocr_model_id(bad_model)
                raise AssertionError(f"Expected ValueError rejecting incompatible model: {bad_model}")
            except ValueError as ve:
                assert bad_model in str(ve) or "OCR" in str(ve) or "Live" in str(ve), str(ve)

        # Blank-scan detector: white sheet + thin outer scanner shadow = blank; sparse printed page = non-blank
        blank_im = Image.new("RGB", (800, 1100), (253, 253, 253))
        bd = ImageDraw.Draw(blank_im)
        bd.rectangle([0, 0, 799, 18], fill=(120, 120, 120))  # thin outer scanner edge shadow (<5%)
        assert is_blank_scan_image(blank_im), "Pure white scan with edge shadow should be detected as blank"
        blank_jpg = tmp / "syn_blank.jpg"
        blank_im.save(blank_jpg, "JPEG", quality=90)
        assert not is_blank_scan_image(Image.open(scan_p3)), "Printed Bengali scan should NOT be detected as blank"

        # Rate limiter interval math & cooperative spacing
        rl5 = RequestRateLimiter(5)
        assert abs(rl5.min_interval - 12.0) < 0.01
        rl_fast = RequestRateLimiter(60)
        rl_fast.min_interval = 0.08
        t0 = time.monotonic()
        rl_fast.acquire()
        rl_fast.acquire()
        assert (time.monotonic() - t0) >= 0.065, "RequestRateLimiter did not pace consecutive requests"

        # End-to-end: 7-page scanned PDF (page 1 cover, pages 2-5 text, page 6 blank scan, page 7 text)
        # Batch=6 puts all 6 scanned pages into 1 batch; page 6 is skipped locally (0 tokens, 0 RPM);
        # gemini-4-hydrogen raises DailyQuotaExceededError -> automatically switches to gemini-3.5-flash-lite!
        fb_models_called: list[tuple[str, list[int]]] = []

        def fake_quota_fallback_batch(page_images, prompt: str, api_key: str, model: str, thinking_level: str = "minimal") -> str:
            pnos = [p for p, _, _ in page_images]
            fb_models_called.append((model, pnos))
            if model == "gemini-4-hydrogen":
                raise DailyQuotaExceededError("GenerateRequestsPerDayPerProjectPerModel exhausted")
            assert model == "gemini-3.5-flash-lite", f"Unexpected fallback model: {model}"
            chunks = []
            for p in pnos:
                hdr = "# প্রথম অধ্যায়\n\n" if p == 2 else ""
                chunks.append(
                    f"<<<PUTHIPRESS_PAGE:{p}>>>\n"
                    f"<!-- PDF_PAGE: {p:03d} | BOOK_PAGE: {p - 1} -->\n\n"
                    f"{hdr}স্বয়ংক্রিয় ফলব্যাক মডেলে রূপান্তরিত পাতা {p}-এর সম্পূর্ণ বাংলা অনুচ্ছেদ।\n"
                )
            return "\n\n".join(chunks)

        fmgr = JobManager(tmp / "fbdata", gemini_batch_transport=fake_quota_fallback_batch)
        fpdf = tmp / "fallback_syn.pdf"
        make_scanned_pdf(fpdf, [cov_path, scan_p2, scan_p3, scan_p2, scan_p3, blank_jpg, scan_p3])
        jf = fmgr.create_job_from_pdf(fpdf, "fallback_book.pdf")
        fmgr.start_job(
            jf["job_id"],
            ConvertOptions(
                title="কোটা ফলব্যাক পরীক্ষা",
                mode="gemini",
                gemini_api_key="TEST_FB_SECRET",
                gemini_model="gemini-4-hydrogen",
                thinking_level="minimal",
                media_resolution="low",
                batch_size=6,
                max_rpm=0,
                fallback_model="gemini-3.5-flash-lite",
                concurrency=1,
            ),
        )
        df = wait_job(fmgr, jf["job_id"])
        assert df["status"] == "completed", df
        assert df["page_info"]["6"]["method"] == "blank", f"Blank scanned page 6 was not skipped locally: {df['page_info']}"
        assert fb_models_called == [
            ("gemini-4-hydrogen", [2, 3, 4, 5, 7]),
            ("gemini-3.5-flash-lite", [2, 3, 4, 5, 7]),
        ], f"Unexpected fallback call trace: {fb_models_called}"
        epub_f, _ = fmgr.get_epub_path(jf["job_id"])
        assert_epub_ok(epub_f, df["result"], "Gemini 4 Blank-Scan Skip + Auto-Fallback")

        # Verify daily quota exhaustion WITHOUT fallback pauses cleanly preserving cached state
        def fake_always_exhausted(page_images, prompt: str, api_key: str, model: str, thinking_level: str = "minimal") -> str:
            raise DailyQuotaExceededError("TokensPerDay exceeded")

        pmgr = JobManager(tmp / "pdata", gemini_batch_transport=fake_always_exhausted)
        ppdf = tmp / "pause_syn.pdf"
        make_scanned_pdf(ppdf, [cov_path, scan_p2, scan_p3])
        jp = pmgr.create_job_from_pdf(ppdf, "pause_book.pdf")
        pmgr.start_job(
            jp["job_id"],
            ConvertOptions(
                title="কোটা বিরতি পরীক্ষা",
                mode="gemini",
                gemini_api_key="TEST_PAUSE_SECRET",
                gemini_model="gemini-4-hydrogen",
                fallback_model="",
                batch_size=2,
                concurrency=1,
            ),
        )
        dp = wait_job(pmgr, jp["job_id"])
        assert dp["status"] == "cancelled" and "Daily quota" in (dp.get("message") or ""), dp
        print("  [PASS] Gemini 4 config/guard, blank-scan skip (0 RPM/TPD), RPM pacer & daily-quota fallback/pause")

        # 6. FastAPI endpoint tests using Starlette/FastAPI HTTP via live localhost ephemeral thread
        print("6. FastAPI API integration (upload, cover, edit, rebuild, download, traversal guard)...")
        import socket
        import threading
        import urllib.error
        import urllib.request
        import uvicorn
        from puthipress.server import create_app

        s = socket.socket()
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
        s.close()

        api_app = create_app(data_dir=tmp / "api_data", persist_config=False)
        srv = uvicorn.Server(uvicorn.Config(api_app, host="127.0.0.1", port=port, log_level="error"))
        th = threading.Thread(target=srv.run, daemon=True)
        th.start()
        base = f"http://127.0.0.1:{port}"
        for _ in range(40):
            try:
                with urllib.request.urlopen(f"{base}/api/health", timeout=1) as r:
                    if r.status == 200:
                        health = json.loads(r.read().decode("utf-8"))
                        break
            except Exception:
                time.sleep(0.1)
        assert health["bundled_fonts"] == 6
        assert "storage" in health and health["storage"]["data_dir"]

        # Verify zero persistent renders/build/tmp bloat on completed Tesseract & Gemini batch jobs
        sc_jdir = tmp / "data" / "jobs" / job_sc["job_id"]
        assert not (sc_jdir / "renders").exists(), "Tesseract job left persistent renders/ directory"
        assert not (sc_jdir / "build").exists(), "Tesseract job left persistent build/ directory"
        assert not any((tmp / "data" / ".tmp").iterdir()), "Leftover files in .tmp/ after Tesseract OCR"
        b_jdir = tmp / "bdata" / "jobs" / jb["job_id"]
        assert not (b_jdir / "renders").exists(), "Gemini batch job left persistent renders/ directory"
        assert not (b_jdir / "build").exists(), "Gemini batch job left persistent build/ directory"
        assert not any((tmp / "bdata" / ".tmp").iterdir()), "Leftover files in .tmp/ after Gemini batch OCR"

        def post_multipart(url: str, field: str, fname: str, content: bytes, ctype: str):
            boundary = "----PuthiPressTestBoundary77"
            body = (
                f"--{boundary}\r\n"
                f'Content-Disposition: form-data; name="{field}"; filename="{fname}"\r\n'
                f"Content-Type: {ctype}\r\n\r\n"
            ).encode("utf-8") + content + f"\r\n--{boundary}--\r\n".encode("utf-8")
            req = urllib.request.Request(url, data=body, headers={"Content-Type": f"multipart/form-data; boundary={boundary}"})
            return urllib.request.urlopen(req, timeout=20)

        # Reject non-PDF
        try:
            post_multipart(f"{base}/api/upload", "file", "evil.txt", b"hello", "text/plain")
            raise AssertionError("Should reject non-PDF")
        except urllib.error.HTTPError as e:
            assert e.code == 400

        # Upload sample Bengali PDF
        bn_pdf2 = tmp / "api_bn.pdf"
        make_bengali_digital_pdf(bn_pdf2)
        with post_multipart(f"{base}/api/upload", "file", "test_bn.pdf", bn_pdf2.read_bytes(), "application/pdf") as r:
            ujob = json.loads(r.read().decode("utf-8"))
        jid = ujob["job_id"]

        # Cover preview & custom cover upload
        with urllib.request.urlopen(f"{base}/api/jobs/{jid}/cover?crop=1") as r:
            assert r.headers["Content-Type"].startswith("image/jpeg")
        buf = io.BytesIO()
        Image.new("RGB", (400, 600), (140, 50, 30)).save(buf, format="PNG")
        with post_multipart(f"{base}/api/jobs/{jid}/cover", "file", "custom.png", buf.getvalue(), "image/png") as r:
            assert json.loads(r.read())["width"] == 400

        # Upfront API rejection of incompatible Live API model (gemini-4-live)
        req_bad_model = urllib.request.Request(
            f"{base}/api/jobs/{jid}/start",
            data=json.dumps({
                "title": "Bad Model Test",
                "mode": "gemini",
                "gemini_api_key": "TEST_DUMMY_KEY",
                "gemini_model": "gemini-4-live",
            }).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        try:
            urllib.request.urlopen(req_bad_model)
            raise AssertionError("Expected HTTP 400 for gemini-4-live")
        except urllib.error.HTTPError as e:
            assert e.code == 400
            err_body = e.read().decode("utf-8", errors="replace")
            assert "gemini-4-live" in err_body or "Live" in err_body, err_body

        # Start conversion with per-book custom output_dir
        custom_book_out = tmp / "custom_book_epubs"
        req = urllib.request.Request(
            f"{base}/api/jobs/{jid}/start",
            data=json.dumps({
                "title": "এপিআই বাংলা বই",
                "mode": "auto",
                "output_dir": str(custom_book_out),
            }).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with urllib.request.urlopen(req) as r:
            assert r.status == 200
        for _ in range(50):
            with urllib.request.urlopen(f"{base}/api/jobs/{jid}") as r:
                cur = json.loads(r.read().decode("utf-8"))
            if cur["status"] == "completed":
                break
            time.sleep(0.15)
        assert cur["status"] == "completed"
        assert (custom_book_out / "এপিআই_বাংলা_বই.epub").is_file(), "Custom per-book output_dir copy missing"

        # ZIP-backed preview & in-memory scan rendering write ZERO bytes to renders/ or build/
        with urllib.request.urlopen(f"{base}/api/jobs/{jid}/preview/text/sec_001.xhtml") as r:
            assert r.status == 200 and "বাংলা" in r.read().decode("utf-8")
        with urllib.request.urlopen(f"{base}/api/jobs/{jid}/preview/fonts/NotoSerif-Regular.ttf") as r:
            assert r.status == 200 and len(r.read()) > 50_000
        with urllib.request.urlopen(f"{base}/api/jobs/{jid}/pages/1/image") as r:
            assert r.headers["Content-Type"].startswith("image/jpeg") and len(r.read()) > 1000
        api_jdir = tmp / "api_data" / "jobs" / jid
        assert not (api_jdir / "renders").exists(), "In-memory scan preview unexpectedly created renders/"
        assert not (api_jdir / "build").exists(), "ZIP-backed preview unexpectedly left build/"

        # Save As to explicit custom target path
        save_as_dest = tmp / "my_saved_copy" / "custom_name.epub"
        req_sa = urllib.request.Request(
            f"{base}/api/jobs/{jid}/save-as",
            data=json.dumps({"target_path": str(save_as_dest)}).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with urllib.request.urlopen(req_sa) as r:
            sa_res = json.loads(r.read().decode("utf-8"))
            assert sa_res["saved_path"] == str(save_as_dest.resolve())
        assert save_as_dest.is_file() and save_as_dest.read_bytes().startswith(b"PK")

        # Edit page 1 Markdown & rebuild
        with urllib.request.urlopen(f"{base}/api/jobs/{jid}/pages/1") as r:
            p1_data = json.loads(r.read().decode("utf-8"))
        edited_md = p1_data["markdown"] + "\n\nবিশেষ_সম্পাদিত_টোকেন_২০২৬।\n"
        req_put = urllib.request.Request(
            f"{base}/api/jobs/{jid}/pages/1",
            data=json.dumps({"markdown": edited_md}).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="PUT",
        )
        with urllib.request.urlopen(req_put) as r:
            assert json.loads(r.read())["edited"] is True

        req_rb = urllib.request.Request(f"{base}/api/jobs/{jid}/rebuild", data=b"{}", headers={"Content-Type": "application/json"}, method="POST")
        with urllib.request.urlopen(req_rb) as r:
            rebuilt = json.loads(r.read().decode("utf-8"))
            assert rebuilt["result"]["xml_valid"]

        # Download & inspect edited text + RFC 5987 header
        with urllib.request.urlopen(f"{base}/api/jobs/{jid}/download") as r:
            cd = r.headers["Content-Disposition"]
            assert "filename*=UTF-8''" in cd
            dl_bytes = r.read()
        with zipfile.ZipFile(io.BytesIO(dl_bytes)) as zf:
            sec_text = zf.read("OEBPS/text/sec_001.xhtml").decode("utf-8")
            assert "বিশেষ_সম্পাদিত_টোকেন_২০২৬" in sec_text

        # Path traversal check on ZIP-backed preview route
        try:
            urllib.request.urlopen(f"{base}/api/jobs/{jid}/preview/%2e%2e/%2e%2e/source.pdf")
            raise AssertionError("Traversal must be blocked")
        except urllib.error.HTTPError as e:
            assert e.code in (400, 404)

        # 6b. Manual Edit & Build Recovery when extraction fails (blank PDF -> error -> user edits & attaches page image -> builds valid EPUB)
        print("6b. Manual Edit & Build Recovery + Storage Migration & Cleanup API...")
        blank_pdf = tmp / "blank_fail.pdf"
        bdoc = fitz.open()
        bdoc.new_page(width=595, height=842)
        bdoc.new_page(width=595, height=842)
        bdoc.save(str(blank_pdf))
        bdoc.close()

        with post_multipart(f"{base}/api/upload", "file", "blank_fail.pdf", blank_pdf.read_bytes(), "application/pdf") as r:
            fjob = json.loads(r.read().decode("utf-8"))
        fid = fjob["job_id"]

        # Run auto mode -> fails cleanly with no readable text
        req_f = urllib.request.Request(
            f"{base}/api/jobs/{fid}/start",
            data=json.dumps({"title": "ম্যানুয়াল রিকভারি বই", "mode": "auto", "auto_cleanup_source": True}).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with urllib.request.urlopen(req_f) as r:
            assert r.status == 200
        for _ in range(40):
            with urllib.request.urlopen(f"{base}/api/jobs/{fid}") as r:
                fcur = json.loads(r.read().decode("utf-8"))
            if fcur["status"] in ("completed", "error", "cancelled"):
                break
            time.sleep(0.1)
        assert fcur["status"] == "error", f"Expected blank PDF failure, got {fcur['status']}"

        # All pages are still listed & editable; attach page 2 image + write manual Bangla text on page 1 -> rebuild
        with urllib.request.urlopen(f"{base}/api/jobs/{fid}/pages") as r:
            fpages = json.loads(r.read().decode("utf-8"))["pages"]
            assert len(fpages) == 2
        with urllib.request.urlopen(f"{base}/api/jobs/{fid}/pages/1") as r:
            fp1 = json.loads(r.read().decode("utf-8"))
            assert "PDF_PAGE: 001" in fp1["markdown"] and fp1["has_source"] is True

        req_att = urllib.request.Request(f"{base}/api/jobs/{fid}/pages/2/attach-image", data=b"", method="POST")
        with urllib.request.urlopen(req_att) as r:
            att = json.loads(r.read().decode("utf-8"))
            assert "[[IMAGE_FILE: page_p002.jpg" in att["tag"]

        manual_md = "<!-- PDF_PAGE: 001 | BOOK_PAGE: ১ -->\n\n# প্রথম অধ্যায়\n\nব্যর্থ হওয়া PDF থেকে নিজে সম্পাদনা করে তৈরি করা সম্পূর্ণ পরিষ্কার বাংলা প্যারাগ্রাফ।\n\n" + att["tag"] + "\n"
        req_mput = urllib.request.Request(
            f"{base}/api/jobs/{fid}/pages/1",
            data=json.dumps({"markdown": manual_md}).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="PUT",
        )
        with urllib.request.urlopen(req_mput) as r:
            assert json.loads(r.read().decode("utf-8"))["edited"] is True

        req_mrb = urllib.request.Request(f"{base}/api/jobs/{fid}/rebuild", data=b"{}", headers={"Content-Type": "application/json"}, method="POST")
        with urllib.request.urlopen(req_mrb) as r:
            recovered = json.loads(r.read().decode("utf-8"))
        assert recovered["status"] == "completed" and recovered["result"]["xml_valid"]
        assert recovered["result"]["figure_count"] == 1
        assert recovered["source_removed"] is True, "auto_cleanup_source did not remove source.pdf"
        assert not (tmp / "api_data" / "jobs" / fid / "source.pdf").exists()
        if recovered["result"]["epubcheck"].get("ran"):
            assert recovered["result"]["epubcheck"]["valid"], recovered["result"]["epubcheck"]

        # Storage stats, live cross-folder migration & cleanup API
        # Seed a synthetic legacy renders/ file on jid to verify cleanup frees it
        leg_renders = tmp / "api_data" / "jobs" / jid / "renders"
        leg_renders.mkdir(parents=True, exist_ok=True)
        (leg_renders / "page_001.jpg").write_bytes(b"X" * 32768)

        with urllib.request.urlopen(f"{base}/api/storage") as r:
            st_before = json.loads(r.read().decode("utf-8"))
        assert st_before["renders_cache_bytes"] >= 32768 and len(st_before["drives"]) >= 1

        req_cl = urllib.request.Request(
            f"{base}/api/storage/cleanup",
            data=json.dumps({"scope": "cache"}).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with urllib.request.urlopen(req_cl) as r:
            cl_res = json.loads(r.read().decode("utf-8"))
        assert cl_res["freed_bytes"] >= 32768 and cl_res["stats"]["renders_cache_bytes"] == 0

        # Live relocate working data_dir & custom output_dir with migration
        reloc_data = tmp / "relocated_drive_data"
        reloc_out = tmp / "relocated_drive_epubs"
        req_mv = urllib.request.Request(
            f"{base}/api/storage/location",
            data=json.dumps({
                "data_dir": str(reloc_data),
                "output_dir": str(reloc_out),
                "migrate_existing": True,
            }).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="PUT",
        )
        with urllib.request.urlopen(req_mv) as r:
            mv_res = json.loads(r.read().decode("utf-8"))
        assert Path(mv_res["stats"]["data_dir"]).resolve() == reloc_data.resolve()
        assert Path(mv_res["stats"]["output_dir"]).resolve() == reloc_out.resolve()
        assert mv_res["migrated"]["moved_jobs"] >= 2
        with urllib.request.urlopen(f"{base}/api/jobs/{jid}/download") as r:
            assert r.read().startswith(b"PK")

        # Cleanup completed source PDFs after migration
        req_cls = urllib.request.Request(
            f"{base}/api/storage/cleanup",
            data=json.dumps({"scope": "completed_sources"}).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with urllib.request.urlopen(req_cls) as r:
            cls_res = json.loads(r.read().decode("utf-8"))
        assert cls_res["freed_bytes"] > 0 and cls_res["stats"]["completed_source_pdfs_bytes"] == 0

        # Delete jobs
        for del_id in (jid, fid):
            req_del = urllib.request.Request(f"{base}/api/jobs/{del_id}", method="DELETE")
            with urllib.request.urlopen(req_del) as r:
                assert json.loads(r.read())["deleted"] is True

        srv.should_exit = True
        th.join(timeout=3)
        print("  [PASS] FastAPI REST, ZIP preview, Save-As, manual recovery, storage migration & cleanup")

        # 7. CLI smoke test
        print("7. CLI conversion smoke test...")
        cli_pdf = tmp / "cli_in.pdf"
        cli_out = tmp / "cli_out.epub"
        make_english_digital_pdf(cli_pdf)
        proc = subprocess.run([sys.executable, str(ROOT / "cli.py"), str(cli_pdf), "-o", str(cli_out)], capture_output=True, text=True, timeout=60)
        assert proc.returncode == 0, proc.stderr + proc.stdout
        assert cli_out.is_file() and cli_out.stat().st_size > 10_000
        print("  [PASS] CLI:", proc.stdout.strip().splitlines()[-1])

    print("\nALL PUTHIPRESS TESTS PASSED.")


if __name__ == "__main__":
    run_tests()
