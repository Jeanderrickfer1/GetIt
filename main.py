import base64
import os
import re
import shutil
import tempfile
from typing import List, Optional
from fastapi import FastAPI, HTTPException, Query
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, StreamingResponse
from pydantic import BaseModel
import yt_dlp

app = FastAPI(title="GetIt yt-dlp API", version="2.3.5")

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_methods=["*"],
    allow_headers=["*"],
)

URL_REGEX = re.compile(r"^https?://", re.IGNORECASE)


class MediaQueryReq(BaseModel):
    query: str
    limit: int = 6


class DownloadReq(BaseModel):
    url: str
    quality: str = "1080p"  # "1080p", "720p", "mp3"
    title: Optional[str] = None


def is_url(value: str) -> bool:
    return bool(URL_REGEX.match(value.strip()))


def _is_valid_netscape_cookies(content: str) -> bool:
    cleaned = content.strip()
    if not cleaned:
        return False
    has_header = "# Netscape HTTP Cookie File" in cleaned or "# HTTP Cookie File" in cleaned
    has_tab_line = any(
        not line.strip().startswith("#") and len(line.split("\t")) >= 7
        for line in cleaned.splitlines()
        if line.strip()
    )
    return has_header or has_tab_line


def get_active_cookies_file() -> str:
    env_path = os.environ.get("YTDLP_COOKIES_FILE", "").strip()
    if env_path and os.path.isfile(env_path):
        try:
            with open(env_path, "r", encoding="utf-8", errors="ignore") as f:
                if _is_valid_netscape_cookies(f.read()):
                    return env_path
        except Exception:
            pass

    cookies_b64 = os.environ.get("YTDLP_COOKIES_B64", "").strip()
    cookies_text = os.environ.get("YTDLP_COOKIES_TEXT", "").strip()

    content = ""
    if cookies_b64:
        try:
            content = base64.b64decode(cookies_b64).decode("utf-8", errors="ignore")
        except Exception:
            content = ""
    elif cookies_text:
        content = cookies_text

    if _is_valid_netscape_cookies(content):
        target_path = os.path.join(tempfile.gettempdir(), "getit_youtube_cookies.txt")
        with open(target_path, "w", encoding="utf-8") as f:
            f.write(content.strip() + "\n")
        return target_path

    return ""


def base_yt_opts(use_cookies: bool = True) -> dict:
    opts = {
        "quiet": True,
        "no_warnings": True,
        "noplaylist": True,
    }
    if use_cookies:
        cookies_path = get_active_cookies_file()
        if cookies_path and os.path.isfile(cookies_path):
            opts["cookiefile"] = cookies_path
    return opts


def fallback_format_for_quality(quality: str) -> str:
    if quality == "mp3":
        return "bestaudio/best/worst"
    if quality == "720p":
        return "best[height<=720]/bestvideo[height<=720]+bestaudio/best/worst"
    return "best[height<=1080]/bestvideo[height<=1080]+bestaudio/best/worst"


def run_with_multi_fallback(url: str, opts: dict, download: bool, quality: Optional[str] = None):
    has_cookiefile = bool(opts.get("cookiefile"))
    strategies = []

    strategies.append((dict(opts), None))

    opts_clients = dict(opts)
    opts_clients["extractor_args"] = {"youtube": {"player_client": ["web", "mweb", "android"]}}
    strategies.append((opts_clients, None))

    if download and quality:
        opts_fmt = dict(opts)
        opts_fmt.pop("extractor_args", None)
        opts_fmt["format"] = fallback_format_for_quality(quality)
        strategies.append((opts_fmt, None))

    if has_cookiefile:
        opts_nocookie = dict(opts)
        opts_nocookie.pop("cookiefile", None)
        opts_nocookie.pop("extractor_args", None)
        if download and quality:
            opts_nocookie["format"] = "bestaudio/best/worst" if quality == "mp3" else "best/worst"
        strategies.append((opts_nocookie, None))

    last_exc = None
    for candidate_opts, _ in strategies:
        try:
            with yt_dlp.YoutubeDL(candidate_opts) as ydl:
                info = ydl.extract_info(url, download=download)
                return ydl, info
        except Exception as exc:
            last_exc = exc
            continue

    raise last_exc


def format_duration(seconds: Optional[int]) -> str:
    if not seconds or seconds <= 0:
        return "Live / Inconnu"
    mins, secs = divmod(int(seconds), 60)
    hours, mins = divmod(mins, 60)
    if hours > 0:
        return f"{hours}:{mins:02d}:{secs:02d}"
    return f"{mins}:{secs:02d}"


def relevance_score(query: str, title: str, uploader: str, duration: Optional[int], music_mode: bool = False) -> float:
    q_tokens = [t for t in re.findall(r"\w+", query.lower()) if len(t) > 1]
    haystack = f"{title} {uploader}".lower()
    title_low = title.lower()

    score = 0.0
    if query.lower().strip() in title_low:
        score += 35.0
    for tok in q_tokens:
        if tok in title_low:
            score += 14.0
        elif tok in haystack:
            score += 7.0

    if music_mode and duration:
        if duration > 900:
            score -= 25.0
        elif 60 <= duration <= 540:
            score += 10.0

    return round(score, 1)


def serialize_entry(entry: dict, query: str = "", music_mode: bool = False) -> dict:
    title = entry.get("title") or query or "Média GetIt"
    uploader = entry.get("uploader") or entry.get("channel") or "Créateur inconnu"
    duration = entry.get("duration")
    webpage_url = entry.get("webpage_url") or entry.get("url") or ""

    thumbnails = entry.get("thumbnails") or []
    thumb = entry.get("thumbnail") or ""
    if not thumb and thumbnails:
        thumb = thumbnails[-1].get("url", "")

    return {
        "id": entry.get("id") or webpage_url,
        "title": title,
        "uploader": uploader,
        "duration": duration,
        "duration_label": format_duration(duration),
        "thumbnail": thumb,
        "webpage_url": webpage_url,
        "extractor": entry.get("extractor_key") or "Web",
        "relevance": relevance_score(query, title, uploader, duration, music_mode=music_mode) if query else 100.0,
    }


def search_entries(query: str, limit: int = 6, music_mode: bool = False) -> List[dict]:
    clean_q = query.strip()
    if not clean_q:
        raise HTTPException(status_code=400, detail="Veuillez entrer un lien ou un mot-clé.")

    safe_limit = max(1, min(int(limit), 12))
    search_query = f"{clean_q} official audio" if music_mode else clean_q
    target = f"ytsearch{safe_limit}:{search_query}"

    opts = base_yt_opts(use_cookies=True)
    opts.update({
        "extract_flat": True,
        "skip_download": True,
        "ignoreerrors": True,
    })

    try:
        _, info = run_with_multi_fallback(target, opts, download=False)
        raw_entries = info.get("entries") if isinstance(info, dict) else None
        if not raw_entries:
            return []

        items = []
        for e in raw_entries:
            if not e or not e.get("title"):
                continue
            vid_id = e.get("id")
            url = e.get("webpage_url") or e.get("url") or (f"https://www.youtube.com/watch?v={vid_id}" if vid_id else "")
            if not url:
                continue
            entry_copy = dict(e)
            entry_copy["webpage_url"] = url
            items.append(serialize_entry(entry_copy, query=clean_q, music_mode=music_mode))

        items.sort(key=lambda x: x["relevance"], reverse=True)
        return items
    except yt_dlp.utils.DownloadError as exc:
        raise HTTPException(status_code=400, detail=f"Recherche impossible : {exc}")
    except Exception as exc:
        raise HTTPException(status_code=500, detail=f"Erreur serveur : {exc}")


def build_ydl_opts(quality: str, out_tmpl: str, convert_mp3: bool = True) -> dict:
    opts = base_yt_opts(use_cookies=True)
    opts["outtmpl"] = out_tmpl

    if quality == "mp3":
        opts["format"] = "bestaudio/best"
        if convert_mp3:
            opts["postprocessors"] = [{
                "key": "FFmpegExtractAudio",
                "preferredcodec": "mp3",
                "preferredquality": "128",
            }]
    elif quality == "720p":
        opts.update({
            "format": "best[height<=720]/bestvideo[height<=720]+bestaudio/best",
            "merge_output_format": "mp4",
        })
    else:
        opts.update({
            "format": "best[height<=1080]/bestvideo[height<=1080]+bestaudio/best",
            "merge_output_format": "mp4",
        })
    return opts


def _pick_audio_file(tmp_dir: str):
    if not os.path.isdir(tmp_dir):
        return None, "audio/mpeg", []
    created = [
        os.path.join(tmp_dir, f)
        for f in os.listdir(tmp_dir)
        if os.path.isfile(os.path.join(tmp_dir, f)) and os.path.getsize(os.path.join(tmp_dir, f)) > 0
    ]
    if not created:
        return None, "audio/mpeg", []

    mp3s = [p for p in created if p.lower().endswith(".mp3")]
    if mp3s:
        return mp3s[0], "audio/mpeg", created

    raws = [p for p in created if p.lower().endswith((".m4a", ".webm", ".opus", ".ogg", ".aac", ".mp4"))]
    target = raws[0] if raws else created[0]
    ext = os.path.splitext(target)[1].lower()
    mime = {
        ".m4a": "audio/mp4",
        ".mp4": "audio/mp4",
        ".aac": "audio/aac",
        ".webm": "audio/webm",
        ".opus": "audio/ogg",
        ".ogg": "audio/ogg",
    }.get(ext, "application/octet-stream")
    return target, mime, created


@app.get("/health")
def health_check():
    cookies_path = get_active_cookies_file()
    return {
        "status": "ok",
        "service": "GetIt yt-dlp API",
        "yt_dlp_version": yt_dlp.version.__version__,
        "cookies_loaded": bool(cookies_path and os.path.isfile(cookies_path)),
    }


@app.post("/api/info")
def media_info(req: MediaQueryReq):
    raw = req.query.strip()
    if not raw:
        raise HTTPException(status_code=400, detail="Collez un lien ou saisissez un titre de vidéo.")

    if is_url(raw):
        opts = base_yt_opts(use_cookies=True)
        try:
            _, data = run_with_multi_fallback(raw, opts, download=False)
            item = serialize_entry(data, query=raw, music_mode=False)
            return {
                "mode": "url",
                "title": item["title"],
                "thumbnail": item["thumbnail"],
                "extractor": item["extractor"],
                "duration_label": item["duration_label"],
                "webpage_url": item["webpage_url"],
                "results": [item],
            }
        except Exception as exc:
            raise HTTPException(status_code=400, detail=f"Extraction impossible : {exc}")

    results = search_entries(raw, limit=req.limit, music_mode=False)
    if not results:
        raise HTTPException(status_code=404, detail="Aucune vidéo correspondante trouvée.")
    top = results[0]
    return {
        "mode": "search",
        "title": top["title"],
        "thumbnail": top["thumbnail"],
        "extractor": top["extractor"],
        "duration_label": top["duration_label"],
        "webpage_url": top["webpage_url"],
        "results": results,
    }


@app.post("/api/download")
def download_media(req: DownloadReq):
    target_url = req.url.strip()
    if not is_url(target_url):
        matches = search_entries(target_url, limit=1, music_mode=(req.quality == "mp3"))
        if not matches:
            raise HTTPException(status_code=404, detail="Média introuvable.")
        target_url = matches[0]["webpage_url"]

    tmp_dir = tempfile.mkdtemp(prefix="getit_")
    out_tmpl = os.path.join(tmp_dir, "media.%(ext)s")
    opts = build_ydl_opts(req.quality, out_tmpl, convert_mp3=(req.quality == "mp3"))

    try:
        ydl, info = run_with_multi_fallback(target_url, opts, download=True, quality=req.quality)
        if req.quality == "mp3":
            filepath, _, created_files = _pick_audio_file(tmp_dir)
            safe_name = re.sub(r'[\\/*?:"<>|]+', "_", (req.title or info.get("title") or "audio"))[:65] + ".mp3"
        else:
            filepath = ydl.prepare_filename(info)
            if not os.path.exists(filepath):
                mp4_fallback = os.path.join(tmp_dir, "media.mp4")
                filepath = mp4_fallback if os.path.exists(mp4_fallback) else filepath
            created_files = []
            safe_name = os.path.basename(filepath)

        if not filepath or not os.path.exists(filepath):
            shutil.rmtree(tmp_dir, ignore_errors=True)
            raise HTTPException(
                status_code=500,
                detail=f"Fichier généré introuvable (fichiers: {[os.path.basename(x) for x in created_files]}).",
            )

        return FileResponse(
            path=filepath,
            filename=safe_name,
            media_type="application/octet-stream",
        )
    except HTTPException:
        raise
    except Exception as exc:
        shutil.rmtree(tmp_dir, ignore_errors=True)
        raise HTTPException(status_code=400, detail=f"Échec du téléchargement : {exc}")


@app.get("/api/stream-video")
def stream_video(q: str = Query(..., min_length=1)):
    target = q.strip() if is_url(q) else None
    if not target:
        matches = search_entries(q, limit=1, music_mode=False)
        if not matches:
            raise HTTPException(status_code=404, detail="Vidéo introuvable.")
        target = matches[0]["webpage_url"]

    tmp_dir = tempfile.mkdtemp(prefix="getit_vstream_")
    out_tmpl = os.path.join(tmp_dir, "video.%(ext)s")
    opts = build_ydl_opts("720p", out_tmpl, convert_mp3=False)

    try:
        ydl, info = run_with_multi_fallback(target, opts, download=True, quality="720p")
        filepath = ydl.prepare_filename(info)
        if not os.path.exists(filepath):
            mp4_fallback = os.path.join(tmp_dir, "video.mp4")
            filepath = mp4_fallback if os.path.exists(mp4_fallback) else filepath
        if not os.path.exists(filepath):
            shutil.rmtree(tmp_dir, ignore_errors=True)
            raise HTTPException(status_code=500, detail="Flux vidéo indisponible.")

        def iter_video():
            try:
                with open(filepath, "rb") as f:
                    while chunk := f.read(65536):
                        yield chunk
            finally:
                shutil.rmtree(tmp_dir, ignore_errors=True)

        return StreamingResponse(iter_video(), media_type="video/mp4")
    except HTTPException:
        raise
    except Exception as exc:
        shutil.rmtree(tmp_dir, ignore_errors=True)
        raise HTTPException(status_code=400, detail=f"Erreur lecture vidéo : {exc}")


@app.post("/api/search-music")
def search_music(req: MediaQueryReq):
    results = search_entries(req.query, limit=req.limit, music_mode=True)
    return {"query": req.query.strip(), "results": results}


@app.get("/api/audio-url")
def get_audio_url(q: str = Query(..., min_length=1)):
    target = q.strip() if is_url(q) else None
    if not target:
        matches = search_entries(q, limit=1, music_mode=True)
        if not matches:
            raise HTTPException(status_code=404, detail="Chanson introuvable.")
        target = matches[0]["webpage_url"]

    opts = base_yt_opts(use_cookies=True)
    opts.update({
        "format": "bestaudio[ext=m4a]/bestaudio[ext=mp3]/bestaudio/best",
        "skip_download": True,
    })

    try:
        _, info = run_with_multi_fallback(target, opts, download=False, quality="mp3")
        if isinstance(info, dict) and info.get("entries"):
            info = info["entries"][0]

        direct_url = info.get("url") if isinstance(info, dict) else None
        if not direct_url:
            raise HTTPException(status_code=404, detail="URL audio directe introuvable.")

        return {
            "url": direct_url,
            "title": info.get("title") or q,
            "uploader": info.get("uploader") or info.get("channel") or "Créateur",
            "ext": info.get("ext") or "audio",
        }
    except HTTPException:
        raise
    except Exception as exc:
        raise HTTPException(status_code=400, detail=f"Extraction URL audio impossible : {exc}")


@app.get("/api/stream-mp3")
def stream_mp3(q: str = Query(..., min_length=1)):
    target = q.strip() if is_url(q) else None
    if not target:
        matches = search_entries(q, limit=1, music_mode=True)
        if not matches:
            raise HTTPException(status_code=404, detail="Chanson introuvable.")
        target = matches[0]["webpage_url"]

    tmp_dir = tempfile.mkdtemp(prefix="getit_stream_")
    out_tmpl = os.path.join(tmp_dir, "audio.%(ext)s")
    opts = build_ydl_opts("mp3", out_tmpl, convert_mp3=False)

    try:
        run_with_multi_fallback(target, opts, download=True, quality="mp3")
        media_path, media_type, created_files = _pick_audio_file(tmp_dir)
        if not media_path or not os.path.exists(media_path):
            shutil.rmtree(tmp_dir, ignore_errors=True)
            raise HTTPException(
                status_code=500,
                detail=f"Flux audio indisponible (fichiers: {[os.path.basename(x) for x in created_files]}).",
            )

        def iter_audio():
            try:
                with open(media_path, "rb") as f:
                    while chunk := f.read(65536):
                        yield chunk
            finally:
                shutil.rmtree(tmp_dir, ignore_errors=True)

        return StreamingResponse(iter_audio(), media_type=media_type)
    except HTTPException:
        raise
    except Exception as exc:
        shutil.rmtree(tmp_dir, ignore_errors=True)
        raise HTTPException(status_code=400, detail=f"Erreur lecture audio : {exc}")


@app.post("/api/download-mp3")
def download_mp3(req: MediaQueryReq):
    target = req.query.strip() if is_url(req.query) else None
    if not target:
        matches = search_entries(req.query, limit=1, music_mode=True)
        if not matches:
            raise HTTPException(status_code=404, detail="Chanson introuvable.")
        target = matches[0]["webpage_url"]

    tmp_dir = tempfile.mkdtemp(prefix="getit_mp3_")
    out_tmpl = os.path.join(tmp_dir, "track.%(ext)s")
    opts = build_ydl_opts("mp3", out_tmpl, convert_mp3=True)

    try:
        _, info = run_with_multi_fallback(target, opts, download=True, quality="mp3")
        mp3_path, _, created_files = _pick_audio_file(tmp_dir)
        if not mp3_path or not os.path.exists(mp3_path):
            shutil.rmtree(tmp_dir, ignore_errors=True)
            raise HTTPException(
                status_code=500,
                detail=f"Fichier MP3 introuvable (fichiers: {[os.path.basename(x) for x in created_files]}).",
            )

        ext = os.path.splitext(mp3_path)[1] or ".mp3"
        title_clean = re.sub(r'[\\/*?:"<>|]+', "_", (info.get("title") or req.query or "audio")).strip()[:65]
        return FileResponse(
            path=mp3_path,
            filename=f"{title_clean}{ext}",
            media_type="audio/mpeg" if ext.lower() == ".mp3" else "application/octet-stream",
        )
    except HTTPException:
        raise
    except Exception as exc:
        shutil.rmtree(tmp_dir, ignore_errors=True)
        raise HTTPException(status_code=400, detail=f"Échec téléchargement MP3 : {exc}")
