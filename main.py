# -*- coding: utf-8 -*-
"""Полный прогон: аудио-детект моментов -> нарезка видео -> готовые клипы."""
import json, os, sys
from audio_analyzer import find_moments_audio
from cutter import cut_clips

def run_pipeline(vod: str):
    print("=== Этап 1: ищем моменты по звуку ===")
    clips = find_moments_audio(vod, model_size="base")  # base = быстро на CPU
    if not clips:
        print("Моментов не найдено"); return
    json.dump(clips, open("clips.json", "w"), ensure_ascii=False, indent=2)
    print(f"Найдено моментов: {len(clips)}")
    for c in clips:
        print(f"  {int(c['start'])}s - {int(c['end'])}s (скор {c['score']})")

    print("=== Этап 2: режем видео ===")
    paths = cut_clips(vod, clips)
    print("Готовые клипы:", paths)

if __name__ == "__main__":
    run_pipeline(sys.argv[1])
