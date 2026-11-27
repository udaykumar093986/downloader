"""
File converter: upload an audio/video file and convert it with FFmpeg
(e.g. MP4 -> MP3, MKV -> MP4, WAV -> MP3, video -> GIF).

Flow
----
1. POST /api/convert/upload?filename=...   raw file bytes in the body (streamed to disk)
   -> {upload_id, duration, has_video, has_audio, ...}
2. POST /api/convert {upload_id, target, audio_bitrate, resolution}
   -> {task_id}; progress is streamed by the existing /api/progress/{task_id}/events
3. The result lands in DOWNLOADS_DIR, so /api/files, history and the 30-minute
   auto-cleanup work exactly as they do for downloads.
"""

import os
import re
import json
import time
import uuid
import shutil
import logging
import subprocess
import threading
from pathlib import Path
from typing import Optional
from concurrent.futures import ThreadPoolExecutor

from fastapi import APIRouter, HTTPException, Request
from fastapi.concurrency import run_in_threadpool
from pydantic import BaseModel

from app.models import DownloadProgress
from app.downloader import tasks, DOWNLOADS_DIR, format_bytes, format_duration

logger = logging.getLogger("downloader.converter")
router = APIRouter()

UPLOADS_DIR = DOWNLOADS_DIR.parent / "uploads"
UPLOADS_DIR.mkdir(exist_ok=True)

MAX_UPLOAD_MB = int(os.environ.get("CONVERT_MAX_MB", "300"))
MAX_UPLOAD_BYTES = MAX_UPLOAD_MB * 1024 * 1024
UPLOAD_TTL_SECONDS = 1800          # uploads are kept 30 min so they can be converted to several formats
CONVERT_TIMEOUT_SECONDS = 60 * 60  # hard stop for a single FFmpeg run
GIF_MAX_SECONDS = 60

# Conversions are CPU heavy; run at most two at a time.
convert_executor = ThreadPoolExecutor(max_workers=2)

# upload_id -> metadata
uploads: dict[str, dict] = {}

AUDIO_TARGETS = {
    "mp3":  {"label": "MP3",  "ext": "mp3",  "lossy": True},
    "m4a":  {"label": "M4A (AAC)", "ext": "m4a", "lossy": True},
    "wav":  {"label": "WAV",  "ext": "wav",  "lossy": False},
    "flac": {"label": "FLAC", "ext": "flac", "lossy": False},
    "ogg":  {"label": "OGG (Vorbis)", "ext": "ogg", "lossy": True},
    "opus": {"label": "OPUS", "ext": "opus", "lossy": True},
}
VIDEO_TARGETS = {
    "mp4":  {"label": "MP4 (H.264)", "ext": "mp4"},
    "webm": {"label": "WEBM (VP9)",  "ext": "webm"},
    "mkv":  {"label": "MKV",         "ext": "mkv"},
    "mov":  {"label": "MOV",         "ext": "mov"},
    "avi":  {"label": "AVI",         "ext": "avi"},
    "gif":  {"label": "GIF",         "ext": "gif"},
}
AUDIO_BITRATES = {"320", "256", "192", "160", "128", "96"}
RESOLUTIONS = {"original", "2160", "1440", "1080", "720", "480", "360", "240"}


# ---------------------------------------------------------------------------
# FFmpeg helpers
# ---------------------------------------------------------------------------

def _require_ffmpeg():
    if not shutil.which("ffmpeg") or not shutil.which("ffprobe"):
        raise HTTPException(status_code=500, detail="FFmpeg is not installed on the server.")


def probe_media(path: Path) -> dict:
    """Read duration and stream info with ffprobe."""
    cmd = [
        "ffprobe", "-v", "error", "-print_format", "json",
        "-show_entries", "format=duration,format_name:stream=codec_type,codec_name,width,height",
        str(path),
    ]
    try:
        out = subprocess.run(cmd, capture_output=True, text=True, timeout=60)
        data = json.loads(out.stdout or "{}")
    except Exception as e:
        logger.warning(f"ffprobe failed for {path.name}: {e}")
        data = {}

    streams = data.get("streams") or []
    video = next((s for s in streams if s.get("codec_type") == "video"
                  and s.get("codec_name") not in ("mjpeg", "png", "bmp")), None)
    audio = next((s for s in streams if s.get("codec_type") == "audio"), None)
    try:
        duration = float((data.get("format") or {}).get("duration") or 0)
    except ValueError:
        duration = 0.0
    return {
        "duration": duration,
        "has_video": video is not None,
        "has_audio": audio is not None,
        "video_codec": video.get("codec_name") if video else None,
        "audio_codec": audio.get("codec_name") if audio else None,
        "width": video.get("width") if video else None,
        "height": video.get("height") if video else None,
    }


def _scale_filter(resolution: str) -> Optional[str]:
    if resolution == "original":
        return None
    h = int(resolution)
    # Only ever shrink, and keep both dimensions even (required by H.264/VP9).
    return f"scale=-2:'trunc(min({h},ih)/2)*2'"


def build_ffmpeg_args(src: Path, dst: Path, target: str, info: dict,
                      audio_bitrate: str, resolution: str) -> list[str]:
    args = ["ffmpeg", "-hide_banner", "-nostdin", "-y", "-i", str(src)]
    br = f"{audio_bitrate}k"

    if target in AUDIO_TARGETS:
        args += ["-vn", "-map", "0:a:0"]
        if target == "mp3":
            args += ["-c:a", "libmp3lame", "-b:a", br]
        elif target == "m4a":
            args += ["-c:a", "aac", "-b:a", br]
        elif target == "wav":
            args += ["-c:a", "pcm_s16le"]
        elif target == "flac":
            args += ["-c:a", "flac"]
        elif target == "ogg":
            args += ["-c:a", "libvorbis", "-b:a", br]
        elif target == "opus":
            args += ["-c:a", "libopus", "-b:a", f"{min(int(audio_bitrate), 256)}k"]
        args += ["-map_metadata", "0"]

    elif target == "gif":
        width = {"original": 480}.get(resolution, None)
        if width is None:
            width = min(int(resolution) * 16 // 9, 1280)
        args += [
            "-t", str(GIF_MAX_SECONDS), "-an",
            "-vf", f"fps=12,scale='min({width},iw)':-2:flags=lanczos,split[a][b];[a]palettegen[p];[b][p]paletteuse",
            "-loop", "0",
        ]

    else:
        vcodec, acodec = info.get("video_codec"), info.get("audio_codec")
        scale = _scale_filter(resolution)
        # Fast path: just change the container when the streams are already compatible.
        can_copy = (
            scale is None
            and (
                (target in ("mp4", "mov") and vcodec in ("h264", "hevc") and acodec in (None, "aac", "mp3"))
                or (target == "mkv" and vcodec is not None)
            )
        )
        if can_copy:
            args += ["-map", "0:v:0", "-map", "0:a:0?", "-c", "copy"]
        else:
            args += ["-map", "0:v:0", "-map", "0:a:0?"]
            if scale:
                args += ["-vf", scale]
            if target in ("mp4", "mov", "mkv"):
                args += ["-c:v", "libx264", "-preset", "veryfast", "-crf", "23", "-pix_fmt", "yuv420p",
                         "-c:a", "aac", "-b:a", "160k"]
            elif target == "webm":
                args += ["-c:v", "libvpx-vp9", "-deadline", "realtime", "-cpu-used", "8", "-row-mt", "1",
                         "-b:v", "0", "-crf", "33", "-pix_fmt", "yuv420p", "-c:a", "libopus", "-b:a", "128k"]
            elif target == "avi":
                args += ["-c:v", "mpeg4", "-q:v", "4", "-c:a", "libmp3lame", "-b:a", "192k"]
        if target in ("mp4", "mov"):
            args += ["-movflags", "+faststart"]

    args += ["-progress", "pipe:1", "-nostats", str(dst)]
    return args


def _safe_stem(name: str) -> str:
    stem = Path(name).stem or "converted"
    stem = re.sub(r"[^\w\-. ()\[\]]+", "_", stem, flags=re.UNICODE).strip(" ._")
    return (stem or "converted")[:80]


# ---------------------------------------------------------------------------
# Conversion worker
# ---------------------------------------------------------------------------

def run_conversion(task_id: str, upload: dict, target: str, audio_bitrate: str, resolution: str):
    progress = tasks[task_id]
    info = upload["info"]
    ext = (AUDIO_TARGETS.get(target) or VIDEO_TARGETS[target])["ext"]
    out_name = f"{_safe_stem(upload['original_name'])}-{uuid.uuid4().hex[:6]}.{ext}"
    dst = DOWNLOADS_DIR / out_name
    src = Path(upload["path"])

    duration = info.get("duration") or 0.0
    if target == "gif":
        duration = min(duration, GIF_MAX_SECONDS) if duration else GIF_MAX_SECONDS
    total_str = format_duration(int(duration)) if duration else None

    args = build_ffmpeg_args(src, dst, target, info, audio_bitrate, resolution)
    logger.info("Converting %s -> %s", src.name, out_name)
    progress.status = "converting"
    started = time.time()
    stderr_tail: list[str] = []

    try:
        proc = subprocess.Popen(args, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, bufsize=1)
        # Drain stderr in the background so FFmpeg never blocks on a full pipe.
        def _drain():
            for line in proc.stderr:
                stderr_tail.append(line.rstrip())
                del stderr_tail[:-40]
        threading.Thread(target=_drain, daemon=True).start()

        speed = None
        for line in proc.stdout:
            key, _, value = line.strip().partition("=")
            if key in ("out_time_us", "out_time_ms") and value.isdigit():
                t = int(value) / 1_000_000
                if duration > 0:
                    progress.percent = round(min(99.0, t / duration * 100), 1)
                progress.downloaded_str = format_duration(int(t))
                progress.total_str = total_str
            elif key == "speed" and value.endswith("x"):
                try:
                    speed = float(value[:-1])
                    progress.speed_str = f"{speed:.1f}x"
                except ValueError:
                    pass
            if speed and duration > 0 and progress.percent:
                remaining = duration * (1 - progress.percent / 100) / max(speed, 0.01)
                progress.eta_str = f"{int(remaining)}s"
            if time.time() - started > CONVERT_TIMEOUT_SECONDS:
                proc.kill()
                raise RuntimeError("Conversion took too long and was stopped.")

        code = proc.wait()
        if code != 0 or not dst.exists() or dst.stat().st_size == 0:
            detail = next((l for l in reversed(stderr_tail) if l and not l.startswith("[")), "") or \
                (stderr_tail[-1] if stderr_tail else "")
            raise RuntimeError(f"FFmpeg could not convert this file. {detail}".strip())

        progress.filename = out_name
        progress.download_url = f"/api/files/{out_name}"
        progress.total_str = format_bytes(dst.stat().st_size)
        progress.percent = 100.0
        progress.status = "completed"
    except Exception as e:
        logger.error(f"Conversion failed for {src.name}: {e}")
        dst.unlink(missing_ok=True)
        progress.status = "failed"
        progress.error = str(e)[:400]


# ---------------------------------------------------------------------------
# Routes
# ---------------------------------------------------------------------------

class ConvertRequest(BaseModel):
    upload_id: str
    target: str
    audio_bitrate: str = "192"
    resolution: str = "original"


@router.get("/api/convert/formats")
async def list_formats():
    return {
        "audio": [{"id": k, "label": v["label"], "lossy": v["lossy"]} for k, v in AUDIO_TARGETS.items()],
        "video": [{"id": k, "label": v["label"]} for k, v in VIDEO_TARGETS.items()],
        "max_upload_mb": MAX_UPLOAD_MB,
        "gif_max_seconds": GIF_MAX_SECONDS,
    }


@router.post("/api/convert/upload")
async def upload_file(request: Request, filename: str = "upload"):
    """Receive the raw file body (no multipart) and stream it to disk."""
    _require_ffmpeg()
    declared = int(request.headers.get("content-length") or 0)
    if declared > MAX_UPLOAD_BYTES:
        raise HTTPException(status_code=413, detail=f"File is too large. The limit is {MAX_UPLOAD_MB} MB.")

    cleanup_uploads()
    upload_id = uuid.uuid4().hex
    suffix = re.sub(r"[^A-Za-z0-9.]", "", Path(filename).suffix)[:10]
    path = UPLOADS_DIR / f"{upload_id}{suffix}"
    size = 0
    try:
        with open(path, "wb") as f:
            async for chunk in request.stream():
                size += len(chunk)
                if size > MAX_UPLOAD_BYTES:
                    raise HTTPException(status_code=413, detail=f"File is too large. The limit is {MAX_UPLOAD_MB} MB.")
                f.write(chunk)
    except BaseException:
        path.unlink(missing_ok=True)
        raise

    if size == 0:
        path.unlink(missing_ok=True)
        raise HTTPException(status_code=400, detail="The uploaded file is empty.")

    info = await run_in_threadpool(probe_media, path)
    if not info["has_audio"] and not info["has_video"]:
        path.unlink(missing_ok=True)
        raise HTTPException(status_code=400, detail="This doesn't look like an audio or video file FFmpeg can read.")

    uploads[upload_id] = {
        "path": str(path),
        "original_name": Path(filename).name or "upload",
        "size": size,
        "info": info,
        "created": time.time(),
    }
    return {
        "upload_id": upload_id,
        "filename": Path(filename).name,
        "size_str": format_bytes(size),
        "duration": info["duration"],
        "duration_str": format_duration(int(info["duration"])) if info["duration"] else None,
        "has_video": info["has_video"],
        "has_audio": info["has_audio"],
        "video_codec": info["video_codec"],
        "audio_codec": info["audio_codec"],
        "width": info["width"],
        "height": info["height"],
    }


@router.post("/api/convert")
async def start_conversion(req: ConvertRequest):
    _require_ffmpeg()
    upload = uploads.get(req.upload_id)
    if not upload or not Path(upload["path"]).exists():
        raise HTTPException(status_code=404, detail="Uploaded file expired. Please choose the file again.")
    if req.target not in AUDIO_TARGETS and req.target not in VIDEO_TARGETS:
        raise HTTPException(status_code=400, detail="Unsupported output format.")
    if req.audio_bitrate not in AUDIO_BITRATES or req.resolution not in RESOLUTIONS:
        raise HTTPException(status_code=400, detail="Invalid quality option.")

    info = upload["info"]
    if req.target in AUDIO_TARGETS and not info["has_audio"]:
        raise HTTPException(status_code=400, detail="This file has no audio track to convert.")
    if req.target in VIDEO_TARGETS and not info["has_video"]:
        raise HTTPException(status_code=400, detail="This is an audio-only file, so it can't be converted to a video format.")

    upload["created"] = time.time()   # keep it alive while it's being used
    task_id = str(uuid.uuid4())
    tasks[task_id] = DownloadProgress(
        task_id=task_id,
        status="queued",
        percent=0.0,
        title=upload["original_name"],
    )
    convert_executor.submit(run_conversion, task_id, upload, req.target, req.audio_bitrate, req.resolution)
    return {"task_id": task_id, "status": "queued"}


def cleanup_uploads(max_age_seconds: int = UPLOAD_TTL_SECONDS) -> int:
    """Delete uploaded source files older than the TTL (also catches orphaned files)."""
    now = time.time()
    removed = 0
    for upload_id, meta in list(uploads.items()):
        if now - meta["created"] > max_age_seconds:
            Path(meta["path"]).unlink(missing_ok=True)
            uploads.pop(upload_id, None)
            removed += 1
    known = {Path(m["path"]).name for m in uploads.values()}
    for item in UPLOADS_DIR.iterdir():
        try:
            if item.is_file() and item.name not in known and now - item.stat().st_mtime > max_age_seconds:
                item.unlink(missing_ok=True)
                removed += 1
        except OSError:
            pass
    return removed
