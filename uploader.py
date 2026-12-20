# -*- coding: utf-8 -*-
"""Отправка готовых клипов в Telegram через бота."""
import os, requests

BOT_TOKEN = os.environ.get("TELEGRAM_BOT_TOKEN")   # секрет из GitHub
CHAT_ID   = os.environ.get("TELEGRAM_CHAT_ID")     # твой chat id

def send_clip(path: str, caption: str = "") -> bool:
    if not BOT_TOKEN or not CHAT_ID:
        print("Не заданы TELEGRAM_BOT_TOKEN / TELEGRAM_CHAT_ID"); return False
    with open(path, "rb") as f:
        r = requests.post(
            f"https://api.telegram.org/bot{BOT_TOKEN}/sendVideo",
            data={"chat_id": CHAT_ID, "caption": caption[:1024],
                  "supports_streaming": True},
            files={"video": f}, timeout=300)
    ok = r.status_code == 200
    print(("Отправлено: " if ok else "Ошибка отправки: ") + path)
    return ok
