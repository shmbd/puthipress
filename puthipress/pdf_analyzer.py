"""PDF analysis: classify digital vs scanned vs legacy-encoded pages, detect language,
read embedded metadata, and render / auto-crop page & cover images using PyMuPDF."""

from __future__ import annotations

import io
import re
import unicodedata
from pathlib import Path
from typing import Dict, List, Tuple

import pymupdf as fitz
from PIL import Image, ImageOps

BENGALI_RE = re.compile(r"[\u0980-\u09FF]")
LATIN_RE = re.compile(r"[A-Za-z]")
# Heuristics for legacy ASCII-mapped Bengali fonts (e.g., SutonnyMJ / Bijoy / Boishakhi)
LEGACY_BN_FONT_RE = re.compile(
    r"(sutonny|bijoy|boishakhi|tonny|sulekha|bangsee|dhanshiri|chandrabati|proshika|moinamoti|kongsho|falguni)",
    re.I,
)
PUA_OR_REPLACE_RE = re.compile(r"[\uE000-\uF8FF\uFFFD]")
BIJOY_PATTERN_RE = re.compile(r"(?:evsjv|Avwg|K‡i|n‡q‡Q|†`k|gvbyl|m¤ú|we‡k|Zv‡`|cÖwZ)")


def has_legacy_bengali_encoding(page: fitz.Page, text: str) -> bool:
    """Detect non-Unicode legacy Bengali font encoding (Bijoy/ANSI) that needs OCR instead of text copy."""
    if PUA_OR_REPLACE_RE.search(text):
        bad_ratio = len(PUA_OR_REPLACE_RE.findall(text)) / max(len(text), 1)
        if bad_ratio > 0.04:
            return True
    try:
        fonts = page.get_fonts(full=False)
        for f in fonts:
            fname = f[3] or ""
            if LEGACY_BN_FONT_RE.search(fname):
                # Only flag if output text lacks real Unicode Bengali characters
                if len(BENGALI_RE.findall(text)) < 15 and len(text.strip()) > 30:
                    return True
    except Exception:
        pass
    if len(BIJOY_PATTERN_RE.findall(text)) >= 2 and len(BENGALI_RE.findall(text)) < 10:
        return True
    return False


def classify_page(page: fitz.Page) -> Tuple[str, str]:
    """Return (kind, sample_text) where kind is 'text' | 'scanned' | 'legacy' | 'blank'."""
    text = unicodedata.normalize("NFC", page.get_text("text") or "").strip()
    non_space = re.sub(r"\s+", "", text)
    images = page.get_images(full=False)

    if len(non_space) >= 45:
        if has_legacy_bengali_encoding(page, text):
            return "legacy", text
        # Check for invisible tiny bogus OCR watermark (< 5% real letters)
        letters = len(BENGALI_RE.findall(non_space)) + len(LATIN_RE.findall(non_space))
        if letters / max(len(non_space), 1) < 0.35 and images:
            return "scanned", ""
        return "text", text

    if images:
        return "scanned", text
    if len(non_space) > 0:
        if has_legacy_bengali_encoding(page, text):
            return "legacy", text
        return "text", text
    return "blank", ""


def clean_title_from_filename(filename: str) -> str:
    stem = Path(filename).stem
    stem = re.sub(r"[_\-]+", " ", stem)
    stem = re.sub(r"\s+", " ", stem).strip()
    return stem or "Untitled Book"


def detect_language_from_text(text: str) -> str:
    bn = len(BENGALI_RE.findall(text))
    en = len(LATIN_RE.findall(text))
    total = bn + en
    if total < 20:
        return "auto"
    bn_ratio = bn / total
    if bn_ratio >= 0.72:
        return "bn"
    if bn_ratio <= 0.12:
        return "en"
    return "bn+en"


def analyze_pdf(pdf_path: Path, original_filename: str = "") -> Dict:
    """Inspect a PDF quickly (sampling up to 24 evenly distributed pages for huge books)."""
    doc = fitz.open(str(pdf_path))
    try:
        total_pages = len(doc)
        if total_pages == 0:
            raise ValueError("The uploaded PDF contains 0 pages.")

        meta = doc.metadata or {}
        if total_pages <= 24:
            sample_indices = list(range(total_pages))
        else:
            step = (total_pages - 1) / 23.0
            sample_indices = sorted({round(i * step) for i in range(24)})

        counts = {"text": 0, "scanned": 0, "legacy": 0, "blank": 0}
        sample_chunks: List[str] = []
        for idx in sample_indices:
            kind, txt = classify_page(doc[idx])
            counts[kind] += 1
            if kind == "text" and txt:
                sample_chunks.append(txt[:800])

        non_blank = max(counts["text"] + counts["scanned"] + counts["legacy"], 1)
        if counts["legacy"] / non_blank >= 0.3:
            doc_type = "legacy_encoding"
        elif counts["text"] / non_blank >= 0.8:
            doc_type = "digital_text"
        elif counts["scanned"] / non_blank >= 0.8:
            doc_type = "scanned"
        else:
            doc_type = "mixed"

        combined_sample = "\n".join(sample_chunks)
        detected_lang = detect_language_from_text(combined_sample)
        # Hint Bengali from filename when PDF is purely scanned
        fname_check = original_filename or pdf_path.name
        if detected_lang == "auto":
            if BENGALI_RE.search(fname_check):
                detected_lang = "bn"
            elif LATIN_RE.search(fname_check):
                detected_lang = "en"

        raw_title = (meta.get("title") or "").strip()
        if not raw_title or raw_title.lower() in ("untitled", "document", "microsoft word") or raw_title.lower().endswith(".pdf"):
            title = clean_title_from_filename(fname_check)
        else:
            title = unicodedata.normalize("NFC", raw_title)

        author = unicodedata.normalize("NFC", (meta.get("author") or "").strip())
        # Parse PDF date D:YYYYMMDD...
        raw_date = (meta.get("creationDate") or "").strip()
        pub_date = ""
        dm = re.search(r"(19|20)\d{2}", raw_date)
        if dm and doc_type == "digital_text":
            pub_date = dm.group(0)

        # Page 1 dimensions (aspect info)
        p0 = doc[0].rect
        return {
            "total_pages": total_pages,
            "file_size_bytes": pdf_path.stat().st_size,
            "doc_type": doc_type,
            "sample_counts": counts,
            "sampled_pages": len(sample_indices),
            "detected_language": detected_lang,
            "suggested_title": title,
            "suggested_author": author,
            "suggested_date": pub_date,
            "has_toc": bool(doc.get_toc(simple=True)),
            "toc_entries": len(doc.get_toc(simple=True)),
            "page_width_pt": round(p0.width, 1),
            "page_height_pt": round(p0.height, 1),
        }
    finally:
        doc.close()


def auto_trim_margins(im: Image.Image, white_thresh: int = 240, min_frac: float = 0.025) -> Image.Image:
    """Trim uniform white scanner borders around a cover image while safeguarding full-bleed pages."""
    rgb = im.convert("RGB")
    w, h = rgb.size
    if w < 40 or h < 40:
        return rgb
    gray = rgb.convert("L")
    # Downscale briefly to keep border scanning sub-millisecond even on huge 4K scans
    scale = max(1, max(w, h) // 700)
    small = gray.resize((max(1, w // scale), max(1, h // scale)))
    sw, sh = small.size
    px = small.load()

    col_counts = [sum(1 for y in range(sh) if px[x, y] < white_thresh) for x in range(sw)]
    row_counts = [sum(1 for x in range(sw) if px[x, y] < white_thresh) for y in range(sh)]

    try:
        x0 = next(x for x, c in enumerate(col_counts) if c > sh * min_frac)
        x1 = sw - 1 - next(x for x, c in enumerate(reversed(col_counts)) if c > sh * min_frac)
        y0 = next(y for y, c in enumerate(row_counts) if c > sw * min_frac)
        y1 = sh - 1 - next(y for y, c in enumerate(reversed(row_counts)) if c > sw * min_frac)
    except StopIteration:
        return rgb

    bx0 = max(0, x0 * scale)
    by0 = max(0, y0 * scale)
    bx1 = min(w, (x1 + 1) * scale)
    by1 = min(h, (y1 + 1) * scale)

    # Guard against over-cropping sparse minimalist text covers (> 45% area loss)
    if (bx1 - bx0) < w * 0.55 or (by1 - by0) < h * 0.55:
        return rgb
    return rgb.crop((bx0, by0, bx1, by1))


def render_page_image(pdf_path: Path, page_num_1: int, dpi: int = 180, max_dim: int = 2000) -> Image.Image:
    """Render a 1-based PDF page to an RGB PIL Image. For single full-page image scans at
    reasonable native resolution, extract the embedded image directly to avoid blur."""
    doc = fitz.open(str(pdf_path))
    try:
        page = doc[page_num_1 - 1]
        # Prefer raw lossless embedded image if the page consists strictly of one large raster
        imgs = page.get_images(full=True)
        if len(imgs) == 1 and not (page.get_text("text") or "").strip():
            xref = imgs[0][0]
            try:
                base = doc.extract_image(xref)
                raw_im = Image.open(io.BytesIO(base["image"])).convert("RGB")
                # Respect page rotation if set
                rot = page.rotation or 0
                if rot:
                    raw_im = raw_im.rotate(-rot, expand=True)
                if raw_im.width >= 700 and raw_im.height >= 900:
                    if max(raw_im.size) > max_dim:
                        raw_im.thumbnail((max_dim, max_dim), Image.Resampling.LANCZOS)
                    return raw_im
            except Exception:
                pass

        zoom = dpi / 72.0
        rect = page.rect
        if max(rect.width, rect.height) * zoom > max_dim:
            zoom = max_dim / max(rect.width, rect.height)
        mat = fitz.Matrix(zoom, zoom)
        pix = page.get_pixmap(matrix=mat, alpha=False)
        return Image.frombytes("RGB", [pix.width, pix.height], pix.samples)
    finally:
        doc.close()


def is_blank_scan_image(im: Image.Image) -> bool:
    """Detect genuinely blank / near-white scanned book leaves locally (saving API RPM & tokens).
    Ignores outer 5% scanner edge shadow and uses a conservative threshold so sparse title/dedication pages are never skipped."""
    thumb = im.convert("L")
    thumb.thumbnail((220, 220), Image.Resampling.BILINEAR)
    w, h = thumb.size
    if w < 20 or h < 20:
        return False
    bx, by = max(1, int(w * 0.05)), max(1, int(h * 0.05))
    inner = thumb.crop((bx, by, w - bx, h - by))
    hist = inner.histogram()
    total = max(inner.width * inner.height, 1)
    # Pixels darker than 220 represent actual ink/print (allowing mild paper aging/cream tint)
    dark = sum(hist[:220])
    # Also check contrast spread so faint pale gray scans aren't misread as blank
    very_dark = sum(hist[:185])
    return (dark / total) < 0.0012 and (very_dark / total) < 0.0005


def crop_normalized_figure(
    page_image_path: Path,
    bbox_norm: Tuple[int, int, int, int],
    out_path: Path,
    pad_px: int = 8,
) -> Tuple[int, int]:
    """Crop [ymin, xmin, ymax, xmax] scaled 0..1000 from a page scan, softly whiten near-white paper,
    and save an optimized baseline JPEG suitable for all EPUB readers."""
    ymin, xmin, ymax, xmax = bbox_norm
    im = Image.open(page_image_path).convert("RGB")
    w, h = im.size
    x0 = max(0, min(w - 10, int(round(xmin * w / 1000.0))))
    y0 = max(0, min(h - 10, int(round(ymin * h / 1000.0))))
    x1 = max(x0 + 10, min(w, int(round(xmax * w / 1000.0))))
    y1 = max(y0 + 10, min(h, int(round(ymax * h / 1000.0))))
    crop = im.crop((x0, y0, x1, y1))

    # Gently pull very near-white paper noise to pure white without hurting photos
    r, g, b = crop.split()
    gray = crop.convert("L")
    px_c = crop.load()
    px_g = gray.load()
    cw, ch = crop.size
    sat_sum = 0
    step = max(1, (cw * ch) // 4000)
    samples = 0
    for i in range(0, cw * ch, step):
        rr, gg, bb = px_c[i % cw, i // cw]
        sat_sum += max(rr, gg, bb) - min(rr, gg, bb)
        samples += 1
    avg_sat = sat_sum / max(samples, 1)
    if avg_sat < 10:
        # Grayscale line-art map or diagram
        out_im = gray.point(lambda p: 255 if p >= 244 else p)
        out_im = ImageOps.expand(out_im, border=pad_px, fill=255)
    else:
        out_im = crop

    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_im.save(out_path, "JPEG", quality=91, optimize=True, progressive=False)
    return out_im.size
