"""FastAPI backend exposing PuthiPress Studio UI and conversion REST + SSE endpoints."""

from __future__ import annotations

import asyncio
import json
import queue
import shutil
import tempfile
import threading
import urllib.parse
from pathlib import Path
from typing import Callable, Optional

from fastapi import FastAPI, File, HTTPException, Query, UploadFile
from fastapi.responses import FileResponse, HTMLResponse, Response, StreamingResponse
from fastapi.staticfiles import StaticFiles

from . import __version__
from .epub_builder import FONTS_DIR, FONT_FILES
from .job_manager import JobManager
from .models import (
    BrowseRequest,
    ConvertOptions,
    DEFAULT_GEMINI_MODELS,
    GeminiModelsRequest,
    PageUpdateRequest,
    RebuildRequest,
    SaveAsRequest,
    StorageCleanupRequest,
    StorageLocationRequest,
)
from .ocr_gemini import list_gemini_models
from .ocr_tesseract import get_tesseract_status
from .storage_config import (
    configure_process_temp,
    migrate_storage_dirs,
    open_folder_native,
    pick_folder_native,
    pick_save_file_native,
    save_storage_config,
    validate_writable_dir,
)

PACKAGE_DIR = Path(__file__).resolve().parent
STATIC_DIR = PACKAGE_DIR / "static"
MAX_UPLOAD_BYTES = 300 * 1024 * 1024  # 300 MB
MAX_COVER_BYTES = 20 * 1024 * 1024    # 20 MB


def create_app(
    data_dir: Optional[Path] = None,
    output_dir: Optional[Path] = None,
    is_portable: bool = False,
    persist_config: bool = True,
    gemini_transport: Optional[Callable[..., str]] = None,
    gemini_batch_transport: Optional[Callable[..., str]] = None,
) -> FastAPI:
    root_data = Path(data_dir) if data_dir else (PACKAGE_DIR.parent / "data")
    manager = JobManager(
        root_data,
        output_dir=output_dir,
        gemini_transport=gemini_transport,
        gemini_batch_transport=gemini_batch_transport,
    )

    app = FastAPI(title="PuthiPress — PDF to EPUB 3 Studio", version=__version__)
    app.state.manager = manager
    app.state.is_portable = is_portable
    app.state.persist_config = persist_config
    app.state.gemini_transport = gemini_transport
    app.state.gemini_batch_transport = gemini_batch_transport
    app.state.storage_lock = threading.Lock()

    def get_mgr() -> JobManager:
        return app.state.manager

    app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")
    if FONTS_DIR.is_dir():
        app.mount("/fonts", StaticFiles(directory=str(FONTS_DIR)), name="fonts")

    @app.get("/", response_class=HTMLResponse)
    def index() -> HTMLResponse:
        return HTMLResponse((STATIC_DIR / "index.html").read_text(encoding="utf-8"))

    @app.get("/api/health")
    def health() -> dict:
        m = get_mgr()
        tess = get_tesseract_status()
        bundled = [f for f, _, _, _ in FONT_FILES if (FONTS_DIR / f).is_file()]
        st = m.get_storage_stats(is_portable=app.state.is_portable)
        return {
            "status": "ok",
            "version": __version__,
            "tesseract": tess,
            "epubcheck_available": bool(shutil.which("epubcheck")),
            "bundled_fonts": len(bundled),
            "gemini_models": DEFAULT_GEMINI_MODELS,
            "data_dir": str(m.data_dir),
            "output_dir": str(m.output_dir),
            "storage": {
                "data_dir": st["data_dir"],
                "output_dir": st["output_dir"],
                "drive_root": st["drive_root"],
                "is_system_drive": st["is_system_drive"],
                "is_portable": st["is_portable"],
                "free_bytes": st["free_bytes"],
                "total_used_bytes": st["total_used_bytes"],
                "cache_bytes": st["cache_bytes"],
                "suggested_alt_drive": st["suggested_alt_drive"],
            },
        }

    @app.get("/api/storage")
    def get_storage() -> dict:
        return get_mgr().get_storage_stats(is_portable=app.state.is_portable)

    @app.post("/api/storage/browse")
    def browse_folder(req: Optional[BrowseRequest] = None) -> dict:
        init_dir = req.initial_dir if (req and req.initial_dir) else str(get_mgr().data_dir)
        title = req.title if (req and req.title) else "Select Folder"
        return pick_folder_native(initial_dir=init_dir, title=title)

    @app.put("/api/storage/location")
    def update_storage_location(req: StorageLocationRequest) -> dict:
        with app.state.storage_lock:
            cur = get_mgr()
            if cur.has_active_jobs():
                raise HTTPException(
                    status_code=409,
                    detail="Wait until the active conversion finishes or pauses before switching storage folders.",
                )

            old_data = cur.data_dir
            old_out = cur.output_dir
            new_data = old_data
            new_out = old_out
            data_changed = False
            out_changed = False

            try:
                if req.data_dir is not None and req.data_dir.strip():
                    new_data = Path(validate_writable_dir(req.data_dir)["path"])
                    data_changed = new_data.resolve() != old_data.resolve()

                if req.output_dir is not None:
                    if req.output_dir.strip():
                        new_out = Path(validate_writable_dir(req.output_dir)["path"])
                    else:
                        new_out = new_data / "output"
                    out_changed = new_out.resolve() != old_out.resolve()
                elif data_changed and old_out.resolve() == (old_data / "output").resolve():
                    # Keep default output/ following data_dir unless user explicitly customized output_dir
                    new_out = new_data / "output"
                    out_changed = new_out.resolve() != old_out.resolve()
            except ValueError as e:
                raise HTTPException(status_code=400, detail=str(e))

            migrated = {"moved_jobs": 0, "moved_epubs": 0}
            if req.migrate_existing and (data_changed or out_changed):
                try:
                    migrated = migrate_storage_dirs(old_data, new_data, old_out, new_out)
                except Exception as e:
                    raise HTTPException(status_code=400, detail=f"Could not move existing files: {e}")

            configure_process_temp(new_data)
            if app.state.persist_config:
                cfg_out = "" if new_out.resolve() == (new_data / "output").resolve() else str(new_out)
                save_storage_config(data_dir=str(new_data), output_dir=cfg_out)

            app.state.is_portable = False
            app.state.manager = JobManager(
                new_data,
                output_dir=new_out,
                gemini_transport=app.state.gemini_transport,
                gemini_batch_transport=app.state.gemini_batch_transport,
            )
            stats = app.state.manager.get_storage_stats(is_portable=False)
            return {"migrated": migrated, "stats": stats}

    @app.post("/api/storage/cleanup")
    def cleanup_storage(req: Optional[StorageCleanupRequest] = None) -> dict:
        scope = req.scope if req else "cache"
        return get_mgr().cleanup_storage(scope=scope, is_portable=app.state.is_portable)

    @app.post("/api/gemini/models")
    def fetch_gemini_models(req: GeminiModelsRequest) -> dict:
        try:
            models = list_gemini_models(req.api_key)
            return {"models": models}
        except (ValueError, RuntimeError) as e:
            raise HTTPException(status_code=400, detail=str(e))

    @app.get("/api/jobs")
    def list_jobs() -> dict:
        return {"jobs": get_mgr().list_jobs()}

    @app.post("/api/upload")
    async def upload_pdf(file: UploadFile = File(...)) -> dict:
        m = get_mgr()
        fname = file.filename or "document.pdf"
        if not fname.lower().endswith(".pdf"):
            raise HTTPException(status_code=400, detail="Only PDF files (.pdf) are supported.")

        m.tmp_dir.mkdir(parents=True, exist_ok=True)
        tmp = tempfile.NamedTemporaryFile(delete=False, suffix=".pdf", dir=str(m.tmp_dir))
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
            return m.create_job_from_pdf(tmp_path, original_filename=fname)
        except HTTPException:
            tmp_path.unlink(missing_ok=True)
            raise
        except Exception as e:
            tmp_path.unlink(missing_ok=True)
            raise HTTPException(status_code=400, detail=f"Could not read PDF: {e}")

    @app.get("/api/jobs/{job_id}")
    def get_job(job_id: str) -> dict:
        try:
            return get_mgr().get_job(job_id)
        except (KeyError, ValueError) as e:
            raise HTTPException(status_code=404, detail=str(e))

    @app.delete("/api/jobs/{job_id}")
    def delete_job(job_id: str) -> dict:
        try:
            get_mgr().delete_job(job_id)
            return {"deleted": True}
        except ValueError as e:
            raise HTTPException(status_code=400, detail=str(e))

    @app.get("/api/jobs/{job_id}/cover")
    def get_cover(job_id: str, crop: bool = Query(True), custom: bool = Query(True)) -> FileResponse:
        try:
            p = get_mgr().get_cover_path(job_id, cropped=crop, allow_custom=custom)
            return FileResponse(p, media_type="image/jpeg", headers={"Cache-Control": "no-store"})
        except (FileNotFoundError, ValueError, KeyError) as e:
            raise HTTPException(status_code=404, detail=str(e))

    @app.post("/api/jobs/{job_id}/cover")
    async def upload_cover(job_id: str, file: UploadFile = File(...)) -> dict:
        raw = await file.read(MAX_COVER_BYTES + 1)
        if len(raw) > MAX_COVER_BYTES:
            raise HTTPException(status_code=413, detail="Cover image exceeds 20 MB limit.")
        try:
            return get_mgr().set_custom_cover(job_id, raw)
        except (KeyError, ValueError) as e:
            raise HTTPException(status_code=404, detail=str(e))
        except Exception as e:
            raise HTTPException(status_code=400, detail=f"Invalid image file: {e}")

    @app.post("/api/jobs/{job_id}/start")
    def start_job(job_id: str, options: ConvertOptions, force: bool = Query(False)) -> dict:
        try:
            return get_mgr().start_job(job_id, options, force_reextract=force)
        except KeyError as e:
            raise HTTPException(status_code=404, detail=str(e))
        except (ValueError, RuntimeError) as e:
            raise HTTPException(status_code=400, detail=str(e))

    @app.post("/api/jobs/{job_id}/cancel")
    def cancel_job(job_id: str) -> dict:
        try:
            return get_mgr().cancel_job(job_id)
        except (KeyError, ValueError) as e:
            raise HTTPException(status_code=404, detail=str(e))

    @app.get("/api/jobs/{job_id}/events")
    async def stream_events(job_id: str) -> StreamingResponse:
        m = get_mgr()
        try:
            initial = m.get_job(job_id)
        except (KeyError, ValueError) as e:
            raise HTTPException(status_code=404, detail=str(e))

        q = m.subscribe(job_id)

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
                        cur = m.get_job(job_id)
                        if cur.get("status") in ("completed", "error", "cancelled"):
                            yield f"event: done\ndata: {json.dumps(cur, ensure_ascii=False)}\n\n"
                            break
            finally:
                m.unsubscribe(job_id, q)

        return StreamingResponse(
            gen(),
            media_type="text/event-stream",
            headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
        )

    @app.get("/api/jobs/{job_id}/pages")
    def list_pages(job_id: str) -> dict:
        try:
            return {"pages": get_mgr().list_all_pages(job_id)}
        except (KeyError, ValueError) as e:
            raise HTTPException(status_code=404, detail=str(e))

    @app.get("/api/jobs/{job_id}/pages/{page_num}")
    def get_page(job_id: str, page_num: int) -> dict:
        try:
            return get_mgr().get_page_markdown(job_id, page_num)
        except (FileNotFoundError, ValueError, KeyError) as e:
            raise HTTPException(status_code=404, detail=str(e))

    @app.put("/api/jobs/{job_id}/pages/{page_num}")
    def update_page(job_id: str, page_num: int, req: PageUpdateRequest) -> dict:
        try:
            return get_mgr().update_page_markdown(job_id, page_num, req.markdown)
        except (FileNotFoundError, ValueError, KeyError) as e:
            raise HTTPException(status_code=404, detail=str(e))

    @app.get("/api/jobs/{job_id}/pages/{page_num}/image")
    def get_page_image(job_id: str, page_num: int) -> Response:
        try:
            img_bytes = get_mgr().render_page_image_bytes(job_id, page_num)
            return Response(img_bytes, media_type="image/jpeg", headers={"Cache-Control": "private, max-age=3600"})
        except (FileNotFoundError, ValueError, KeyError, IndexError) as e:
            raise HTTPException(status_code=404, detail=str(e))

    @app.post("/api/jobs/{job_id}/pages/{page_num}/attach-image")
    def attach_page_image(job_id: str, page_num: int) -> dict:
        try:
            return get_mgr().attach_page_as_image(job_id, page_num)
        except (FileNotFoundError, KeyError, ValueError) as e:
            raise HTTPException(status_code=400, detail=str(e))

    @app.post("/api/jobs/{job_id}/rebuild")
    def rebuild(job_id: str, req: Optional[RebuildRequest] = None) -> dict:
        try:
            opts = req.options if req else None
            return get_mgr().rebuild_job(job_id, new_options=opts)
        except KeyError as e:
            raise HTTPException(status_code=404, detail=str(e))
        except (ValueError, RuntimeError) as e:
            raise HTTPException(status_code=400, detail=str(e))

    @app.get("/api/jobs/{job_id}/preview/{rel_path:path}")
    def preview_asset(job_id: str, rel_path: str) -> Response:
        try:
            data, ctype = get_mgr().read_preview_asset(job_id, rel_path)
        except (FileNotFoundError, ValueError, KeyError) as e:
            raise HTTPException(status_code=404, detail=str(e))
        cache_hdr = "private, max-age=3600" if ctype == "font/ttf" else "no-store"
        return Response(data, media_type=ctype, headers={"Cache-Control": cache_hdr})

    @app.post("/api/jobs/{job_id}/save-as")
    def save_epub_as(job_id: str, req: Optional[SaveAsRequest] = None) -> dict:
        m = get_mgr()
        try:
            _, fname = m.get_epub_path(job_id)
        except (FileNotFoundError, KeyError, ValueError) as e:
            raise HTTPException(status_code=404, detail=str(e))

        target_str = req.target_path.strip() if (req and req.target_path) else ""
        if not target_str:
            cur_saved = m.get_saved_output_path(job_id)
            dlg = pick_save_file_native(default_name=fname, initial_dir=str(cur_saved.parent))
            if not dlg.get("supported"):
                return {"supported": False, "cancelled": False, "saved_path": None}
            if dlg.get("cancelled") or not dlg.get("path"):
                return {"supported": True, "cancelled": True, "saved_path": None}
            target_str = dlg["path"]

        try:
            saved = m.copy_epub_to_path(job_id, Path(target_str))
            return {"supported": True, "cancelled": False, "saved_path": str(saved)}
        except Exception as e:
            raise HTTPException(status_code=400, detail=f"Could not save EPUB to '{target_str}': {e}")

    @app.post("/api/jobs/{job_id}/open-output-folder")
    def open_output_folder(job_id: str) -> dict:
        try:
            target = get_mgr().get_saved_output_path(job_id)
        except (FileNotFoundError, KeyError, ValueError) as e:
            raise HTTPException(status_code=404, detail=str(e))
        opened = open_folder_native(target)
        return {"opened": opened, "path": str(target)}

    @app.get("/api/jobs/{job_id}/download")
    def download_epub(job_id: str) -> Response:
        try:
            epub_path, fname = get_mgr().get_epub_path(job_id)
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
