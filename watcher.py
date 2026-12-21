# -*- coding: utf-8 -*-
"""Автослежка по расписанию: каналы Twitch из config.py.

Обработанные VODы запоминаются в state.json (done) — чтобы каждые 6 часов
не нарезать один и тот же стрим заново. state.json коммитится workflow-ом
обратно в репозиторий, поэтому дедупликация работает и между запусками.
"""
import json, os
from config import STREAMERS
from main import process_twitch_channel

STATE_FILE = "state.json"
KEEP_DONE = 300   # сколько последних обработанных VODов помнить

def load_state():
    if os.path.exists(STATE_FILE):
        try:
            return json.load(open(STATE_FILE))
        except Exception:
            pass
    return {"done": []}

def save_state(st):
    json.dump(st, open(STATE_FILE, "w"), ensure_ascii=False)

if __name__ == "__main__":
    st = load_state()
    done = st.setdefault("done", [])
    for ch in STREAMERS:
        if "twitch.tv" not in ch:
            continue
        try:
            vod = process_twitch_channel(ch, skip_vods=tuple(done))
            if vod:
                done.append(vod)
                del done[:-KEEP_DONE]
                save_state(st)
        except Exception as e:
            print(f"Ошибка по {ch}: {e}")
    save_state(st)
    print("Слежка завершена")
