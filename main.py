import os
import tempfile
from fastapi import FastAPI, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse
from pydantic import BaseModel, HttpUrl
import yt_dlp

app = FastAPI(title="GetIt yt-dlp API")

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_methods=["*"],
    allow_headers=["*"],
)


class VideoReq(BaseModel):
    url: HttpUrl
    quality: str = "1080p"


def get_opts(quality: str, out_tmpl: str) -> dict:
    opts = {"outtmpl": out_tmpl, "noplaylist": True, "quiet": True, "no_warnings": True}
    if quality == "mp3":
        opts.update({
            "format": "bestaudio/best",
            "postprocessors": [{"key": "FFmpegExtractAudio", "preferredcodec": "mp3", "preferredquality": "320"}],
        })
    elif quality == "720p":
        opts.update({"format": "bv*[height<=720]+ba/b[height<=720]/b", "merge_output_format": "mp4"})
    else:
        opts.update({"format": "bv*[height<=1080]+ba/b[height<=1080]/b", "merge_output_format": "mp4"})
    return opts


@app.post("/api/info")
def info(req: VideoReq):
    try:
        with yt_dlp.YoutubeDL({"quiet": True, "noplaylist": True}) as ydl:
            data = ydl.extract_info(str(req.url), download=False)
            return {
                "title": data.get("title"),
                "thumbnail": data.get("thumbnail"),
                "extractor": data.get("extractor_key"),
            }
    except Exception as exc:
        raise HTTPException(status_code=400, detail=str(exc))


@app.post("/api/download")
def download(req: VideoReq):
    tmp = tempfile.mkdtemp(prefix="getit_")
    out_tmpl = os.path.join(tmp, "%(title).60s.%(ext)s")
    try:
        with yt_dlp.YoutubeDL(get_opts(req.quality, out_tmpl)) as ydl:
            data = ydl.extract_info(str(req.url), download=True)
            path = ydl.prepare_filename(data)
            if req.quality == "mp3":
                path = os.path.splitext(path)[0] + ".mp3"
            return FileResponse(path=path, filename=os.path.basename(path), media_type="application/octet-stream")
    except Exception as exc:
        raise HTTPException(status_code=400, detail=str(exc))
