# -*- coding: utf-8 -*-
"""Анализ чата: ищем всплески сообщений и реакции."""
import json, collections
from config import TRIGGER_WORDS, SPIKE_FACTOR, WINDOW_SEC

def parse_chat(chat_file: str) -> list[dict]:
    """Парсит live_chat.json -> [{t, text}] (t в секундах от начала стрима)."""
    events = []
    with open(chat_file, encoding="utf-8") as f:
        for line in f:
            try:
                j = json.loads(line)
            except json.JSONDecodeError:
                continue
            action = j.get("replayChatItemAction", {})
            ts = int(action.get("videoOffsetTimeMsec", 0)) // 1000
            for item in action.get("actions", []):
                msg = (item.get("addChatItemAction", {})
                           .get("item", {})
                           .get("liveChatTextMessageRenderer", {}))
                text = "".join(r.get("text", "")
                               for r in msg.get("message", {}).get("runs", []))
                if text:
                    events.append({"t": ts, "text": text.lower()})
    return events

def find_spikes(events: list[dict]) -> list[dict]:
    """Возвращает окна с аномально высокой активностью + 'вес' момента."""
    if not events:
        return []
    counts = collections.Counter(e["t"] // WINDOW_SEC for e in events)
    avg = sum(counts.values()) / max(len(counts), 1)
    spikes = []
    for win, n in counts.items():
        if avg > 0 and n >= avg * SPIKE_FACTOR and n >= 5:
            t0, t1 = win * WINDOW_SEC, (win + 1) * WINDOW_SEC
            msgs = [e for e in events if t0 <= e["t"] < t1]
            trig = sum(1 for m in msgs if any(w in m["text"] for w in TRIGGER_WORDS))
            spikes.append({"t": t0, "msgs": n, "triggers": trig,
                           "weight": n + trig * 3})  # триггеры важнее
    return sorted(spikes, key=lambda s: -s["weight"])
