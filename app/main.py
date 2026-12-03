"""
YTDWN API — server side of the YTDWN Android app (APK).

Thin HTTP layer over yt-dlp. The APK is frontend-only: it calls these
endpoints, and this API does all the YouTube logic (metadata extraction,
format discovery, stream-URL resolution).

Design notes (Vercel hobby limits):
- No FFmpeg on Vercel, so the API NEVER downloads/merges files itself.
  /api/download returns a 302 redirect to YouTube's direct media URL and
  the APK downloads the bytes straight from Google. That also keeps long
  videos inside Vercel's 60-second function limit.
- 1080p+ video is video-only (adaptive). The APK must download the video
  stream AND the audio stream and merge on-device, or pick a progressive
  (muxed) format, which tops out at 720p.
- MP3 conversion needs FFmpeg, so it cannot happen here. /api/audio gives
  the best audio-only stream (m4a/webm); the APK converts on-device if it
  needs real .mp3.
- Direct stream URLs expire (typically within a few hours). The APK should
  fetch /api/info, then start the download promptly.
"""

import re
from typing import Optional

import yt_dlp
from fastapi import FastAPI, Query
from fastapi.responses import JSONResponse, RedirectResponse

app = FastAPI(title="YTDWN API", version="1.0.0")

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


@app.get("/")
def root():
    return {
        "service": "YTDWN API",
        "version": "1.0.0",
        "for": "YTDWN Android app (APK) — the APK is frontend-only; all YouTube logic runs here.",
        "endpoints": {
            "GET /api/info?url=": "Video metadata + available video/audio streams (with direct download URLs).",
            "GET /api/download?url=&format_id=": "302 redirect to the direct media URL for that format. Omit format_id for the best progressive (muxed) video.",
            "GET /api/download?url=&type=audio": "302 redirect to the best audio-only stream.",
            "GET /api/playlist?url=": "Playlist title, count and items (video_id, title, duration, url).",
        },
        "notes": [
            "No FFmpeg on this server: no merging and no MP3 conversion here.",
            "Adaptive video (1080p+) is video-only; the APK downloads video + audio and merges on-device, or uses a progressive format (max 720p).",
            "Only direct media files are listed. HLS streaming-only formats are filtered out.",
            "Most videos have no single-file (muxed) format. /api/download without format_id returns the suggested video+audio format_ids to download and merge on-device.",
            "Direct stream URLs expire within a few hours — download promptly after /api/info.",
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

    formats = data.get("formats", [])
    target = None
    if type == "audio":
        audio_only = [f for f in formats
                      if f.get("vcodec", "none") == "none" and f.get("acodec", "none") != "none"
                      and _is_direct_url(f)]
        audio_only.sort(key=lambda f: (f.get("abr", 0) or 0), reverse=True)
        target = audio_only[0] if audio_only else None
    elif format_id:
        target = next((f for f in formats if str(f.get("format_id")) == str(format_id)), None)
        if target is None:
            return JSONResponse(
                {"error": f"Format {format_id} is no longer available. Call /api/info again."},
                status_code=404,
            )
        if not _is_direct_url(target):
            return JSONResponse(
                {"error": f"Format {format_id} is a streaming-only (HLS) format, not a downloadable file. Pick a format from /api/info."},
                status_code=400,
            )
    else:
        # Best progressive (muxed) video: has both video and audio, no merge needed.
        muxed = [f for f in formats
                 if f.get("vcodec", "none") != "none" and f.get("acodec", "none") != "none"
                 and _is_direct_url(f)]
        muxed.sort(key=lambda f: (f.get("height", 0) or 0), reverse=True)
        target = muxed[0] if muxed else None
        if target is None:
            # Most videos have no single-file format: the APK must download
            # video + audio separately and merge on-device. Hand it the pair.
            videos, audios = _split_formats(data)
            best_video = next((v for v in videos if int(v["resolution"].rstrip("p") or 0) <= 720), videos[0] if videos else None)
            best_audio = audios[0] if audios else None
            return JSONResponse(
                {
                    "error": "No single-file video available for this video. Download video + audio separately and merge on-device.",
                    "suggested_video_format_id": best_video["format_id"] if best_video else None,
                    "suggested_audio_format_id": best_audio["format_id"] if best_audio else None,
                },
                status_code=404,
            )

    if not target or not target.get("url"):
        return JSONResponse({"error": "No downloadable stream found."}, status_code=404)
    return RedirectResponse(url=target["url"], status_code=302)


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
