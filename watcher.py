# -*- coding: utf-8 -*-
"""Автослежка по расписанию: каналы Twitch из config.py."""
import json, os
from config import STREAMERS
from main import process_twitch_channel

STATE_FILE = "state.json"

def load_state():
    return json.load(open(STATE_FILE)) if os.path.exists(STATE_FILE) else {"done": []}

def save_state(st):
    json.dump(st, open(STATE_FILE, "w"))

if __name__ == "__main__":
    st = load_state()
    for ch in STREAMERS:
        if "twitch.tv" not in ch:
            continue
        try:
            process_twitch_channel(ch)
        except Exception as e:
            print(f"Ошибка по {ch}: {e}")
    save_state(st)
    print("Слежка завершена")
