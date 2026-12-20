# -*- coding: utf-8 -*-
"""Прогон: скачать чат -> найти моменты -> (модули 2-4: нарезка, субтитры, отправка)."""
from config import CLIP_BEFORE_SEC, CLIP_AFTER_SEC, MIN_CLIP_GAP_SEC, MAX_CLIPS_PER_STREAM
from chat_analyzer import parse_chat, find_spikes
from downloader import download_chat
import json, sys

def pick_timestamps(spikes: list[dict]) -> list[dict]:
    """Отбираем лучшие непересекающиеся моменты."""
    clips = []
    for s in spikes:
        start = max(0, s["t"] - CLIP_BEFORE_SEC)
        end = s["t"] + CLIP_AFTER_SEC
        if any(not (end < c["start"] - MIN_CLIP_GAP_SEC or start > c["end"] + MIN_CLIP_GAP_SEC) for c in clips):
            continue
        clips.append({"start": start, "end": end, "weight": s["weight"]})
        if len(clips) >= MAX_CLIPS_PER_STREAM:
            break
    return clips

def run_pipeline(vod: str):
    """Полный цикл обработки одного стрима (пока: чат + таймкоды)."""
    chat = download_chat(vod)
    if not chat:
        print("Чат не скачался"); return
    spikes = find_spikes(parse_chat(chat))
    clips = pick_timestamps(spikes)
    json.dump(clips, open("clips.json", "w"), ensure_ascii=False, indent=2)
    print(f"Найдено моментов: {len(clips)}")
    for c in clips:
        print(f"  {c['start']}s - {c['end']}s (вес {c['weight']})")
    # TODO модуль 2: whisper-расшифровка + уточнение моментов
    # TODO модуль 3: ffmpeg-нарезка + субтитры-караоке
    # TODO модуль 4: раскладка + uploader.send_clip(...)

if __name__ == "__main__":
    run_pipeline(sys.argv[1])
