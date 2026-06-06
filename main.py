"""
Video Downloader API
=====================
A FastAPI service that wraps yt-dlp to fetch info and download videos from
YouTube, TikTok, X/Twitter, Instagram, and ~1000 other sites.

Downloads run as background jobs so long videos never hit a request timeout:
    POST /api/download      -> starts a job, returns { job_id }
    GET  /api/jobs/{id}     -> poll status + progress
    GET  /api/jobs/{id}/file-> download the finished file (once ready)

Run locally:
    uvicorn main:app --reload --port 8000

NOTE: the job store is in-process, so run with a single worker (the Dockerfile
does). Concurrency is handled by a thread pool (MAX_CONCURRENT), not workers.
"""

from __future__ import annotations

import os
import re
import shutil
import tempfile
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Optional

from fastapi import Depends, FastAPI, Header, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field
from starlette.background import BackgroundTask

import yt_dlp

# --------------------------------------------------------------------------- #
# Configuration
# --------------------------------------------------------------------------- #

# Comma-separated list of allowed website origins, or "*" for any (dev only).
ALLOWED_ORIGINS = os.environ.get("ALLOWED_ORIGINS", "*").split(",")

# Where finished/in-progress downloads are written before being streamed back.
DOWNLOAD_DIR = Path(os.environ.get("DOWNLOAD_DIR", tempfile.gettempdir())) / "downloader_api"
DOWNLOAD_DIR.mkdir(parents=True, exist_ok=True)

# Optional shared secret. If set, callers must send header `X-API-Key: <value>`.
API_KEY = os.environ.get("API_KEY", "")

# Optional path to a Netscape-format cookies.txt (e.g. exported YouTube cookies).
COOKIES_FILE = os.environ.get("COOKIES_FILE", "")

# How many downloads may run at once, and how long a finished job is kept.
MAX_CONCURRENT = int(os.environ.get("MAX_CONCURRENT", "3"))
JOB_TTL_SECONDS = int(os.environ.get("JOB_TTL_SECONDS", "1800"))  # 30 min

app = FastAPI(title="Video Downloader API", version="2.0.0")

app.add_middleware(
    CORSMiddleware,
    allow_origins=[o.strip() for o in ALLOWED_ORIGINS],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)


def require_api_key(x_api_key: Optional[str] = Header(default=None)):
    """Reject requests without the right X-API-Key, unless API_KEY is unset."""
    if API_KEY and x_api_key != API_KEY:
        raise HTTPException(status_code=401, detail="Invalid or missing API key")


# --------------------------------------------------------------------------- #
# Job store (in-process)
# --------------------------------------------------------------------------- #

EXECUTOR = ThreadPoolExecutor(max_workers=MAX_CONCURRENT)
JOBS: dict[str, dict] = {}
JOBS_LOCK = threading.Lock()


def _set_job(job_id: str, **fields) -> None:
    with JOBS_LOCK:
        if job_id in JOBS:
            JOBS[job_id].update(fields)


def _get_job(job_id: str) -> Optional[dict]:
    with JOBS_LOCK:
        job = JOBS.get(job_id)
        return dict(job) if job else None


def _sweep_jobs() -> None:
    """Drop jobs (and their files) older than JOB_TTL_SECONDS."""
    now = time.time()
    expired: list[tuple[str, Optional[str]]] = []
    with JOBS_LOCK:
        for jid, job in list(JOBS.items()):
            ref = job.get("finished_at") or job.get("created_at") or now
            if now - ref > JOB_TTL_SECONDS:
                expired.append((jid, job.get("workdir")))
                JOBS.pop(jid, None)
    for _, workdir in expired:
        if workdir:
            shutil.rmtree(workdir, ignore_errors=True)


# --------------------------------------------------------------------------- #
# Request / response models
# --------------------------------------------------------------------------- #

class InfoRequest(BaseModel):
    url: str = Field(..., description="The video page URL")


class DownloadRequest(BaseModel):
    url: str = Field(..., description="The video page URL")
    # "best" | "1080" | "720" | "480" | "360" | "audio"
    quality: str = Field("best", description="Target quality or 'audio' for audio-only")
    audio_only: bool = Field(False, description="Extract audio as mp3")
    format_id: Optional[str] = Field(
        None, description="Exact yt-dlp format id (overrides quality if set)"
    )


# --------------------------------------------------------------------------- #
# Helpers
# --------------------------------------------------------------------------- #

def _common_ydl_opts() -> dict:
    """Base yt-dlp options shared by info + download (incl. cookies if set)."""
    opts: dict = {"quiet": True, "no_warnings": True, "noplaylist": True}
    if COOKIES_FILE and Path(COOKIES_FILE).exists():
        opts["cookiefile"] = COOKIES_FILE
    return opts


def _build_format_selector(req: DownloadRequest) -> str:
    """Translate the friendly request into a yt-dlp format string."""
    if req.format_id:
        # User picked an exact format id from /api/info. Still merge audio if
        # it's a video-only stream.
        return f"{req.format_id}+bestaudio/{req.format_id}"

    if req.audio_only or req.quality == "audio":
        return "bestaudio/best"

    if req.quality and req.quality.isdigit():
        h = int(req.quality)
        return f"bv*[height<={h}]+ba/b[height<={h}]/bv*+ba/b"

    # Default: best video + best audio, merged.
    return "bv*+ba/b"


def _safe_filename(name: str) -> str:
    """Strip characters that are illegal in filenames / HTTP headers."""
    name = re.sub(r'[\\/*?:"<>|\r\n]+', "_", name)
    return name.strip() or "download"


def _serialize_formats(info: dict) -> list[dict]:
    """Pick the useful subset of yt-dlp's format list for the frontend."""
    formats = []
    for f in info.get("formats", []):
        if f.get("vcodec") == "none" and f.get("acodec") == "none":
            continue
        formats.append(
            {
                "format_id": f.get("format_id"),
                "ext": f.get("ext"),
                "resolution": f.get("resolution")
                or (f"{f.get('width')}x{f.get('height')}" if f.get("height") else None),
                "height": f.get("height"),
                "fps": f.get("fps"),
                "filesize": f.get("filesize") or f.get("filesize_approx"),
                "vcodec": f.get("vcodec"),
                "acodec": f.get("acodec"),
                "audio_only": f.get("vcodec") == "none",
                "note": f.get("format_note"),
            }
        )
    return formats


def _run_download(job_id: str, req: DownloadRequest) -> None:
    """Worker: download + (merge/convert), updating the job as it goes."""
    job = _get_job(job_id)
    if not job:
        return
    workdir = Path(job["workdir"])
    _set_job(job_id, status="downloading", phase="downloading")

    def hook(d: dict) -> None:
        if d.get("status") == "downloading":
            total = d.get("total_bytes") or d.get("total_bytes_estimate")
            done = d.get("downloaded_bytes") or 0
            pct = round(done / total * 100, 1) if total else None
            _set_job(
                job_id,
                progress=pct,
                speed=d.get("speed"),
                eta=d.get("eta"),
                phase="downloading",
            )
        elif d.get("status") == "finished":
            # A stream finished; merging/converting may still follow.
            _set_job(job_id, phase="processing")

    ydl_opts = {
        **_common_ydl_opts(),
        "format": _build_format_selector(req),
        "outtmpl": str(workdir / "%(title).200B.%(ext)s"),
        "merge_output_format": "mp4",
        "progress_hooks": [hook],
    }
    if req.audio_only or req.quality == "audio":
        ydl_opts["postprocessors"] = [
            {"key": "FFmpegExtractAudio", "preferredcodec": "mp3", "preferredquality": "192"}
        ]
        ydl_opts.pop("merge_output_format", None)

    try:
        with yt_dlp.YoutubeDL(ydl_opts) as ydl:
            info = ydl.extract_info(req.url, download=True)
    except yt_dlp.utils.DownloadError as e:
        _set_job(job_id, status="error", error=f"Download failed: {e}")
        shutil.rmtree(workdir, ignore_errors=True)
        return
    except Exception as e:  # noqa: BLE001
        _set_job(job_id, status="error", error=str(e))
        shutil.rmtree(workdir, ignore_errors=True)
        return

    files = [f for f in workdir.glob("*") if f.is_file()]
    files.sort(key=lambda p: p.stat().st_mtime, reverse=True)
    if not files:
        _set_job(job_id, status="error", error="No output file was produced.")
        shutil.rmtree(workdir, ignore_errors=True)
        return

    output = files[0]
    title = _safe_filename(info.get("title", output.stem))
    _set_job(
        job_id,
        status="finished",
        phase="done",
        progress=100.0,
        title=info.get("title"),
        filepath=str(output),
        filename=f"{title}{output.suffix}",
        filesize=output.stat().st_size,
        finished_at=time.time(),
    )


# --------------------------------------------------------------------------- #
# Routes
# --------------------------------------------------------------------------- #

@app.get("/health")
def health():
    return {"status": "ok", "yt_dlp": yt_dlp.version.__version__}


@app.post("/api/info", dependencies=[Depends(require_api_key)])
def get_info(req: InfoRequest):
    """Return metadata + available formats without downloading anything."""
    ydl_opts = {**_common_ydl_opts(), "skip_download": True}
    try:
        with yt_dlp.YoutubeDL(ydl_opts) as ydl:
            info = ydl.extract_info(req.url, download=False)
    except yt_dlp.utils.DownloadError as e:
        raise HTTPException(status_code=400, detail=f"Could not fetch info: {e}")
    except Exception as e:  # noqa: BLE001
        raise HTTPException(status_code=500, detail=str(e))

    return {
        "id": info.get("id"),
        "title": info.get("title"),
        "uploader": info.get("uploader"),
        "duration": info.get("duration"),
        "thumbnail": info.get("thumbnail"),
        "webpage_url": info.get("webpage_url"),
        "extractor": info.get("extractor_key"),
        "formats": _serialize_formats(info),
    }


@app.post("/api/download", dependencies=[Depends(require_api_key)])
def start_download(req: DownloadRequest):
    """Start a background download job and return its id immediately."""
    _sweep_jobs()
    job_id = uuid.uuid4().hex
    workdir = DOWNLOAD_DIR / job_id
    workdir.mkdir(parents=True, exist_ok=True)
    with JOBS_LOCK:
        JOBS[job_id] = {
            "id": job_id,
            "status": "queued",
            "phase": "queued",
            "progress": None,
            "title": None,
            "error": None,
            "filepath": None,
            "filename": None,
            "filesize": None,
            "workdir": str(workdir),
            "created_at": time.time(),
            "finished_at": None,
        }
    EXECUTOR.submit(_run_download, job_id, req)
    return {"job_id": job_id, "status": "queued"}


@app.get("/api/jobs/{job_id}", dependencies=[Depends(require_api_key)])
def job_status(job_id: str):
    """Poll a job's status and progress."""
    job = _get_job(job_id)
    if not job:
        raise HTTPException(status_code=404, detail="Job not found")
    return {
        "job_id": job["id"],
        "status": job["status"],        # queued | downloading | finished | error
        "phase": job.get("phase"),      # queued | downloading | processing | done
        "progress": job.get("progress"),  # 0-100 or null
        "eta": job.get("eta"),
        "title": job.get("title"),
        "error": job.get("error"),
        "filename": job.get("filename") if job["status"] == "finished" else None,
        "filesize": job.get("filesize") if job["status"] == "finished" else None,
    }


@app.get("/api/jobs/{job_id}/file", dependencies=[Depends(require_api_key)])
def job_file(job_id: str):
    """Stream the finished file, then clean up the job + temp files."""
    job = _get_job(job_id)
    if not job:
        raise HTTPException(status_code=404, detail="Job not found")
    if job["status"] != "finished":
        raise HTTPException(status_code=409, detail=f"Job not ready (status: {job['status']})")

    path = Path(job["filepath"]) if job.get("filepath") else None
    if not path or not path.exists():
        raise HTTPException(status_code=410, detail="File no longer available (expired).")

    def _cleanup():
        shutil.rmtree(job["workdir"], ignore_errors=True)
        with JOBS_LOCK:
            JOBS.pop(job_id, None)

    return FileResponse(
        path=path,
        filename=job["filename"],
        media_type="application/octet-stream",
        background=BackgroundTask(_cleanup),
    )


# Serve the test page at "/" (mounted last so it doesn't shadow /api routes).
static_dir = Path(__file__).parent / "static"
if static_dir.exists():
    app.mount("/", StaticFiles(directory=str(static_dir), html=True), name="static")


@app.exception_handler(404)
def not_found(_request, _exc):
    return JSONResponse(status_code=404, content={"detail": "Not found"})
