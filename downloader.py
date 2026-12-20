# -*- coding: utf-8 -*-
"""Скачивание: аудио дорожки, URL эфира, список стримов канала."""
import subprocess, os
from yt import ytdlp, stream_url

WORK = "work"

def download_audio(url: str) -> str:
    """Качает звук в pcm 16kHz mono -> путь к файлу."""
    os.makedirs(WORK, exist_ok=True)
    raw = os.path.join(WORK, "audio.pcm")
    r = ytdlp(["-f", "ba", "--no-playlist",
               "-o", os.path.join(WORK, "src.%(ext)s"), url], timeout=5400)
    src = next((os.path.join(WORK, f) for f in os.listdir(WORK)
                if f.startswith("src.")), None)
    if not src:
        raise RuntimeError("аудио не скачалось: " + r.stderr[-300:])
    subprocess.run(["ffmpeg", "-hide_banner", "-loglevel", "error",
                    "-i", src, "-ac", "1", "-ar", "16000",
                    "-f", "s16le", "-y", raw], check=True)
    return raw

def live_url(channel_url: str) -> str | None:
    """URL потока, если канал сейчас в эфире."""
    return stream_url(channel_url)

def latest_twitch_vods(channel_url: str, count: int = 3) -> list[str]:
    """Последние VODы канала через yt-dlp (надёжнее ручных запросов)."""
    r = ytdlp(["--flat-playlist", "--print", "%(id)s",
               "--playlist-end", str(count), channel_url + "/videos"],
              timeout=120)
    return [f"https://www.twitch.tv/videos/{i}"
            for i in r.stdout.split() if i.isdigit()]
