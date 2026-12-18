"""NovaGrab API: the small server the NovaGrab web page talks to.

POST /  {action:"info", url}                       -> title, thumbnail, author, duration, formats, audio, subtitles
POST /  {action:"download", url, format}           -> {file}   format: "720" | "mp3" | "sub:en"
POST /  {action:"feedback", rating, message, page} -> {ok:true}
GET  /files/<name>                                 -> the prepared file

Environment variables (all optional):
  ALLOWED_ORIGIN  your website address, e.g. https://mysite.netlify.app  (default: any site)
  MAX_MINUTES     longest video allowed, default 60
  MAX_MB          biggest file allowed, default 500
  MAX_JOBS        downloads at the same time, default 2
  COOKIES_FILE    path to a cookies.txt, helps when a platform asks to confirm you are not a bot
"""
import os, re, time, uuid, json, glob, threading
from urllib.parse import urlparse
from flask import Flask, request, jsonify, send_from_directory, abort
from flask_cors import CORS
import yt_dlp

app = Flask(__name__)
CORS(app, origins=[o.strip() for o in os.environ.get("ALLOWED_ORIGIN", "*").split(",")])

OUT = os.environ.get("OUT_DIR", "/tmp/novagrab")
os.makedirs(OUT, exist_ok=True)
MAX_MIN = int(os.environ.get("MAX_MINUTES", "60"))
MAX_MB = int(os.environ.get("MAX_MB", "500"))
JOBS = threading.BoundedSemaphore(int(os.environ.get("MAX_JOBS", "2")))
TTL = 15 * 60
HOSTS = re.compile(r"(^|\.)(youtube\.com|youtu\.be|tiktok\.com|instagram\.com|facebook\.com|fb\.watch|twitter\.com|x\.com|pinterest\.[a-z.]+|pin\.it)$", re.I)
BASE = {"quiet": True, "no_warnings": True, "noplaylist": True, "socket_timeout": 20}
if os.path.exists(os.environ.get("COOKIES_FILE", "")):
    BASE["cookiefile"] = os.environ["COOKIES_FILE"]

hits = {}


class Err(Exception):
    def __init__(self, msg, code=400):
        super().__init__(msg)
        self.code = code


def allowed(url):
    try:
        u = urlparse(url)
    except Exception:
        return False
    return u.scheme in ("http", "https") and bool(u.hostname) and bool(HOSTS.search(u.hostname))


def limited(ip):
    now = time.time()
    q = [t for t in hits.get(ip, []) if now - t < 60]
    q.append(now)
    hits[ip] = q
    return len(q) > 20


def cleanup():
    now = time.time()
    for f in glob.glob(os.path.join(OUT, "*")):
        try:
            if now - os.path.getmtime(f) > TTL:
                os.remove(f)
        except OSError:
            pass


def size_text(b):
    return "%d MB" % max(1, round(b / 1048576)) if b else ""


def dur_text(s):
    s = int(s or 0)
    h, m, sec = s // 3600, s % 3600 // 60, s % 60
    return ("%d:%02d:%02d" % (h, m, sec)) if h else ("%d:%02d" % (m, sec))


def get_info(url):
    with yt_dlp.YoutubeDL({**BASE, "skip_download": True}) as y:
        d = y.extract_info(url, download=False)
    if d.get("entries"):
        d = next(iter(d["entries"]))
    dur = d.get("duration") or 0
    if dur > MAX_MIN * 60:
        raise Err("too_long")
    fmts = d.get("formats") or []
    audio = max([f.get("filesize") or f.get("filesize_approx") or 0 for f in fmts if f.get("vcodec") == "none"] or [0])
    best = {}
    for f in fmts:
        h = f.get("height")
        if not h or f.get("vcodec") in (None, "none"):
            continue
        best[h] = max(best.get(h, 0), f.get("filesize") or f.get("filesize_approx") or 0)
    subs = []
    for lang, items in (d.get("subtitles") or {}).items():
        if lang.startswith("live_chat"):
            continue
        subs.append({"lang": lang, "name": (items[0].get("name") if items else None) or lang})
    return {
        "title": d.get("title") or "Video",
        "thumbnail": d.get("thumbnail") or "",
        "author": d.get("uploader") or d.get("channel") or "",
        "duration": dur_text(dur) if dur else "",
        "formats": [{"height": h, "size": size_text(s + audio) if s else ""} for h, s in sorted(best.items())],
        "audio": {"size": size_text(dur * 24000)},
        "subtitles": subs[:8],
    }


def make_file(url, fmt):
    uid = uuid.uuid4().hex[:12]
    opts = {**BASE, "outtmpl": os.path.join(OUT, uid + ".%(ext)s"), "max_filesize": MAX_MB * 1048576}
    if fmt == "mp3":
        opts.update(format="bestaudio/best", postprocessors=[{"key": "FFmpegExtractAudio", "preferredcodec": "mp3", "preferredquality": "192"}])
    elif fmt.startswith("sub:"):
        lang = re.sub(r"[^\w-]", "", fmt[4:])
        opts.update(skip_download=True, writesubtitles=True, subtitleslangs=[lang], subtitlesformat="srt/vtt/best",
                    postprocessors=[{"key": "FFmpegSubtitlesConvertor", "format": "srt"}])
    elif fmt.isdigit():
        h = int(fmt)
        opts.update(format="bv*[height<=%d]+ba/b[height<=%d]/bv*+ba/b" % (h, h), merge_output_format="mp4", format_sort=["ext:mp4:m4a"])
    else:
        raise Err("bad_format")
    with yt_dlp.YoutubeDL(opts) as y:
        d = y.extract_info(url, download=True)
    if d.get("entries"):
        d = next(iter(d["entries"]))
    files = [f for f in glob.glob(os.path.join(OUT, uid + "*")) if not f.endswith(".part")]
    if not files:
        raise Err("no_file")
    name = os.path.basename(files[0])
    title = re.sub(r"[^\w\- ]", "", d.get("title") or "video").strip()[:60] or "video"
    return "%s/files/%s?n=%s" % (request.host_url.rstrip("/"), name, title.replace(" ", "-"))


@app.get("/")
def home():
    return jsonify(ok=True, name="NovaGrab API")


@app.get("/files/<name>")
def files(name):
    if not re.fullmatch(r"[0-9a-f]{12}[\w.\-]*", name):
        abort(404)
    ext = os.path.splitext(name)[1] or ".mp4"
    nice = re.sub(r"[^\w\-]", "", request.args.get("n", "video"))[:60] or "video"
    return send_from_directory(OUT, name, as_attachment=True, download_name=nice + ext)


@app.post("/")
def api():
    ip = (request.headers.get("X-Forwarded-For", request.remote_addr) or "").split(",")[0].strip()
    if limited(ip):
        return jsonify(error="slow_down"), 429
    cleanup()
    b = request.get_json(silent=True) or {}
    act = b.get("action")
    try:
        if act == "feedback":
            r = int(b.get("rating", 0))
            if not 1 <= r <= 5:
                raise Err("bad_rating")
            with open(os.path.join(OUT, "feedback.jsonl"), "a", encoding="utf-8") as fh:
                fh.write(json.dumps({"t": time.time(), "rating": r, "message": str(b.get("message", ""))[:1000], "page": str(b.get("page", ""))[:60]}, ensure_ascii=False) + "\n")
            print("FEEDBACK", r, str(b.get("message", ""))[:200], flush=True)
            return jsonify(ok=True)
        url = str(b.get("url", ""))
        if not allowed(url):
            raise Err("bad_url")
        if act == "info":
            return jsonify(get_info(url))
        if act == "download":
            if not JOBS.acquire(blocking=False):
                return jsonify(error="busy"), 429
            try:
                return jsonify(file=make_file(url, str(b.get("format", ""))))
            finally:
                JOBS.release()
        raise Err("bad_action")
    except Err as e:
        return jsonify(error=str(e)), e.code
    except Exception as e:
        print("ERROR", repr(e)[:300], flush=True)
        return jsonify(error="failed"), 502
