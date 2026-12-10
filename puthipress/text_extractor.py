"""Structured offline extractor for digital Unicode Bengali & English PDFs using PyMuPDF.
Infers body font size, headings, bold/italic emphasis, paragraph continuations, running headers/footers,
printed page numbers, and embedded figures in vertical reading order."""

from __future__ import annotations

import collections
import io
import re
import statistics
import unicodedata
from pathlib import Path
from typing import Dict, List, Optional, Set, Tuple

import pymupdf as fitz
from PIL import Image

PAGE_NUM_RE = re.compile(r"^[\s\-–—\[\]()|।.]*([\u09E6-\u09EF0-9]{1,4}|[ivxlcdmIVXLCDM]{1,6})[\s\-–—\[\]()|।.]*$")
CHAPTER_TEXT_RE = re.compile(
    r"^(?:অধ্যায়|অধ্যায়|প্রথম অধ্যায়|প্রথম অধ্যায়|দ্বিতীয় অধ্যায়|দ্বিতীয় অধ্যায়|"
    r"তৃতীয় অধ্যায়|তৃতীয় অধ্যায়|চতুর্থ অধ্যায়|চতুর্থ অধ্যায়|পঞ্চম অধ্যায়|পঞ্চম অধ্যায়|"
    r"ষষ্ঠ অধ্যায়|সপ্তম অধ্যায়|অষ্টম অধ্যায়|নবম অধ্যায়|দশম অধ্যায়|"
    r"অবতরণিকা|ভূমিকা|লেখকের কথা|প্রাককথন|উপসংহার|উৎসর্গ|সূচিপত্র|গ্রন্থপঞ্জ[িী]|নির্ঘণ্ট|"
    r"chapter\s+[0-9ivxlc]+|part\s+[0-9ivxlc]+|book\s+[0-9ivxlc]+|"
    r"prologue|epilogue|preface|foreword|introduction|conclusion|"
    r"bibliography|references|index|acknowledgements?|dedication|table of contents)(?=$|[\s:।.\-–—])",
    re.I,
)


def _norm_header_key(s: str) -> str:
    s = unicodedata.normalize("NFC", s).strip().lower()
    s = re.sub(r"[\u09E6-\u09EF0-9]+", "#", s)
    s = re.sub(r"\s+", " ", s)
    return s


def compute_document_profile(doc: fitz.Document, page_nums: List[int]) -> Dict:
    """Measure median body font size, left margin baseline, and recurring running headers/footers."""
    sizes: List[float] = []
    left_margins: List[float] = []
    top_counter: collections.Counter = collections.Counter()
    bot_counter: collections.Counter = collections.Counter()

    sample = page_nums if len(page_nums) <= 60 else [page_nums[round(i * (len(page_nums) - 1) / 59)] for i in range(60)]
    for pno in sample:
        page = doc[pno - 1]
        ph = page.rect.height or 800.0
        d = page.get_text("dict", flags=fitz.TEXT_PRESERVE_WHITESPACE)
        page_tops: Set[str] = set()
        page_bots: Set[str] = set()
        for blk in d.get("blocks", []):
            if blk.get("type") != 0:
                continue
            bx0, by0, bx1, by1 = blk["bbox"]
            lines = blk.get("lines", [])
            blk_text_parts = []
            for ln in lines:
                lx0 = ln["bbox"][0]
                if by0 > ph * 0.1 and by1 < ph * 0.9:
                    left_margins.append(round(lx0, 1))
                for sp in ln.get("spans", []):
                    t = (sp.get("text") or "").strip()
                    if not t:
                        continue
                    blk_text_parts.append(t)
                    sz = round(float(sp.get("size", 11.0)), 1)
                    if 6.0 <= sz <= 28.0:
                        weight = min(len(t), 40)
                        sizes.extend([sz] * max(1, weight // 4))
            full_t = " ".join(blk_text_parts).strip()
            if not full_t or len(full_t) > 100:
                continue
            key = _norm_header_key(full_t)
            if by1 <= ph * 0.11:
                page_tops.add(key)
            elif by0 >= ph * 0.89:
                page_bots.add(key)
        for k in page_tops:
            top_counter[k] += 1
        for k in page_bots:
            bot_counter[k] += 1

    body_size = statistics.median(sizes) if sizes else 11.0
    # 20th percentile left margin approximates flush-left body column edge
    if left_margins:
        left_margins.sort()
        flush_left = left_margins[int(len(left_margins) * 0.2)]
    else:
        flush_left = 72.0

    min_repeat = max(3, int(len(sample) * 0.28))
    running_tops = {k for k, c in top_counter.items() if c >= min_repeat}
    running_bots = {k for k, c in bot_counter.items() if c >= min_repeat}

    # Build 1-based page -> list of top-level embedded PDF outline headings
    outline_map: Dict[int, List[str]] = collections.defaultdict(list)
    try:
        for lvl, title, pno in doc.get_toc(simple=True):
            if lvl <= 2 and pno >= 1 and title.strip():
                outline_map[pno].append(unicodedata.normalize("NFC", title.strip()))
    except Exception:
        pass

    return {
        "body_size": body_size,
        "flush_left": flush_left,
        "running_tops": running_tops,
        "running_bots": running_bots,
        "outline_map": dict(outline_map),
    }


def _format_span(text: str, bold: bool, italic: bool) -> str:
    if not text:
        return ""
    lead_ws = len(text) - len(text.lstrip(" "))
    trail_ws = len(text) - len(text.rstrip(" "))
    core = text.strip(" ")
    if not core:
        return text
    # Escape literal asterisks so Markdown rendering keeps them untouched
    core = core.replace("*", r"\*")
    if bold and italic:
        wrapped = f"***{core}***"
    elif bold:
        wrapped = f"**{core}**"
    elif italic:
        wrapped = f"*{core}*"
    else:
        wrapped = core
    return (" " * lead_ws) + wrapped + (" " * trail_ws)


def _merge_adjacent_emphasis(s: str) -> str:
    s = s.replace("******", "")
    s = s.replace("****", "")
    s = re.sub(r"(?<!\*)\*\*(?!\*)", lambda m: m.group(0), s)
    # Collapse e.g. '*foo* *bar*' -> '*foo bar*'
    for _ in range(3):
        s = re.sub(r"\*\*\*([^\*]+?)\*\*\*(\s+)\*\*\*([^\*]+?)\*\*\*", r"***\1\2\3***", s)
        s = re.sub(r"(?<!\*)\*\*([^\*]+?)\*\*(\s+)\*\*([^\*]+?)\*\*(?!\*)", r"**\1\2\3**", s)
        s = re.sub(r"(?<!\*)\*([^\*]+?)\*(\s+)\*([^\*]+?)\*(?!\*)", r"*\1\2\3*", s)
    return s


def _join_wrapped_lines(lines_text: List[str]) -> str:
    out = ""
    for raw in lines_text:
        t = re.sub(r"[ \t]+", " ", raw).strip()
        if not t:
            continue
        if not out:
            out = t
        elif out.endswith("-") and not out.endswith(" -") and not out.endswith("--"):
            # Plain English word wrapped across line -> drop hyphen; Bengali compound -> keep hyphen
            plain_tail = re.sub(r"[\*]+$", "", out)
            plain_head = re.sub(r"^[\*]+", "", t)
            if re.search(r"[a-z]{2}-$", plain_tail) and re.match(r"^[a-z]", plain_head):
                out = out[:-1] + t
            else:
                out = out + t
        else:
            out = out + " " + t
    return _merge_adjacent_emphasis(out).strip()


def extract_digital_page(
    doc: fitz.Document,
    pdf_page: int,
    profile: Dict,
    figures_dir: Path,
    strip_headers_footers: bool = True,
    extract_figures: bool = True,
    auto_chapters: bool = True,
    link_footnotes: bool = True,
    first_selected_page: bool = False,
) -> Tuple[str, str, List[str]]:
    """Extract a single 1-based Unicode PDF page into PuthiPress structured Markdown.
    Returns (markdown_text, book_page_label, extracted_figure_filenames)."""
    page = doc[pdf_page - 1]
    ph = page.rect.height or 800.0
    pw = page.rect.width or 600.0
    body_size = profile["body_size"]
    flush_left = profile["flush_left"]
    running_tops: Set[str] = profile["running_tops"]
    running_bots: Set[str] = profile["running_bots"]

    d = page.get_text("dict", flags=fitz.TEXT_PRESERVE_WHITESPACE)
    items: List[Tuple[float, str, dict]] = []  # (y0, kind, payload)

    # Collect embedded raster images
    saved_figs: List[str] = []
    seen_xrefs: Set[int] = set()
    if extract_figures:
        fig_seq = 0
        for img_info in page.get_images(full=True):
            xref = img_info[0]
            if xref in seen_xrefs:
                continue
            seen_xrefs.add(xref)
            rects = page.get_image_rects(xref)
            if not rects:
                continue
            rect = rects[0]
            # Skip tiny icons, rules, or repeating thin edge strips
            if rect.width < pw * 0.14 or rect.height < ph * 0.06:
                continue
            try:
                raw = doc.extract_image(xref)
                im = Image.open(io.BytesIO(raw["image"]))
                if im.width < 90 or im.height < 60:
                    continue
                if im.mode in ("RGBA", "LA", "P"):
                    bg = Image.new("RGB", im.size, (255, 255, 255))
                    conv = im.convert("RGBA")
                    bg.paste(conv, mask=conv.split()[-1])
                    im = bg
                else:
                    im = im.convert("RGB")
                if max(im.size) > 1600:
                    im.thumbnail((1600, 1600), Image.Resampling.LANCZOS)
                fig_seq += 1
                fname = f"fig_p{pdf_page:03d}_{fig_seq}.jpg"
                figures_dir.mkdir(parents=True, exist_ok=True)
                im.save(figures_dir / fname, "JPEG", quality=90, optimize=True, progressive=False)
                saved_figs.append(fname)
                items.append((rect.y0, "image", {"file": fname}))
            except Exception:
                continue

    for blk in d.get("blocks", []):
        if blk.get("type") != 0:
            continue
        lines = blk.get("lines", [])
        if not lines:
            continue
        items.append((blk["bbox"][1], "text", blk))

    items.sort(key=lambda x: x[0])

    book_page = "NONE"
    md_blocks: List[str] = []
    footnotes: List[Tuple[str, str]] = []
    first_prose_seen = False

    for y0, kind, payload in items:
        if kind == "image":
            md_blocks.append(f"[[IMAGE_FILE: {payload['file']} | ]]")
            first_prose_seen = True
            continue

        bx0, by0, bx1, by1 = payload["bbox"]
        lines = payload["lines"]
        raw_plain_lines: List[str] = []
        fmt_lines: List[str] = []
        span_sizes: List[float] = []
        bold_chars = 0
        total_chars = 0

        for ln in lines:
            plain_buf = []
            fmt_buf = []
            for sp in ln.get("spans", []):
                txt = unicodedata.normalize("NFC", sp.get("text") or "")
                if not txt:
                    continue
                sz = float(sp.get("size", body_size))
                flags = int(sp.get("flags", 0))
                font_name = (sp.get("font") or "").lower()
                is_bold = bool(flags & 16) or ("bold" in font_name) or ("semibold" in font_name) or ("demi" in font_name)
                is_italic = bool(flags & 2) or ("italic" in font_name) or ("oblique" in font_name)
                is_super = bool(flags & 1) and sz <= body_size * 0.82

                stripped = txt.strip()
                if stripped:
                    span_sizes.extend([sz] * len(stripped))
                    total_chars += len(stripped)
                    if is_bold:
                        bold_chars += len(stripped)

                if link_footnotes and is_super and re.fullmatch(r"[\u09E6-\u09EF0-9]{1,3}", stripped) and by0 < ph * 0.84:
                    plain_buf.append(stripped)
                    fmt_buf.append(f"[^{stripped}]")
                else:
                    plain_buf.append(txt)
                    fmt_buf.append(_format_span(txt, is_bold, is_italic))
            raw_plain = "".join(plain_buf).strip()
            if raw_plain:
                raw_plain_lines.append(raw_plain)
                fmt_lines.append("".join(fmt_buf))

        if not raw_plain_lines:
            continue

        plain_joined = re.sub(r"\s+", " ", " ".join(raw_plain_lines)).strip()
        avg_size = sum(span_sizes) / max(len(span_sizes), 1)
        mostly_bold = (bold_chars / max(total_chars, 1)) >= 0.72
        norm_k = _norm_header_key(plain_joined)

        # Standalone page number in top or bottom margin zone
        if strip_headers_footers and (by0 >= ph * 0.86 or by1 <= ph * 0.12):
            pm = PAGE_NUM_RE.match(plain_joined)
            if pm and len(plain_joined) <= 10:
                if book_page == "NONE":
                    book_page = pm.group(1)
                continue
            if by1 <= ph * 0.11 and norm_k in running_tops:
                continue
            if by0 >= ph * 0.89 and norm_k in running_bots:
                continue

        # Small bottom-zone footnotes starting with a numeral
        if link_footnotes and by0 >= ph * 0.78 and avg_size <= body_size * 0.88:
            fn_m = re.match(r"^(?:\[\^)?([\u09E6-\u09EF0-9]{1,3})(?:\])?[.)।]?\s+(.+)$", _join_wrapped_lines(fmt_lines))
            if fn_m:
                footnotes.append((fn_m.group(1), fn_m.group(2).strip()))
                continue

        first_line_x0 = lines[0]["bbox"][0]
        is_centered = abs(((bx0 + bx1) / 2.0) - (pw / 2.0)) <= pw * 0.08 and (bx1 - bx0) < pw * 0.76
        is_indented = (first_line_x0 - flush_left) >= max(10.0, body_size * 0.9)
        all_lines_indented = (bx0 - flush_left) >= max(18.0, body_size * 1.6) and len(lines) >= 2 and not is_centered

        # Heading classification
        heading_lvl: Optional[int] = None
        if auto_chapters and len(plain_joined) <= 130 and len(lines) <= 4:
            if avg_size >= body_size * 1.32:
                heading_lvl = 1
            elif avg_size >= body_size * 1.15 and (mostly_bold or is_centered):
                heading_lvl = 1 if (CHAPTER_TEXT_RE.match(plain_joined) or by0 < ph * 0.35) else 2
            elif mostly_bold and CHAPTER_TEXT_RE.match(plain_joined) and (is_centered or by0 < ph * 0.35):
                heading_lvl = 1
            elif mostly_bold and len(lines) <= 2 and len(plain_joined) <= 85 and not plain_joined.endswith((".", "।", ",", ";")):
                heading_lvl = 2 if avg_size >= body_size * 0.98 else 3
            elif is_centered and len(lines) == 1 and re.fullmatch(r"[\u09E6-\u09EF0-9]{1,2}|[*#•—–\s]{3,9}", plain_joined):
                heading_lvl = 2

        if heading_lvl:
            clean_h = re.sub(r"^\*\*|\*\*$", "", plain_joined).strip()
            md_blocks.append(f"{'#' * heading_lvl} {clean_h}")
            first_prose_seen = True
            continue

        joined_fmt = _join_wrapped_lines(fmt_lines)
        if not joined_fmt:
            continue

        if all_lines_indented and not re.match(r"^(?:[\u09E6-\u09EF0-9]+[।.)]|\([\u09E6-\u09EF0-9]+\)|[-•–])\s+", plain_joined):
            md_blocks.append(f"> {joined_fmt}")
        else:
            if (
                not first_prose_seen
                and not first_selected_page
                and not is_indented
                and not is_centered
                and abs(first_line_x0 - flush_left) <= max(10.0, body_size * 0.85)
                and not re.match(r"^(?:[\u09E6-\u09EF0-9]+[।.)]|\([\u09E6-\u09EF0-9]+\)|[-•–])\s+", plain_joined)
            ):
                md_blocks.append(f"{{{{CONT}}}} {joined_fmt}")
            else:
                md_blocks.append(joined_fmt)
        first_prose_seen = True

    header = f"<!-- PDF_PAGE: {pdf_page:03d} | BOOK_PAGE: {book_page} -->"
    body = "\n\n".join(md_blocks)
    if footnotes:
        fn_lines = "\n".join(f"[^{k}]: {v}" for k, v in footnotes)
        return f"{header}\n\n{body}\n\n---FOOTNOTES---\n{fn_lines}\n", book_page, saved_figs
    return f"{header}\n\n{body}\n", book_page, saved_figs
