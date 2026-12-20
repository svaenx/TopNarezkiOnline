# -*- coding: utf-8 -*-
"""Скачивание: аудио дорожки стрима/VOD и URL прямого эфира (Twitch)."""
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
