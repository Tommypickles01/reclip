import os
import uuid
import glob
import tempfile
import threading
import yt_dlp
from flask import Flask, request, jsonify, send_file, render_template

_base = os.environ.get("RECLIP_BASE_DIR", os.path.dirname(os.path.abspath(__file__)))
_app_dir = os.environ.get("RECLIP_APP_DIR", os.path.dirname(os.path.abspath(__file__)))
app = Flask(__name__, template_folder=os.path.join(_base, "templates"), static_folder=os.path.join(_base, "static"))
DOWNLOAD_DIR = os.path.join(_app_dir, "downloads")
os.makedirs(DOWNLOAD_DIR, exist_ok=True)

jobs = {}

# Load YouTube cookies from environment variable (set YOUTUBE_COOKIES in Railway)
_COOKIES_FILE = None
_cookies_env = os.environ.get("YOUTUBE_COOKIES", "").strip()
if _cookies_env:
    _tmp = tempfile.NamedTemporaryFile(mode="w", suffix=".txt", delete=False)
    _tmp.write(_cookies_env)
    _tmp.close()
    _COOKIES_FILE = _tmp.name

# Errors that indicate YouTube bot-detection — worth retrying with browser cookies
_BOT_ERRORS = (
    "page needs to be reloaded",
    "access denied",
    "sign in to confirm",
    "not a bot",
    "sign in",
    "bot",
    "confirm your age",
    "http error 403",
)

# Errors from missing/inaccessible browser — skip to next browser
_COOKIE_ERRORS = (
    "could not find",
    "cookies database",
    "no such file",
    "unable to load",
    "failed to decrypt",
)

YDL_BASE = {
    "noplaylist": True,
    "quiet": True,
    "extractor_args": {
        "youtube": {
            "player_client": ["tv_embedded", "android", "web_creator"],
            "player_skip": ["webpage", "configs"],
        }
    },
    **({"cookiefile": _COOKIES_FILE} if _COOKIES_FILE else {}),
}

_BROWSERS = ["chrome", "edge", "firefox", "brave"]


def _is_bot_error(e):
    return any(msg in str(e).lower() for msg in _BOT_ERRORS)


def _is_cookie_error(e):
    return any(msg in str(e).lower() for msg in _COOKIE_ERRORS)


def _extract_info(opts, url):
    """extract_info with automatic browser-cookie fallback on bot detection."""
    first_error = None
    try:
        with yt_dlp.YoutubeDL(opts) as ydl:
            return ydl.extract_info(url, download=False)
    except Exception as e:
        if not _is_bot_error(e):
            raise
        first_error = e
    for browser in _BROWSERS:
        try:
            with yt_dlp.YoutubeDL({**opts, "cookiesfrombrowser": (browser,)}) as ydl:
                return ydl.extract_info(url, download=False)
        except Exception as e:
            if _is_bot_error(e) or _is_cookie_error(e):
                continue
            raise
    raise first_error or Exception("YouTube is blocking the request. Try again later.")


def _download(opts, url):
    """ydl.download with automatic browser-cookie fallback on bot detection."""
    first_error = None
    try:
        with yt_dlp.YoutubeDL(opts) as ydl:
            ydl.download([url])
        return
    except Exception as e:
        if not _is_bot_error(e):
            raise
        first_error = e
    for browser in _BROWSERS:
        try:
            with yt_dlp.YoutubeDL({**opts, "cookiesfrombrowser": (browser,)}) as ydl:
                ydl.download([url])
            return
        except Exception as e:
            if _is_bot_error(e) or _is_cookie_error(e):
                continue
            raise
    raise first_error or Exception("YouTube is blocking the request. Try again later.")


def run_download(job_id, url, format_choice, format_id):
    job = jobs[job_id]
    out_template = os.path.join(DOWNLOAD_DIR, f"{job_id}.%(ext)s")

    if format_choice == "audio":
        ydl_opts = {
            **YDL_BASE,
            "format": "bestaudio/best",
            "outtmpl": out_template,
            "postprocessors": [{"key": "FFmpegExtractAudio", "preferredcodec": "mp3"}],
        }
    else:
        # Prefer the chosen format; fall back to best merged mp4, then best overall
        fmt = f"{format_id}+bestaudio/best[ext=mp4]/best" if format_id else "best[ext=mp4]/best"
        ydl_opts = {
            **YDL_BASE,
            "format": fmt,
            "outtmpl": out_template,
            "merge_output_format": "mp4",
        }

    try:
        _download(ydl_opts, url)

        files = glob.glob(os.path.join(DOWNLOAD_DIR, f"{job_id}.*"))
        if not files:
            job["status"] = "error"
            job["error"] = "Download completed but no file was found"
            return

        if format_choice == "audio":
            target = [f for f in files if f.endswith(".mp3")]
            chosen = target[0] if target else files[0]
        else:
            target = [f for f in files if f.endswith(".mp4")]
            chosen = target[0] if target else files[0]

        for f in files:
            if f != chosen:
                try:
                    os.remove(f)
                except OSError:
                    pass

        job["status"] = "done"
        job["file"] = chosen
        ext = os.path.splitext(chosen)[1]
        title = job.get("title", "").strip()
        if title:
            safe_title = "".join(c for c in title if c not in r'\/:*?"<>|').strip()[:20].strip()
            job["filename"] = f"{safe_title}{ext}" if safe_title else os.path.basename(chosen)
        else:
            job["filename"] = os.path.basename(chosen)
    except Exception as e:
        job["status"] = "error"
        job["error"] = str(e)


@app.route("/")
def index():
    return render_template("index.html")


@app.route("/api/info", methods=["POST"])
def get_info():
    data = request.json
    url = data.get("url", "").strip()
    if not url:
        return jsonify({"error": "No URL provided"}), 400

    ydl_opts = {**YDL_BASE}
    try:
        info = _extract_info(ydl_opts, url)

        # Build quality options — prefer pre-merged formats (both video+audio)
        best_by_height = {}
        for f in info.get("formats", []):
            height = f.get("height")
            has_video = f.get("vcodec", "none") not in ("none", None)
            has_audio = f.get("acodec", "none") not in ("none", None)
            if height and has_video and has_audio:
                tbr = f.get("tbr") or 0
                if height not in best_by_height or tbr > (best_by_height[height].get("tbr") or 0):
                    best_by_height[height] = f

        formats = []
        for height, f in best_by_height.items():
            formats.append({
                "id": f["format_id"],
                "label": f"{height}p",
                "height": height,
            })
        formats.sort(key=lambda x: x["height"], reverse=True)

        return jsonify({
            "title": info.get("title", ""),
            "thumbnail": info.get("thumbnail", ""),
            "duration": info.get("duration"),
            "uploader": info.get("uploader", ""),
            "formats": formats,
        })
    except Exception as e:
        return jsonify({"error": str(e)}), 400


@app.route("/api/download", methods=["POST"])
def start_download():
    data = request.json
    url = data.get("url", "").strip()
    format_choice = data.get("format", "video")
    format_id = data.get("format_id")
    title = data.get("title", "")

    if not url:
        return jsonify({"error": "No URL provided"}), 400

    job_id = uuid.uuid4().hex[:10]
    jobs[job_id] = {"status": "downloading", "url": url, "title": title}

    thread = threading.Thread(target=run_download, args=(job_id, url, format_choice, format_id))
    thread.daemon = True
    thread.start()

    return jsonify({"job_id": job_id})


@app.route("/api/status/<job_id>")
def check_status(job_id):
    job = jobs.get(job_id)
    if not job:
        return jsonify({"error": "Job not found"}), 404
    return jsonify({
        "status": job["status"],
        "error": job.get("error"),
        "filename": job.get("filename"),
    })


@app.route("/api/file/<job_id>")
def download_file(job_id):
    job = jobs.get(job_id)
    if not job or job["status"] != "done":
        return jsonify({"error": "File not ready"}), 404
    return send_file(job["file"], as_attachment=True, download_name=job["filename"])


if __name__ == "__main__":
    port = int(os.environ.get("PORT", 8899))
    host = os.environ.get("HOST", "127.0.0.1")
    app.run(host=host, port=port)
