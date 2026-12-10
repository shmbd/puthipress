"""Gemini Vision REST API OCR client for high-accuracy Bangla & English scanned book pages.
Uses Python stdlib urllib so zero heavy cloud SDK installation is required."""

from __future__ import annotations

import base64
import json
import re
import threading
import time
import unicodedata
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Callable, List, Optional, Tuple

from .pdf_analyzer import crop_normalized_figure

FIGURE_BBOX_RE = re.compile(
    r"\[\[FIGURE:\s*(\d{1,4})\s*,\s*(\d{1,4})\s*,\s*(\d{1,4})\s*,\s*(\d{1,4})\s*\|\s*(.*?)\s*\]\]"
)
HEADER_LINE_RE = re.compile(r"^<!--\s*PDF_PAGE:\s*\d+\s*\|\s*BOOK_PAGE:\s*(.+?)\s*-->$")


def build_ocr_prompt(
    pdf_page: int,
    language: str = "auto",
    verbatim: bool = True,
    extract_figures: bool = True,
    strip_headers_footers: bool = True,
    link_footnotes: bool = True,
) -> str:
    lang_hint = {
        "bn": "The book is primarily in Bengali (বাংলা) with occasional English terms/citations.",
        "en": "The book is in English.",
        "bn+en": "The book is bilingual Bengali (বাংলা) and English.",
        "auto": "The book may be in Bengali (বাংলা), English, or mixed Bengali and English.",
    }.get(language, "The book may be in Bengali (বাংলা) or English.")

    fidelity_rule = (
        "Transcribe EVERY word, number, spelling, archaic form, and punctuation mark STRICTLY verbatim as printed. "
        "Do NOT summarize, rewrite, paraphrase, modernize spelling, or skip lines."
        if verbatim
        else "Transcribe EVERY word completely and faithfully without summarizing or skipping lines; fix only obvious mechanical print smudges or split characters."
    )

    header_rule = (
        "Do NOT repeat the running page header or bottom running page number inside the body text; put only the printed page number in BOOK_PAGE (or NONE if absent)."
        if strip_headers_footers
        else "Record the printed page number in BOOK_PAGE (or NONE if absent)."
    )

    figure_rule = (
        "If the page contains a map, photo, diagram, chart, or meaningful illustration (not decorative borders/rules), "
        "insert a standalone line at its reading position using normalized 0–1000 coordinates [ymin, xmin, ymax, xmax] "
        "tightly framing ONLY the graphic (excluding its printed text caption above/below):\n"
        "[[FIGURE: ymin,xmin,ymax,xmax | exact printed caption here (or brief alt description if uncaptioned)]]\n"
        "Do NOT duplicate that caption on a separate paragraph line."
        if extract_figures
        else "Ignore illustrations and transcribe only the text."
    )

    footnote_rule = (
        "For superscript footnotes: place `[^N]` (matching the exact printed numeral, e.g. `[^১]` or `[^1]`) inline where it appears. "
        "At the very bottom of your output, add a line `---FOOTNOTES---` followed by each footnote on its own unwrapped line as `[^N]: footnote text`. "
        "If a bottom footnote continues from the previous page without a leading number, write `[^CONT]: continuation text`. "
        "If there are no footnotes, omit `---FOOTNOTES---`."
        if link_footnotes
        else "Transcribe any bottom notes cleanly at the end of the page."
    )

    return f"""You are a meticulous scholarly book transcriber preparing scanned PDF page {pdf_page} for an EPUB 3 edition.
{lang_hint}

OUTPUT ONLY the clean Markdown for this single page — no preamble, no explanation, and do NOT wrap the response in ```markdown code fences.

RULES:
1. First line MUST be strictly:
<!-- PDF_PAGE: {pdf_page:03d} | BOOK_PAGE: YYY -->
{header_rule}
2. {fidelity_rule}
3. Use clean NFC Unicode. For Bengali, carefully distinguish similar glyphs (র/ব, য/য়, ড/ড়, ঢ/ঢ়, ই/ঈ, উ/ঊ, ন/ণ, শ/ষ/স, ক্ষ/হ্ম/জ্ঞ, ৎ/ত্, ং/ঃ/ঁ, দাড়ি `।`). Keep Bengali digits (০-৯) where printed in Bengali and ASCII digits (0-9) where printed in English. Escape literal multiplication asterisks as `\\*`.
4. Paragraph flow: join visual line wraps within each paragraph onto a single continuous line. Remove a line-end hyphen ONLY when a single word was split across a line wrap for margin justification; ALWAYS preserve genuine compound hyphens (e.g., এপার-ওপার, ব-দ্বীপ, self-contained). Separate distinct paragraphs with one blank line.
5. Cross-page continuation: if the VERY FIRST line of body prose is NOT indented and continues an unfinished paragraph from the previous page (not a heading, table, figure, or new list/bibliography/index entry), start that line with `{{{{CONT}}}} `.
6. Headings & structure:
   - `# Title` for major chapter/part titles (if ordinal like `প্রথম অধ্যায়` / `Chapter 1` and title are separate lines, output two `# ` lines separated by a blank line).
   - `## Heading` for section subheadings or standalone section numbers (`## ১`, `## 2`).
   - `### Heading` for minor sub-subheadings.
   - `**bold**` and `*italic*` only where visibly styled (close inline emphasis at the bottom of the page if a quoted passage continues onto the next page).
   - `> ` prefix for indented prose blockquotes.
   - Wrap poems/song lyrics (where line breaks matter) inside `:::poem` and `:::`.
   - Wrap dedication page lines inside `:::dedication` and `:::`.
   - Keep tables as clean GitHub Markdown pipe tables.
   - Preserve multi-column pages (such as indexes) strictly in column order: left column top-to-bottom, then right column top-to-bottom, keeping alphabetical headers as `## A` / `## অ` and each complete entry on its own line separated by blank lines.
   - Preserve list markers exactly as printed (`১.`, `১।`, `1.`, `(a)`, `- `).
7. {figure_rule}
8. {footnote_rule}
9. If the page is completely blank, output ONLY:
<!-- PDF_PAGE: {pdf_page:03d} | BOOK_PAGE: NONE -->
"""


def _strip_code_fence(text: str) -> str:
    s = text.strip()
    m = re.match(r"^```(?:markdown|md|text)?\s*\n(.*?)\n```\s*$", s, flags=re.S | re.I)
    if m:
        return m.group(1).strip()
    return s


def call_gemini_generate(
    image_bytes: bytes,
    prompt: str,
    api_key: str,
    model: str = "gemini-2.5-flash",
    timeout_sec: int = 120,
    mime_type: str = "image/jpeg",
) -> str:
    """Invoke the official Gemini generateContent endpoint and return response text."""
    safe_model = re.sub(r"[^a-zA-Z0-9._\-]", "", model.strip()) or "gemini-2.5-flash"
    if not safe_model.startswith("models/"):
        endpoint_model = f"models/{safe_model}"
    else:
        endpoint_model = safe_model
    url = f"https://generativelanguage.googleapis.com/v1beta/{endpoint_model}:generateContent"

    payload = {
        "contents": [
            {
                "role": "user",
                "parts": [
                    {"text": prompt},
                    {
                        "inline_data": {
                            "mime_type": mime_type,
                            "data": base64.b64encode(image_bytes).decode("ascii"),
                        }
                    },
                ],
            }
        ],
        "generationConfig": {
            "temperature": 0.05,
            "maxOutputTokens": 8192,
        },
    }
    body = json.dumps(payload).encode("utf-8")
    req = urllib.request.Request(
        url,
        data=body,
        headers={
            "Content-Type": "application/json",
            "x-goog-api-key": api_key.strip(),
        },
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=timeout_sec) as resp:
        data = json.loads(resp.read().decode("utf-8"))

    candidates = data.get("candidates") or []
    if not candidates:
        block_reason = (data.get("promptFeedback") or {}).get("blockReason")
        raise RuntimeError(f"Gemini returned no transcription candidate (blockReason={block_reason}).")
    cand = candidates[0]
    parts = ((cand.get("content") or {}).get("parts")) or []
    texts = [p.get("text", "") for p in parts if not p.get("thought") and p.get("text")]
    if not texts:
        finish = cand.get("finishReason")
        raise RuntimeError(f"Gemini returned empty text (finishReason={finish}).")
    return "\n".join(texts)


def postprocess_gemini_markdown(
    raw_text: str,
    pdf_page: int,
    image_path: Path,
    figures_dir: Path,
    extract_figures: bool = True,
) -> Tuple[str, str, List[str]]:
    """Normalize header comment and auto-crop any [[FIGURE: ymin,xmin,ymax,xmax | caption]] tags."""
    cleaned = unicodedata.normalize("NFC", _strip_code_fence(raw_text)).replace("\r\n", "\n").strip()
    lines = cleaned.split("\n") if cleaned else []
    book_page = "NONE"
    if lines:
        hm = HEADER_LINE_RE.match(lines[0].strip())
        if hm:
            book_page = hm.group(1).strip()
            body = "\n".join(lines[1:]).strip()
        else:
            body = cleaned
    else:
        body = ""

    saved_figs: List[str] = []
    fig_seq = 0

    def repl_figure(m: re.Match) -> str:
        nonlocal fig_seq
        ymin, xmin, ymax, xmax = int(m.group(1)), int(m.group(2)), int(m.group(3)), int(m.group(4))
        caption = m.group(5).strip()
        if not extract_figures:
            return caption
        if ymax <= ymin + 15 or xmax <= xmin + 15 or max(ymin, xmin, ymax, xmax) > 1050:
            return caption
        ymin, xmin = max(0, ymin), max(0, xmin)
        ymax, xmax = min(1000, ymax), min(1000, xmax)
        fig_seq += 1
        fname = f"fig_p{pdf_page:03d}_{fig_seq}.jpg"
        try:
            crop_normalized_figure(image_path, (ymin, xmin, ymax, xmax), figures_dir / fname)
            saved_figs.append(fname)
            return f"[[IMAGE_FILE: {fname} | {caption}]]"
        except Exception:
            return caption

    body = FIGURE_BBOX_RE.sub(repl_figure, body)
    header = f"<!-- PDF_PAGE: {pdf_page:03d} | BOOK_PAGE: {book_page} -->"
    return f"{header}\n\n{body}\n" if body else f"{header}\n", book_page, saved_figs


def transcribe_page_gemini(
    image_path: Path,
    pdf_page: int,
    figures_dir: Path,
    api_key: str,
    model: str = "gemini-2.5-flash",
    language: str = "auto",
    verbatim: bool = True,
    extract_figures: bool = True,
    strip_headers_footers: bool = True,
    link_footnotes: bool = True,
    cancel_event: Optional[threading.Event] = None,
    max_retries: int = 4,
    transport_fn: Optional[Callable[..., str]] = None,
) -> Tuple[str, str, List[str]]:
    """Transcribe a rendered page JPEG using Gemini Vision with exponential backoff retries."""
    if not api_key or not api_key.strip():
        raise ValueError("Gemini API key is required for AI Vision OCR mode.")

    image_bytes = image_path.read_bytes()
    prompt = build_ocr_prompt(
        pdf_page=pdf_page,
        language=language,
        verbatim=verbatim,
        extract_figures=extract_figures,
        strip_headers_footers=strip_headers_footers,
        link_footnotes=link_footnotes,
    )
    caller = transport_fn or call_gemini_generate
    last_err: Optional[Exception] = None

    for attempt in range(max_retries + 1):
        if cancel_event and cancel_event.is_set():
            raise InterruptedError("Conversion cancelled by user.")
        try:
            raw = caller(
                image_bytes=image_bytes,
                prompt=prompt,
                api_key=api_key,
                model=model,
                mime_type="image/jpeg",
            )
            return postprocess_gemini_markdown(
                raw_text=raw,
                pdf_page=pdf_page,
                image_path=image_path,
                figures_dir=figures_dir,
                extract_figures=extract_figures,
            )
        except urllib.error.HTTPError as e:
            err_body = ""
            try:
                err_body = e.read().decode("utf-8", errors="replace")[:320]
            except Exception:
                pass
            if e.code in (400, 401, 403):
                # Do not retry authentication or bad-model/key errors
                detail = err_body
                try:
                    detail = json.loads(err_body).get("error", {}).get("message", err_body)
                except Exception:
                    pass
                raise RuntimeError(f"Gemini API rejected the request (HTTP {e.code}): {detail}") from e
            if e.code == 404:
                raise RuntimeError(f"Gemini model '{model}' was not found (HTTP 404). Choose another model.") from e
            last_err = RuntimeError(f"Gemini HTTP {e.code}: {err_body[:180]}")
        except (urllib.error.URLError, TimeoutError, OSError, RuntimeError) as e:
            last_err = e

        if attempt < max_retries:
            wait_s = min(30.0, 2.0 * (2 ** attempt))
            deadline = time.monotonic() + wait_s
            while time.monotonic() < deadline:
                if cancel_event and cancel_event.is_set():
                    raise InterruptedError("Conversion cancelled by user.")
                time.sleep(0.25)

    raise RuntimeError(f"Gemini OCR failed on page {pdf_page} after retries: {last_err}")
