# -*- coding: utf-8 -*-
"""Слежка по расписанию: проверяет всех стримеров из config.py."""
import subprocess, json, os
from config import STREAMERS
from main import process_channel

STATE_FILE = "state.json"

def load_state():
    return json.load(open(STATE_FILE)) if os.path.exists(STATE_FILE) else {"done": []}

def save_state(st):
    json.dump(st, open(STATE_FILE, "w"))

def latest_vods(channel_url: str) -> list[str]:
    r = subprocess.run(
        ["yt-dlp", "--flat-playlist", "--print", "%(id)s", "--playlist-end", "3",
         channel_url + "/videos"],
        capture_output=True, text=True, timeout=120)
    return ["https://youtu.be/" + i for i in r.stdout.split() if i]

if __name__ == "__main__":
    st = load_state()
    for ch in STREAMERS:
        try:
            process_channel(ch)
        except Exception as e:
            print(f"Ошибка по {ch}: {e}")
    save_state(st)
    print("Слежка завершена")
