"""FastAPI backend exposing PuthiPress Studio UI and conversion REST + SSE endpoints."""

from __future__ import annotations

import asyncio
import json
import mimetypes
import queue
import shutil
import tempfile
import urllib.parse
from pathlib import Path
from typing import Callable, Optional

from fastapi import FastAPI, File, HTTPException, Query, UploadFile
from fastapi.responses import FileResponse, HTMLResponse, Response, StreamingResponse
from fastapi.staticfiles import StaticFiles

from . import __version__
from .epub_builder import FONTS_DIR, FONT_FILES
from .job_manager import JobManager
from .models import ConvertOptions, DEFAULT_GEMINI_MODELS, GeminiModelsRequest, PageUpdateRequest, RebuildRequest
from .ocr_gemini import list_gemini_models
from .ocr_tesseract import get_tesseract_status

PACKAGE_DIR = Path(__file__).resolve().parent
STATIC_DIR = PACKAGE_DIR / "static"
MAX_UPLOAD_BYTES = 300 * 1024 * 1024  # 300 MB
MAX_COVER_BYTES = 20 * 1024 * 1024    # 20 MB


def create_app(
    data_dir: Optional[Path] = None,
    gemini_transport: Optional[Callable[..., str]] = None,
    gemini_batch_transport: Optional[Callable[..., str]] = None,
) -> FastAPI:
    root_data = Path(data_dir) if data_dir else (PACKAGE_DIR.parent / "data")
    manager = JobManager(
        root_data,
        gemini_transport=gemini_transport,
        gemini_batch_transport=gemini_batch_transport,
    )

    app = FastAPI(title="PuthiPress — PDF to EPUB 3 Studio", version=__version__)
    app.state.manager = manager

    app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")
    if FONTS_DIR.is_dir():
        app.mount("/fonts", StaticFiles(directory=str(FONTS_DIR)), name="fonts")

    @app.get("/", response_class=HTMLResponse)
    def index() -> HTMLResponse:
        return HTMLResponse((STATIC_DIR / "index.html").read_text(encoding="utf-8"))

    @app.get("/api/health")
    def health() -> dict:
        tess = get_tesseract_status()
        bundled = [f for f, _, _, _ in FONT_FILES if (FONTS_DIR / f).is_file()]
        return {
            "status": "ok",
            "version": __version__,
            "tesseract": tess,
            "epubcheck_available": bool(shutil.which("epubcheck")),
            "bundled_fonts": len(bundled),
            "gemini_models": DEFAULT_GEMINI_MODELS,
            "output_dir": str(manager.output_dir),
        }

    @app.post("/api/gemini/models")
    def fetch_gemini_models(req: GeminiModelsRequest) -> dict:
        try:
            models = list_gemini_models(req.api_key)
            return {"models": models}
        except (ValueError, RuntimeError) as e:
            raise HTTPException(status_code=400, detail=str(e))

    @app.get("/api/jobs")
    def list_jobs() -> dict:
        return {"jobs": manager.list_jobs()}

    @app.post("/api/upload")
    async def upload_pdf(file: UploadFile = File(...)) -> dict:
        fname = file.filename or "document.pdf"
        if not fname.lower().endswith(".pdf"):
            raise HTTPException(status_code=400, detail="Only PDF files (.pdf) are supported.")

        tmp = tempfile.NamedTemporaryFile(delete=False, suffix=".pdf", dir=str(manager.data_dir))
        tmp_path = Path(tmp.name)
        total = 0
        try:
            with tmp:
                first_chunk = await file.read(1024 * 1024)
                if not first_chunk or b"%PDF" not in first_chunk[:1024]:
                    raise HTTPException(status_code=400, detail="File does not appear to be a valid PDF.")
                total += len(first_chunk)
                tmp.write(first_chunk)
                while True:
                    chunk = await file.read(1024 * 1024)
                    if not chunk:
                        break
                    total += len(chunk)
                    if total > MAX_UPLOAD_BYTES:
                        raise HTTPException(status_code=413, detail="PDF exceeds the 300 MB upload limit.")
                    tmp.write(chunk)
            return manager.create_job_from_pdf(tmp_path, original_filename=fname)
        except HTTPException:
            tmp_path.unlink(missing_ok=True)
            raise
        except Exception as e:
            tmp_path.unlink(missing_ok=True)
            raise HTTPException(status_code=400, detail=f"Could not read PDF: {e}")

    @app.get("/api/jobs/{job_id}")
    def get_job(job_id: str) -> dict:
        try:
            return manager.get_job(job_id)
        except (KeyError, ValueError) as e:
            raise HTTPException(status_code=404, detail=str(e))

    @app.delete("/api/jobs/{job_id}")
    def delete_job(job_id: str) -> dict:
        try:
            manager.delete_job(job_id)
            return {"deleted": True}
        except ValueError as e:
            raise HTTPException(status_code=400, detail=str(e))

    @app.get("/api/jobs/{job_id}/cover")
    def get_cover(job_id: str, crop: bool = Query(True), custom: bool = Query(True)) -> FileResponse:
        try:
            p = manager.get_cover_path(job_id, cropped=crop, allow_custom=custom)
            return FileResponse(p, media_type="image/jpeg", headers={"Cache-Control": "no-store"})
        except (FileNotFoundError, ValueError, KeyError) as e:
            raise HTTPException(status_code=404, detail=str(e))

    @app.post("/api/jobs/{job_id}/cover")
    async def upload_cover(job_id: str, file: UploadFile = File(...)) -> dict:
        raw = await file.read(MAX_COVER_BYTES + 1)
        if len(raw) > MAX_COVER_BYTES:
            raise HTTPException(status_code=413, detail="Cover image exceeds 20 MB limit.")
        try:
            return manager.set_custom_cover(job_id, raw)
        except (KeyError, ValueError) as e:
            raise HTTPException(status_code=404, detail=str(e))
        except Exception as e:
            raise HTTPException(status_code=400, detail=f"Invalid image file: {e}")

    @app.post("/api/jobs/{job_id}/start")
    def start_job(job_id: str, options: ConvertOptions, force: bool = Query(False)) -> dict:
        try:
            return manager.start_job(job_id, options, force_reextract=force)
        except KeyError as e:
            raise HTTPException(status_code=404, detail=str(e))
        except (ValueError, RuntimeError) as e:
            raise HTTPException(status_code=400, detail=str(e))

    @app.post("/api/jobs/{job_id}/cancel")
    def cancel_job(job_id: str) -> dict:
        try:
            return manager.cancel_job(job_id)
        except (KeyError, ValueError) as e:
            raise HTTPException(status_code=404, detail=str(e))

    @app.get("/api/jobs/{job_id}/events")
    async def stream_events(job_id: str) -> StreamingResponse:
        try:
            initial = manager.get_job(job_id)
        except (KeyError, ValueError) as e:
            raise HTTPException(status_code=404, detail=str(e))

        q = manager.subscribe(job_id)

        async def gen():
            try:
                yield f"event: snapshot\ndata: {json.dumps(initial, ensure_ascii=False)}\n\n"
                if initial.get("status") in ("completed", "error", "cancelled"):
                    yield f"event: done\ndata: {json.dumps(initial, ensure_ascii=False)}\n\n"
                    return
                loop = asyncio.get_running_loop()
                while True:
                    try:
                        msg = await loop.run_in_executor(None, q.get, True, 12.0)
                        ev = msg["event"]
                        data = json.dumps(msg["data"], ensure_ascii=False)
                        yield f"event: {ev}\ndata: {data}\n\n"
                        if ev == "done":
                            break
                    except queue.Empty:
                        yield ": keepalive\n\n"
                        cur = manager.get_job(job_id)
                        if cur.get("status") in ("completed", "error", "cancelled"):
                            yield f"event: done\ndata: {json.dumps(cur, ensure_ascii=False)}\n\n"
                            break
            finally:
                manager.unsubscribe(job_id, q)

        return StreamingResponse(
            gen(),
            media_type="text/event-stream",
            headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
        )

    @app.get("/api/jobs/{job_id}/pages")
    def list_pages(job_id: str) -> dict:
        try:
            st = manager.get_job(job_id)
        except (KeyError, ValueError) as e:
            raise HTTPException(status_code=404, detail=str(e))
        pinfo = st.get("page_info") or {}
        ordered = [pinfo[str(p)] for p in st.get("selected_pages", []) if str(p) in pinfo]
        return {"pages": ordered}

    @app.get("/api/jobs/{job_id}/pages/{page_num}")
    def get_page(job_id: str, page_num: int) -> dict:
        try:
            return manager.get_page_markdown(job_id, page_num)
        except (FileNotFoundError, ValueError, KeyError) as e:
            raise HTTPException(status_code=404, detail=str(e))

    @app.put("/api/jobs/{job_id}/pages/{page_num}")
    def update_page(job_id: str, page_num: int, req: PageUpdateRequest) -> dict:
        try:
            return manager.update_page_markdown(job_id, page_num, req.markdown)
        except (FileNotFoundError, ValueError, KeyError) as e:
            raise HTTPException(status_code=404, detail=str(e))

    @app.get("/api/jobs/{job_id}/pages/{page_num}/image")
    def get_page_image(job_id: str, page_num: int) -> FileResponse:
        try:
            p = manager.get_page_image_path(job_id, page_num)
            return FileResponse(p, media_type="image/jpeg", headers={"Cache-Control": "private, max-age=3600"})
        except (FileNotFoundError, ValueError, IndexError) as e:
            raise HTTPException(status_code=404, detail=str(e))

    @app.post("/api/jobs/{job_id}/rebuild")
    def rebuild(job_id: str, req: Optional[RebuildRequest] = None) -> dict:
        try:
            opts = req.options if req else None
            return manager.rebuild_job(job_id, new_options=opts)
        except KeyError as e:
            raise HTTPException(status_code=404, detail=str(e))
        except (ValueError, RuntimeError) as e:
            raise HTTPException(status_code=400, detail=str(e))

    @app.get("/api/jobs/{job_id}/preview/{rel_path:path}")
    def preview_asset(job_id: str, rel_path: str) -> Response:
        try:
            target = manager.resolve_preview_file(job_id, rel_path)
        except (FileNotFoundError, ValueError) as e:
            raise HTTPException(status_code=404, detail=str(e))
        suf = target.suffix.lower()
        if suf == ".xhtml":
            # Serve preview XHTML as HTML5 UTF-8 so iframes apply reader theming effortlessly across browsers
            return Response(target.read_bytes(), media_type="text/html; charset=utf-8", headers={"Cache-Control": "no-store"})
        if suf == ".ttf":
            return FileResponse(target, media_type="font/ttf")
        ctype = mimetypes.guess_type(target.name)[0] or "application/octet-stream"
        return FileResponse(target, media_type=ctype, headers={"Cache-Control": "no-store"})

    @app.get("/api/jobs/{job_id}/download")
    def download_epub(job_id: str) -> Response:
        try:
            epub_path, fname = manager.get_epub_path(job_id)
        except (FileNotFoundError, KeyError, ValueError) as e:
            raise HTTPException(status_code=404, detail=str(e))
        ascii_fallback = "".join(c if (32 <= ord(c) < 127 and c not in '"\\;') else "_" for c in fname).strip("_") or "book.epub"
        if not ascii_fallback.endswith(".epub"):
            ascii_fallback += ".epub"
        encoded = urllib.parse.quote(fname, safe="")
        headers = {
            "Content-Disposition": f"attachment; filename=\"{ascii_fallback}\"; filename*=UTF-8''{encoded}",
            "Cache-Control": "no-store",
        }
        return FileResponse(epub_path, media_type="application/epub+zip", headers=headers)

    return app


app = create_app()
