import os
import re
import math
import time
import uuid
import logging
import threading
from typing import Dict, Any, Optional, List
from pathlib import Path
import yt_dlp

try:
    from yt_dlp.networking.impersonate import ImpersonateTarget
    CHROME_TARGET = ImpersonateTarget.from_str("chrome")
except Exception:
    CHROME_TARGET = None

from app.models import (
    VideoInfoResponse,
    FormatOption,
    DownloadRequest,
    DownloadProgress,
)

logger = logging.getLogger("downloader")
BASE_DIR = Path(__file__).resolve().parent.parent
DOWNLOADS_DIR = BASE_DIR / "downloads"
DOWNLOADS_DIR.mkdir(exist_ok=True)

# In-memory store for task progress
tasks: Dict[str, DownloadProgress] = {}


def format_bytes(b: Optional[float]) -> Optional[str]:
    if b is None or math.isnan(b) or b < 0:
        return None
    if b < 1024:
        return f"{int(b)} B"
    elif b < 1024 * 1024:
        return f"{b / 1024:.1f} KB"
    elif b < 1024 * 1024 * 1024:
        return f"{b / (1024 * 1024):.1f} MB"
    else:
        return f"{b / (1024 * 1024 * 1024):.2f} GB"


def format_duration(seconds: Optional[int]) -> Optional[str]:
    if seconds is None or seconds < 0:
        return None
    m, s = divmod(int(seconds), 60)
    h, m = divmod(m, 60)
    if h > 0:
        return f"{h:02d}:{m:02d}:{s:02d}"
    return f"{m:02d}:{s:02d}"


def normalize_url(url: str) -> str:
    if not url:
        return ""
    u = url.strip()
    if not u.startswith(("http://", "https://")):
        u = "https://" + u
    return u


def clean_error_message(err: Any) -> str:
    raw = str(err)
    # Strip ANSI escape sequences and control characters
    text = re.sub(r"\x1b\[[0-9;]*[a-zA-Z]", "", raw)
    text = re.sub(r"[\x00-\x1f\x7f-\x9f]", " ", text)
    text = re.sub(r"^(?:ERROR:\s*)+", "", text.strip())

    # Detect network / ISP RST blocks (WinError 10054 / curl error 35)
    if (
        "10054" in text
        or "forcibly closed" in text
        or "ConnectionResetError" in text
        or "Connection reset" in text
        or "Connection was reset" in text
        or "curl: (35)" in text
        or "Recv failure" in text
        or "SSL/TLS connection failed" in text
    ):
        return (
            "Connection was reset by your local ISP / network firewall (curl error 35: Connection was reset). "
            "This domain is filtered or blocked by your internet provider. "
            "Solution: 1) Open your live Cloud link (https://omnidownloader-x2mk.onrender.com) which has zero ISP blocks, "
            "or 2) Turn on a VPN (e.g. Cloudflare 1.1.1.1 WARP, ProtonVPN) or configure a proxy in Proxy Settings."
        )
    if "confirm you" in text and "not a bot" in text:
        if get_cookie_file():
            return (
                "YouTube is asking this server to prove it isn't a bot, even with the saved YouTube cookies. "
                "The cookies have probably expired: export fresh youtube_cookies.txt and update it on the server. "
                "Trying again in a minute sometimes works too."
            )
        return (
            "YouTube is temporarily blocking this server (\"Sign in to confirm you're not a bot\"). "
            "This happens to downloaders hosted on cloud servers. Try again in a minute, run the app on your own PC, "
            "or add YouTube cookies on the server (see README)."
        )
    if "10060" in text or "timed out" in text.lower():
        return (
            "Connection timed out. The remote server or ISP did not respond in time. "
            "Please check your internet connection, retry, or use a VPN/Proxy."
        )
    if "10061" in text or "actively refused" in text.lower():
        return "Connection was actively refused by the server (WinError 10061). Please check the URL or proxy."
    if "HTTP Error 403" in text or "Forbidden" in text:
        return (
            "Access Forbidden (HTTP 403). The website may require login/cookies, bot verification, "
            "or is blocking requests from this IP region."
        )
    if "is not a valid URL" in text or "Unsupported URL" in text:
        return (
            "Please paste the direct link to a specific video page (e.g. containing /view_video.php?viewkey=... or /watch?v=...), "
            "rather than a general homepage or category page."
        )
    if "HTTP Error 404" in text:
        return "Video not found (HTTP 404). Please verify that the link is correct and active."

    return text.strip()


# ---------------------------------------------------------------------------
# YouTube cookies
# ---------------------------------------------------------------------------
# YouTube shows "Sign in to confirm you're not a bot" to cloud/data-center IPs.
# Passing cookies from a signed-in (spare) account avoids most of these checks.
# Cookies are read from the first source that exists:
#   1. YTDLP_COOKIES_FILE env var (path to a Netscape cookies.txt)
#   2. /etc/secrets/youtube_cookies.txt   (Render "Secret File" named youtube_cookies.txt)
#   3. youtube_cookies.txt in the project folder (for running locally)
#   4. YTDLP_COOKIES env var containing the cookies.txt text itself
# The source is copied to a private writable file because yt-dlp rewrites the
# cookie file as YouTube rotates cookies (Render's /etc/secrets is read-only).
COOKIE_SOURCES = [
    os.environ.get("YTDLP_COOKIES_FILE", ""),
    "/etc/secrets/youtube_cookies.txt",
    str(BASE_DIR / "youtube_cookies.txt"),
]
COOKIE_WORK_FILE = BASE_DIR / ".cookies" / "youtube_cookies.txt"
_cookie_lock = threading.Lock()
_cookie_state: Dict[str, Any] = {"ready": False, "path": None, "source": None}


def _load_cookie_text() -> tuple[Optional[str], Optional[str]]:
    for src in COOKIE_SOURCES:
        if src and Path(src).is_file():
            try:
                return Path(src).read_text(encoding="utf-8", errors="replace"), src
            except OSError as e:
                logger.warning(f"Could not read cookie file {src}: {e}")
    env_text = os.environ.get("YTDLP_COOKIES", "").strip()
    if env_text:
        return env_text.replace("\\n", "\n") + "\n", "YTDLP_COOKIES env var"
    return None, None


def get_cookie_file() -> Optional[str]:
    """Path of the writable cookies.txt to hand to yt-dlp, or None if no cookies are configured."""
    with _cookie_lock:
        if _cookie_state["ready"]:
            return _cookie_state["path"]
        _cookie_state["ready"] = True
        text, source = _load_cookie_text()
        if not text:
            logger.info("No YouTube cookies configured.")
            return None
        if "youtube.com" not in text:
            logger.warning(f"Cookie file from {source} has no youtube.com cookies; ignoring it.")
            return None
        if not text.lstrip().startswith(("# Netscape HTTP Cookie File", "# HTTP Cookie File")):
            # yt-dlp requires the Netscape header line
            text = "# Netscape HTTP Cookie File\n" + text
        try:
            COOKIE_WORK_FILE.parent.mkdir(exist_ok=True)
            COOKIE_WORK_FILE.write_text(text, encoding="utf-8")
            try:
                os.chmod(COOKIE_WORK_FILE, 0o600)
            except OSError:
                pass
        except OSError as e:
            logger.error(f"Could not prepare cookie file: {e}")
            return None
        _cookie_state["path"] = str(COOKIE_WORK_FILE)
        _cookie_state["source"] = source
        logger.info(f"Using YouTube cookies from {source}.")
        return _cookie_state["path"]


def cookies_status() -> dict:
    return {"youtube_cookies": bool(get_cookie_file())}


class _YdlLogger:
    """Send yt-dlp warnings/errors to the server log (visible in Render's Logs tab)."""

    def debug(self, msg):
        pass

    def info(self, msg):
        pass

    def warning(self, msg):
        if 'Overwriting params from "color"' in msg:   # harmless, caused by no_color
            return
        logger.warning(f"yt-dlp: {msg}")

    def error(self, msg):
        logger.error(f"yt-dlp: {msg}")


DEFAULT_YT_CLIENTS = ["android", "ios", "web_creator", "mweb"]


def get_ydl_base_opts(proxy: Optional[str] = None, use_cookies: bool = True) -> dict:
    opts = {
        "quiet": True,
        "no_warnings": False,
        "logger": _YdlLogger(),
        # YouTube's web/TV players need a JavaScript runtime to solve their challenges
        # (Deno is installed in the Docker image; Node is used if present locally).
        "js_runtimes": {"deno": {}, "node": {}},
        "nocheckcertificate": True,
        "ignoreerrors": False,
        "logtostderr": False,
        "no_color": True,
        "socket_timeout": 30,
        "user_agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/130.0.0.0 Safari/537.36",
        "extractor_args": {
            "youtube": {
                "player_client": list(DEFAULT_YT_CLIENTS)
            }
        },
    }
    if CHROME_TARGET:
        opts["impersonate"] = CHROME_TARGET
    cookie_file = get_cookie_file() if use_cookies else None
    if cookie_file:
        opts["cookiefile"] = cookie_file
        # The android/ios clients can't use cookies (yt-dlp skips them), so let
        # yt-dlp choose its default clients for signed-in sessions instead.
        opts.pop("extractor_args", None)
    if proxy and proxy.strip():
        opts["proxy"] = proxy.strip()
    return opts


_COOKIE_RETRY_ERRORS = (
    "No video formats found",
    "Requested format is not available",
    "page needs to be reloaded",
    "confirm you",
    "PO Token",
)


def _extract_with_fallback(url: str, opts: dict, download: bool):
    """
    Run yt-dlp with cookies; if YouTube still refuses (no formats, bot check...), retry
    once without cookies using the original mobile clients. Returns (ydl, info).
    """
    try:
        with yt_dlp.YoutubeDL(opts) as ydl:
            return ydl, ydl.extract_info(url, download=download)
    except Exception as e:
        if "cookiefile" not in opts or not any(k in str(e) for k in _COOKIE_RETRY_ERRORS):
            raise
        logger.warning(f"YouTube failed with cookies ({str(e)[:160]}); retrying without cookies.")
        fallback = dict(opts)
        fallback.pop("cookiefile", None)
        fallback["extractor_args"] = {"youtube": {"player_client": list(DEFAULT_YT_CLIENTS)}}
        with yt_dlp.YoutubeDL(fallback) as ydl:
            return ydl, ydl.extract_info(url, download=download)


def get_video_info(url: str, proxy: Optional[str] = None) -> VideoInfoResponse:
    url = normalize_url(url)
    ydl_opts = get_ydl_base_opts(proxy)
    ydl_opts.update({
        "extract_flat": "in_playlist",
        "skip_download": True,
    })

    try:
        _, info = _extract_with_fallback(url, ydl_opts, download=False)
    except Exception as e:
        cleaned = clean_error_message(e)
        logger.error(f"Error extracting info for {url}: {cleaned}")
        raise ValueError(cleaned)

    if not info:
        raise ValueError("No video information could be found.")

    # If it's a playlist or multiple entries, take the first entry
    if "entries" in info and info["entries"]:
        info = info["entries"][0]

    title = info.get("title") or "Unknown Title"
    uploader = info.get("uploader") or info.get("creator") or info.get("channel") or "Unknown Creator"
    uploader_url = info.get("uploader_url") or info.get("channel_url")
    duration = info.get("duration")
    duration_str = format_duration(duration)
    thumbnail = info.get("thumbnail")
    webpage_url = info.get("webpage_url") or url
    extractor = info.get("extractor") or "Generic"
    extractor_key = info.get("extractor_key") or "generic"

    raw_formats = info.get("formats", [])

    # Process and build clean quality options
    video_formats: List[FormatOption] = []
    audio_formats: List[FormatOption] = []

    # Standard preset resolutions to offer
    standard_resolutions = [
        ("4K (2160p)", "2160"),
        ("2K (1440p)", "1440"),
        ("Full HD (1080p)", "1080"),
        ("HD (720p)", "720"),
        ("SD (480p)", "480"),
        ("360p", "360"),
    ]

    # Find highest available height in raw formats
    max_height = 0
    for f in raw_formats:
        h = f.get("height")
        if h and isinstance(h, (int, float)) and h > max_height:
            max_height = int(h)

    # Always provide "Best Available"
    video_formats.append(
        FormatOption(
            format_id="best",
            label="Best Available Quality (Automatic)",
            ext="mp4",
            resolution="Auto / Best",
            filesize=None,
            filesize_str="Varies",
            note="Highest video + highest audio combined",
            format_type="video",
        )
    )

    # Add resolutions up to max_height (or all standards if max_height unknown)
    for label, res in standard_resolutions:
        res_int = int(res)
        if max_height == 0 or max_height >= res_int or res_int <= 720:
            video_formats.append(
                FormatOption(
                    format_id=res,
                    label=label,
                    ext="mp4",
                    resolution=f"{res}p",
                    filesize=None,
                    filesize_str=None,
                    note=f"Max {res}p with best stereo audio",
                    format_type="video",
                )
            )

    # Audio presets
    audio_formats.append(
        FormatOption(
            format_id="mp3_320",
            label="MP3 High Quality (320 kbps)",
            ext="mp3",
            resolution="320 kbps",
            filesize=None,
            filesize_str=None,
            note="Best audio fidelity, converted to MP3",
            format_type="audio",
        )
    )
    audio_formats.append(
        FormatOption(
            format_id="mp3_192",
            label="MP3 Standard (192 kbps)",
            ext="mp3",
            resolution="192 kbps",
            filesize=None,
            filesize_str=None,
            note="Great balance between file size & quality",
            format_type="audio",
        )
    )
    audio_formats.append(
        FormatOption(
            format_id="mp3_128",
            label="MP3 Compact (128 kbps)",
            ext="mp3",
            resolution="128 kbps",
            filesize=None,
            filesize_str=None,
            note="Smallest file size",
            format_type="audio",
        )
    )
    audio_formats.append(
        FormatOption(
            format_id="m4a",
            label="Original M4A / AAC (Lossless extraction)",
            ext="m4a",
            resolution="Lossless/Original",
            filesize=None,
            filesize_str=None,
            note="Direct stream copy if available",
            format_type="audio",
        )
    )

    return VideoInfoResponse(
        title=title,
        uploader=uploader,
        uploader_url=uploader_url,
        duration=duration,
        duration_str=duration_str,
        thumbnail=thumbnail,
        webpage_url=webpage_url,
        extractor=extractor,
        extractor_key=extractor_key,
        video_formats=video_formats,
        audio_formats=audio_formats,
    )


def start_download_task(request: DownloadRequest) -> str:
    task_id = str(uuid.uuid4())
    tasks[task_id] = DownloadProgress(
        task_id=task_id,
        status="queued",
        percent=0.0,
        title="Initializing download...",
    )
    return task_id


def execute_download(task_id: str, request: DownloadRequest):
    progress = tasks.get(task_id)
    if not progress:
        return

    request.url = normalize_url(request.url)
    progress.status = "downloading"
    final_filepath: Optional[Path] = None

    def progress_hook(d: dict):
        nonlocal final_filepath
        status = d.get("status")
        if status == "downloading":
            downloaded = d.get("downloaded_bytes", 0)
            total = d.get("total_bytes") or d.get("total_bytes_estimate")
            if total and total > 0:
                percent = round((downloaded / total) * 100, 1)
            else:
                percent_str = d.get("_percent_str", "").replace("%", "").strip()
                try:
                    percent = float(percent_str) if percent_str else 0.0
                except ValueError:
                    percent = 0.0

            speed = d.get("speed")
            eta = d.get("eta")

            progress.percent = percent
            progress.speed_str = f"{format_bytes(speed)}/s" if speed else "Calculating..."
            progress.eta_str = f"{int(eta)}s" if eta else "Calculating..."
            progress.downloaded_str = format_bytes(downloaded)
            progress.total_str = format_bytes(total)
            progress.status = "downloading"

        elif status == "finished":
            progress.status = "processing"
            progress.percent = 99.0
            filename = d.get("filename")
            if filename:
                final_filepath = Path(filename)

    def postprocessor_hook(d: dict):
        nonlocal final_filepath
        if d.get("status") == "finished":
            fn = d.get("info_dict", {}).get("filepath") or d.get("filename")
            if fn:
                final_filepath = Path(fn)

    out_tmpl = str(DOWNLOADS_DIR / "%(title).150B-%(id)s.%(ext)s")
    ydl_opts = get_ydl_base_opts(request.proxy)
    ydl_opts.update({
        "outtmpl": out_tmpl,
        "progress_hooks": [progress_hook],
        "postprocessor_hooks": [postprocessor_hook],
        "windowsfilenames": True,
        "restrictfilenames": False,
        "overwrites": True,
    })

    # Configure formats according to request
    if request.format_type == "audio":
        if request.quality == "m4a":
            ydl_opts.update({
                "format": "bestaudio[ext=m4a]/bestaudio/best",
                "postprocessors": [
                    {
                        "key": "FFmpegExtractAudio",
                        "preferredcodec": "m4a",
                    }
                ],
            })
        else:
            # MP3 with bitrate
            bitrate_map = {
                "mp3_320": "320",
                "mp3_192": "192",
                "mp3_128": "128",
            }
            bitrate = bitrate_map.get(request.quality, "320")
            ydl_opts.update({
                "format": "bestaudio/best",
                "postprocessors": [
                    {
                        "key": "FFmpegExtractAudio",
                        "preferredcodec": "mp3",
                        "preferredquality": bitrate,
                    }
                ],
            })
    else:
        # Video format configuration
        quality = request.quality
        if quality == "best" or quality == "auto":
            ydl_opts.update({
                "format": "bestvideo[ext=mp4]+bestaudio[ext=m4a]/bestvideo+bestaudio/best",
                "merge_output_format": "mp4",
            })
        else:
            try:
                h_max = int(quality)
                ydl_opts.update({
                    "format": (
                        f"bestvideo[height<={h_max}][ext=mp4]+bestaudio[ext=m4a]/"
                        f"bestvideo[height<={h_max}]+bestaudio/"
                        f"best[height<={h_max}]/best"
                    ),
                    "merge_output_format": "mp4",
                })
            except ValueError:
                ydl_opts.update({
                    "format": "bestvideo+bestaudio/best",
                    "merge_output_format": "mp4",
                })

    try:
        ydl, info = _extract_with_fallback(request.url, ydl_opts, download=True)
        if info:
            progress.title = info.get("title") or "Downloaded Media"

        # Determine actual produced file
        if final_filepath and final_filepath.exists():
            actual_file = final_filepath
        else:
            expected_fn = ydl.prepare_filename(info)
            # Check with actual extension after postprocessing
            if request.format_type == "audio":
                ext = "m4a" if request.quality == "m4a" else "mp3"
                candidate = Path(expected_fn).with_suffix(f".{ext}")
            else:
                candidate = Path(expected_fn).with_suffix(".mp4")

            if candidate.exists():
                actual_file = candidate
            elif Path(expected_fn).exists():
                actual_file = Path(expected_fn)
            else:
                # Search recent files in downloads folder
                candidates = sorted(
                    DOWNLOADS_DIR.glob(f"*{info.get('id', '')}*"),
                    key=lambda p: p.stat().st_mtime,
                    reverse=True,
                )
                actual_file = candidates[0] if candidates else None

        if actual_file and actual_file.exists():
            safe_name = actual_file.name
            progress.filename = safe_name
            progress.download_url = f"/api/files/{safe_name}"
            progress.percent = 100.0
            progress.status = "completed"
        else:
            progress.status = "completed"
            progress.percent = 100.0

    except Exception as e:
        cleaned = clean_error_message(e)
        logger.error(f"Download failed for {request.url}: {cleaned}", exc_info=True)
        progress.status = "failed"
        progress.error = cleaned


def list_downloaded_files() -> List[dict]:
    results = []
    if not DOWNLOADS_DIR.exists():
        return results

    for item in sorted(DOWNLOADS_DIR.iterdir(), key=lambda p: p.stat().st_mtime, reverse=True):
        if item.is_file() and not item.name.endswith(".part") and not item.name.endswith(".ytdl"):
            stat = item.stat()
            ext = item.suffix.lower().lstrip(".")
            file_type = "audio" if ext in ["mp3", "m4a", "wav", "flac", "ogg", "aac", "opus"] else "video"
            results.append({
                "filename": item.name,
                "size_bytes": stat.st_size,
                "size_str": format_bytes(stat.st_size),
                "created_at": stat.st_mtime,
                "created_str": time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(stat.st_mtime)),
                "type": file_type,
                "ext": ext,
                "download_url": f"/api/files/{item.name}",
            })
    return results


def delete_downloaded_file(filename: str) -> bool:
    safe_name = Path(filename).name  # Prevent directory traversal
    target = DOWNLOADS_DIR / safe_name
    if target.exists() and target.is_file():
        target.unlink()
        return True
    return False


def cleanup_old_downloads(max_age_seconds: int = 1800) -> int:
    """Removes downloaded files older than max_age_seconds (default 30 mins) to protect server disk space."""
    now = time.time()
    removed = 0
    if not DOWNLOADS_DIR.exists():
        return 0

    for item in DOWNLOADS_DIR.iterdir():
        if item.is_file() and item.name != ".gitkeep":
            try:
                age = now - item.stat().st_mtime
                if age > max_age_seconds or (item.name.endswith((".part", ".ytdl")) and age > 600):
                    item.unlink(missing_ok=True)
                    removed += 1
            except Exception as e:
                logger.warning(f"Error cleaning file {item.name}: {e}")
    return removed


def verify_files_status(filenames: List[str]) -> List[dict]:
    """Returns metadata only for the specific filenames requested by the client that still exist."""
    results = []
    for fn in filenames:
        safe_name = Path(fn).name
        target = DOWNLOADS_DIR / safe_name
        if target.exists() and target.is_file() and not target.name.endswith((".part", ".ytdl")):
            stat = target.stat()
            ext = target.suffix.lower().lstrip(".")
            file_type = "audio" if ext in ["mp3", "m4a", "wav", "flac", "ogg", "aac", "opus"] else "video"
            results.append({
                "filename": target.name,
                "size_bytes": stat.st_size,
                "size_str": format_bytes(stat.st_size),
                "created_at": stat.st_mtime,
                "created_str": time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(stat.st_mtime)),
                "type": file_type,
                "ext": ext,
                "download_url": f"/api/files/{target.name}",
            })
    return results

