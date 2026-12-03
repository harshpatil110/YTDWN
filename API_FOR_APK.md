# YTDWN — Backend API + APK Handoff

> **For the AI IDE building the Android APK.** This document is the complete
> handoff: the live backend, its API contract, the verified facts, and the one
> problem that changes the download design. Paste this whole file into the IDE.

## 1. The live backend

- **Backend URL (production): https://ytdwn-api.vercel.app**
- Vercel project: `ytdwn-api` (team `harshpatil110s-projects`, hobby plan)
- GitHub repo: `harshpatil110/YTDWN`, branch `main` — pushes to `main` auto-deploy to Vercel.
- Backend code: `app/main.py` (FastAPI + yt-dlp). No database, no keys, no login.
- Status: **LIVE and verified 2026-12-03** (see §5 for exactly what was tested).

## 2. The plan (as the owner defined it)

- The APK is **frontend-only**. All YouTube logic runs on this API.
- The APK calls the API, the API does extraction / format discovery / stream
  resolution, and the APK downloads the video file.
- **READ §6 FIRST.** The "APK downloads the direct URL" step is throttled to
  ~2–3 KB/s in testing (verified twice). The API works, but the download step
  needs one of the three designs in §6. Do not build the APK assuming a direct
  URL downloads at full speed.

## 3. API contract

Base URL: `https://ytdwn-api.vercel.app`. All responses are JSON unless a 302
redirect is noted. All endpoints take a YouTube URL (`youtube.com`,
`youtu.be`, `music.youtube.com`). Errors are `{"error": "..."}` with HTTP
400 (bad URL), 404 (format/playlist not found) or 502 (YouTube-side failure).

### GET / — service info
Returns service name, version and the endpoint list. Use as a health check.

### GET /api/info?url={youtube_url}
Video metadata + downloadable streams. **This is the main endpoint.**

Response (real example — Rick Astley, `dQw4w9WgXcQ`):
```json
{
  "video_id": "dQw4w9WgXcQ",
  "title": "Rick Astley - Never Gonna Give You Up (Official Video) (4K Remaster)",
  "author": "Rick Astley",
  "duration": 213,
  "views": 123456789,
  "upload_date": "20091024",
  "thumbnail": "https://i.ytimg.com/vi/dQw4w9WgXcQ/hqdefault.jpg",
  "video_formats": [
    {"format_id": "401", "resolution": "2160p", "ext": "mp4", "codec": "av01.0.12M.08",
     "fps": 25, "has_audio": false, "filesize": 508000000, "filesize_str": "~ 484.5 MB",
     "url": "https://rr...googlevideo.com/videoplayback?..."},
    {"format_id": "137", "resolution": "1080p", "ext": "mp4", "codec": "avc1.640028",
     "fps": 25, "has_audio": false, "...": "..."},
    {"format_id": "136", "resolution": "720p", "ext": "mp4", "...": "..."}
  ],
  "audio_formats": [
    {"format_id": "140", "abr": "129kbps", "ext": "m4a", "codec": "mp4a.40.2",
     "filesize": 3449447, "filesize_str": "3.3 MB", "url": "https://rr...googlevideo.com/..."},
    {"format_id": "251", "abr": "128kbps", "ext": "webm", "...": "..."}
  ]
}
```

Rules the APK must follow:
- `video_formats` are **video-only** (`has_audio: false`). There is no audio in
  them. Pair with an `audio_formats` entry and merge on-device, or use
  `/api/download` with no `format_id` (see below).
- Only **direct media files** are listed. HLS streaming-only formats are
  filtered out server-side (they are `.m3u8` playlists, not files).
- Formats are deduped by resolution/bitrate, best first, mp4/avc preferred
  (most compatible on Android).
- `url` is a **direct Google download link, but it expires within a few
  hours**. Fetch `/api/info`, then start the download immediately. Do not
  store URLs for later.
- `filesize` may be estimated from bitrate when YouTube does not report it
  (`filesize_str` is then prefixed with `~`).

### GET /api/download?url={youtube_url}&format_id={id}
**302 redirect** to the direct media URL for that format. The APK follows the
redirect and saves the bytes. `format_id` comes from `/api/info`.

- `GET /api/download?url=...&type=audio` → 302 to the best audio-only stream
  (m4a/webm). **No MP3 conversion happens on the server** (no FFmpeg on
  Vercel). If the APK needs real `.mp3`, convert on-device (FFmpeg Kit) or
  keep the m4a.
- `GET /api/download?url=...` (no `format_id`) → 302 to the best **progressive
  (muxed) single file** (video + audio in one file, max 720p) — **if one
  exists**. Most videos have NO muxed format. In that case it returns HTTP 404
  JSON with a suggested pair instead:
  ```json
  {"error": "No single-file video available for this video. Download video + audio separately and merge on-device.",
   "suggested_video_format_id": "136",
   "suggested_audio_format_id": "140"}
  ```
  (For the test video the suggestion is 720p video `136` + 129kbps audio `140`.)
- A `format_id` that is streaming-only (HLS) returns HTTP 400 with an
  explanation. Pick a format from `/api/info` instead.

### GET /api/playlist?url={playlist_url}
Flat playlist extraction (fast, metadata only — no media downloaded).

```json
{
  "playlist_id": "...",
  "title": "Mix - Rick Astley - ...",
  "uploader": "...",
  "total_count": 2631,
  "items": [
    {"index": 1, "video_id": "dQw4w9WgXcQ",
     "title": "Rick Astley - ...", "duration": 214,
     "url": "https://www.youtube.com/watch?v=dQw4w9WgXcQ",
     "uploader": "Rick Astley"}
  ]
}
```

Notes: huge playlists return thousands of items (the test mix returned 2,631)
and can take 10–30+ seconds — show a loading state and paginate client-side.
Accepts playlist URLs, `watch?v=...&list=...` URLs, and channel video pages.

## 4. Recommended APK flow

1. User pastes a URL → `GET /api/info?url=`.
2. Show title, thumbnail, duration + quality list from `video_formats` /
   `audio_formats`.
3. User picks a quality:
   - **Simple path:** `GET /api/download?url=...` (no `format_id`) → if 302,
     save that file (single file, has audio, ≤720p).
   - **Quality path:** download the chosen `video_format` URL **and** the
     chosen/best `audio_format` URL, then merge on-device with FFmpeg Kit
     (`-c:v copy -c:a aac`) into one `.mp4`. This is exactly what the desktop
     app does (see `core/downloader.py` `download_video`).
   - **Audio path:** `GET /api/download?url=...&type=audio` → save the m4a/webm
     (or convert to mp3 on-device).
4. Playlist mode: `GET /api/playlist?url=` → list items → per item, run the
   same flow; keep a per-item status list (the desktop app's
   `core/playlist_manager.py` is the reference for states: selected /
   downloading / completed / failed / skipped, archive of done IDs, retry-failed).
5. Always handle: expired URLs (re-call `/api/info`), the 404-with-suggestion
   response, and YouTube 403/429 errors (show "try again later").

## 5. What was verified live (2026-12-03)

- Desktop engine (repo's own `core/downloader.py`): extraction + adaptive
  download + FFmpeg merge ran for real on a test video and produced a valid
  5.5 MB `.mp4` (Rick Astley, 144p video + audio merged).
- API tested locally first (FastAPI + uvicorn), then on Vercel production:
  - `GET /` → 200, service JSON.
  - `GET /api/info` → **200 in ~2 s**, 8 video formats (144p–2160p) + 5 audio
    formats. YouTube does **not** block extraction from Vercel IPs.
  - `GET /api/download?format_id=137` → **302** to a real `videoplayback` URL.
  - `GET /api/download` (no format) → honest 404 JSON with suggested pair
    `136` + `140`.
  - `GET /api/playlist` → **200 in ~33 s**, 2,631 items for the test mix.
- One real bug was found and fixed during deployment: the first deploy used
  `api/index.py` + a catch-all rewrite, which made FastAPI see the literal
  path `/api/index.py` and 404 every route. Fixed per Vercel's FastAPI docs by
  moving the app to the documented entrypoint `app/main.py` and removing the
  rewrite. Current deployment is `READY` on commit `0c43c02`.

## 6. ⚠️ THE PROBLEM — direct-URL downloads are throttled (read this)

**Finding (verified twice, clean A/B):** a stream URL extracted on Vercel
downloads at **~2.5 KB/s** from another machine, while the same video/format
downloaded by yt-dlp running locally goes at **~2 MB/s**.

- Test 1: API-provided audio URL (format 139, 1.3 MB) → 1 MB in 90 s, then
  timed out.
- Test 2: fresh API-provided URL for the same format → 114 KB in 45 s
  (2.5 KB/s).
- Control: yt-dlp on the test machine, same video/format → 1.24 MB in ~1 s.
- Same downloader machine and network in all tests — the only difference is
  **where the URL was extracted**. Google's redirect even records it: the
  302 target carries `mip=<Vercel egress IPv6>` and `ipbypass=yes`.
- Cause: YouTube binds stream URLs to the extracting IP and throttles
  cross-IP playback. A phone's IP will also differ from Vercel's, so expect
  the same throttle on the APK. (A 100 MB video at 2.5 KB/s would take ~11
  hours — unusable.)

**What this means:** the API is the right backend for metadata, formats and
playlists, but the APK must NOT rely on "download the API's direct URL" as
the file path. Pick one of these three designs (in order of robustness):

1. **Server downloads the file, APK downloads from server storage (BEST).**
   The API downloads the video itself (extractor IP = downloader IP = full
   speed), saves it to object storage (Cloudflare R2 / S3 / Vercel Blob), and
   returns a link to the stored file. The APK downloads from storage at full
   speed. This needs a real always-on server (Render / Railway / Fly.io or a
   VPS) + a storage bucket — **Vercel hobby cannot do this** (60 s function
   limit, no persistent disk). This is the correct architecture for
   "all logic on the server, APK frontend-only".
2. **Extract on the phone.** The APK runs yt-dlp (or NewPipe-style
   extraction) on-device, so the URL's IP matches the phone and downloads run
   at full speed. This is how Seal / NewPipe / YTDLnis work. It moves
   extraction logic to the phone — against the stated plan, but it is the
   standard working design.
3. **Parallel range-request downloads in the APK.** The throttle is
   per-connection; opening several parallel range requests against the same
   direct URL often defeats it. Fragile, may break without warning, and still
   needs the merge step on-device.

**Do not ship the APK with design "call /api/info, then download the URL"
without testing a full video download on a real phone first.**

## 7. Vercel limits the APK must respect

- **60 s function timeout (hobby plan).** `/api/info` is ~2 s; huge playlists
  can take 30 s+. File bytes must never flow through the API.
- **No FFmpeg on Vercel.** No merging, no MP3 conversion server-side.
- **No persistent disk.** Nothing is stored between calls.
- **Cold starts:** first call after idle can take a few extra seconds
  (yt-dlp import). Show a loading state.

## 8. Repo analysis (whole-repo summary)

Repo `harshpatil110/YTDWN`, 10 commits (Jun–Sep 2026), ~2,900 lines of Python.
Desktop Tkinter app (Windows), dark "Stitch" UI, yt-dlp engine, FFmpeg merge.

- `main.py` (14 lines) — Tkinter entrypoint.
- `ui/app_ui.py` (1,217 lines) — full UI: single-video + playlist modes,
  quality cards, playlist rows, progress, cancel, retry-failed, open-folder.
  Design tokens match `stitch_ui.html` (a static HTML mockup, not wired to
  the app).
- `core/downloader.py` — single-video engine: `fetch_streams`,
  `download_video` (progressive, or adaptive video+audio + FFmpeg merge),
  `download_mp3`, 3-attempt retries with backoff, user-friendly error
  classification (private / age-restricted / 403 / 429 / bot / SABR / PoToken).
- `core/playlist_manager.py` (762 lines) — playlist extraction (flat),
  sequential queue, quality presets (Best, 2160p–360p, Audio Only; default
  720p), download archive (`download_archive.txt`, skips already-downloaded),
  resume state JSON, cancel, retry-failed.
- `core/models.py` — dataclasses/enums + quality presets.
- `core/helpers.py` — filename sanitising, default path
  `~/Downloads/YouTube`, logging to `.../YouTube/logs/ytdwn.log`.
- `core/ffmpeg_utils.py` — FFmpeg locate/merge (`-c:v copy -c:a aac`) /
  MP3 convert (`libmp3lame -q:a 0`).
- `ytdwn.py` — **legacy CLI, effectively dead**: uses `pytubefix`, which is
  NOT in `requirements.txt` (fresh install → `ModuleNotFoundError`); hardcodes
  `C:\Users\harsh\Downloads\YouTube`; MP3 choice prints "Only video mode
  enabled". The real engine is `core/` + yt-dlp.
- `requirements.txt` — `yt-dlp>=2026.8.0` + `fastapi` (fastapi added for this API).
- **Issues found:** no `.gitignore` (fixed — added, covers `__pycache__`,
  `.claude/`, logs); 6 compiled `.pyc` files committed under
  `core/__pycache__` + `ui/__pycache__`; README clone URL still says
  `yourusername`; MIT badge but no `LICENSE` file; `helpers.safe_get_stream_info`
  is dead pytube-era code; `PlaylistState_` has a stray trailing underscore
  in its name (cosmetic); no tests / CI.
- **Server-safety note:** `core/` cannot run on Vercel as-is —
  `Downloader.__init__` raises if FFmpeg is missing, and it writes to local
  disk + Windows paths. That is why the API (`app/main.py`) is a separate,
  self-contained yt-dlp layer instead of importing `core/`.

## 9. For the AI IDE — APK build notes

- Base URL: `https://ytdwn-api.vercel.app` (hardcode as default; keep it
  configurable in settings).
- HTTP client: follow redirects on `/api/download`; set a generous timeout
  (30 s) for `/api/playlist`.
- Screens: URL input → loading → video details + quality list → download
  progress → done; playlist screen with per-item checkboxes, quality picker,
  select-all/deselect-all, cancel, retry-failed (mirror the desktop UI in
  `ui/app_ui.py`).
- Merging on-device: FFmpeg Kit (mobile-ffmpeg), command
  `ffmpeg -y -i video.mp4 -i audio.m4a -c:v copy -c:a aac out.mp4`.
- Download manager: use Android `DownloadManager` or OkHttp with resume;
  filenames from the `title` in `/api/info`, sanitised
  (strip `\/:*?"<>|`).
- Handle URL expiry: if a download fails with 403/expired, re-call
  `/api/info` for a fresh URL instead of showing a generic error.
- Test on a real phone, on mobile data and Wi-Fi, with a full-length video
  before calling the download flow done (§6).

## 10. Links

- Backend: https://ytdwn-api.vercel.app
- Repo: https://github.com/harshpatil110/YTDWN
- Vercel project: `ytdwn-api` (team `harshpatil110s-projects`)
- API code: `app/main.py` in the repo.
