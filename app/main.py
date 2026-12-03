"""
YTDWN API — server side of the YTDWN Android app (APK).

Thin HTTP layer over yt-dlp. The APK is frontend-only: it calls these
endpoints, and this API does all the YouTube logic (metadata extraction,
format discovery, stream-URL resolution).

Design notes:
- Two deployments share this code. Vercel (https://ytdwn-api.vercel.app)
  serves /api/info and /api/playlist — fast, serverless, instant.
- Render (free web service) serves /api/stream — it downloads the file
  from Google itself and streams the bytes to the phone. That is the fix
  for YouTube throttling direct stream URLs: a URL extracted on Vercel is
  bound to Vercel's IP and downloads at ~2.5 KB/s from any other IP, while
  the server downloading it itself (extractor IP == downloader IP) runs at
  full speed. /api/download's 302 redirect is kept for compatibility, but
  the APK should use /api/stream for actual files.
- No FFmpeg on either host, so the API NEVER merges or converts.
  1080p+ video is video-only (adaptive). The APK downloads the video
  stream AND the audio stream (two /api/stream calls) and merges on-device,
  or picks a progressive (muxed) format, which tops out at 720p.
- MP3 conversion cannot happen here. /api/stream with type=audio gives
  the best audio-only stream (m4a/webm); the APK converts on-device if it
  needs real .mp3.
- Direct stream URLs expire (typically within a few hours). /api/stream
  re-extracts on every call, so expiry is not an issue for it.
"""

import re
from typing import Optional

import requests
import yt_dlp
from fastapi import FastAPI, Query, Request
from fastapi.responses import JSONResponse, RedirectResponse, StreamingResponse

app = FastAPI(title="YTDWN API", version="1.1.0")

YOUTUBE_HOSTS = ("youtube.com", "youtu.be", "music.youtube.com")


def _is_youtube_url(url: str) -> bool:
    return any(h in url for h in YOUTUBE_HOSTS)


def _ydl_opts(extra=None):
    opts = {
        "quiet": True,
        "no_warnings": True,
        "socket_timeout": 30,
    }
    if extra:
        opts.update(extra)
    return opts


def _extract(url: str, extra=None):
    with yt_dlp.YoutubeDL(_ydl_opts(extra)) as ydl:
        return ydl.extract_info(url, download=False)


def _classify_error(err: Exception) -> str:
    msg = str(err).lower()
    if "private" in msg:
        return "This video is private and cannot be accessed."
    if "unavailable" in msg or "not available" in msg:
        return "This video is unavailable."
    if "age" in msg and "restrict" in msg:
        return "This video is age-restricted and requires authentication."
    if "sign in" in msg or "login" in msg:
        return "This video requires authentication to access."
    if "403" in msg:
        return "YouTube blocked access (HTTP 403). Please try again later."
    if "429" in msg:
        return "YouTube rate-limited the request (HTTP 429). Please wait and try again."
    if "bot" in msg:
        return "YouTube rejected the request as bot traffic. Please try again shortly."
    if "sabr" in msg or "potoken" in msg:
        return "YouTube's stream protection rejected the request. Try again or pick another quality."
    if "network" in msg or "connection" in msg or "timeout" in msg:
        return "A network error occurred. Please try again."
    return f"An error occurred: {type(err).__name__}: {err}"


def _format_size(n):
    if not n:
        return "Unknown Size"
    n = float(n)
    for unit in ["B", "KB", "MB", "GB"]:
        if n < 1024.0:
            return f"{n:.1f} {unit}"
        n /= 1024.0
    return f"{n:.1f} TB"


def _shape_format(fmt, duration=0, is_video=True):
    filesize = fmt.get("filesize") or fmt.get("filesize_approx") or 0
    estimated = False
    if not filesize and duration:
        tbr = fmt.get("tbr") or 0
        if tbr:
            filesize = int(tbr * 1000 / 8 * duration)
            estimated = True
    out = {
        "format_id": str(fmt.get("format_id", "")),
        "ext": fmt.get("ext", ""),
        "filesize": filesize,
        "filesize_str": ("~ " if estimated else "") + _format_size(filesize)
        if filesize else "Unknown Size",
        # Direct download URL. Expires after a few hours — download promptly.
        "url": fmt.get("url", ""),
    }
    if is_video:
        h = fmt.get("height", 0)
        out["resolution"] = f"{h}p" if h else "N/A"
        out["fps"] = fmt.get("fps") or "N/A"
        out["codec"] = fmt.get("vcodec", "N/A")
        out["has_audio"] = fmt.get("acodec", "none") != "none"
    else:
        abr = fmt.get("abr", 0)
        out["abr"] = f"{int(abr)}kbps" if abr else "N/A"
        out["codec"] = fmt.get("acodec", "N/A")
    return out


def _is_direct_url(fmt):
    """Only direct media files are downloadable. HLS manifests (.m3u8) are
    streaming playlists, not files — the APK cannot save them as a video."""
    url = fmt.get("url") or ""
    return bool(url) and "manifest.googlevideo.com" not in url and not url.endswith(".m3u8")


def _split_formats(info):
    duration = info.get("duration") or 0
    videos, audios = [], []
    for f in info.get("formats", []):
        if not _is_direct_url(f):
            continue
        v, a = f.get("vcodec", "none"), f.get("acodec", "none")
        if v != "none" and a == "none":
            videos.append(f)
        elif v == "none" and a != "none":
            audios.append(f)
    # Highest first; prefer mp4/avc (most compatible on Android) at each height.
    videos.sort(key=lambda f: (
        f.get("height", 0) or 0,
        1 if f.get("ext") == "mp4" else 0,
        1 if (f.get("vcodec") or "").startswith("avc") else 0,
    ), reverse=True)
    audios.sort(key=lambda f: (
        f.get("abr", 0) or 0,
        1 if f.get("ext") == "m4a" else 0,
    ), reverse=True)
    seen_v, seen_a = set(), set()
    out_v, out_a = [], []
    for f in videos:
        h = f.get("height", 0)
        if h and h not in seen_v:
            seen_v.add(h)
            out_v.append(_shape_format(f, duration, True))
    for f in audios:
        abr = int(f.get("abr", 0) or 0)
        if abr and abr not in seen_a:
            seen_a.add(abr)
            out_a.append(_shape_format(f, duration, False))
    return out_v, out_a


def _safe_filename(name):
    if not name:
        return "video"
    return "".join(c for c in name if c not in r'\/:*?"<>|').strip(". ") or "video"


def _resolve_target(data, format_id=None, type=None):
    """Pick the format to serve from extracted info.

    Returns (target_format_dict_or_None, title, error_JSONResponse_or_None).
    Shared by /api/download (redirect) and /api/stream (proxy).
    """
    title = data.get("title") or "video"
    formats = data.get("formats", [])
    if type == "audio":
        audio_only = [f for f in formats
                      if f.get("vcodec", "none") == "none" and f.get("acodec", "none") != "none"
                      and _is_direct_url(f)]
        audio_only.sort(key=lambda f: (f.get("abr", 0) or 0), reverse=True)
        target = audio_only[0] if audio_only else None
        if target is None:
            return None, title, JSONResponse({"error": "No audio stream found."}, status_code=404)
        return target, title, None
    if format_id:
        target = next((f for f in formats if str(f.get("format_id")) == str(format_id)), None)
        if target is None:
            return None, title, JSONResponse(
                {"error": f"Format {format_id} is no longer available. Call /api/info again."},
                status_code=404,
            )
        if not _is_direct_url(target):
            return None, title, JSONResponse(
                {"error": f"Format {format_id} is a streaming-only (HLS) format, not a downloadable file. Pick a format from /api/info."},
                status_code=400,
            )
        return target, title, None
    # Best progressive (muxed) video: has both video and audio, no merge needed.
    muxed = [f for f in formats
             if f.get("vcodec", "none") != "none" and f.get("acodec", "none") != "none"
             and _is_direct_url(f)]
    muxed.sort(key=lambda f: (f.get("height", 0) or 0), reverse=True)
    if muxed:
        return muxed[0], title, None
    # Most videos have no single-file format: hand the APK the pair to
    # download separately and merge on-device.
    videos, audios = _split_formats(data)
    best_video = next((v for v in videos if int(v["resolution"].rstrip("p") or 0) <= 720), videos[0] if videos else None)
    best_audio = audios[0] if audios else None
    return None, title, JSONResponse(
        {
            "error": "No single-file video available for this video. Download video + audio separately and merge on-device.",
            "suggested_video_format_id": best_video["format_id"] if best_video else None,
            "suggested_audio_format_id": best_audio["format_id"] if best_audio else None,
        },
        status_code=404,
    )


@app.get("/")
def root():
    return {
        "service": "YTDWN API",
        "version": "1.1.0",
        "for": "YTDWN Android app (APK) — the APK is frontend-only; all YouTube logic runs here.",
        "endpoints": {
            "GET /api/info?url=": "Video metadata + available video/audio streams (with direct download URLs).",
            "GET /api/download?url=&format_id=": "302 redirect to the direct media URL for that format. Omit format_id for the best progressive (muxed) video. NOTE: direct URLs are throttled to ~KB/s from other IPs — use /api/stream for files.",
            "GET /api/download?url=&type=audio": "302 redirect to the best audio-only stream.",
            "GET /api/stream?url=&format_id=": "STREAMS the file through this server at full speed (server downloads from Google, phone downloads from server). Omit format_id for the best progressive video; type=audio for best audio. Supports Range for resume.",
            "GET /api/playlist?url=": "Playlist title, count and items (video_id, title, duration, url).",
        },
        "notes": [
            "No FFmpeg on this server: no merging and no MP3 conversion here.",
            "Adaptive video (1080p+) is video-only; the APK downloads video + audio and merges on-device, or uses a progressive format (max 720p).",
            "Only direct media files are listed. HLS streaming-only formats are filtered out.",
            "Most videos have no single-file (muxed) format. /api/download and /api/stream without format_id return the suggested video+audio format_ids to download and merge on-device.",
            "Direct stream URLs expire within a few hours — download promptly after /api/info. /api/stream re-extracts per call, so it is not affected.",
        ],
    }


@app.get("/api/info")
def info(url: str = Query(..., description="YouTube video URL")):
    if not _is_youtube_url(url):
        return JSONResponse({"error": "Not a YouTube URL."}, status_code=400)
    try:
        data = _extract(url, {"skip_download": True})
    except Exception as e:
        return JSONResponse({"error": _classify_error(e)}, status_code=502)
    videos, audios = _split_formats(data)
    return {
        "video_id": data.get("id", ""),
        "title": data.get("title") or "Unknown Title",
        "author": data.get("channel") or data.get("uploader") or "Unknown Author",
        "duration": data.get("duration") or 0,
        "views": data.get("view_count") or 0,
        "upload_date": data.get("upload_date"),
        "thumbnail": data.get("thumbnail"),
        "video_formats": videos,
        "audio_formats": audios,
    }


@app.get("/api/download")
def download(
    url: str = Query(..., description="YouTube video URL"),
    format_id: Optional[str] = Query(None, description="format_id from /api/info"),
    type: Optional[str] = Query(None, description="'audio' for the best audio-only stream"),
):
    if not _is_youtube_url(url):
        return JSONResponse({"error": "Not a YouTube URL."}, status_code=400)
    try:
        data = _extract(url, {"skip_download": True})
    except Exception as e:
        return JSONResponse({"error": _classify_error(e)}, status_code=502)

    target, _title, err = _resolve_target(data, format_id, type)
    if err is not None:
        return err
    if not target or not target.get("url"):
        return JSONResponse({"error": "No downloadable stream found."}, status_code=404)
    return RedirectResponse(url=target["url"], status_code=302)


@app.get("/api/stream")
def stream(
    request: Request,
    url: str = Query(..., description="YouTube video URL"),
    format_id: Optional[str] = Query(None, description="format_id from /api/info"),
    type: Optional[str] = Query(None, description="'audio' for the best audio-only stream"),
):
    """Stream the file THROUGH this server at full speed.

    The server downloads from Google itself (extractor IP == downloader IP,
    so no throttle) and relays the bytes to the phone. This is the endpoint
    the APK should use for actual files. Supports Range for resume.
    NOTE: only meaningful on a real server (Render). On Vercel's 60 s
    function limit, long files will be cut off — use the Render URL.
    """
    if not _is_youtube_url(url):
        return JSONResponse({"error": "Not a YouTube URL."}, status_code=400)
    try:
        data = _extract(url, {"skip_download": True})
    except Exception as e:
        return JSONResponse({"error": _classify_error(e)}, status_code=502)

    target, title, err = _resolve_target(data, format_id, type)
    if err is not None:
        return err
    if not target or not target.get("url"):
        return JSONResponse({"error": "No downloadable stream found."}, status_code=404)

    filename = f"{_safe_filename(title)}.{target.get('ext', 'mp4')}"
    headers = {"User-Agent": "Mozilla/5.0"}
    range_header = request.headers.get("range")
    if range_header:
        headers["Range"] = range_header
    start_offset = 0
    if range_header:
        m = re.match(r"bytes=(\d+)-", range_header)
        if m:
            start_offset = int(m.group(1))
    # First fetch (retried: plain clients sometimes see the upstream
    # connection drop). A later break mid-stream is resumed with Range.
    upstream = None
    last_err = None
    for _attempt in range(3):
        try:
            upstream = requests.get(target["url"], headers=headers, stream=True, timeout=(10, 30))
            last_err = None
            break
        except Exception as e:
            last_err = e
    if upstream is None:
        return JSONResponse({"error": f"Could not fetch the media stream: {last_err}"}, status_code=502)
    if upstream.status_code not in (200, 206):
        upstream.close()
        return JSONResponse(
            {"error": f"YouTube refused the stream (HTTP {upstream.status_code}). Try again or pick another quality."},
            status_code=502,
        )

    resp_headers = {
        "Content-Disposition": f'attachment; filename="{filename}"',
        "Accept-Ranges": "bytes",
    }
    if upstream.headers.get("Content-Type"):
        resp_headers["Content-Type"] = upstream.headers["Content-Type"]
    if upstream.headers.get("Content-Length"):
        resp_headers["Content-Length"] = upstream.headers["Content-Length"]
    if upstream.headers.get("Content-Range"):
        resp_headers["Content-Range"] = upstream.headers["Content-Range"]

    def _chunks():
        up = upstream
        pos = start_offset
        tries = 0
        while True:
            try:
                for chunk in up.iter_content(chunk_size=1024 * 1024):
                    if chunk:
                        pos += len(chunk)
                        yield chunk
                up.close()
                return
            except (requests.exceptions.ChunkedEncodingError,
                    requests.exceptions.ConnectionError):
                # Connection dropped mid-file: resume from where we stopped.
                up.close()
                tries += 1
                if tries > 5:
                    raise
                rh = dict(headers)
                if pos:
                    rh["Range"] = f"bytes={pos}-"
                up = requests.get(target["url"], headers=rh, stream=True, timeout=(10, 30))
                if pos and up.status_code != 206:
                    up.close()
                    raise RuntimeError(f"Upstream refused resume (HTTP {up.status_code})")

    return StreamingResponse(
        _chunks(),
        status_code=upstream.status_code,
        headers=resp_headers,
    )


@app.get("/api/playlist")
def playlist(url: str = Query(..., description="YouTube playlist URL")):
    if not _is_youtube_url(url):
        return JSONResponse({"error": "Not a YouTube URL."}, status_code=400)
    try:
        data = _extract(url, {"skip_download": True, "extract_flat": "in_playlist"})
    except Exception as e:
        return JSONResponse({"error": _classify_error(e)}, status_code=502)
    if data.get("_type") != "playlist" and not data.get("entries"):
        return JSONResponse({"error": "URL does not point to a playlist."}, status_code=400)
    items = []
    for i, entry in enumerate(data.get("entries", []) or []):
        if not entry:
            continue
        vid = entry.get("id", "") or ""
        items.append({
            "index": i + 1,
            "video_id": vid,
            "title": entry.get("title", "") or f"Video {i + 1}",
            "duration": entry.get("duration") or 0,
            "url": f"https://www.youtube.com/watch?v={vid}" if vid else entry.get("url", ""),
            "uploader": entry.get("uploader", "") or entry.get("channel", "") or "",
        })
    return {
        "playlist_id": data.get("id", ""),
        "title": data.get("title", "") or "Playlist",
        "uploader": data.get("uploader", "") or data.get("channel", "") or "",
        "total_count": len(items),
        "items": items,
    }
