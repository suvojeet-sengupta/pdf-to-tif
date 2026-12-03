"""FastAPI application: sign in, convert a PDF, watch it live, download the ZIP."""
from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import os
import shutil
from pathlib import Path

from fastapi import Depends, FastAPI, Form, HTTPException, Request, Response, UploadFile
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, JSONResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from starlette.background import BackgroundTask
from pydantic import BaseModel, Field
from starlette.requests import ClientDisconnect

from . import auth, config, uploads
from .drive import DriveError, safe_folder, uploader
from .converter import normalise_options
from .jobs import manager

logging.basicConfig(
    level=logging.INFO, format="%(asctime)s  %(levelname)-7s %(name)s: %(message)s"
)
log = logging.getLogger("pdf2tif")

STATIC_DIR = Path(__file__).parent / "static"
CHUNK = 1024 * 1024

SSE_HEADERS = {
    "Cache-Control": "no-cache, no-transform",
    "Connection": "keep-alive",
    # Stops nginx / Cloudflare style proxies from buffering the event stream.
    "X-Accel-Buffering": "no",
}

Guarded = Depends(auth.require_session)


@contextlib.asynccontextmanager
async def lifespan(_: FastAPI):
    if not config.AUTH_ENABLED and not config.ALLOW_NO_PASSWORD:
        raise RuntimeError(
            "APP_PASSWORD is not set. Set it in your environment (see .env.example), "
            "or set ALLOW_NO_PASSWORD=true if the app is already protected by "
            "Cloudflare Access or a VPN."
        )
    if not config.AUTH_ENABLED:
        log.warning("running without a password - ALLOW_NO_PASSWORD is enabled")

    manager.start()
    manager.pinned = uploader.pinned_jobs
    restored = manager.restore()
    if restored:
        log.info("restored %d job(s) from disk", restored)
    uploader.restore()
    resumed = uploads.store.restore()
    if resumed:
        log.info("restored %d unfinished upload(s)", resumed)

    cleaner = asyncio.create_task(_cleanup_loop())
    try:
        yield
    finally:
        cleaner.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await cleaner
        manager.shutdown()
        uploader.shutdown()


async def _cleanup_loop() -> None:
    while True:
        try:
            removed = await asyncio.to_thread(manager.cleanup)
            if removed:
                log.info("cleaned up %d expired job(s)", removed)
            dropped = await asyncio.to_thread(uploads.store.cleanup)
            if dropped:
                log.info("discarded %d abandoned upload(s)", dropped)
        except Exception:  # noqa: BLE001
            log.exception("cleanup failed")
        await asyncio.sleep(config.CLEANUP_INTERVAL_SECONDS)


app = FastAPI(title=config.APP_NAME, docs_url=None, redoc_url=None, lifespan=lifespan)


# ---------------------------------------------------------------------------
# session
# ---------------------------------------------------------------------------
@app.get("/api/config")
async def api_config(request: Request) -> dict:
    """Public: the login screen needs this before a session exists."""
    return {
        "app_name": config.APP_NAME,
        "auth_enabled": config.AUTH_ENABLED,
        "authenticated": auth.is_authenticated(request),
        "max_upload_mb": config.MAX_UPLOAD_MB,
        "max_pages": config.MAX_PAGES,
        "default_dpi": config.DEFAULT_DPI,
        "min_dpi": config.MIN_DPI,
        "max_dpi": config.MAX_DPI,
        "render_workers": config.RENDER_WORKERS,
        "job_ttl_minutes": config.JOB_TTL_MINUTES,
        "chunk_size": config.UPLOAD_CHUNK_BYTES,
        "max_batch_files": config.MAX_BATCH_FILES,
        "max_folder_files": config.MAX_FOLDER_FILES,
    }


@app.post("/api/login")
async def login(response: Response, request: Request, password: str = Form("")) -> dict:
    if not config.AUTH_ENABLED:
        return {"authenticated": True}

    client = auth.client_key(request)
    locked = auth.limiter.locked_for(client)
    if locked:
        raise HTTPException(
            status_code=429,
            detail=f"Too many attempts. Try again in {locked // 60 + 1} minute(s).",
        )

    if not auth.password_matches(password):
        auth.limiter.record_failure(client)
        log.warning("failed login from %s", client)
        raise HTTPException(status_code=401, detail="Wrong password.")

    auth.limiter.clear(client)
    response.set_cookie(value=auth.issue_token(), **auth.cookie_kwargs())
    log.info("login from %s", client)
    return {"authenticated": True}


@app.post("/api/logout")
async def logout(response: Response) -> dict:
    response.delete_cookie(config.SESSION_COOKIE, path="/")
    return {"authenticated": False}


# ---------------------------------------------------------------------------
# jobs
# ---------------------------------------------------------------------------
@app.post("/api/upload", dependencies=[Guarded])
async def upload(
    file: UploadFile,
    dpi: int = Form(config.DEFAULT_DPI),
    color_mode: str = Form("color"),
    compression: str = Form("lzw"),
    zip_compress: str = Form("false"),
    auto_delete: str = Form("false"),
) -> JSONResponse:
    filename = (file.filename or "document.pdf").strip()
    if not filename.lower().endswith(".pdf"):
        raise HTTPException(status_code=400, detail="Please upload a .pdf file.")

    dpi, color_mode, compression = normalise_options(
        dpi, color_mode, compression, config.MIN_DPI, config.MAX_DPI, config.DEFAULT_DPI
    )

    job = manager.create(
        original_name=filename,
        dpi=dpi,
        color_mode=color_mode,
        compression=compression,
        zip_compress=_truthy(zip_compress),
        auto_delete=_truthy(auto_delete),
    )

    written = 0
    try:
        with open(job.pdf_path, "wb") as handle:
            while chunk := await file.read(CHUNK):
                written += len(chunk)
                if written > config.MAX_UPLOAD_BYTES:
                    raise HTTPException(
                        status_code=413,
                        detail=f"File is larger than the {config.MAX_UPLOAD_MB} MB limit.",
                    )
                handle.write(chunk)
    except HTTPException:
        shutil.rmtree(job.dir, ignore_errors=True)
        raise
    except ClientDisconnect:
        # Browser closed, tunnel dropped, user hit cancel - nothing to report
        # back to, just make sure the half-written upload is not left behind.
        shutil.rmtree(job.dir, ignore_errors=True)
        log.info("upload aborted by client after %.1f MB (%s)", written / 1024 / 1024, filename)
        raise HTTPException(status_code=499, detail="Upload aborted.") from None
    except Exception as exc:  # noqa: BLE001
        shutil.rmtree(job.dir, ignore_errors=True)
        log.exception("upload of %s failed", filename)
        raise HTTPException(status_code=500, detail=f"Upload failed: {exc}") from exc
    finally:
        with contextlib.suppress(Exception):
            await file.close()

    if written == 0:
        shutil.rmtree(job.dir, ignore_errors=True)
        raise HTTPException(status_code=400, detail="The uploaded file is empty.")

    manager.submit(job)
    log.info("job %s accepted (%s, %.1f MB)", job.id, filename, written / 1024 / 1024)
    return JSONResponse({"job_id": job.id, "status_url": f"/api/events/{job.id}"})


class UploadInit(BaseModel):
    filename: str
    size: int = Field(gt=0)
    dpi: int = config.DEFAULT_DPI
    color_mode: str = "color"
    compression: str = "lzw"
    zip_compress: bool = False
    auto_delete: bool = False
    by_page: bool = False


@app.post("/api/uploads", dependencies=[Guarded])
async def upload_begin(body: UploadInit) -> dict:
    """Open a resumable upload and hand back the chunk size to send."""
    if not body.filename.lower().endswith(".pdf"):
        raise HTTPException(status_code=400, detail="Please upload a .pdf file.")

    dpi, color_mode, compression = normalise_options(
        body.dpi, body.color_mode, body.compression,
        config.MIN_DPI, config.MAX_DPI, config.DEFAULT_DPI,
    )
    options = {
        "dpi": dpi,
        "color_mode": color_mode,
        "compression": compression,
        "zip_compress": body.zip_compress,
        "auto_delete": body.auto_delete,
        "by_page": body.by_page,
    }
    try:
        upload = uploads.store.begin(body.filename.strip(), body.size, options)
    except uploads.UploadError as exc:
        raise HTTPException(status_code=413, detail=str(exc)) from exc
    return upload.state()


@app.get("/api/uploads/{upload_id}", dependencies=[Guarded])
async def upload_state(upload_id: str) -> dict:
    """How many bytes the server holds - the client resumes from here."""
    try:
        return uploads.store.get(upload_id).state()
    except uploads.UploadError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc


@app.patch("/api/uploads/{upload_id}", dependencies=[Guarded])
async def upload_chunk(upload_id: str, request: Request) -> dict:
    """Append one chunk at the offset named by the X-Offset header."""
    try:
        offset = int(request.headers.get("x-offset", "-1"))
    except ValueError:
        offset = -1
    if offset < 0:
        raise HTTPException(status_code=400, detail="Missing or invalid X-Offset header.")

    try:
        chunk = await request.body()
    except ClientDisconnect:
        raise HTTPException(status_code=499, detail="Chunk aborted.") from None
    if not chunk:
        raise HTTPException(status_code=400, detail="Empty chunk.")
    if len(chunk) > config.UPLOAD_CHUNK_BYTES * 2:
        raise HTTPException(status_code=413, detail="Chunk is too large.")

    try:
        upload = await asyncio.to_thread(uploads.store.append, upload_id, offset, chunk)
    except uploads.UploadError as exc:
        # 409 carries the server's real offset so the client can resync.
        status = 404 if "expired" in str(exc) else 409
        detail = str(exc)
        if status == 409:
            try:
                detail = {"message": detail, "received": uploads.store.get(upload_id).received}
            except uploads.UploadError:
                pass
        raise HTTPException(status_code=status, detail=detail) from exc
    return upload.state()


@app.post("/api/uploads/{upload_id}/finish", dependencies=[Guarded])
async def upload_finish(upload_id: str) -> JSONResponse:
    """Turn a completed upload into a conversion job. Safe to call twice: a
    retry after a dropped response gets the job the first call created."""
    existing = manager.find_by_token(upload_id)
    if existing is not None:
        return JSONResponse({"job_id": existing.id, "status_url": f"/api/events/{existing.id}"})
    try:
        upload = uploads.store.finish(upload_id)
    except uploads.UploadError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc

    job = manager.create(
        original_name=upload.filename,
        dpi=upload.options["dpi"],
        color_mode=upload.options["color_mode"],
        compression=upload.options["compression"],
        zip_compress=upload.options["zip_compress"],
        auto_delete=upload.options["auto_delete"],
        token=upload_id,
        by_page=upload.options.get("by_page", False),
    )
    try:
        # Same filesystem, so this is a rename rather than a second copy.
        os.replace(upload.path, job.pdf_path)
    except OSError as exc:
        manager.delete(job.id)
        raise HTTPException(status_code=500, detail=f"Could not store the upload: {exc}") from exc
    finally:
        uploads.store.discard(upload_id)

    manager.submit(job)
    log.info("job %s accepted from upload %s (%s)", job.id, upload_id, upload.filename)
    return JSONResponse({"job_id": job.id, "status_url": f"/api/events/{job.id}"})


class FolderFinish(BaseModel):
    name: str = Field(min_length=1, max_length=200)
    upload_ids: list[str] = Field(min_length=1)


@app.post("/api/folder-jobs", dependencies=[Guarded])
async def folder_finish(body: FolderFinish) -> JSONResponse:
    """Turn a set of completed uploads into one job: every page of every PDF
    becomes its own TIFF, all packed into a single ZIP."""
    if len(body.upload_ids) > config.MAX_FOLDER_FILES:
        raise HTTPException(
            status_code=400,
            detail=f"A folder can hold at most {config.MAX_FOLDER_FILES} PDFs.",
        )
    token = f"folder:{body.upload_ids[0]}"
    existing = manager.find_by_token(token)
    if existing is not None:
        return JSONResponse({"job_id": existing.id, "status_url": f"/api/events/{existing.id}"})
    try:
        parts = [uploads.store.finish(upload_id) for upload_id in body.upload_ids]
    except uploads.UploadError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc

    options = parts[0].options
    job = manager.create(
        original_name=body.name.strip(),
        dpi=options["dpi"],
        color_mode=options["color_mode"],
        compression=options["compression"],
        zip_compress=options["zip_compress"],
        auto_delete=options["auto_delete"],
        token=token,
    )
    source_dir = job.dir / "sources"
    source_dir.mkdir(parents=True, exist_ok=True)
    sources = []
    try:
        for index, part in enumerate(parts):
            target = source_dir / f"{index:05d}.pdf"
            os.replace(part.path, target)
            sources.append((part.filename, target))
    except OSError as exc:
        manager.delete(job.id)
        raise HTTPException(status_code=500, detail=f"Could not store the upload: {exc}") from exc
    finally:
        for upload_id in body.upload_ids:
            uploads.store.discard(upload_id)

    job.sources = sources
    manager.submit(job)
    log.info("folder job %s accepted (%s, %d PDFs)", job.id, job.original_name, len(sources))
    return JSONResponse({"job_id": job.id, "status_url": f"/api/events/{job.id}"})


@app.delete("/api/uploads/{upload_id}", dependencies=[Guarded])
async def upload_abort(upload_id: str) -> dict:
    uploads.store.discard(upload_id)
    return {"discarded": True}


@app.get("/api/jobs", dependencies=[Guarded])
async def list_jobs() -> dict:
    """Everything this server still knows about - lets any browser pick up
    a conversion that is already running, or re-download a finished one."""
    return {"jobs": manager.list_jobs()}


@app.get("/api/status/{job_id}", dependencies=[Guarded])
async def status(job_id: str) -> dict:
    job = manager.get(job_id)
    if job is None:
        raise HTTPException(status_code=404, detail="Unknown or expired job.")
    return job.snapshot()


@app.post("/api/cancel/{job_id}", dependencies=[Guarded])
async def cancel(job_id: str) -> dict:
    if not manager.cancel(job_id):
        raise HTTPException(status_code=404, detail="Job is not running.")
    return {"cancelled": True}


@app.delete("/api/jobs/{job_id}", dependencies=[Guarded])
async def delete_job(job_id: str) -> dict:
    if job_id in uploader.pinned_jobs():
        raise HTTPException(status_code=409, detail="This archive is being uploaded to Google Drive.")
    if not manager.delete(job_id):
        raise HTTPException(status_code=404, detail="Unknown or expired job.")
    return {"deleted": True}


@app.get("/api/events/{job_id}", dependencies=[Guarded])
async def events(job_id: str, request: Request) -> StreamingResponse:
    job = manager.get(job_id)
    if job is None:
        raise HTTPException(status_code=404, detail="Unknown or expired job.")

    async def stream():
        last_version = -1
        idle_ticks = 0
        while True:
            if await request.is_disconnected():
                return
            version = job.version
            if version != last_version:
                last_version = version
                idle_ticks = 0
                yield f"data: {json.dumps(job.snapshot())}\n\n"
                if job.terminal:
                    return
            else:
                idle_ticks += 1
                if idle_ticks >= 60:  # ~15s keepalive through the tunnel
                    idle_ticks = 0
                    yield ": keepalive\n\n"
            await asyncio.sleep(0.25)

    return StreamingResponse(stream(), media_type="text/event-stream", headers=SSE_HEADERS)


@app.get("/api/download/{job_id}", dependencies=[Guarded])
async def download(job_id: str) -> FileResponse:
    job = manager.get(job_id)
    if job is None:
        raise HTTPException(status_code=404, detail="Unknown or expired job.")
    if job.stage != "done":
        raise HTTPException(status_code=409, detail="This job is not finished yet.")

    zip_path = job.dir / job.zip_name
    if not zip_path.is_file():
        raise HTTPException(status_code=410, detail="The archive has already expired.")

    manager.touch_download(job)
    # "Delete after download" runs once the response has been fully sent.
    cleanup = BackgroundTask(manager.delete, job.id) if job.auto_delete else None

    return FileResponse(
        zip_path,
        media_type="image/tiff" if zip_path.suffix == ".tif" else "application/zip",
        filename=job.zip_name,
        headers={"Cache-Control": "no-store"},
        background=cleanup,
    )


@app.get("/api/jobs/{job_id}/pages", dependencies=[Guarded])
async def ready_pages(job_id: str) -> dict:
    """The TIFFs of a by-page job that can be fetched so far."""
    job = manager.get(job_id)
    if job is None:
        raise HTTPException(status_code=404, detail="Unknown or expired job.")
    return {"pages": job.ready_pages()}


@app.get("/api/jobs/{job_id}/pages/{name}", dependencies=[Guarded])
async def page_file(job_id: str, name: str) -> FileResponse:
    job = manager.get(job_id)
    # Only names the renderer registered, so the path cannot leave the job.
    if job is None or name not in job.ready:
        raise HTTPException(status_code=404, detail="Unknown or expired page.")
    path = job.dir / "tif" / name
    if not path.is_file():
        raise HTTPException(status_code=410, detail="The page has already expired.")
    return FileResponse(
        path,
        media_type="image/tiff" if path.suffix == ".tif" else "text/plain",
        filename=name,
        headers={"Cache-Control": "no-store"},
    )


class DriveStart(BaseModel):
    job_ids: list[str] = Field(min_length=1, max_length=200)
    folder: str = Field(default="", max_length=200)


@app.get("/api/drive", dependencies=[Guarded])
async def drive_list() -> dict:
    return {"uploads": uploader.list()}


@app.post("/api/drive", dependencies=[Guarded])
async def drive_start(body: DriveStart) -> dict:
    """One archive goes into a folder of its own name; several go into one
    folder, each in a subfolder."""
    jobs = []
    for job_id in dict.fromkeys(body.job_ids):
        job = manager.get(job_id)
        if job is None:
            raise HTTPException(status_code=404, detail="One of the selected archives has expired.")
        if job.stage != "done" or not (job.dir / job.zip_name).is_file():
            raise HTTPException(status_code=409, detail=f"{job.original_name} is not ready to upload.")
        jobs.append(job)

    if len(jobs) == 1:
        folder = safe_folder(body.folder) or safe_folder(Path(jobs[0].zip_name).stem) or "archive"
    else:
        folder = safe_folder(body.folder)
        if not folder:
            raise HTTPException(status_code=400, detail="Give the Drive folder a name.")

    try:
        await asyncio.to_thread(uploader.check_setup)
    except DriveError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc

    upload = uploader.start(folder, jobs)
    log.info("drive upload %s started (%s, %d archive(s))", upload.id, folder, len(jobs))
    return upload.snapshot()


@app.post("/api/drive/{upload_id}/cancel", dependencies=[Guarded])
async def drive_cancel(upload_id: str) -> dict:
    if not uploader.cancel(upload_id):
        raise HTTPException(status_code=404, detail="This upload is not running.")
    return {"cancelled": True}


@app.delete("/api/drive/{upload_id}", dependencies=[Guarded])
async def drive_remove(upload_id: str) -> dict:
    if not uploader.remove(upload_id):
        raise HTTPException(status_code=409, detail="Only a finished upload can be removed.")
    return {"removed": True}


@app.get("/healthz")
async def healthz() -> dict:
    return {"status": "ok"}


@app.middleware("http")
async def reject_oversized_uploads(request: Request, call_next):
    """Turn away a too-large body before it is buffered to disk.

    Without this the whole file is spooled first and only then measured, so a
    2 GB mistake costs 2 GB of writes before the 413 comes back.
    """
    if request.method == "POST" and request.url.path == "/api/upload":
        declared = request.headers.get("content-length")
        # A little slack for the multipart envelope around the file itself.
        if declared and declared.isdigit() and int(declared) > config.MAX_UPLOAD_BYTES + (1 << 20):
            return JSONResponse(
                {"detail": f"File is larger than the {config.MAX_UPLOAD_MB} MB limit."},
                status_code=413,
            )
    return await call_next(request)


@app.middleware("http")
async def no_store_app_shell(request: Request, call_next):
    """Keep index.html / app.js / style.css out of every cache.

    Cloudflare caches .js and .css by file extension but leaves the HTML
    alone, so after a redeploy a browser could pair new markup with a stale
    script - which renders a blank page. The app is tiny and private, so
    revalidating on every load costs nothing and removes the whole class of
    problem. API responses set their own headers.
    """
    response = await call_next(request)
    if not request.url.path.startswith("/api/"):
        response.headers["Cache-Control"] = "no-store, must-revalidate"
        response.headers["Pragma"] = "no-cache"
    return response


def _truthy(value: str) -> bool:
    return str(value).strip().lower() in ("1", "true", "yes", "on")


# Added last, so it wraps every response, errors included. No credentials: other
# origins use the API key, never a visitor's session cookie.
app.add_middleware(
    CORSMiddleware,
    allow_origins=config.CORS_ORIGINS,
    allow_methods=["GET", "POST", "PATCH", "DELETE"],
    allow_headers=["Authorization", "Content-Type", "X-Offset"],
    expose_headers=["Content-Disposition"],
)

app.mount("/", StaticFiles(directory=STATIC_DIR, html=True), name="static")
