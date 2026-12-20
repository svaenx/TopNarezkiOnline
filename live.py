# -*- coding: utf-8 -*-
"""Live-режим: поймать хвост прямого эфира, найти моменты, нарезать."""
import subprocess, os, time
import numpy as np
from audio_analyzer import volume_curve, find_volume_spikes, transcribe_words, \
    profanity_hits, score_moments, pick_clips, WORK

LIVE_WINDOW_MIN = 30   # сколько минут эфира брать для анализа

def get_stream_url(channel_url: str) -> str | None:
    r = subprocess.run(["yt-dlp", "-g", "--no-playlist", channel_url],
                       capture_output=True, text=True, timeout=120)
    urls = r.stdout.strip().splitlines()
    return urls[0] if urls else None

def record_live(channel_url: str, minutes: int = LIVE_WINDOW_MIN) -> str | None:
    """Пишет видео последних N минут эфира в файл (без перекодирования)."""
    m3u8 = get_stream_url(channel_url)
    if not m3u8:
        return None
    os.makedirs(WORK, exist_ok=True)
    path = os.path.join(WORK, "live.mp4")
    subprocess.run(["ffmpeg", "-hide_banner", "-loglevel", "error",
                    "-i", m3u8, "-t", str(minutes * 60),
                    "-c", "copy", "-y", path],
                   check=True, timeout=minutes * 60 + 300)
    return path

def process_live(channel_url: str) -> list[str]:
    """Полный live-цикл: записать хвост -> найти моменты -> нарезать."""
    from cutter import cut_file_clips
    print("Стример в эфире, записываю хвост...")
    path = record_live(channel_url)
    if not path:
        print("Не удалось записать эфир"); return []
    pcm = os.path.join(WORK, "live_audio.pcm")
    subprocess.run(["ffmpeg", "-hide_banner", "-loglevel", "error",
                      "-i", path, "-ac", "1", "-ar", "16000",
                      "-f", "s16le", "-y", pcm], check=True)
    rms = volume_curve(pcm)
    spikes = find_volume_spikes(rms)
    words = transcribe_words(pcm, model_size="base")
    hits = profanity_hits(words)
    clips = pick_clips(score_moments(spikes, hits))
    print(f"Live: моментов найдено: {len(clips)}")
    return cut_file_clips(path, clips)
