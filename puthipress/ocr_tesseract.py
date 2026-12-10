"""Cross-platform offline Tesseract OCR integration and independent similarity cross-check."""

from __future__ import annotations

import difflib
import os
import platform
import re
import shutil
import subprocess
import unicodedata
from pathlib import Path
from typing import Dict, List, Optional, Tuple


def find_tesseract_binary() -> Optional[str]:
    """Locate tesseract across PATH and common Windows/macOS installation folders."""
    found = shutil.which("tesseract")
    if found:
        return found

    candidates: List[Path] = []
    sys_name = platform.system()
    if sys_name == "Windows":
        for env_key in ("ProgramFiles", "ProgramFiles(x86)", "LOCALAPPDATA"):
            base = os.environ.get(env_key)
            if base:
                candidates.append(Path(base) / "Tesseract-OCR" / "tesseract.exe")
                candidates.append(Path(base) / "Programs" / "Tesseract-OCR" / "tesseract.exe")
    elif sys_name == "Darwin":
        candidates.extend([
            Path("/opt/homebrew/bin/tesseract"),
            Path("/usr/local/bin/tesseract"),
        ])

    for c in candidates:
        if c.is_file():
            return str(c)
    return None


def get_tesseract_status() -> Dict:
    binary = find_tesseract_binary()
    if not binary:
        return {
            "available": False,
            "path": None,
            "version": None,
            "languages": [],
            "has_ben": False,
            "has_eng": False,
        }
    version = None
    langs: List[str] = []
    try:
        v = subprocess.run([binary, "--version"], capture_output=True, text=True, timeout=6)
        if v.returncode == 0 and v.stdout:
            version = v.stdout.splitlines()[0].strip()
    except Exception:
        pass
    try:
        lp = subprocess.run([binary, "--list-langs"], capture_output=True, text=True, timeout=6)
        if lp.returncode == 0:
            for line in lp.stdout.splitlines()[1:]:
                code = line.strip()
                if code:
                    langs.append(code)
    except Exception:
        pass
    return {
        "available": True,
        "path": binary,
        "version": version,
        "languages": langs,
        "has_ben": "ben" in langs,
        "has_eng": "eng" in langs,
    }


def choose_tess_lang(requested: str, status: Dict) -> str:
    has_ben = status.get("has_ben", False)
    has_eng = status.get("has_eng", False)
    if requested == "bn":
        if has_ben and has_eng:
            return "ben+eng"
        if has_ben:
            return "ben"
    elif requested == "en":
        if has_eng:
            return "eng"
    else:
        if has_ben and has_eng:
            return "ben+eng"
        if has_ben:
            return "ben"
        if has_eng:
            return "eng"
    langs = status.get("languages") or []
    if langs:
        return langs[0]
    raise RuntimeError("Tesseract is installed, but no OCR language packs (ben / eng) were found.")


def run_tesseract_raw(image_path: Path, language: str = "auto", timeout_sec: int = 90) -> str:
    """Run Tesseract CLI and return NFC Unicode text."""
    status = get_tesseract_status()
    if not status["available"] or not status["path"]:
        raise RuntimeError(
            "Offline Tesseract OCR is not installed on this computer. "
            "Add a Gemini API key for AI Vision OCR, or install Tesseract with 'ben' and 'eng' language packs."
        )
    lang_flag = choose_tess_lang(language, status)
    env = os.environ.copy()
    env["OMP_THREAD_LIMIT"] = "1"
    proc = subprocess.run(
        [status["path"], str(image_path), "stdout", "-l", lang_flag, "--psm", "3", "--oem", "1"],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=timeout_sec,
        env=env,
    )
    if proc.returncode != 0:
        raise RuntimeError(f"Tesseract failed (exit {proc.returncode}): {proc.stderr.strip()[:200]}")
    return unicodedata.normalize("NFC", proc.stdout or "")


def _is_standalone_page_number(line: str) -> bool:
    s = line.strip(" -–—[]()|।.")
    return bool(re.fullmatch(r"[\u09E6-\u09EF0-9]{1,4}|[ivxlcdmIVXLCDM]{1,6}", s)) and len(line.strip()) <= 10


def _looks_like_heading(line: str) -> Optional[int]:
    s = line.strip()
    if not s or len(s) > 105:
        return None
    if re.match(
        r"^(?:অধ্যায়|অধ্যায়|প্রথম অধ্যায়|প্রথম অধ্যায়|দ্বিতীয় অধ্যায়|দ্বিতীয় অধ্যায়|"
        r"তৃতীয় অধ্যায়|তৃতীয় অধ্যায়|চতুর্থ অধ্যায়|চতুর্থ অধ্যায়|পঞ্চম অধ্যায়|পঞ্চম অধ্যায়|"
        r"ষষ্ঠ অধ্যায়|সপ্তম অধ্যায়|অষ্টম অধ্যায়|নবম অধ্যায়|দশম অধ্যায়|"
        r"অবতরণিকা|ভূমিকা|লেখকের কথা|প্রাককথন|উপসংহার|উৎসর্গ|সূচিপত্র|গ্রন্থপঞ্জ[িী]|নির্ঘণ্ট|"
        r"chapter\s+[0-9ivxlc]+|part\s+[0-9ivxlc]+|prologue|epilogue|preface|"
        r"introduction|conclusion|bibliography|references|index|acknowledgements?|dedication)(?=$|[\s:।.\-–—])",
        s,
        re.I,
    ):
        return 1
    if re.fullmatch(r"[\u09E6-\u09EF0-9]{1,2}", s):
        return 2
    return None


def tesseract_page_to_markdown(
    image_path: Path,
    pdf_page: int,
    language: str = "auto",
    strip_page_num: bool = True,
) -> Tuple[str, str]:
    """OCR a scanned image via Tesseract and structure paragraphs, page number, and obvious headings.
    Returns (markdown_text, book_page_label)."""
    raw = run_tesseract_raw(image_path, language=language).replace("\r\n", "\n")
    raw = raw.replace("\x0c", "").strip()
    lines = raw.split("\n")

    book_page = "NONE"
    # Detect bottom or top standalone printed page numeral
    non_empty_idx = [i for i, l in enumerate(lines) if l.strip()]
    if strip_page_num and non_empty_idx:
        last_i = non_empty_idx[-1]
        if _is_standalone_page_number(lines[last_i]):
            book_page = lines[last_i].strip(" -–—[]()|।.")
            lines[last_i] = ""
            non_empty_idx.pop()
    if strip_page_num and book_page == "NONE" and non_empty_idx:
        first_i = non_empty_idx[0]
        if _is_standalone_page_number(lines[first_i]):
            book_page = lines[first_i].strip(" -–—[]()|।.")
            lines[first_i] = ""

    # Group visual lines into paragraphs separated by blank lines
    raw_paras: List[List[str]] = []
    buf: List[str] = []
    for ln in lines:
        if not ln.strip():
            if buf:
                raw_paras.append(buf)
                buf = []
        else:
            # Fix common Tesseract vertical-bar confusion for Bengali danda (।)
            cleaned_ln = ln.rstrip()
            if re.search(r"[\u0980-\u09FF]", cleaned_ln):
                cleaned_ln = re.sub(r"([\u0980-\u09FF’”'\"\)])\|", r"\1।", cleaned_ln)
                cleaned_ln = re.sub(r"\s+\|(\s|$)", r"। ", cleaned_ln).rstrip()
            buf.append(cleaned_ln)
    if buf:
        raw_paras.append(buf)

    md_blocks: List[str] = []
    for pi, p_lines in enumerate(raw_paras):
        first_indent = len(p_lines[0]) - len(p_lines[0].lstrip(" \t"))
        joined = ""
        for piece in p_lines:
            t = piece.strip()
            if not joined:
                joined = t
            elif joined.endswith("-") and not joined.endswith(" -") and re.match(r"^[a-z]", t):
                # Rejoin Latin soft wrap hyphen
                joined = joined[:-1] + t
            elif joined.endswith("-") and not joined.endswith(" -") and re.match(r"^[\u0980-\u09FF]", t):
                joined = joined + t
            else:
                joined = joined + " " + t
        joined = re.sub(r"\s{2,}", " ", joined).strip()
        if not joined:
            continue
        hlvl = _looks_like_heading(joined) if len(p_lines) <= 2 else None
        if hlvl == 1:
            md_blocks.append(f"# {joined}")
        elif hlvl == 2:
            md_blocks.append(f"## {joined}")
        else:
            if pi == 0 and pdf_page > 1 and first_indent == 0 and re.match(r"^[\u0980-\u09FFa-z(\[]", joined):
                md_blocks.append(f"{{{{CONT}}}} {joined}")
            else:
                md_blocks.append(joined)

    header = f"<!-- PDF_PAGE: {pdf_page:03d} | BOOK_PAGE: {book_page} -->"
    return header + "\n\n" + "\n\n".join(md_blocks) + "\n", book_page


def _normalize_compare(text: str) -> str:
    text = unicodedata.normalize("NFC", text)
    text = re.sub(r"<!--.*?-->", " ", text)
    text = re.sub(r"\[\[FIGURE:[^\]]*\]\]", " ", text)
    text = re.sub(r"^\{\{CONT\}\}\s*", "", text, flags=re.M)
    text = re.sub(r"\[\^[^\]]+\]:?", " ", text)
    text = re.sub(r"[^\u0980-\u09FFa-zA-Z0-9\s]", " ", text)
    return re.sub(r"\s+", " ", text).strip().lower()


def crosscheck_with_tesseract(image_path: Path, vision_md: str, language: str = "auto") -> Dict:
    """Compare an AI Vision Markdown page against an independent Tesseract pass to spot dropped lines."""
    tess_text = run_tesseract_raw(image_path, language=language)
    v_norm = _normalize_compare(vision_md)
    t_norm = _normalize_compare(tess_text)
    v_chars = len(v_norm.replace(" ", ""))
    t_chars = len(t_norm.replace(" ", ""))
    sim = difflib.SequenceMatcher(None, v_norm, t_norm).quick_ratio() if (v_norm or t_norm) else 1.0
    char_ratio = v_chars / max(t_chars, 1) if t_chars else 1.0
    flagged = t_chars >= 80 and (char_ratio < 0.85 or sim < 0.72)
    return {
        "similarity": round(sim, 3),
        "char_ratio": round(char_ratio, 3),
        "flagged": flagged,
    }
