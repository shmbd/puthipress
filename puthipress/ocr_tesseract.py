"""Cross-platform offline Tesseract OCR integration with bundled binary/tessdata discovery,
Bengali-safe strict language validation, image upscaling/contrast preprocessing, and
independent Vision OCR similarity cross-checking."""

from __future__ import annotations

import difflib
import os
import platform
import re
import shutil
import subprocess
import sys
import tempfile
import unicodedata
from pathlib import Path
from typing import Dict, List, Optional, Tuple

from PIL import Image, ImageFilter, ImageOps

PACKAGE_DIR = Path(__file__).resolve().parent


def _candidate_bundled_dirs() -> List[Path]:
    dirs: List[Path] = []
    if getattr(sys, "frozen", False):
        exe_dir = Path(sys.executable).resolve().parent
        dirs.append(exe_dir / "tesseract")
        meipass = getattr(sys, "_MEIPASS", None)
        if meipass:
            dirs.append(Path(meipass) / "tesseract")
    dirs.append(PACKAGE_DIR / "tesseract")
    dirs.append(PACKAGE_DIR.parent / "tesseract")
    return dirs


def find_tesseract_runtime() -> Tuple[Optional[str], Optional[str], Optional[str], bool]:
    """Return (binary_path, tessdata_dir, lib_dir, is_bundled).
    Prefers the self-contained bundled Tesseract directory when present so an incomplete
    system installation (e.g. English-only winget Tesseract) never shadows bundled Bengali data."""
    exe_name = "tesseract.exe" if platform.system() == "Windows" else "tesseract"
    for bdir in _candidate_bundled_dirs():
        bin_path = bdir / exe_name
        if bin_path.is_file():
            td = bdir / "tessdata"
            ld = bdir / "lib"
            return (
                str(bin_path),
                str(td) if td.is_dir() else None,
                str(ld) if ld.is_dir() else None,
                True,
            )

    found = shutil.which("tesseract")
    if not found:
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
                found = str(c)
                break

    if not found:
        return None, None, None, False

    # Allow standalone bundled tessdata folder alongside source package if present
    tessdata_override: Optional[str] = None
    for bdir in _candidate_bundled_dirs():
        td = bdir / "tessdata"
        if td.is_dir() and any(td.glob("*.traineddata")):
            tessdata_override = str(td)
            break
    if not tessdata_override and platform.system() == "Windows":
        sibling_td = Path(found).resolve().parent / "tessdata"
        if sibling_td.is_dir():
            tessdata_override = str(sibling_td)

    return found, tessdata_override, None, False


def find_tesseract_binary() -> Optional[str]:
    binary, _, _, _ = find_tesseract_runtime()
    return binary


def _build_tess_env(tessdata_dir: Optional[str], lib_dir: Optional[str], binary_path: str) -> Dict[str, str]:
    env = os.environ.copy()
    env["OMP_THREAD_LIMIT"] = "1"
    if tessdata_dir:
        env["TESSDATA_PREFIX"] = tessdata_dir
    if lib_dir:
        sys_name = platform.system()
        if sys_name == "Linux":
            prev = env.get("LD_LIBRARY_PATH_ORIG", "") if getattr(sys, "frozen", False) else env.get("LD_LIBRARY_PATH", "")
            env["LD_LIBRARY_PATH"] = f"{lib_dir}:{prev}" if prev else lib_dir
        elif sys_name == "Darwin":
            prev = env.get("DYLD_LIBRARY_PATH", "")
            env["DYLD_LIBRARY_PATH"] = f"{lib_dir}:{prev}" if prev else lib_dir
    if platform.system() == "Windows":
        bdir = str(Path(binary_path).resolve().parent)
        prev_path = env.get("PATH", "")
        env["PATH"] = f"{bdir};{prev_path}" if prev_path else bdir
    return env


def _subprocess_kwargs() -> Dict:
    kwargs: Dict = {}
    if platform.system() == "Windows" and hasattr(subprocess, "CREATE_NO_WINDOW"):
        kwargs["creationflags"] = subprocess.CREATE_NO_WINDOW
    return kwargs


def get_tesseract_status() -> Dict:
    binary, tessdata_dir, lib_dir, is_bundled = find_tesseract_runtime()
    if not binary:
        return {
            "available": False,
            "bundled": False,
            "path": None,
            "tessdata_dir": None,
            "version": None,
            "languages": [],
            "has_ben": False,
            "has_eng": False,
        }
    env = _build_tess_env(tessdata_dir, lib_dir, binary)
    extra = _subprocess_kwargs()
    version = None
    langs: List[str] = []
    try:
        v = subprocess.run([binary, "--version"], capture_output=True, text=True, timeout=8, env=env, **extra)
        if v.returncode == 0 and v.stdout:
            version = v.stdout.splitlines()[0].strip()
    except Exception:
        pass
    try:
        cmd = [binary]
        if tessdata_dir:
            cmd.extend(["--tessdata-dir", tessdata_dir])
        cmd.append("--list-langs")
        lp = subprocess.run(cmd, capture_output=True, text=True, timeout=8, env=env, **extra)
        if lp.returncode == 0:
            for line in lp.stdout.splitlines()[1:]:
                code = line.strip()
                if code:
                    langs.append(code)
    except Exception:
        pass
    return {
        "available": True,
        "bundled": is_bundled,
        "path": binary,
        "tessdata_dir": tessdata_dir,
        "version": version,
        "languages": langs,
        "has_ben": "ben" in langs,
        "has_eng": "eng" in langs,
    }


def choose_tess_lang(requested: str, status: Dict, strict_auto_bn: bool = False) -> str:
    """Resolve Tesseract -l flag without EVER silently falling back to English for Bengali text."""
    has_ben = bool(status.get("has_ben", False))
    has_eng = bool(status.get("has_eng", False))

    if requested == "bn":
        if has_ben and has_eng:
            return "ben+eng"
        if has_ben:
            return "ben"
        raise RuntimeError(
            "Bengali OCR language pack (ben.traineddata) is missing. "
            "Install ben.traineddata (or download the all-in-one PuthiPress release) so Bengali text is not misread as English."
        )

    if requested == "bn+en":
        if has_ben and has_eng:
            return "ben+eng"
        if not has_ben:
            raise RuntimeError(
                "Bengali OCR language pack (ben.traineddata) is missing for bilingual (bn+en) OCR. "
                "Install ben.traineddata or switch language to English if the book contains only English."
            )
        return "ben"

    if requested == "en":
        if has_eng:
            return "eng"
        raise RuntimeError("English OCR language pack (eng.traineddata) is missing in Tesseract.")

    # Auto mode
    if has_ben and has_eng:
        return "ben+eng"
    if strict_auto_bn and not has_ben:
        raise RuntimeError(
            "Bengali OCR language pack (ben.traineddata) is missing. "
            "Install ben.traineddata or set Language explicitly to English if this is an English-only PDF."
        )
    if has_ben:
        return "ben"
    if has_eng:
        return "eng"
    raise RuntimeError("Tesseract is installed, but no OCR language packs (ben / eng) were found.")


def _preprocess_for_ocr(image_path: Path, out_png: Path) -> Path:
    """Enhance resolution and stroke crispness for small/soft Bengali & English scans."""
    im = Image.open(image_path).convert("L")
    w, h = im.size
    target_h = 2200
    max_dim = 2800
    if h < target_h and max(w, h) < max_dim:
        scale = min(2.2, target_h / max(h, 1), max_dim / max(w, h, 1))
        if scale > 1.08:
            im = im.resize((int(round(w * scale)), int(round(h * scale))), Image.Resampling.LANCZOS)
    im = ImageOps.autocontrast(im, cutoff=1)
    im = im.filter(ImageFilter.UnsharpMask(radius=1.1, percent=105, threshold=4))
    im.save(out_png, "PNG")
    return out_png


def _exec_tesseract(
    binary: str,
    tessdata_dir: Optional[str],
    env: Dict[str, str],
    image_path: Path,
    lang_flag: str,
    psm: int,
    timeout_sec: int,
) -> str:
    cmd = [binary]
    if tessdata_dir:
        cmd.extend(["--tessdata-dir", tessdata_dir])
    cmd.extend([str(image_path), "stdout", "-l", lang_flag, "--psm", str(psm), "--oem", "1"])
    proc = subprocess.run(
        cmd,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=timeout_sec,
        env=env,
        **_subprocess_kwargs(),
    )
    if proc.returncode != 0:
        raise RuntimeError(f"Tesseract failed (exit {proc.returncode}): {proc.stderr.strip()[:220]}")
    return unicodedata.normalize("NFC", proc.stdout or "")


def _count_real_letters(text: str) -> int:
    return len(re.findall(r"[\u0980-\u09FFA-Za-z]", text))


def run_tesseract_raw(
    image_path: Path,
    language: str = "auto",
    timeout_sec: int = 120,
    preprocess: bool = True,
    temp_dir: Optional[Path] = None,
) -> str:
    """Run Tesseract CLI and return NFC Unicode text, retrying with PSM 6 if PSM 3 drops sparse pages."""
    binary, tessdata_dir, lib_dir, _ = find_tesseract_runtime()
    status = get_tesseract_status()
    if not status["available"] or not binary:
        raise RuntimeError(
            "Offline Tesseract OCR is not available. "
            "Add a Gemini API key for AI Vision OCR, or install PuthiPress v1.0.1+ with bundled Tesseract."
        )
    lang_flag = choose_tess_lang(language, status)
    env = _build_tess_env(tessdata_dir, lib_dir, binary)

    tmp_path: Optional[Path] = None
    target_img = image_path
    try:
        if preprocess:
            if temp_dir is not None:
                Path(temp_dir).mkdir(parents=True, exist_ok=True)
            tf = tempfile.NamedTemporaryFile(
                delete=False,
                suffix=".png",
                dir=str(temp_dir) if temp_dir is not None else None,
            )
            tmp_path = Path(tf.name)
            tf.close()
            target_img = _preprocess_for_ocr(image_path, tmp_path)

        text_psm3 = _exec_tesseract(binary, tessdata_dir, env, target_img, lang_flag, psm=3, timeout_sec=timeout_sec)
        if _count_real_letters(text_psm3) >= 18:
            return text_psm3
        # Sparse pages (dedications, short headings, poems) occasionally yield empty output under PSM 3
        text_psm6 = _exec_tesseract(binary, tessdata_dir, env, target_img, lang_flag, psm=6, timeout_sec=timeout_sec)
        return text_psm6 if _count_real_letters(text_psm6) > _count_real_letters(text_psm3) else text_psm3
    finally:
        if tmp_path is not None:
            tmp_path.unlink(missing_ok=True)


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
    temp_dir: Optional[Path] = None,
) -> Tuple[str, str]:
    """OCR a scanned image via Tesseract and structure paragraphs, page number, and obvious headings."""
    raw = run_tesseract_raw(image_path, language=language, preprocess=True, temp_dir=temp_dir).replace("\r\n", "\n")
    raw = raw.replace("\x0c", "").strip()
    lines = raw.split("\n")

    book_page = "NONE"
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

    raw_paras: List[List[str]] = []
    buf: List[str] = []
    for ln in lines:
        if not ln.strip():
            if buf:
                raw_paras.append(buf)
                buf = []
        else:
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


def crosscheck_with_tesseract(
    image_path: Path,
    vision_md: str,
    language: str = "auto",
    temp_dir: Optional[Path] = None,
) -> Dict:
    """Compare an AI Vision Markdown page against an independent Tesseract pass to spot dropped lines."""
    tess_text = run_tesseract_raw(image_path, language=language, preprocess=False, temp_dir=temp_dir)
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
