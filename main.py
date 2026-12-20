# -*- coding: utf-8 -*-
"""Роутер: принимает ссылки (через запятую/пробел), раздаёт задачи."""
import sys, os
from audio_analyzer import find_moments_audio
from cutter import cut_clips
from live import get_stream_url, process_live

def is_channel(url: str) -> bool:
    return any(k in url for k in ("@", "/channel/", "/c/", "/videos", "/streams"))

def process_video(vod: str):
    """Обычное видео или VOD: аудио-детект -> нарезка."""
    print(f"=== Видео: {vod} ===")
    clips = find_moments_audio(vod, model_size="base")
    if not clips:
        print("Моментов не найдено"); return
    print(f"Найдено моментов: {len(clips)}")
    cut_clips(vod, clips)

def process_channel(ch: str):
    """Канал: если в эфире — ловим live, иначе последний VOD."""
    print(f"=== Канал: {ch} ===")
    if get_stream_url(ch):
        print("В эфире! Live-режим.")
        process_live(ch)
    else:
        print("Не в эфире. Беру последний VOD.")
        from watcher import latest_vods
        vods = latest_vods(ch)
        if vods:
            process_video(vods[0])

def run_pipeline(targets: str):
    for t in targets.replace(",", " ").split():
        t = t.strip()
        if not t:
            continue
        try:
            if is_channel(t):
                process_channel(t)
            else:
                process_video(t)
        except Exception as e:
            print(f"Ошибка по {t}: {e}")

if __name__ == "__main__":
    run_pipeline(sys.argv[1])
