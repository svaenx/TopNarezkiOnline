# -*- coding: utf-8 -*-
"""Слежка: проверяет стримеров из config.py, обрабатывает свежие стримы."""
import subprocess, json, os, sys
from config import STREAMERS
from main import run_pipeline

STATE_FILE = "state.json"  # запоминаем, какие стримы уже обработаны

def load_state():
    return json.load(open(STATE_FILE)) if os.path.exists(STATE_FILE) else {"done": []}

def save_state(st):
    json.dump(st, open(STATE_FILE, "w"))

def latest_vods(channel_url: str) -> list[str]:
    """Последние видео канала (yt-dlp flat playlist)."""
    r = subprocess.run(
        ["yt-dlp", "--flat-playlist", "--print", "%(id)s", "--playlist-end", "3",
         channel_url + "/videos"],
        capture_output=True, text=True, timeout=120)
    return ["https://youtu.be/" + i for i in r.stdout.split() if i]

if __name__ == "__main__":
    st = load_state()
    new = 0
    for ch in STREAMERS:
        for vod in latest_vods(ch):
            if vod in st["done"]:
                continue
            print("Новый стрим:", vod)
            try:
                run_pipeline(vod)
            except Exception as e:
                print("Ошибка обработки:", e)
            st["done"].append(vod)
            new += 1
            save_state(st)   # сохраняем прогресс даже при падении
    print(f"Обработано новых стримов: {new}")
