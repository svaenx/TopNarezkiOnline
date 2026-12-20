# -*- coding: utf-8 -*-
"""Получение live-потока и чата стрима через yt-dlp."""
import subprocess, json, os, glob

def get_live_url(channel_url: str) -> str | None:
    """Возвращает прямой URL потока (m3u8), если стример сейчас в эфире."""
    r = subprocess.run(
        ["yt-dlp", "-g", "--no-playlist", channel_url],
        capture_output=True, text=True, timeout=120)
    url = r.stdout.strip().splitlines()
    return url[0] if url else None

def is_live(channel_url: str) -> bool:
    return get_live_url(channel_url) is not None

def download_chat(vod_url: str, out_dir: str = "work") -> str | None:
    """Качает replay чата VODа в json. Работает и для закончившихся стримов."""
    os.makedirs(out_dir, exist_ok=True)
    subprocess.run([
        "yt-dlp", "--skip-download", "--write-subs",
        "--sub-langs", "live_chat", "--no-playlist",
        "-o", os.path.join(out_dir, "chat"), vod_url],
        capture_output=True, text=True, timeout=600)
    files = glob.glob(os.path.join(out_dir, "chat.*.live_chat.json"))
    return files[0] if files else None
