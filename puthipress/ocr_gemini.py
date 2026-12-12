"""Gemini Vision REST API client for high-accuracy Bangla & English scanned book pages.
Supports Gemini 3.x / 4.x models (default temperature, model-aware thinkingLevel with automatic
minimal->low mapping on Gemini 4, mediaResolution low/medium/high, compact systemInstruction
for implicit prefix caching, live model listing, multi-page batching 1-10 pages/request,
RPM request pacing, daily-quota detection, token usage telemetry, and figure auto-cropping)."""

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
EXCLUDE_MODEL_RE = re.compile(
    r"(embedding|tts|live|audio|imagen|veo|aqa|robotics|computer-use|learnlm|genie|transcribe|decision|nano-banana|omni)",
    re.I,
)
DAILY_QUOTA_RE = re.compile(
    r"(perday|per_day|requestsperday|tokensperday|generate_requests_per_day|daily\s+limit|\btpd\b|\brpd\b)",
    re.I,
)
RETRY_IN_RE = re.compile(r"retry\s+(?:in|after)\s+(\d+(?:\.\d+)?)\s*s", re.I)

MEDIA_RESOLUTION_MAP = {
    "low": "MEDIA_RESOLUTION_LOW",
    "medium": "MEDIA_RESOLUTION_MEDIUM",
    "high": "MEDIA_RESOLUTION_HIGH",
}


class DailyQuotaExceededError(RuntimeError):
    """Raised immediately when the Gemini API reports daily (RPD/TPD) quota exhaustion."""


class RequestRateLimiter:
    """Thread-safe cooperative request pacer that spaces API calls to prevent RPM 429 bursts."""

    def __init__(self, max_rpm: int = 0):
        self.max_rpm = max(0, int(max_rpm or 0))
        self.min_interval = (60.0 / self.max_rpm) if self.max_rpm > 0 else 0.0
        self._lock = threading.Lock()
        self._next_allowed = 0.0

    def acquire(self, cancel_event: Optional[threading.Event] = None) -> None:
        if self.min_interval <= 0.0:
            return
        with self._lock:
            now = time.monotonic()
            wait_until = max(now, self._next_allowed)
            self._next_allowed = wait_until + self.min_interval
        while True:
            rem = wait_until - time.monotonic()
            if rem <= 0:
                return
            if cancel_event and cancel_event.is_set():
                raise InterruptedError("Conversion cancelled by user.")
            time.sleep(min(0.25, rem))


def _is_gemini_3_or_newer(model_id: str) -> bool:
    return bool(re.search(r"gemini-(?:[3-9]|[1-9]\d)(?:[.\-]|$)", (model_id or "").lower()))


def _is_gemini_4(model_id: str) -> bool:
    return bool(re.search(r"gemini-(?:[4-9]|[1-9]\d)(?:[.\-]|$)", (model_id or "").lower()))


def resolve_effective_thinking_level(model_id: str, requested: str = "minimal") -> str:
    """Resolve valid thinkingLevel per model family.
    Gemini 4 models (Hydrogen, Neon, Carbon) reject 'minimal' and default to 'high' if omitted,
    so mapping 'minimal' -> 'low' avoids both wasted HTTP 400 retries and excessive thinking tokens."""
    req = (requested or "minimal").strip().lower()
    if _is_gemini_4(model_id):
        if req in ("low", "medium", "high"):
            return req
        return "low"
    if _is_gemini_3_or_newer(model_id):
        if req in ("minimal", "low", "medium", "high"):
            return req
        return "minimal"
    return ""


def validate_ocr_model_id(model_id: str) -> str:
    """Reject non-OCR specialized endpoints (such as WebSocket Gemini 4 Live or TTS) upfront."""
    clean = re.sub(r"[^a-zA-Z0-9._\-]", "", (model_id or "").strip())
    if not clean:
        return "gemini-3.5-flash-lite"
    low = clean.lower()
    if "live" in low:
        raise ValueError(
            f"'{clean}' is a real-time Gemini Live API (WebSocket voice/video) model and does not support "
            "scanned PDF OCR (generateContent). Select 'gemini-4-hydrogen' or 'gemini-3.5-flash-lite' instead."
        )
    if EXCLUDE_MODEL_RE.search(low):
        raise ValueError(
            f"'{clean}' is not a document OCR generateContent model. "
            "Select 'gemini-3.5-flash-lite' or 'gemini-4-hydrogen' instead."
        )
    return clean


def build_system_instruction(
    language: str = "auto",
    verbatim: bool = True,
    extract_figures: bool = True,
    strip_headers_footers: bool = True,
    link_footnotes: bool = True,
) -> str:
    """Compact (~320-token) static transcription rules placed in systemInstruction
    to reduce per-request token burn and enable Gemini 4 implicit prefix caching."""
    lang_hint = {
        "bn": "Language: Bengali (বাংলা) with occasional English terms.",
        "en": "Language: English.",
        "bn+en": "Language: Bilingual Bengali (বাংলা) and English.",
        "auto": "Language: Bengali (বাংলা), English, or mixed.",
    }.get(language, "Language: Bengali or English.")

    fidelity = (
        "Transcribe EVERY word, archaic spelling, digit, and punctuation strictly verbatim; never summarize or omit lines."
        if verbatim
        else "Transcribe completely without summarizing; fix only obvious mechanical print smudges."
    )
    hf = (
        "Omit running page headers/footers from body; put only printed page number in BOOK_PAGE (or NONE)."
        if strip_headers_footers
        else "Put printed page number in BOOK_PAGE (or NONE)."
    )
    fig = (
        "Figures/maps/diagrams (skip decorative rules): emit standalone line at reading position "
        "`[[FIGURE: ymin,xmin,ymax,xmax | exact caption]]` (0-1000 coords tightly around graphic only; do not repeat caption)."
        if extract_figures
        else "Ignore illustrations; output text only."
    )
    fn = (
        "Footnotes: inline `[^N]` matching printed numeral; at bottom of that page add `---FOOTNOTES---` then `[^N]: text` "
        "(unwrapped, one per line; `[^CONT]: text` if continuing from prior page). Omit `---FOOTNOTES---` if none."
        if link_footnotes
        else "Place bottom notes cleanly at the end of the page."
    )
    return (
        f"You are a scholarly book OCR transcriber for EPUB 3. {lang_hint}\n"
        "Output ONLY clean Markdown (no preamble, no ``` fences).\n"
        "RULES:\n"
        f"- {hf}\n"
        f"- {fidelity}\n"
        "- NFC Unicode. Bengali glyphs: distinguish র/ব, য/য়, ড/ড়, ঢ/ঢ়, ই/ঈ, উ/ঊ, ন/ণ, শ/ষ/স, ক্ষ/হ্ম/জ্ঞ, ৎ/ত্, ং/ঃ/ঁ, দাড়ি `।`. "
        "Keep Bengali digits (০-৯) in Bengali and ASCII (0-9) in English. Escape literal `*` as `\\*`.\n"
        "- Join wrapped lines inside paragraphs; remove wrap-only end-hyphens, preserve compound hyphens (এপার-ওপার, self-contained). Blank line between paragraphs.\n"
        "- If first prose line continues an unfinished paragraph from prior page (not indented/heading/list/table), prefix `{{CONT}} `.\n"
        "- Structure: `# ` chapter/part titles (two `# ` lines if ordinal & title split), `## ` subheadings/section numbers, `### ` minor heads, "
        "`**bold**`/`*italic*` only where printed (close emphasis before page break), `> ` blockquotes, `:::poem`...`:::` lyrics, "
        "`:::dedication`...`:::` dedications, GitHub pipe tables, preserve list markers, read multi-column indexes column-by-column.\n"
        f"- {fig}\n"
        f"- {fn}"
    )


def build_ocr_prompt(
    pdf_page: int,
    language: str = "auto",
    verbatim: bool = True,
    extract_figures: bool = True,
    strip_headers_footers: bool = True,
    link_footnotes: bool = True,
) -> str:
    return (
        f"Transcribe scanned PDF page {pdf_page} into EPUB 3 Markdown.\n"
        f"First line MUST be strictly:\n<!-- PDF_PAGE: {pdf_page:03d} | BOOK_PAGE: YYY -->\n"
        f"If completely blank, output ONLY `<!-- PDF_PAGE: {pdf_page:03d} | BOOK_PAGE: NONE -->`."
    )


def build_batch_ocr_prompt(
    pdf_pages: List[int],
    language: str = "auto",
    verbatim: bool = True,
    extract_figures: bool = True,
    strip_headers_footers: bool = True,
    link_footnotes: bool = True,
) -> str:
    plist = ", ".join(str(p) for p in pdf_pages)
    first_p = pdf_pages[0]
    return (
        f"Transcribe ALL {len(pdf_pages)} scanned PDF pages ({plist}) in exact order.\n"
        "Start EACH page on its own line with `<<<PUTHIPRESS_PAGE:N>>>` (integer N), immediately followed by "
        "`<!-- PDF_PAGE: NNN | BOOK_PAGE: YYY -->` (3-digit NNN).\n"
        f"Example:\n<<<PUTHIPRESS_PAGE:{first_p}>>>\n<!-- PDF_PAGE: {first_p:03d} | BOOK_PAGE: YYY -->\n"
        "Never omit or merge any page delimiter. If a page is blank, output its delimiter and `BOOK_PAGE: NONE`."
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
        is_lite = 0 if "flash-lite" in mid else (1 if ("hydrogen" in mid or "flash" in mid) else 2)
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


def _parse_usage_metadata(data: Dict) -> Dict[str, int]:
    u = data.get("usageMetadata") or {}
    return {
        "prompt": int(u.get("promptTokenCount") or 0),
        "output": int(u.get("candidatesTokenCount") or 0),
        "thinking": int(u.get("thoughtsTokenCount") or 0),
        "cached": int(u.get("cachedContentTokenCount") or 0),
        "total": int(u.get("totalTokenCount") or 0),
        "requests": 1,
    }


def _post_generate(
    endpoint_model: str,
    parts: List[Dict],
    api_key: str,
    gen_config: Dict,
    timeout_sec: int,
    system_instruction: Optional[str] = None,
) -> Tuple[str, Dict[str, int]]:
    url = f"https://generativelanguage.googleapis.com/v1beta/{endpoint_model}:generateContent"
    payload: Dict = {
        "contents": [{"role": "user", "parts": parts}],
        "generationConfig": gen_config,
    }
    if system_instruction:
        payload["systemInstruction"] = {"parts": [{"text": system_instruction}]}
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

    usage = _parse_usage_metadata(data)
    candidates = data.get("candidates") or []
    if not candidates:
        block_reason = (data.get("promptFeedback") or {}).get("blockReason")
        raise RuntimeError(f"Gemini returned no transcription candidate (blockReason={block_reason}).")
    cand = candidates[0]
    out_parts = ((cand.get("content") or {}).get("parts")) or []
    texts = [p.get("text", "") for p in out_parts if not p.get("thought") and p.get("text")]
    if not texts:
        raise RuntimeError(f"Gemini returned empty text (finishReason={cand.get('finishReason')}).")
    return "\n".join(texts), usage


def build_generation_config(
    model: str,
    num_pages: int,
    thinking_level: str = "minimal",
    media_resolution: str = "medium",
) -> Dict:
    """Build Gemini 3 / Gemini 4 / legacy generationConfig cleanly (exposed for unit testing)."""
    safe_model = validate_ocr_model_id(model)
    if _is_gemini_4(safe_model):
        # Gemini 4 shares maxOutputTokens across thinking + answer; keep >= 32K floor per docs
        max_tokens = min(65536, max(32768, 8192 * max(1, num_pages)))
    else:
        max_tokens = min(65536, max(8192, 6144 * max(1, num_pages)))

    gen_config: Dict = {"maxOutputTokens": max_tokens}
    if _is_gemini_3_or_newer(safe_model):
        eff_lvl = resolve_effective_thinking_level(safe_model, thinking_level)
        if eff_lvl:
            gen_config["thinkingConfig"] = {"thinkingLevel": eff_lvl}
        mr = MEDIA_RESOLUTION_MAP.get((media_resolution or "medium").lower())
        if mr:
            gen_config["mediaResolution"] = mr
    else:
        gen_config["temperature"] = 0.05
    return gen_config


def call_gemini_generate(
    image_bytes: bytes,
    prompt: str,
    api_key: str,
    model: str = "gemini-3.5-flash-lite",
    timeout_sec: int = 120,
    mime_type: str = "image/jpeg",
    thinking_level: str = "minimal",
    media_resolution: str = "medium",
    system_instruction: Optional[str] = None,
    on_usage: Optional[Callable[[Dict[str, int]], None]] = None,
) -> str:
    """Invoke generateContent for a single scanned page."""
    return call_gemini_generate_multi(
        page_images=[(1, image_bytes, mime_type)],
        prompt=prompt,
        api_key=api_key,
        model=model,
        timeout_sec=timeout_sec,
        thinking_level=thinking_level,
        media_resolution=media_resolution,
        system_instruction=system_instruction,
        on_usage=on_usage,
    )


def call_gemini_generate_multi(
    page_images: List[Tuple[int, bytes, str]],
    prompt: str,
    api_key: str,
    model: str = "gemini-3.5-flash-lite",
    timeout_sec: int = 240,
    thinking_level: str = "minimal",
    media_resolution: str = "medium",
    system_instruction: Optional[str] = None,
    on_usage: Optional[Callable[[Dict[str, int]], None]] = None,
) -> str:
    """Invoke generateContent for 1..N scanned pages respecting Gemini 3+/4 generationConfig conventions."""
    safe_model = validate_ocr_model_id(model)
    endpoint_model = safe_model if safe_model.startswith("models/") else f"models/{safe_model}"
    parts = _build_parts_payload(prompt, page_images)
    gen_config = build_generation_config(
        model=safe_model,
        num_pages=len(page_images),
        thinking_level=thinking_level,
        media_resolution=media_resolution,
    )

    # Selective HTTP 400 fallback: drop ONLY the unsupported parameter without disturbing others
    cfg = dict(gen_config)
    for _ in range(3):
        try:
            text, usage = _post_generate(
                endpoint_model, parts, api_key, cfg, timeout_sec, system_instruction=system_instruction
            )
            if on_usage is not None:
                on_usage(usage)
            return text
        except urllib.error.HTTPError as e:
            if e.code != 400:
                raise
            err_txt = e.read().decode("utf-8", errors="replace")
            low_err = err_txt.lower()
            if ("mediaresolution" in low_err or "media_resolution" in low_err) and "mediaResolution" in cfg:
                cfg.pop("mediaResolution", None)
                continue
            if "thinking" in low_err and "thinkingConfig" in cfg:
                # If minimal rejected on an unrecognized G4 alias, try 'low' before stripping!
                if cfg["thinkingConfig"].get("thinkingLevel") == "minimal":
                    cfg["thinkingConfig"] = {"thinkingLevel": "low"}
                else:
                    cfg.pop("thinkingConfig", None)
                continue
            raise urllib.error.HTTPError(e.url, e.code, e.msg, e.hdrs, None) from RuntimeError(err_txt)
    raise RuntimeError("Gemini generateContent failed after configuration fallback.")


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


def _is_daily_quota_error(err_body: str) -> bool:
    return bool(DAILY_QUOTA_RE.search(err_body or ""))


def _extract_retry_wait(err_body: str, headers: Optional[object], attempt: int) -> float:
    if headers is not None:
        ra = headers.get("Retry-After") if hasattr(headers, "get") else None
        if ra:
            try:
                return max(2.0, min(65.0, float(ra)))
            except ValueError:
                pass
    m = RETRY_IN_RE.search(err_body or "")
    if m:
        try:
            return max(2.0, min(65.0, float(m.group(1)) + 1.0))
        except ValueError:
            pass
    return min(60.0, 5.0 * (2 ** attempt))


def _run_with_retries(
    fn: Callable[[], str],
    label: str,
    model: str,
    cancel_event: Optional[threading.Event],
    max_retries: int,
    rate_limiter: Optional[RequestRateLimiter] = None,
) -> str:
    last_err: Optional[Exception] = None
    for attempt in range(max_retries + 1):
        if cancel_event and cancel_event.is_set():
            raise InterruptedError("Conversion cancelled by user.")
        if rate_limiter is not None:
            rate_limiter.acquire(cancel_event)
        wait_override: Optional[float] = None
        try:
            return fn()
        except DailyQuotaExceededError:
            raise
        except urllib.error.HTTPError as e:
            err_body = ""
            try:
                err_body = e.read().decode("utf-8", errors="replace")[:500] if e.fp else str(e.__cause__ or "")[:500]
            except Exception:
                pass
            detail = err_body
            try:
                detail = json.loads(err_body).get("error", {}).get("message", err_body)
            except Exception:
                pass
            if e.code in (400, 401, 403):
                raise RuntimeError(f"Gemini API rejected the request (HTTP {e.code}): {detail[:260]}") from e
            if e.code == 404:
                raise RuntimeError(
                    f"Gemini model '{model}' was not found (HTTP 404). Pick another model or click Fetch Models."
                ) from e
            if e.code == 429:
                if _is_daily_quota_error(err_body):
                    raise DailyQuotaExceededError(
                        f"Daily quota (TPD/RPD) exhausted on '{model}': {detail[:220]}"
                    ) from e
                wait_override = _extract_retry_wait(err_body, e.headers, attempt)
                last_err = RuntimeError(f"Gemini rate limit (HTTP 429): {detail[:180]}")
            else:
                last_err = RuntimeError(f"Gemini HTTP {e.code}: {detail[:180]}")
        except (urllib.error.URLError, TimeoutError, OSError, RuntimeError) as e:
            last_err = e

        if attempt < max_retries:
            wait_s = wait_override if wait_override is not None else min(35.0, 2.5 * (2 ** attempt))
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
    media_resolution: str = "medium",
    language: str = "auto",
    verbatim: bool = True,
    extract_figures: bool = True,
    strip_headers_footers: bool = True,
    link_footnotes: bool = True,
    cancel_event: Optional[threading.Event] = None,
    max_retries: int = 4,
    transport_fn: Optional[Callable[..., str]] = None,
    rate_limiter: Optional[RequestRateLimiter] = None,
    on_usage: Optional[Callable[[Dict[str, int]], None]] = None,
) -> Tuple[str, str, List[str]]:
    """Transcribe a single rendered page JPEG using Gemini Vision with exponential backoff retries."""
    if not api_key or not api_key.strip():
        raise ValueError("Gemini API key is required for AI Vision OCR mode.")
    validate_ocr_model_id(model)
    image_bytes = image_path.read_bytes()
    sys_inst = build_system_instruction(
        language=language,
        verbatim=verbatim,
        extract_figures=extract_figures,
        strip_headers_footers=strip_headers_footers,
        link_footnotes=link_footnotes,
    )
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
            media_resolution=media_resolution,
            system_instruction=sys_inst,
            on_usage=on_usage,
        )

    raw = _run_with_retries(invoke, f"page {pdf_page}", model, cancel_event, max_retries, rate_limiter=rate_limiter)
    return postprocess_gemini_markdown(raw, pdf_page, image_path, figures_dir, extract_figures)


def transcribe_batch_gemini(
    page_items: List[Tuple[int, Path]],
    figures_dir: Path,
    api_key: str,
    model: str = "gemini-3.5-flash-lite",
    thinking_level: str = "minimal",
    media_resolution: str = "medium",
    language: str = "auto",
    verbatim: bool = True,
    extract_figures: bool = True,
    strip_headers_footers: bool = True,
    link_footnotes: bool = True,
    cancel_event: Optional[threading.Event] = None,
    max_retries: int = 4,
    transport_fn: Optional[Callable[..., str]] = None,
    batch_transport_fn: Optional[Callable[..., str]] = None,
    rate_limiter: Optional[RequestRateLimiter] = None,
    on_usage: Optional[Callable[[Dict[str, int]], None]] = None,
) -> Dict[int, Tuple[str, str, List[str]]]:
    """Transcribe 1..10 scanned page images in a SINGLE Gemini API request to conserve RPM & TPD.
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
                media_resolution=media_resolution,
                language=language,
                verbatim=verbatim,
                extract_figures=extract_figures,
                strip_headers_footers=strip_headers_footers,
                link_footnotes=link_footnotes,
                cancel_event=cancel_event,
                max_retries=max_retries,
                transport_fn=transport_fn,
                rate_limiter=rate_limiter,
                on_usage=on_usage,
            )
        }

    if not api_key or not api_key.strip():
        raise ValueError("Gemini API key is required for AI Vision OCR mode.")
    validate_ocr_model_id(model)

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
                media_resolution=media_resolution,
                language=language,
                verbatim=verbatim,
                extract_figures=extract_figures,
                strip_headers_footers=strip_headers_footers,
                link_footnotes=link_footnotes,
                cancel_event=cancel_event,
                max_retries=max_retries,
                transport_fn=transport_fn,
                rate_limiter=rate_limiter,
                on_usage=on_usage,
            )
            for p, ip in page_items
        }

    pdf_pages = [p for p, _ in page_items]
    img_map = {p: ip for p, ip in page_items}
    payload_imgs = [(p, ip.read_bytes(), "image/jpeg") for p, ip in page_items]
    sys_inst = build_system_instruction(
        language=language,
        verbatim=verbatim,
        extract_figures=extract_figures,
        strip_headers_footers=strip_headers_footers,
        link_footnotes=link_footnotes,
    )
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
            media_resolution=media_resolution,
            system_instruction=sys_inst,
            on_usage=on_usage,
        )

    raw = _run_with_retries(invoke, label, model, cancel_event, max_retries, rate_limiter=rate_limiter)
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
                media_resolution=media_resolution,
                language=language,
                verbatim=verbatim,
                extract_figures=extract_figures,
                strip_headers_footers=strip_headers_footers,
                link_footnotes=link_footnotes,
                cancel_event=cancel_event,
                max_retries=max_retries,
                transport_fn=transport_fn,
                rate_limiter=rate_limiter,
                on_usage=on_usage,
            )
    return results
