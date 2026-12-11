"""Gemini Vision REST API client for high-accuracy Bangla & English scanned book pages.
Supports Gemini 3.x / 4.x models (default temperature + configurable thinkingLevel),
live model listing via the user's key, multi-page batching (1-5 pages per API request)
to cut API quota usage dramatically, and automatic [[FIGURE: ymin,xmin,ymax,xmax | caption]] cropping."""

from __future__ import annotations

import base64
import json
import re
import threading
import time
import unicodedata
import urllib.error
import urllib.request
from pathlib import Path
from typing import Callable, Dict, List, Optional, Tuple

from .pdf_analyzer import crop_normalized_figure

FIGURE_BBOX_RE = re.compile(
    r"\[\[FIGURE:\s*(\d{1,4})\s*,\s*(\d{1,4})\s*,\s*(\d{1,4})\s*,\s*(\d{1,4})\s*\|\s*(.*?)\s*\]\]"
)
HEADER_LINE_RE = re.compile(r"^<!--\s*PDF_PAGE:\s*(\d+)\s*\|\s*BOOK_PAGE:\s*(.+?)\s*-->$")
BATCH_MARKER_RE = re.compile(r"^<<<PUTHIPRESS_PAGE:(\d+)>>>\s*$", re.M)
HEADER_ANY_RE = re.compile(r"^(<!--\s*PDF_PAGE:\s*(\d+)\s*\|\s*BOOK_PAGE:\s*.+?-->)\s*$", re.M)
EXCLUDE_MODEL_RE = re.compile(r"(embedding|tts|live|audio|imagen|veo|aqa|robotics|computer-use|learnlm|genie|transcribe)", re.I)


def _is_gemini_3_or_newer(model_id: str) -> bool:
    return bool(re.search(r"gemini-(?:[3-9]|[1-9]\d)(?:[.\-]|$)", model_id.lower()))


def _common_rules(
    language: str,
    verbatim: bool,
    extract_figures: bool,
    strip_headers_footers: bool,
    link_footnotes: bool,
) -> Tuple[str, str]:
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
        "If a page contains a map, photo, diagram, chart, or meaningful illustration (not decorative borders/rules), "
        "insert a standalone line at its reading position using normalized 0–1000 coordinates [ymin, xmin, ymax, xmax] "
        "tightly framing ONLY the graphic (excluding its printed text caption above/below):\n"
        "[[FIGURE: ymin,xmin,ymax,xmax | exact printed caption here (or brief alt description if uncaptioned)]]\n"
        "Do NOT duplicate that caption on a separate paragraph line."
        if extract_figures
        else "Ignore illustrations and transcribe only the text."
    )
    footnote_rule = (
        "For superscript footnotes: place `[^N]` (matching the exact printed numeral, e.g. `[^১]` or `[^1]`) inline where it appears. "
        "At the very bottom of that page's block, add a line `---FOOTNOTES---` followed by each footnote on its own unwrapped line as `[^N]: footnote text`. "
        "If a bottom footnote continues from the previous page without a leading number, write `[^CONT]: continuation text`. "
        "If a page has no footnotes, omit `---FOOTNOTES---`."
        if link_footnotes
        else "Transcribe any bottom notes cleanly at the end of the page."
    )
    rules = f"""- {header_rule}
- {fidelity_rule}
- Use clean NFC Unicode. For Bengali, carefully distinguish similar glyphs (র/ব, য/য়, ড/ড়, ঢ/ঢ়, ই/ঈ, উ/ঊ, ন/ণ, শ/ষ/স, ক্ষ/হ্ম/জ্ঞ, ৎ/ত্, ং/ঃ/ঁ, দাড়ি `।`). Keep Bengali digits (০-৯) where printed in Bengali and ASCII digits (0-9) where printed in English. Escape literal multiplication asterisks as `\\*`.
- Paragraph flow: join visual line wraps within each paragraph onto a single continuous line. Remove a line-end hyphen ONLY when a single word was split across a line wrap for margin justification; ALWAYS preserve genuine compound hyphens (e.g., এপার-ওপার, ব-দ্বীপ, self-contained). Separate distinct paragraphs with one blank line.
- Cross-page continuation: if the VERY FIRST line of body prose on a page is NOT indented and continues an unfinished paragraph from the previous page (not a heading, table, figure, or new list/bibliography/index entry), start that line with `{{{{CONT}}}} `.
- Headings & structure:
  - `# Title` for major chapter/part titles (if ordinal like `প্রথম অধ্যায়` / `Chapter 1` and title are separate lines, output two `# ` lines separated by a blank line).
  - `## Heading` for section subheadings or standalone section numbers (`## ১`, `## 2`).
  - `### Heading` for minor sub-subheadings.
  - `**bold**` and `*italic*` only where visibly styled (close inline emphasis at the bottom of a page if a quote continues onto the next page).
  - `> ` prefix for indented prose blockquotes.
  - Wrap poems/song lyrics (where line breaks matter) inside `:::poem` and `:::`.
  - Wrap dedication page lines inside `:::dedication` and `:::`.
  - Keep tables as clean GitHub Markdown pipe tables.
  - Read multi-column pages (such as indexes) strictly in column order: left column top-to-bottom, then right column top-to-bottom, keeping alphabetical headers as `## A` / `## অ` and each complete entry on its own line separated by blank lines.
  - Preserve list markers exactly as printed (`১.`, `১।`, `1.`, `(a)`, `- `).
- {figure_rule}
- {footnote_rule}"""
    return lang_hint, rules


def build_ocr_prompt(
    pdf_page: int,
    language: str = "auto",
    verbatim: bool = True,
    extract_figures: bool = True,
    strip_headers_footers: bool = True,
    link_footnotes: bool = True,
) -> str:
    lang_hint, rules = _common_rules(language, verbatim, extract_figures, strip_headers_footers, link_footnotes)
    return (
        f"You are a meticulous scholarly book transcriber preparing scanned PDF page {pdf_page} for an EPUB 3 edition.\n"
        f"{lang_hint}\n\n"
        "OUTPUT ONLY the clean Markdown for this single page — no preamble, no explanation, and do NOT wrap in ```markdown fences.\n"
        f"First line MUST be strictly:\n<!-- PDF_PAGE: {pdf_page:03d} | BOOK_PAGE: YYY -->\n"
        f"If the page is completely blank, output ONLY `<!-- PDF_PAGE: {pdf_page:03d} | BOOK_PAGE: NONE -->`.\n\n"
        f"RULES:\n{rules}\n"
    )


def build_batch_ocr_prompt(
    pdf_pages: List[int],
    language: str = "auto",
    verbatim: bool = True,
    extract_figures: bool = True,
    strip_headers_footers: bool = True,
    link_footnotes: bool = True,
) -> str:
    lang_hint, rules = _common_rules(language, verbatim, extract_figures, strip_headers_footers, link_footnotes)
    plist = ", ".join(str(p) for p in pdf_pages)
    first_p = pdf_pages[0]
    return (
        f"You are a meticulous scholarly book transcriber preparing {len(pdf_pages)} consecutive scanned PDF pages "
        f"(PDF pages: {plist}) for an EPUB 3 edition.\n"
        f"{lang_hint}\n\n"
        "OUTPUT ONLY the clean Markdown for ALL provided pages in exact order — no preamble, no summary, and do NOT wrap in ```markdown fences.\n"
        "You MUST start EACH page section on its own line with the exact delimiter `<<<PUTHIPRESS_PAGE:N>>>` "
        "(using the integer PDF page number N shown before each image), immediately followed on the next line by "
        "`<!-- PDF_PAGE: NNN | BOOK_PAGE: YYY -->` (zero-padded 3-digit NNN).\n"
        f"Example start:\n<<<PUTHIPRESS_PAGE:{first_p}>>>\n<!-- PDF_PAGE: {first_p:03d} | BOOK_PAGE: YYY -->\n\n"
        "Do NOT omit or merge any page delimiter. If a page is completely blank, output its delimiter and `BOOK_PAGE: NONE`.\n\n"
        f"RULES (apply strictly to EVERY page):\n{rules}\n"
    )


def _strip_code_fence(text: str) -> str:
    s = text.strip()
    m = re.match(r"^```(?:markdown|md|text)?\s*\n(.*?)\n```\s*$", s, flags=re.S | re.I)
    return m.group(1).strip() if m else s


def list_gemini_models(api_key: str, timeout_sec: int = 20) -> List[Dict[str, str]]:
    """Fetch currently available generateContent Gemini models using the user's API key."""
    key = (api_key or "").strip()
    if not key:
        raise ValueError("API key is required to list available models.")
    url = "https://generativelanguage.googleapis.com/v1beta/models?pageSize=100"
    req = urllib.request.Request(url, headers={"x-goog-api-key": key}, method="GET")
    try:
        with urllib.request.urlopen(req, timeout=timeout_sec) as resp:
            data = json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        raw = e.read().decode("utf-8", errors="replace")[:260]
        try:
            raw = json.loads(raw).get("error", {}).get("message", raw)
        except Exception:
            pass
        raise RuntimeError(f"Could not fetch models (HTTP {e.code}): {raw}") from e

    models: List[Dict[str, str]] = []
    for item in data.get("models") or []:
        methods = item.get("supportedGenerationMethods") or []
        if "generateContent" not in methods:
            continue
        name = (item.get("name") or "").removeprefix("models/")
        if not name.startswith("gemini-") or EXCLUDE_MODEL_RE.search(name):
            continue
        display = (item.get("displayName") or name).strip()
        desc = (item.get("description") or "").strip().splitlines()[0][:110]
        models.append({"id": name, "label": display, "note_en": desc, "note_bn": desc})

    def sort_key(m: Dict[str, str]) -> Tuple:
        mid = m["id"]
        vm = re.search(r"gemini-(\d+)(?:\.(\d+))?", mid)
        major = int(vm.group(1)) if vm else 0
        minor = int(vm.group(2)) if (vm and vm.group(2)) else 0
        is_preview = 1 if ("preview" in mid or "exp" in mid) else 0
        is_lite = 0 if "flash-lite" in mid else (1 if "flash" in mid else 2)
        return (-major, -minor, is_preview, is_lite, mid)

    models.sort(key=sort_key)
    return models


def _build_parts_payload(prompt: str, page_images: List[Tuple[int, bytes, str]]) -> List[Dict]:
    parts: List[Dict] = [{"text": prompt}]
    if len(page_images) == 1:
        _, img_bytes, mime_type = page_images[0]
        parts.append({"inline_data": {"mime_type": mime_type, "data": base64.b64encode(img_bytes).decode("ascii")}})
    else:
        for pdf_page, img_bytes, mime_type in page_images:
            parts.append({"text": f"--- IMAGE FOR PDF PAGE {pdf_page} ---"})
            parts.append({"inline_data": {"mime_type": mime_type, "data": base64.b64encode(img_bytes).decode("ascii")}})
    return parts


def _post_generate(
    endpoint_model: str,
    parts: List[Dict],
    api_key: str,
    gen_config: Dict,
    timeout_sec: int,
) -> str:
    url = f"https://generativelanguage.googleapis.com/v1beta/{endpoint_model}:generateContent"
    payload = {
        "contents": [{"role": "user", "parts": parts}],
        "generationConfig": gen_config,
    }
    req = urllib.request.Request(
        url,
        data=json.dumps(payload).encode("utf-8"),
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
    out_parts = ((cand.get("content") or {}).get("parts")) or []
    texts = [p.get("text", "") for p in out_parts if not p.get("thought") and p.get("text")]
    if not texts:
        raise RuntimeError(f"Gemini returned empty text (finishReason={cand.get('finishReason')}).")
    return "\n".join(texts)


def call_gemini_generate(
    image_bytes: bytes,
    prompt: str,
    api_key: str,
    model: str = "gemini-3.5-flash-lite",
    timeout_sec: int = 120,
    mime_type: str = "image/jpeg",
    thinking_level: str = "minimal",
) -> str:
    """Invoke generateContent for a single scanned page."""
    return call_gemini_generate_multi(
        page_images=[(1, image_bytes, mime_type)],
        prompt=prompt,
        api_key=api_key,
        model=model,
        timeout_sec=timeout_sec,
        thinking_level=thinking_level,
    )


def call_gemini_generate_multi(
    page_images: List[Tuple[int, bytes, str]],
    prompt: str,
    api_key: str,
    model: str = "gemini-3.5-flash-lite",
    timeout_sec: int = 180,
    thinking_level: str = "minimal",
) -> str:
    """Invoke generateContent for 1..N scanned pages respecting Gemini 3+/4 generationConfig conventions."""
    safe_model = re.sub(r"[^a-zA-Z0-9._\-]", "", model.strip()) or "gemini-3.5-flash-lite"
    endpoint_model = safe_model if safe_model.startswith("models/") else f"models/{safe_model}"
    parts = _build_parts_payload(prompt, page_images)
    max_tokens = min(65536, max(8192, 6144 * len(page_images)))
    gen_config: Dict = {"maxOutputTokens": max_tokens}

    is_modern = _is_gemini_3_or_newer(safe_model)
    if is_modern:
        # Gemini 3.x / 4.x models recommend leaving temperature at default and tuning thinkingLevel
        lvl = thinking_level if thinking_level in ("minimal", "low", "medium") else "minimal"
        gen_config["thinkingConfig"] = {"thinkingLevel": lvl}
    else:
        gen_config["temperature"] = 0.05

    try:
        return _post_generate(endpoint_model, parts, api_key, gen_config, timeout_sec)
    except urllib.error.HTTPError as e:
        if e.code == 400 and "thinkingConfig" in gen_config:
            err_txt = e.read().decode("utf-8", errors="replace")
            if "thinking" in err_txt.lower():
                fallback_cfg = {"maxOutputTokens": max_tokens}
                return _post_generate(endpoint_model, parts, api_key, fallback_cfg, timeout_sec)
            raise urllib.error.HTTPError(e.url, e.code, e.msg, e.hdrs, None) from RuntimeError(err_txt)
        raise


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
            book_page = hm.group(2).strip()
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


def split_batch_response(raw_text: str, expected_pages: List[int]) -> Dict[int, str]:
    """Split a multi-page Gemini response into {pdf_page: raw_page_markdown} for requested pages."""
    cleaned = _strip_code_fence(raw_text).replace("\r\n", "\n")
    expected_set = set(expected_pages)
    matches = list(BATCH_MARKER_RE.finditer(cleaned))
    out: Dict[int, str] = {}
    if matches:
        for i, m in enumerate(matches):
            pno = int(m.group(1))
            if pno not in expected_set:
                continue
            start = m.end()
            end = matches[i + 1].start() if i + 1 < len(matches) else len(cleaned)
            out[pno] = cleaned[start:end].strip()
        return out

    # Fallback: split on <!-- PDF_PAGE: NNN | BOOK_PAGE: ... --> comment lines
    hmatches = list(HEADER_ANY_RE.finditer(cleaned))
    for i, m in enumerate(hmatches):
        pno = int(m.group(2))
        if pno not in expected_set:
            continue
        start = m.start()
        end = hmatches[i + 1].start() if i + 1 < len(hmatches) else len(cleaned)
        out[pno] = cleaned[start:end].strip()
    return out


def _run_with_retries(
    fn: Callable[[], str],
    label: str,
    model: str,
    cancel_event: Optional[threading.Event],
    max_retries: int,
) -> str:
    last_err: Optional[Exception] = None
    for attempt in range(max_retries + 1):
        if cancel_event and cancel_event.is_set():
            raise InterruptedError("Conversion cancelled by user.")
        try:
            return fn()
        except urllib.error.HTTPError as e:
            err_body = ""
            try:
                err_body = e.read().decode("utf-8", errors="replace")[:320] if e.fp else str(e.__cause__ or "")[:320]
            except Exception:
                pass
            if e.code in (400, 401, 403):
                detail = err_body
                try:
                    detail = json.loads(err_body).get("error", {}).get("message", err_body)
                except Exception:
                    pass
                raise RuntimeError(f"Gemini API rejected the request (HTTP {e.code}): {detail}") from e
            if e.code == 404:
                raise RuntimeError(f"Gemini model '{model}' was not found (HTTP 404). Pick another model or click Fetch Models.") from e
            last_err = RuntimeError(f"Gemini HTTP {e.code}: {err_body[:180]}")
        except (urllib.error.URLError, TimeoutError, OSError, RuntimeError) as e:
            last_err = e

        if attempt < max_retries:
            wait_s = min(35.0, 2.5 * (2 ** attempt))
            deadline = time.monotonic() + wait_s
            while time.monotonic() < deadline:
                if cancel_event and cancel_event.is_set():
                    raise InterruptedError("Conversion cancelled by user.")
                time.sleep(0.25)
    raise RuntimeError(f"Gemini OCR failed on {label} after retries: {last_err}")


def transcribe_page_gemini(
    image_path: Path,
    pdf_page: int,
    figures_dir: Path,
    api_key: str,
    model: str = "gemini-3.5-flash-lite",
    thinking_level: str = "minimal",
    language: str = "auto",
    verbatim: bool = True,
    extract_figures: bool = True,
    strip_headers_footers: bool = True,
    link_footnotes: bool = True,
    cancel_event: Optional[threading.Event] = None,
    max_retries: int = 4,
    transport_fn: Optional[Callable[..., str]] = None,
) -> Tuple[str, str, List[str]]:
    """Transcribe a single rendered page JPEG using Gemini Vision with exponential backoff retries."""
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

    def invoke() -> str:
        if transport_fn is not None:
            return transport_fn(image_bytes=image_bytes, prompt=prompt, api_key=api_key, model=model, mime_type="image/jpeg")
        return call_gemini_generate(
            image_bytes=image_bytes,
            prompt=prompt,
            api_key=api_key,
            model=model,
            mime_type="image/jpeg",
            thinking_level=thinking_level,
        )

    raw = _run_with_retries(invoke, f"page {pdf_page}", model, cancel_event, max_retries)
    return postprocess_gemini_markdown(raw, pdf_page, image_path, figures_dir, extract_figures)


def transcribe_batch_gemini(
    page_items: List[Tuple[int, Path]],
    figures_dir: Path,
    api_key: str,
    model: str = "gemini-3.5-flash-lite",
    thinking_level: str = "minimal",
    language: str = "auto",
    verbatim: bool = True,
    extract_figures: bool = True,
    strip_headers_footers: bool = True,
    link_footnotes: bool = True,
    cancel_event: Optional[threading.Event] = None,
    max_retries: int = 4,
    transport_fn: Optional[Callable[..., str]] = None,
    batch_transport_fn: Optional[Callable[..., str]] = None,
) -> Dict[int, Tuple[str, str, List[str]]]:
    """Transcribe 1..5 scanned page images in a SINGLE Gemini API request to conserve quota.
    Any page unexpectedly omitted by the model is automatically retried individually."""
    if len(page_items) == 1:
        p, ip = page_items[0]
        return {
            p: transcribe_page_gemini(
                image_path=ip,
                pdf_page=p,
                figures_dir=figures_dir,
                api_key=api_key,
                model=model,
                thinking_level=thinking_level,
                language=language,
                verbatim=verbatim,
                extract_figures=extract_figures,
                strip_headers_footers=strip_headers_footers,
                link_footnotes=link_footnotes,
                cancel_event=cancel_event,
                max_retries=max_retries,
                transport_fn=transport_fn,
            )
        }

    if not api_key or not api_key.strip():
        raise ValueError("Gemini API key is required for AI Vision OCR mode.")

    # When a single-page test stub is supplied without batch_transport_fn, keep single-page contract
    if transport_fn is not None and batch_transport_fn is None:
        return {
            p: transcribe_page_gemini(
                image_path=ip,
                pdf_page=p,
                figures_dir=figures_dir,
                api_key=api_key,
                model=model,
                thinking_level=thinking_level,
                language=language,
                verbatim=verbatim,
                extract_figures=extract_figures,
                strip_headers_footers=strip_headers_footers,
                link_footnotes=link_footnotes,
                cancel_event=cancel_event,
                max_retries=max_retries,
                transport_fn=transport_fn,
            )
            for p, ip in page_items
        }

    pdf_pages = [p for p, _ in page_items]
    img_map = {p: ip for p, ip in page_items}
    payload_imgs = [(p, ip.read_bytes(), "image/jpeg") for p, ip in page_items]
    prompt = build_batch_ocr_prompt(
        pdf_pages=pdf_pages,
        language=language,
        verbatim=verbatim,
        extract_figures=extract_figures,
        strip_headers_footers=strip_headers_footers,
        link_footnotes=link_footnotes,
    )
    label = f"pages {pdf_pages[0]}-{pdf_pages[-1]}"

    def invoke() -> str:
        if batch_transport_fn is not None:
            return batch_transport_fn(
                page_images=payload_imgs,
                prompt=prompt,
                api_key=api_key,
                model=model,
                thinking_level=thinking_level,
            )
        return call_gemini_generate_multi(
            page_images=payload_imgs,
            prompt=prompt,
            api_key=api_key,
            model=model,
            thinking_level=thinking_level,
        )

    raw = _run_with_retries(invoke, label, model, cancel_event, max_retries)
    split_map = split_batch_response(raw, pdf_pages)
    results: Dict[int, Tuple[str, str, List[str]]] = {}
    for p in pdf_pages:
        if p in split_map:
            results[p] = postprocess_gemini_markdown(split_map[p], p, img_map[p], figures_dir, extract_figures)
        else:
            # Automatic single-page recovery so a batch hiccup can never drop a page silently
            results[p] = transcribe_page_gemini(
                image_path=img_map[p],
                pdf_page=p,
                figures_dir=figures_dir,
                api_key=api_key,
                model=model,
                thinking_level=thinking_level,
                language=language,
                verbatim=verbatim,
                extract_figures=extract_figures,
                strip_headers_footers=strip_headers_footers,
                link_footnotes=link_footnotes,
                cancel_event=cancel_event,
                max_retries=max_retries,
                transport_fn=transport_fn,
            )
    return results
