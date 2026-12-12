"""Background conversion manager with disk-backed resumable page cache, zero-bloat streaming
rendering, ZIP-backed EPUB preview, cooperative cancel, live SSE progress streaming,
manual page recovery editing, optional Tesseract cross-checking, and storage cleanup."""

from __future__ import annotations

import concurrent.futures
import io
import json
import mimetypes
import queue
import re
import shutil
import threading
import time
import unicodedata
import uuid
import zipfile
from pathlib import Path
from typing import Callable, Dict, List, Optional, Tuple

import pymupdf as fitz
from PIL import Image

from .epub_builder import build_epub_from_pages
from .models import ConvertOptions, parse_page_range
from .ocr_gemini import (
    DailyQuotaExceededError,
    RequestRateLimiter,
    resolve_effective_thinking_level,
    transcribe_batch_gemini,
    validate_ocr_model_id,
)
from .ocr_tesseract import choose_tess_lang, crosscheck_with_tesseract, get_tesseract_status, tesseract_page_to_markdown
from .pdf_analyzer import analyze_pdf, auto_trim_margins, classify_page, is_blank_scan_image, render_page_image
from .storage_config import (
    get_drive_root,
    is_on_system_drive,
    list_available_drives,
    sweep_temp_dir,
    validate_writable_dir,
)
from .text_extractor import compute_document_profile, extract_digital_page

JOB_ID_RE = re.compile(r"^[a-f0-9]{12}$")


def safe_epub_filename(title: str) -> str:
    cleaned = unicodedata.normalize("NFC", (title or "book")).strip()
    cleaned = re.sub(r'[\\/:*?"<>|\r\n]+', " ", cleaned)
    cleaned = re.sub(r"\s+", "_", cleaned).strip("._ ")
    if not cleaned:
        cleaned = "book"
    return f"{cleaned[:120]}.epub"


def _dir_bytes(path: Path) -> int:
    total = 0
    if not path.is_dir():
        return 0
    for f in path.rglob("*"):
        try:
            if f.is_file():
                total += f.stat().st_size
        except OSError:
            continue
    return total


class JobManager:
    def __init__(
        self,
        data_dir: Path,
        output_dir: Optional[Path] = None,
        gemini_transport: Optional[Callable[..., str]] = None,
        gemini_batch_transport: Optional[Callable[..., str]] = None,
    ):
        self.data_dir = Path(data_dir).resolve()
        self.jobs_dir = self.data_dir / "jobs"
        self.output_dir = Path(output_dir).resolve() if output_dir else (self.data_dir / "output")
        self.tmp_dir = self.data_dir / ".tmp"
        self.jobs_dir.mkdir(parents=True, exist_ok=True)
        self.output_dir.mkdir(parents=True, exist_ok=True)
        self.tmp_dir.mkdir(parents=True, exist_ok=True)
        sweep_temp_dir(self.tmp_dir)

        self.gemini_transport = gemini_transport
        self.gemini_batch_transport = gemini_batch_transport

        self._lock = threading.RLock()
        self._cancel_events: Dict[str, threading.Event] = {}
        self._threads: Dict[str, threading.Thread] = {}
        self._subscribers: Dict[str, List[queue.Queue]] = {}
        self._state_cache: Dict[str, Dict] = {}
        self._load_existing_jobs()

    def _job_dir(self, job_id: str) -> Path:
        if not JOB_ID_RE.fullmatch(job_id):
            raise ValueError("Invalid job identifier.")
        return self.jobs_dir / job_id

    def _meta_path(self, job_id: str) -> Path:
        return self._job_dir(job_id) / "meta.json"

    def _load_existing_jobs(self) -> None:
        for d in sorted(self.jobs_dir.iterdir()):
            if not d.is_dir() or not JOB_ID_RE.fullmatch(d.name):
                continue
            mp = d / "meta.json"
            if not mp.is_file():
                continue
            try:
                state = json.loads(mp.read_text(encoding="utf-8"))
                # Interrupted jobs from a prior app shutdown become resumable cancelled jobs
                if state.get("status") in ("running", "building"):
                    state["status"] = "cancelled"
                    state["message"] = "Previous session ended before completion. Resume or edit pages manually."
                    self._write_meta(d.name, state)
                state["source_removed"] = not (d / "source.pdf").is_file()
                self._state_cache[d.name] = state
            except Exception:
                continue

    def _write_meta(self, job_id: str, state: Dict) -> None:
        mp = self._meta_path(job_id)
        tmp = mp.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8")
        tmp.replace(mp)

    def _emit(self, job_id: str, event_type: str, payload: Dict) -> None:
        with self._lock:
            subs = list(self._subscribers.get(job_id, []))
        msg = {"event": event_type, "data": payload}
        for q in subs:
            try:
                q.put_nowait(msg)
            except queue.Full:
                pass

    def subscribe(self, job_id: str) -> queue.Queue:
        q: queue.Queue = queue.Queue(maxsize=256)
        with self._lock:
            self._subscribers.setdefault(job_id, []).append(q)
        return q

    def unsubscribe(self, job_id: str, q: queue.Queue) -> None:
        with self._lock:
            subs = self._subscribers.get(job_id)
            if subs and q in subs:
                subs.remove(q)

    def has_active_jobs(self) -> bool:
        with self._lock:
            return any(s.get("status") in ("running", "building") for s in self._state_cache.values())

    def list_jobs(self, limit: int = 25) -> List[Dict]:
        with self._lock:
            items = list(self._state_cache.values())
        items.sort(key=lambda x: x.get("updated_at", 0), reverse=True)
        summary = []
        for s in items[:limit]:
            summary.append({
                "job_id": s["job_id"],
                "filename": s.get("filename", ""),
                "title": (s.get("options") or {}).get("title") or (s.get("analysis") or {}).get("suggested_title", ""),
                "status": s.get("status", "uploaded"),
                "completed_pages": s.get("completed_pages", 0),
                "total_selected_pages": s.get("total_selected_pages", 0),
                "total_pdf_pages": (s.get("analysis") or {}).get("total_pages", 0),
                "doc_type": (s.get("analysis") or {}).get("doc_type", ""),
                "source_removed": bool(s.get("source_removed", False)),
                "created_at": s.get("created_at", 0),
                "updated_at": s.get("updated_at", 0),
                "result": {
                    "file_size_bytes": s["result"]["file_size_bytes"],
                    "chapter_count": s["result"]["chapter_count"],
                    "word_count": s["result"]["word_count"],
                } if s.get("result") else None,
            })
        return summary

    def get_job(self, job_id: str) -> Dict:
        with self._lock:
            state = self._state_cache.get(job_id)
            if not state:
                raise KeyError(f"Job '{job_id}' not found.")
            return json.loads(json.dumps(state))

    def create_job_from_pdf(self, temp_pdf_path: Path, original_filename: str) -> Dict:
        job_id = uuid.uuid4().hex[:12]
        jdir = self._job_dir(job_id)
        (jdir / "pages").mkdir(parents=True, exist_ok=True)
        (jdir / "figures").mkdir(parents=True, exist_ok=True)

        pdf_dest = jdir / "source.pdf"
        shutil.move(str(temp_pdf_path), str(pdf_dest))

        try:
            analysis = analyze_pdf(pdf_dest, original_filename=original_filename)
            raw_cover = render_page_image(pdf_dest, 1, dpi=160, max_dim=1600)
            raw_cover.save(jdir / "cover_raw.jpg", "JPEG", quality=92, optimize=True, progressive=False)
            trimmed = auto_trim_margins(raw_cover)
            trimmed.save(jdir / "cover_crop.jpg", "JPEG", quality=92, optimize=True, progressive=False)
            analysis["cover_raw_size"] = list(raw_cover.size)
            analysis["cover_crop_size"] = list(trimmed.size)
            analysis["cover_was_trimmed"] = trimmed.size != raw_cover.size
        except Exception:
            shutil.rmtree(jdir, ignore_errors=True)
            raise

        now = time.time()
        default_lh = 1.56 if analysis["detected_language"] == "en" else 1.72
        default_opts = ConvertOptions(
            title=analysis["suggested_title"],
            author=analysis["suggested_author"],
            date=analysis["suggested_date"],
            language=analysis["detected_language"] if analysis["detected_language"] in ("auto", "bn", "en", "bn+en") else "auto",
            line_height=default_lh,
        )
        state = {
            "job_id": job_id,
            "filename": Path(original_filename).name,
            "status": "uploaded",
            "message": "",
            "error": None,
            "created_at": now,
            "updated_at": now,
            "started_at": None,
            "finished_at": None,
            "analysis": analysis,
            "has_custom_cover": False,
            "source_removed": False,
            "output_copy": None,
            "options": default_opts.sanitized_dict(),
            "selected_pages": list(range(1, analysis["total_pages"] + 1)),
            "completed_pages": 0,
            "total_selected_pages": analysis["total_pages"],
            "page_info": {},
            "token_usage": {"prompt": 0, "output": 0, "thinking": 0, "cached": 0, "total": 0, "requests": 0},
            "logs": [],
            "result": None,
            "epub_filename": safe_epub_filename(default_opts.title),
        }
        with self._lock:
            self._state_cache[job_id] = state
            self._write_meta(job_id, state)
        return self.get_job(job_id)

    def set_custom_cover(self, job_id: str, image_bytes: bytes) -> Dict:
        jdir = self._job_dir(job_id)
        with self._lock:
            if job_id not in self._state_cache:
                raise KeyError(f"Job '{job_id}' not found.")
        im = Image.open(io.BytesIO(image_bytes))
        if im.mode in ("RGBA", "LA", "P"):
            bg = Image.new("RGB", im.size, (255, 255, 255))
            conv = im.convert("RGBA")
            bg.paste(conv, mask=conv.split()[-1])
            im = bg
        else:
            im = im.convert("RGB")
        if max(im.size) > 1800:
            im.thumbnail((1800, 1800), Image.Resampling.LANCZOS)
        out = jdir / "cover_custom.jpg"
        im.save(out, "JPEG", quality=92, optimize=True, progressive=False)
        with self._lock:
            st = self._state_cache[job_id]
            st["has_custom_cover"] = True
            st["updated_at"] = time.time()
            self._write_meta(job_id, st)
        return {"width": im.width, "height": im.height}

    def get_cover_path(self, job_id: str, cropped: bool = True, allow_custom: bool = True) -> Path:
        jdir = self._job_dir(job_id)
        if allow_custom and (jdir / "cover_custom.jpg").is_file():
            return jdir / "cover_custom.jpg"
        if cropped and (jdir / "cover_crop.jpg").is_file():
            return jdir / "cover_crop.jpg"
        p = jdir / "cover_raw.jpg"
        if not p.is_file():
            raise FileNotFoundError("Cover preview not available.")
        return p

    def render_page_image_bytes(self, job_id: str, page_num: int, dpi: int = 160) -> bytes:
        """Render a single PDF scan page directly into memory for the Proofreader (0 bytes cached to disk)."""
        jdir = self._job_dir(job_id)
        with self._lock:
            st = self._state_cache.get(job_id)
            if not st:
                raise KeyError(f"Job '{job_id}' not found.")
            total_pages = int((st.get("analysis") or {}).get("total_pages", 0))
        if page_num < 1 or (total_pages and page_num > total_pages):
            raise ValueError(f"Page {page_num} is out of range (1-{total_pages}).")

        pdf_path = jdir / "source.pdf"
        if pdf_path.is_file():
            im = render_page_image(pdf_path, page_num, dpi=dpi, max_dim=1900)
            buf = io.BytesIO()
            im.save(buf, "JPEG", quality=88, optimize=True, progressive=False)
            return buf.getvalue()

        # Fallback if an older v1.0.x job still has a legacy renders file
        legacy = jdir / "renders" / f"page_{page_num:03d}.jpg"
        if legacy.is_file():
            return legacy.read_bytes()
        raise FileNotFoundError("Original PDF copy was removed to save disk space.")

    def start_job(self, job_id: str, options: ConvertOptions, force_reextract: bool = False) -> Dict:
        jdir = self._job_dir(job_id)
        with self._lock:
            st = self._state_cache.get(job_id)
            if not st:
                raise KeyError(f"Job '{job_id}' not found.")
            if st.get("status") in ("running", "building"):
                raise RuntimeError("This job is already running.")
            total_pages = st["analysis"]["total_pages"]
            selected = parse_page_range(options.page_range, total_pages)

            if not (jdir / "source.pdf").is_file():
                raise ValueError(
                    "The source PDF copy for this job was removed to save disk space. "
                    "Upload the PDF again or edit existing pages manually."
                )

            if (options.output_dir or "").strip():
                validate_writable_dir(options.output_dir)

            # Pre-flight validation before spinning thread
            has_gemini = (
                bool(options.gemini_api_key.strip())
                or (self.gemini_transport is not None)
                or (self.gemini_batch_transport is not None)
            )
            if options.mode == "gemini" and not has_gemini:
                raise ValueError("Please enter your Gemini API key for Gemini Vision OCR mode.")
            if options.mode == "gemini" or (
                options.mode == "auto" and has_gemini and st["analysis"]["doc_type"] != "digital_text"
            ):
                validate_ocr_model_id(options.gemini_model)
                if (options.fallback_model or "").strip():
                    validate_ocr_model_id(options.fallback_model)
            needs_tess = options.mode == "tesseract" or (
                options.mode == "auto"
                and not has_gemini
                and st["analysis"]["doc_type"] in ("scanned", "legacy_encoding")
            )
            if needs_tess:
                ts = get_tesseract_status()
                if not ts["available"]:
                    raise ValueError(
                        "Tesseract OCR is not installed. Enter a Gemini API key or install Tesseract (with ben & eng data)."
                    )
                strict_auto_bn = (
                    st["analysis"]["doc_type"] == "legacy_encoding"
                    or st["analysis"]["detected_language"] in ("bn", "bn+en")
                )
                try:
                    choose_tess_lang(options.language, ts, strict_auto_bn=strict_auto_bn)
                except RuntimeError as e:
                    raise ValueError(str(e)) from e

            if force_reextract:
                shutil.rmtree(jdir / "pages", ignore_errors=True)
                shutil.rmtree(jdir / "figures", ignore_errors=True)
                shutil.rmtree(jdir / "renders", ignore_errors=True)
                (jdir / "pages").mkdir(parents=True, exist_ok=True)
                (jdir / "figures").mkdir(parents=True, exist_ok=True)
                st["page_info"] = {}
                st["token_usage"] = {"prompt": 0, "output": 0, "thinking": 0, "cached": 0, "total": 0, "requests": 0}
            else:
                st.setdefault("token_usage", {"prompt": 0, "output": 0, "thinking": 0, "cached": 0, "total": 0, "requests": 0})

            now = time.time()
            st["options"] = options.sanitized_dict()
            st["selected_pages"] = selected
            st["total_selected_pages"] = len(selected)
            st["completed_pages"] = sum(
                1 for p in selected
                if (jdir / "pages" / f"page_{p:03d}.md").is_file() and str(p) in st.get("page_info", {})
            )
            st["status"] = "running"
            st["error"] = None
            st["message"] = "Preparing pages..."
            st["started_at"] = now
            st["finished_at"] = None
            st["updated_at"] = now
            st["logs"] = st.get("logs", [])[-40:] if not force_reextract else []
            st["epub_filename"] = safe_epub_filename(options.title)
            self._write_meta(job_id, st)

            cancel_ev = threading.Event()
            self._cancel_events[job_id] = cancel_ev
            # Pass live options (with in-memory API key only; never written to disk)
            live_options = options.model_copy(deep=True)
            t = threading.Thread(
                target=self._run_worker,
                args=(job_id, live_options, selected, cancel_ev),
                daemon=True,
                name=f"puthipress-{job_id}",
            )
            self._threads[job_id] = t
            t.start()
        return self.get_job(job_id)

    def cancel_job(self, job_id: str) -> Dict:
        with self._lock:
            if job_id not in self._state_cache:
                raise KeyError(f"Job '{job_id}' not found.")
            ev = self._cancel_events.get(job_id)
            if ev:
                ev.set()
            st = self._state_cache[job_id]
            if st["status"] == "running":
                st["message"] = "Pausing after in-flight pages finish..."
                st["updated_at"] = time.time()
                self._write_meta(job_id, st)
                self._emit(job_id, "status", {"status": st["status"], "message": st["message"]})
        return self.get_job(job_id)

    def delete_job(self, job_id: str) -> None:
        jdir = self._job_dir(job_id)
        with self._lock:
            ev = self._cancel_events.pop(job_id, None)
            if ev:
                ev.set()
            t = self._threads.pop(job_id, None)
        if t and t.is_alive():
            t.join(timeout=5.0)
        with self._lock:
            self._state_cache.pop(job_id, None)
            self._subscribers.pop(job_id, None)
        shutil.rmtree(jdir, ignore_errors=True)

    def _append_log(self, job_id: str, text: str, level: str = "info") -> None:
        entry = {"ts": round(time.time(), 2), "level": level, "text": text}
        with self._lock:
            st = self._state_cache.get(job_id)
            if not st:
                return
            st.setdefault("logs", []).append(entry)
            if len(st["logs"]) > 250:
                st["logs"] = st["logs"][-250:]
        self._emit(job_id, "log", entry)

    def _record_usage(self, job_id: str, usage: Dict[str, int]) -> None:
        if not usage:
            return
        with self._lock:
            st = self._state_cache.get(job_id)
            if not st:
                return
            tu = st.setdefault(
                "token_usage",
                {"prompt": 0, "output": 0, "thinking": 0, "cached": 0, "total": 0, "requests": 0},
            )
            tu["prompt"] = int(tu.get("prompt", 0)) + int(usage.get("prompt", 0))
            tu["output"] = int(tu.get("output", 0)) + int(usage.get("output", 0))
            tu["thinking"] = int(tu.get("thinking", 0)) + int(usage.get("thinking", 0))
            tu["cached"] = int(tu.get("cached", 0)) + int(usage.get("cached", 0))
            tu["total"] = int(tu.get("total", 0)) + int(usage.get("total", 0))
            tu["requests"] = int(tu.get("requests", 0)) + int(usage.get("requests", 1))
            snap = dict(tu)
        self._emit(job_id, "usage", snap)

    def _resolve_page_engine(self, page_kind: str, options: ConvertOptions, has_gemini: bool, has_tess: bool) -> str:
        if options.mode == "text":
            return "text"
        if options.mode == "gemini":
            return "gemini"
        if options.mode == "tesseract":
            return "tesseract"
        # Smart hybrid auto mode
        if page_kind == "text":
            return "text"
        if page_kind == "blank":
            return "blank"
        # Scanned or legacy non-Unicode Bengali font -> needs OCR
        if has_gemini:
            return "gemini"
        if has_tess:
            return "tesseract"
        raise RuntimeError(
            "Scanned or legacy-encoded Bengali pages were detected, but neither a Gemini API key "
            "nor offline Tesseract OCR is available. Add a Gemini API key or install Tesseract."
        )

    def _run_worker(
        self,
        job_id: str,
        options: ConvertOptions,
        selected: List[int],
        cancel_ev: threading.Event,
    ) -> None:
        jdir = self._job_dir(job_id)
        pdf_path = jdir / "source.pdf"
        pages_dir = jdir / "pages"
        figures_dir = jdir / "figures"

        try:
            has_gemini = (
                bool(options.gemini_api_key.strip())
                or (self.gemini_transport is not None)
                or (self.gemini_batch_transport is not None)
            )
            tess_status = get_tesseract_status()
            has_tess = bool(tess_status["available"])
            with self._lock:
                analysis_snap = dict(self._state_cache[job_id].get("analysis") or {})
            strict_auto_bn = (
                analysis_snap.get("doc_type") == "legacy_encoding"
                or analysis_snap.get("detected_language") in ("bn", "bn+en")
            )

            doc = fitz.open(str(pdf_path))
            try:
                page_kinds: Dict[int, str] = {}
                for p in selected:
                    kind, _ = classify_page(doc[p - 1])
                    page_kinds[p] = kind

                # Decide effective engine for each page
                plan: List[Tuple[int, str]] = []
                skipped_cover = False
                for idx, p in enumerate(selected):
                    if (
                        idx == 0
                        and p == 1
                        and options.include_cover
                        and len(selected) > 1
                        and page_kinds[p] == "scanned"
                    ):
                        plan.append((p, "cover_skip"))
                        skipped_cover = True
                        continue
                    eng = self._resolve_page_engine(page_kinds[p], options, has_gemini, has_tess)
                    plan.append((p, eng))

                if skipped_cover:
                    self._append_log(job_id, "Page 1 detected as scanned cover art — embedded as book cover.")

                has_any_text = any(eng == "text" for _, eng in plan)
                profile = compute_document_profile(doc, [p for p, eng in plan if eng == "text"]) if has_any_text else {}

                # Check cached pages (resume cleanly if page_XXX.md already matches chosen engine or user-edited)
                with self._lock:
                    existing_info = dict(self._state_cache[job_id].get("page_info", {}))

                ocr_tasks: List[Tuple[int, str]] = []
                first_content_page = next((p for p, eng in plan if eng != "cover_skip"), selected[0])

                def _is_cached(pno: int, engine: str) -> bool:
                    mdp = pages_dir / f"page_{pno:03d}.md"
                    prev_entry = existing_info.get(str(pno))
                    return mdp.is_file() and bool(prev_entry) and (
                        bool(prev_entry.get("edited")) or prev_entry.get("method") in (engine, "blank")
                    )

                for p, eng in plan:
                    if cancel_ev.is_set():
                        raise InterruptedError("Conversion paused by user.")
                    if _is_cached(p, eng):
                        continue
                    md_path = pages_dir / f"page_{p:03d}.md"

                    if eng == "cover_skip":
                        md_path.write_text(f"<!-- PDF_PAGE: {p:03d} | BOOK_PAGE: NONE -->\n", encoding="utf-8")
                        self._record_page(job_id, p, "cover_skip", "NONE", 0, None, False)
                    elif eng == "blank":
                        md_path.write_text(f"<!-- PDF_PAGE: {p:03d} | BOOK_PAGE: NONE -->\n", encoding="utf-8")
                        self._record_page(job_id, p, "blank", "NONE", 0, None, False)
                    elif eng == "text":
                        md, bp, figs = extract_digital_page(
                            doc=doc,
                            pdf_page=p,
                            profile=profile,
                            figures_dir=figures_dir,
                            strip_headers_footers=options.strip_headers_footers,
                            extract_figures=options.extract_figures,
                            auto_chapters=options.auto_chapters,
                            link_footnotes=options.link_footnotes,
                            first_selected_page=(p == first_content_page),
                        )
                        md_path.write_text(md, encoding="utf-8")
                        wc = len(re.sub(r"<!--.*?-->", "", md).split())
                        self._record_page(job_id, p, "text", bp, wc, None, False, len(figs))
                    else:
                        # Defer rendering until worker picks up this page/batch (zero permanent renders/ disk bloat)
                        ocr_tasks.append((p, eng))
            finally:
                doc.close()

            # Streaming just-in-time temp renderer (each rendered JPEG is unlinked immediately after OCR)
            self.tmp_dir.mkdir(parents=True, exist_ok=True)
            render_lock = threading.Lock()
            quota_pause_msg: Dict[str, Optional[str]] = {"msg": None}

            def _render_temp_page(pno: int) -> Optional[Path]:
                tmp_jpg = self.tmp_dir / f"{job_id}_p{pno:03d}_{uuid.uuid4().hex[:6]}.jpg"
                with render_lock:
                    im = render_page_image(pdf_path, pno, dpi=options.render_dpi, max_dim=1950)
                    if is_blank_scan_image(im):
                        return None
                    im.save(tmp_jpg, "JPEG", quality=90, optimize=True, progressive=False)
                return tmp_jpg

            gemini_pages = [p for p, eng in ocr_tasks if eng == "gemini"]
            tess_pages = [p for p, eng in ocr_tasks if eng == "tesseract"]

            if gemini_pages:
                eff_bsize = (
                    1
                    if (self.gemini_transport is not None and self.gemini_batch_transport is None)
                    else max(1, min(10, int(options.batch_size)))
                )
                batches = [gemini_pages[i : i + eff_bsize] for i in range(0, len(gemini_pages), eff_bsize)]
                eff_workers = min(options.concurrency, len(batches))
                eff_thinking = resolve_effective_thinking_level(options.gemini_model, options.thinking_level)
                rpm_note = f", max_rpm={options.max_rpm}" if options.max_rpm > 0 else ""
                fallback_id = (options.fallback_model or "").strip()
                fb_note = f", fallback={fallback_id}" if fallback_id and fallback_id.lower() != options.gemini_model.lower() else ""
                self._append_log(
                    job_id,
                    f"Running streaming GEMINI OCR ({options.gemini_model}, thinking={eff_thinking or 'off'}, "
                    f"res={options.media_resolution}{rpm_note}{fb_note}) on "
                    f"{len(gemini_pages)} page(s) in {len(batches)} batch(es) of up to {eff_bsize} "
                    f"({eff_workers} worker{'s' if eff_workers > 1 else ''})...",
                )

                rate_limiter = RequestRateLimiter(options.max_rpm)
                model_lock = threading.Lock()
                active_model_box = {"model": options.gemini_model}

                def process_gemini_batch(batch_pnos: List[int]) -> None:
                    if cancel_ev.is_set():
                        raise InterruptedError("Cancelled")
                    temp_items: List[Tuple[int, Path]] = []
                    try:
                        for p in batch_pnos:
                            if cancel_ev.is_set():
                                raise InterruptedError("Cancelled")
                            rendered = _render_temp_page(p)
                            if rendered is None:
                                (pages_dir / f"page_{p:03d}.md").write_text(
                                    f"<!-- PDF_PAGE: {p:03d} | BOOK_PAGE: NONE -->\n",
                                    encoding="utf-8",
                                )
                                self._record_page(job_id, p, "blank", "NONE", 0, None, False)
                                self._append_log(
                                    job_id,
                                    f"Page {p}: blank scanned sheet detected locally — skipped (0 API tokens / 0 RPM).",
                                )
                                continue
                            temp_items.append((p, rendered))
                        if not temp_items:
                            return

                        def _call_batch(model_name: str):
                            return transcribe_batch_gemini(
                                page_items=temp_items,
                                figures_dir=figures_dir,
                                api_key=options.gemini_api_key,
                                model=model_name,
                                thinking_level=options.thinking_level,
                                media_resolution=options.media_resolution,
                                language=options.language,
                                verbatim=options.verbatim,
                                extract_figures=options.extract_figures,
                                strip_headers_footers=options.strip_headers_footers,
                                link_footnotes=options.link_footnotes,
                                cancel_event=cancel_ev,
                                transport_fn=self.gemini_transport,
                                batch_transport_fn=self.gemini_batch_transport,
                                rate_limiter=rate_limiter,
                                on_usage=lambda u: self._record_usage(job_id, u),
                            )

                        with model_lock:
                            cur_model = active_model_box["model"]
                        try:
                            results = _call_batch(cur_model)
                        except DailyQuotaExceededError as dq_err:
                            if fallback_id and fallback_id.lower() != cur_model.lower():
                                with model_lock:
                                    switched_now = active_model_box["model"].lower() != fallback_id.lower()
                                    active_model_box["model"] = fallback_id
                                if switched_now:
                                    self._append_log(
                                        job_id,
                                        f"Daily quota (TPD/RPD) reached on '{cur_model}' — automatically switching remaining pages to '{fallback_id}'.",
                                        level="warn",
                                    )
                                try:
                                    results = _call_batch(fallback_id)
                                except DailyQuotaExceededError as dq_err2:
                                    quota_pause_msg["msg"] = (
                                        f"Daily quota exhausted on both '{cur_model}' and '{fallback_id}'. "
                                        f"All completed pages are safely cached — Resume later or edit manually. ({dq_err2})"
                                    )
                                    cancel_ev.set()
                                    raise InterruptedError(quota_pause_msg["msg"]) from dq_err2
                            else:
                                quota_pause_msg["msg"] = (
                                    f"Daily quota (TPD/RPD) exhausted on '{cur_model}'. "
                                    f"All completed pages are safely cached — switch model or Resume tomorrow. ({dq_err})"
                                )
                                cancel_ev.set()
                                raise InterruptedError(quota_pause_msg["msg"]) from dq_err

                        img_lookup = dict(temp_items)
                        for p, _ in temp_items:
                            if cancel_ev.is_set():
                                raise InterruptedError("Cancelled")
                            md, bp, figs = results[p]
                            sim: Optional[float] = None
                            flagged = False
                            if options.crosscheck_tesseract and has_tess and not cancel_ev.is_set():
                                try:
                                    chk = crosscheck_with_tesseract(
                                        img_lookup[p], md, language=options.language, temp_dir=self.tmp_dir
                                    )
                                    sim = chk["similarity"]
                                    flagged = chk["flagged"]
                                    if flagged:
                                        self._append_log(
                                            job_id,
                                            f"Page {p}: cross-check flagged for review (similarity {int(sim * 100)}%, char ratio {chk['char_ratio']}).",
                                            level="warn",
                                        )
                                except Exception:
                                    pass
                            (pages_dir / f"page_{p:03d}.md").write_text(md, encoding="utf-8")
                            wc = len(re.sub(r"<!--.*?-->", "", md).split())
                            self._record_page(job_id, p, "gemini", bp, wc, sim, flagged, len(figs))
                    finally:
                        for _, ip in temp_items:
                            ip.unlink(missing_ok=True)

                with concurrent.futures.ThreadPoolExecutor(max_workers=eff_workers) as pool:
                    futs = [pool.submit(process_gemini_batch, b) for b in batches]
                    for fut in concurrent.futures.as_completed(futs):
                        try:
                            fut.result()
                        except InterruptedError:
                            cancel_ev.set()
                        except Exception:
                            cancel_ev.set()
                            raise

                if not cancel_ev.is_set():
                    with self._lock:
                        tu = dict(self._state_cache[job_id].get("token_usage") or {})
                    if tu.get("requests", 0) > 0:
                        cached_part = f" · cached {tu['cached']:,}" if tu.get("cached", 0) else ""
                        self._append_log(
                            job_id,
                            f"Gemini usage summary: {tu['requests']} req · {tu['total']:,} tok "
                            f"(in {tu['prompt']:,} · out {tu['output']:,} · think {tu['thinking']:,}{cached_part}).",
                        )

            if tess_pages and not cancel_ev.is_set():
                tess_lang = choose_tess_lang(options.language, tess_status, strict_auto_bn=strict_auto_bn)
                if not tess_status.get("has_ben"):
                    self._append_log(
                        job_id,
                        "Warning: Bengali Tesseract data (ben.traineddata) is missing — running with English-only OCR. "
                        "If this book is in Bengali, use the bundled PuthiPress release or install ben.traineddata.",
                        level="warn",
                    )
                eff_workers = min(options.concurrency, 3, len(tess_pages))
                src_label = "bundled" if tess_status.get("bundled") else "system"
                self._append_log(
                    job_id,
                    f"Running streaming TESSERACT OCR ({src_label}, lang={tess_lang}) on {len(tess_pages)} page(s) "
                    f"({eff_workers} worker{'s' if eff_workers > 1 else ''})...",
                )

                def process_tess_one(p: int) -> None:
                    if cancel_ev.is_set():
                        raise InterruptedError("Cancelled")
                    img_path = _render_temp_page(p)
                    if img_path is None:
                        (pages_dir / f"page_{p:03d}.md").write_text(
                            f"<!-- PDF_PAGE: {p:03d} | BOOK_PAGE: NONE -->\n",
                            encoding="utf-8",
                        )
                        self._record_page(job_id, p, "blank", "NONE", 0, None, False)
                        return
                    try:
                        md, bp = tesseract_page_to_markdown(
                            image_path=img_path,
                            pdf_page=p,
                            language=options.language,
                            strip_page_num=options.strip_headers_footers,
                            temp_dir=self.tmp_dir,
                        )
                    finally:
                        img_path.unlink(missing_ok=True)
                    (pages_dir / f"page_{p:03d}.md").write_text(md, encoding="utf-8")
                    wc = len(re.sub(r"<!--.*?-->", "", md).split())
                    self._record_page(job_id, p, "tesseract", bp, wc, None, False, 0)

                with concurrent.futures.ThreadPoolExecutor(max_workers=eff_workers) as pool:
                    futs = [pool.submit(process_tess_one, p) for p in tess_pages]
                    for fut in concurrent.futures.as_completed(futs):
                        try:
                            fut.result()
                        except InterruptedError:
                            cancel_ev.set()
                        except Exception:
                            cancel_ev.set()
                            raise

            if cancel_ev.is_set():
                raise InterruptedError(
                    quota_pause_msg["msg"]
                    or "Conversion paused by user. Cached pages were preserved — Resume or edit manually anytime."
                )

            # Assemble EPUB 3 package
            self._assemble(job_id, options, selected)

        except InterruptedError as ie:
            now = time.time()
            with self._lock:
                st = self._state_cache.get(job_id)
                if st:
                    st["status"] = "cancelled"
                    st["message"] = str(ie)
                    st["updated_at"] = now
                    st["finished_at"] = now
                    self._write_meta(job_id, st)
            self._append_log(job_id, str(ie), level="warn")
            self._emit(job_id, "done", self.get_job(job_id))
        except Exception as exc:
            now = time.time()
            with self._lock:
                st = self._state_cache.get(job_id)
                if st:
                    st["status"] = "error"
                    st["error"] = str(exc)
                    st["message"] = f"Failed: {exc}"
                    st["updated_at"] = now
                    st["finished_at"] = now
                    self._write_meta(job_id, st)
            self._append_log(job_id, f"Error: {exc}", level="error")
            self._emit(job_id, "done", self.get_job(job_id))
        finally:
            with self._lock:
                self._cancel_events.pop(job_id, None)
                self._threads.pop(job_id, None)

    def _record_page(
        self,
        job_id: str,
        page_num: int,
        method: str,
        book_page: str,
        word_count: int,
        similarity: Optional[float],
        flagged: bool,
        figure_count: int = 0,
    ) -> None:
        now = time.time()
        with self._lock:
            st = self._state_cache.get(job_id)
            if not st:
                return
            st.setdefault("page_info", {})[str(page_num)] = {
                "page": page_num,
                "method": method,
                "book_page": book_page,
                "word_count": word_count,
                "similarity": similarity,
                "flagged": flagged,
                "figure_count": figure_count,
                "edited": False,
            }
            done = sum(1 for p in st["selected_pages"] if str(p) in st["page_info"])
            st["completed_pages"] = done
            st["updated_at"] = now
            total = max(st["total_selected_pages"], 1)
            st["message"] = f"Processed page {page_num} ({method.upper()})"
            if done == total or method in ("gemini", "tesseract") or done % 10 == 0:
                self._write_meta(job_id, st)
            elapsed = max(0.05, now - (st.get("started_at") or now))
            rate = done / elapsed
            eta = round((total - done) / rate, 1) if rate > 0 and done < total else 0.0
            payload = {
                "page": page_num,
                "method": method,
                "book_page": book_page,
                "word_count": word_count,
                "similarity": similarity,
                "flagged": flagged,
                "figure_count": figure_count,
                "completed_pages": done,
                "total_selected_pages": total,
                "elapsed_sec": round(elapsed, 1),
                "eta_sec": eta,
            }
        self._emit(job_id, "progress", payload)

    def _assemble(self, job_id: str, options: ConvertOptions, selected: List[int]) -> Dict:
        jdir = self._job_dir(job_id)
        with self._lock:
            st = self._state_cache[job_id]
            st["status"] = "building"
            st["message"] = "Assembling EPUB 3 package & validating XML..."
            st["updated_at"] = time.time()
            self._write_meta(job_id, st)
        self._emit(job_id, "status", {"status": "building", "message": "Assembling EPUB 3 package..."})

        records: List[Tuple[int, str]] = []
        pages_dir = jdir / "pages"
        for p in selected:
            mp = pages_dir / f"page_{p:03d}.md"
            if mp.is_file():
                records.append((p, mp.read_text(encoding="utf-8")))

        if not records:
            raise ValueError(
                "No readable content found on the selected pages. "
                "Open the Manual Editor to write text or attach page images, then build your EPUB."
            )

        cover_path: Optional[Path] = None
        if options.include_cover:
            try:
                cover_path = self.get_cover_path(job_id, cropped=options.auto_crop_cover, allow_custom=True)
            except FileNotFoundError:
                cover_path = None

        epub_name = safe_epub_filename(options.title)
        out_epub = jdir / "book.epub"
        self.tmp_dir.mkdir(parents=True, exist_ok=True)
        temp_build = self.tmp_dir / f"build_{job_id}_{uuid.uuid4().hex[:6]}"
        try:
            result = build_epub_from_pages(
                page_records=records,
                figures_dir=jdir / "figures",
                cover_path=cover_path,
                build_dir=temp_build,
                output_epub=out_epub,
                options=options,
            )
        finally:
            shutil.rmtree(temp_build, ignore_errors=True)
            # Also prune any legacy v1.0.x unpacked build/ or renders/ directories
            shutil.rmtree(jdir / "build", ignore_errors=True)
            shutil.rmtree(jdir / "renders", ignore_errors=True)

        # Save user-visible copy into custom per-book output_dir or configured default output_dir
        dest_dir = self.output_dir
        if (options.output_dir or "").strip():
            dest_dir = Path(validate_writable_dir(options.output_dir)["path"])
        dest_dir.mkdir(parents=True, exist_ok=True)
        saved_copy = dest_dir / epub_name
        try:
            shutil.copy2(out_epub, saved_copy)
        except Exception:
            saved_copy = out_epub

        source_removed = not (jdir / "source.pdf").is_file()
        if options.auto_cleanup_source and (jdir / "source.pdf").is_file():
            try:
                (jdir / "source.pdf").unlink(missing_ok=True)
                source_removed = True
                self._append_log(job_id, "Removed temporary source PDF copy to save disk space.")
            except Exception:
                pass

        now = time.time()
        with self._lock:
            st = self._state_cache[job_id]
            st["status"] = "completed"
            st["message"] = "EPUB 3 ready."
            st["error"] = None
            st["result"] = result
            st["epub_filename"] = epub_name
            st["output_copy"] = str(saved_copy)
            st["source_removed"] = source_removed
            st["options"] = options.sanitized_dict()
            st["finished_at"] = now
            st["updated_at"] = now
            self._write_meta(job_id, st)

        self._append_log(
            job_id,
            f"Built {epub_name} ({saved_copy}) — {result['chapter_count']} chapter(s), {result['word_count']:,} words, "
            f"{result['footnote_count']} footnote(s), {result['figure_count']} figure(s).",
            level="success",
        )
        final_state = self.get_job(job_id)
        self._emit(job_id, "done", final_state)
        return final_state

    def list_all_pages(self, job_id: str) -> List[Dict]:
        """Return status entries for ALL selected PDF pages (including failed/unextracted pages)
        so users can inspect scans and manually edit/create any page."""
        jdir = self._job_dir(job_id)
        with self._lock:
            st = self._state_cache.get(job_id)
            if not st:
                raise KeyError(f"Job '{job_id}' not found.")
            total_pages = int((st.get("analysis") or {}).get("total_pages", 0))
            selected = list(st.get("selected_pages") or range(1, total_pages + 1))
            pinfo = dict(st.get("page_info") or {})

        pages_dir = jdir / "pages"
        ordered: List[Dict] = []
        for p in selected:
            info = pinfo.get(str(p))
            has_file = (pages_dir / f"page_{p:03d}.md").is_file()
            if info:
                entry = dict(info)
                wc = int(entry.get("word_count", 0) or 0)
                fc = int(entry.get("figure_count", 0) or 0)
                if entry.get("method") == "cover_skip":
                    status = "cover_skip"
                elif entry.get("flagged"):
                    status = "flagged"
                elif entry.get("edited"):
                    status = "edited"
                elif wc == 0 and fc == 0:
                    status = "empty"
                else:
                    status = "ok"
                entry["status"] = status
                entry["exists"] = has_file
                ordered.append(entry)
            else:
                ordered.append({
                    "page": p,
                    "method": "pending",
                    "book_page": "NONE",
                    "word_count": 0,
                    "similarity": None,
                    "flagged": False,
                    "figure_count": 0,
                    "edited": False,
                    "status": "pending",
                    "exists": has_file,
                })
        return ordered

    def get_page_markdown(self, job_id: str, page_num: int) -> Dict:
        jdir = self._job_dir(job_id)
        with self._lock:
            st = self._state_cache.get(job_id)
            if not st:
                raise KeyError(f"Job '{job_id}' not found.")
            total_pages = int((st.get("analysis") or {}).get("total_pages", 0))
            info = dict((st.get("page_info") or {}).get(str(page_num)) or {})
        if page_num < 1 or (total_pages and page_num > total_pages):
            raise ValueError(f"Page {page_num} is out of range (1-{total_pages}).")

        mp = jdir / "pages" / f"page_{page_num:03d}.md"
        has_source = (jdir / "source.pdf").is_file()
        if mp.is_file():
            return {
                "page": page_num,
                "markdown": mp.read_text(encoding="utf-8"),
                "info": info or {"page": page_num, "method": "manual", "word_count": 0, "edited": False},
                "exists": True,
                "has_source": has_source,
            }
        # Allow opening & editing pages that failed OCR or have not been extracted yet
        return {
            "page": page_num,
            "markdown": f"<!-- PDF_PAGE: {page_num:03d} | BOOK_PAGE: NONE -->\n\n",
            "info": info or {"page": page_num, "method": "pending", "word_count": 0, "edited": False},
            "exists": False,
            "has_source": has_source,
        }

    def update_page_markdown(self, job_id: str, page_num: int, markdown: str) -> Dict:
        jdir = self._job_dir(job_id)
        with self._lock:
            st = self._state_cache.get(job_id)
            if not st:
                raise KeyError(f"Job '{job_id}' not found.")
            total_pages = int((st.get("analysis") or {}).get("total_pages", 0))
        if page_num < 1 or (total_pages and page_num > total_pages):
            raise ValueError(f"Page {page_num} is out of range (1-{total_pages}).")

        pages_dir = jdir / "pages"
        pages_dir.mkdir(parents=True, exist_ok=True)
        mp = pages_dir / f"page_{page_num:03d}.md"

        clean_md = unicodedata.normalize("NFC", markdown or "").replace("\r\n", "\n")
        if not re.match(r"^\s*<!--\s*PDF_PAGE:", clean_md):
            clean_md = f"<!-- PDF_PAGE: {page_num:03d} | BOOK_PAGE: NONE -->\n\n{clean_md.lstrip()}"
        if not clean_md.endswith("\n"):
            clean_md += "\n"
        mp.write_text(clean_md, encoding="utf-8")

        body_wo_comments = re.sub(r"<!--.*?-->", "", clean_md)
        wc = len(body_wo_comments.split())
        fig_count = len(re.findall(r"\[\[IMAGE_FILE:", clean_md))
        bm = re.search(r"BOOK_PAGE:\s*([^->]+?)-->", clean_md)
        book_page = bm.group(1).strip() if bm else "NONE"

        with self._lock:
            st = self._state_cache[job_id]
            pinfo = st.setdefault("page_info", {})
            prev = pinfo.get(str(page_num)) or {}
            prev_method = prev.get("method")
            entry = {
                "page": page_num,
                "method": prev_method if prev_method not in (None, "", "pending", "cover_skip") else "manual",
                "book_page": book_page,
                "word_count": wc,
                "similarity": prev.get("similarity"),
                "flagged": False,
                "figure_count": fig_count,
                "edited": True,
            }
            pinfo[str(page_num)] = entry
            if page_num not in st.get("selected_pages", []):
                st.setdefault("selected_pages", []).append(page_num)
                st["selected_pages"].sort()
                st["total_selected_pages"] = len(st["selected_pages"])
            st["completed_pages"] = sum(1 for p in st["selected_pages"] if str(p) in pinfo)
            st["updated_at"] = time.time()
            self._write_meta(job_id, st)
        return entry

    def attach_page_as_image(self, job_id: str, page_num: int, dpi: int = 180) -> Dict:
        """Render a tricky/unreadable PDF page into figures/ and return an [[IMAGE_FILE: ...]] Markdown tag."""
        jdir = self._job_dir(job_id)
        with self._lock:
            st = self._state_cache.get(job_id)
            if not st:
                raise KeyError(f"Job '{job_id}' not found.")
            total_pages = int((st.get("analysis") or {}).get("total_pages", 0))
        if page_num < 1 or (total_pages and page_num > total_pages):
            raise ValueError(f"Page {page_num} is out of range (1-{total_pages}).")
        pdf_path = jdir / "source.pdf"
        if not pdf_path.is_file():
            raise FileNotFoundError("Original PDF copy was removed; cannot capture page image.")

        figs_dir = jdir / "figures"
        figs_dir.mkdir(parents=True, exist_ok=True)
        fname = f"page_p{page_num:03d}.jpg"
        im = render_page_image(pdf_path, page_num, dpi=dpi, max_dim=1700)
        im.save(figs_dir / fname, "JPEG", quality=90, optimize=True, progressive=False)
        return {
            "filename": fname,
            "tag": f"[[IMAGE_FILE: {fname} | পৃষ্ঠা {page_num}]]",
        }

    def rebuild_job(self, job_id: str, new_options: Optional[ConvertOptions] = None) -> Dict:
        with self._lock:
            st = self._state_cache.get(job_id)
            if not st:
                raise KeyError(f"Job '{job_id}' not found.")
            if st.get("status") in ("running", "building"):
                raise RuntimeError("Wait until the active conversion completes before building.")
            opts = new_options if new_options is not None else ConvertOptions(**st["options"])
            selected = list(st.get("selected_pages") or range(1, int(st["analysis"]["total_pages"]) + 1))
        if (opts.output_dir or "").strip():
            validate_writable_dir(opts.output_dir)
        return self._assemble(job_id, opts, selected)

    def get_epub_path(self, job_id: str) -> Tuple[Path, str]:
        jdir = self._job_dir(job_id)
        with self._lock:
            st = self._state_cache.get(job_id)
            if not st:
                raise KeyError(f"Job '{job_id}' not found.")
            fname = st.get("epub_filename", "book.epub")
        p = jdir / "book.epub"
        if not p.is_file():
            raise FileNotFoundError("EPUB has not been built for this job yet.")
        return p, fname

    def get_saved_output_path(self, job_id: str) -> Path:
        with self._lock:
            st = self._state_cache.get(job_id)
            if not st:
                raise KeyError(f"Job '{job_id}' not found.")
            out_copy = st.get("output_copy")
        if out_copy and Path(out_copy).is_file():
            return Path(out_copy)
        p, _ = self.get_epub_path(job_id)
        return p

    def copy_epub_to_path(self, job_id: str, dest_path: Path) -> Path:
        src, default_name = self.get_epub_path(job_id)
        target = Path(dest_path).expanduser()
        if target.is_dir():
            target = target / default_name
        if target.suffix.lower() != ".epub":
            target = target.with_suffix(".epub")
        target.parent.mkdir(parents=True, exist_ok=True)
        resolved = target.resolve()
        if resolved != src.resolve():
            shutil.copy2(src, resolved)
        with self._lock:
            st = self._state_cache.get(job_id)
            if st:
                st["output_copy"] = str(resolved)
                st["updated_at"] = time.time()
                self._write_meta(job_id, st)
        return resolved

    def read_preview_asset(self, job_id: str, rel_path: str) -> Tuple[bytes, str]:
        """Serve preview XHTML/CSS/fonts/images directly from book.epub ZIP (zero unpacked build/ disk bloat)."""
        jdir = self._job_dir(job_id)
        raw_rel = (rel_path or "").replace("\\", "/").lstrip("/")
        parts = [seg for seg in raw_rel.split("/") if seg]
        if not parts or any(seg in (".", "..") or "\x00" in seg for seg in parts):
            raise ValueError("Invalid preview asset path.")
        norm_rel = "/".join(parts)
        zip_member = f"OEBPS/{norm_rel}"

        epub_path = jdir / "book.epub"
        data: Optional[bytes] = None
        if epub_path.is_file():
            try:
                with zipfile.ZipFile(epub_path, "r") as zf:
                    data = zf.read(zip_member)
            except KeyError:
                data = None

        if data is None:
            # Backward-compatible fallback for older v1.0.x jobs that still have build/OEBPS/
            oebps = (jdir / "build" / "OEBPS").resolve()
            target = (oebps / norm_rel).resolve()
            if oebps in target.parents and target.is_file():
                data = target.read_bytes()

        if data is None:
            raise FileNotFoundError("Preview resource not found.")

        suf = Path(norm_rel).suffix.lower()
        if suf == ".xhtml":
            ctype = "text/html; charset=utf-8"
        elif suf == ".ttf":
            ctype = "font/ttf"
        elif suf == ".css":
            ctype = "text/css; charset=utf-8"
        else:
            ctype = mimetypes.guess_type(norm_rel)[0] or "application/octet-stream"
        return data, ctype

    def get_storage_stats(self, is_portable: bool = False) -> Dict:
        renders_bytes = 0
        build_bytes = 0
        source_bytes = 0
        job_epubs_bytes = 0
        other_job_bytes = 0
        completed_source_bytes = 0

        with self._lock:
            states_snap = {k: v.get("status") for k, v in self._state_cache.items()}

        if self.jobs_dir.is_dir():
            for jdir in self.jobs_dir.iterdir():
                if not jdir.is_dir():
                    continue
                renders_bytes += _dir_bytes(jdir / "renders")
                build_bytes += _dir_bytes(jdir / "build")
                sp = jdir / "source.pdf"
                if sp.is_file():
                    sz = sp.stat().st_size
                    source_bytes += sz
                    if states_snap.get(jdir.name) == "completed":
                        completed_source_bytes += sz
                bp = jdir / "book.epub"
                if bp.is_file():
                    job_epubs_bytes += bp.stat().st_size
                for sub in ("pages", "figures"):
                    other_job_bytes += _dir_bytes(jdir / sub)
                for fn in ("cover_raw.jpg", "cover_crop.jpg", "cover_custom.jpg", "meta.json"):
                    fp = jdir / fn
                    if fp.is_file():
                        other_job_bytes += fp.stat().st_size

        tmp_bytes = _dir_bytes(self.tmp_dir)
        out_epubs_bytes = sum(f.stat().st_size for f in self.output_dir.glob("*.epub") if f.is_file()) if self.output_dir.is_dir() else 0
        cache_bytes = renders_bytes + build_bytes + tmp_bytes
        total_used = cache_bytes + source_bytes + job_epubs_bytes + other_job_bytes + out_epubs_bytes

        try:
            du = shutil.disk_usage(str(self.data_dir))
            free_bytes, total_disk_bytes = int(du.free), int(du.total)
        except Exception:
            free_bytes, total_disk_bytes = 0, 0

        drives = list_available_drives()
        on_sys = is_on_system_drive(self.data_dir)
        alt_drive = next((d for d in drives if not d["is_system"] and d["free_bytes"] > 500 * 1024 * 1024), None)

        return {
            "data_dir": str(self.data_dir),
            "output_dir": str(self.output_dir),
            "drive_root": get_drive_root(self.data_dir),
            "is_system_drive": on_sys,
            "is_portable": is_portable,
            "has_active_jobs": self.has_active_jobs(),
            "free_bytes": free_bytes,
            "total_disk_bytes": total_disk_bytes,
            "cache_bytes": cache_bytes,
            "renders_cache_bytes": renders_bytes,
            "build_cache_bytes": build_bytes,
            "tmp_bytes": tmp_bytes,
            "source_pdfs_bytes": source_bytes,
            "completed_source_pdfs_bytes": completed_source_bytes,
            "epubs_bytes": out_epubs_bytes + job_epubs_bytes,
            "total_used_bytes": total_used,
            "drives": drives,
            "suggested_alt_drive": alt_drive,
        }

    def cleanup_storage(self, scope: str = "cache", is_portable: bool = False) -> Dict:
        freed = 0
        if not self.has_active_jobs():
            freed += sweep_temp_dir(self.tmp_dir)

        with self._lock:
            active_ids = {jid for jid, s in self._state_cache.items() if s.get("status") in ("running", "building")}

        if self.jobs_dir.is_dir():
            for jdir in list(self.jobs_dir.iterdir()):
                if not jdir.is_dir() or jdir.name in active_ids:
                    continue
                for sub_name in ("renders", "build"):
                    sub = jdir / sub_name
                    if sub.is_dir():
                        freed += _dir_bytes(sub)
                        shutil.rmtree(sub, ignore_errors=True)
                if scope == "completed_sources":
                    with self._lock:
                        st = self._state_cache.get(jdir.name)
                        is_done = bool(st and st.get("status") == "completed")
                    sp = jdir / "source.pdf"
                    if is_done and sp.is_file():
                        try:
                            sz = sp.stat().st_size
                            sp.unlink(missing_ok=True)
                            freed += sz
                            with self._lock:
                                st = self._state_cache.get(jdir.name)
                                if st:
                                    st["source_removed"] = True
                                    st["updated_at"] = time.time()
                                    self._write_meta(jdir.name, st)
                        except Exception:
                            pass

        return {
            "freed_bytes": freed,
            "stats": self.get_storage_stats(is_portable=is_portable),
        }
