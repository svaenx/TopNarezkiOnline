# -*- coding: utf-8 -*-
"""Автослежка по расписанию: каналы Twitch из config.py и subscriptions.json.

Обработанные VODы запоминаются в state.json (done) — чтобы каждые 6 часов
не нарезать один и тот же стрим заново. state.json и clips.json коммитятся
workflow-ом обратно в репозиторий, поэтому дедупликация и сайт работают
и между запусками.

Чтобы уложиться в лимит задачи (6 часов), watcher обрабатывает каналы
по очереди и останавливается по тайм-бюджету: кто не успел — нарезается
в следующем запуске (порядок не меняется, ничего не теряется).
"""
import json, os, time
from config import STREAMERS
from main import process_twitch_channel

STATE_FILE = "state.json"
KEEP_DONE = 300   # сколько последних обработанных VODов помнить
TIME_BUDGET_MIN = float(os.environ.get("CLIP_TIME_BUDGET_MIN", "260"))  # минут на прогон

def load_state():
    if os.path.exists(STATE_FILE):
        try:
            return json.load(open(STATE_FILE))
        except Exception:
            pass
    return {"done": []}

def save_state(st):
    json.dump(st, open(STATE_FILE, "w"), ensure_ascii=False)

def all_channels() -> list:
    """config.STREAMERS + Twitch-каналы из subscriptions.json (сайт может менять)."""
    out = list(STREAMERS)
    try:
        subs = json.load(open("subscriptions.json"))
        for c in (subs.get("channels") or []) + (subs.get("auto_channels") or []):
            if "twitch.tv" in str(c):
                out.append(str(c).strip())
    except Exception:
        pass
    seen, uniq = set(), []
    for c in out:
        if c and c not in seen:
            seen.add(c); uniq.append(c)
    return uniq

if __name__ == "__main__":
    st = load_state()
    done = st.setdefault("done", [])
    started = time.time()
    processed = 0
    for ch in all_channels():
        if time.time() - started > TIME_BUDGET_MIN * 60 and processed > 0:
            print(f"Тайм-бюджет {TIME_BUDGET_MIN:.0f} мин исчерпан — "
                  f"остальные каналы нарежутся в следующем запуске")
            break
        try:
            vod = process_twitch_channel(ch, skip_vods=tuple(done))
            if vod:
                done.append(vod)
                del done[:-KEEP_DONE]
                processed += 1
                save_state(st)
        except Exception as e:
            print(f"Ошибка по {ch}: {e}")
    save_state(st)
    print(f"Слежка завершена: обработано VODов за прогон: {processed}")
