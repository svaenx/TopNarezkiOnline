# -*- coding: utf-8 -*-
"""Настройки нарезальщика Twitch."""

# Стримеры за которыми следим (каналы Twitch, автослежка раз в 6 часов).
# Список можно также править в subscriptions.json (сайт умеет его менять) —
# watcher объединяет оба источника.
STREAMERS = [
    "https://www.twitch.tv/honeymad",
    "https://www.twitch.tv/strogo",
    "https://www.twitch.tv/recrent",
    "https://www.twitch.tv/t2x2",
    "https://www.twitch.tv/bratishkinoff",
    "https://www.twitch.tv/skywhywalker",
    "https://www.twitch.tv/leb1ga",
    "https://www.twitch.tv/sasavot",
    "https://www.twitch.tv/dmitry_lixxx",
    "https://www.twitch.tv/blackufa",
    "https://www.twitch.tv/leva2k",
    "https://www.twitch.tv/melharucos",
    "https://www.twitch.tv/zloyn",
    "https://www.twitch.tv/chopperinho",
    "https://www.twitch.tv/dunduk",
    "https://www.twitch.tv/alohadancetv",
    "https://www.twitch.tv/shiishak",
    "https://www.twitch.tv/ghostik",
]

# Слова/эмоуты в чате, усиливающие "вес" момента
TRIGGER_WORDS = [
    # смех
    "лол", "лолл", "лул", "лулв", "кек", "кекв", "кеkw", "ахах", "аха",
    "ахаха", "ахахах", "ахахаха", "азаза", "аза", "хех", "хи-хи", "хихи",
    "хах", "хаха", "ыыы", "ыы", "ору", "ор", "оруул", "умер", "поседел",
    # реакции
    "втф", "втфф", "втфк", "ого", "огоо", "жесть", "жестянка", "кринж",
    "кринжанул", "пиздец", "пздц", "пздц", "пипец", "ппц", "обосрался",
    "ахуеть", "ахренеть", "обалдеть", "обосраться", "краш", "фейл",
    # эмоуты и сленг
    "pog", "пог", "поггерс", "poggers", "omegalul", "омегалул", "monka",
    "монка", "sadge", "садж", "гигачад", "gigachad", "база", "базированно",
    "базар", "имба", "имбов", "скуф", "бумер", "зумер", "брух", "bruh",
    "ф", "f", "rip", "рип", "мегалул", "сигма", "пук", "хехе", "дед",
    "брат", "отец", "батя", "легенда", "легендарно", "респект", "уважаю",
    "гл", "hf", "гг", "gg", "wp", "го", "поехали",
    # конфликт/ор
    "бан", "банн", "таймаут", "мут", "разбан", "моды", "модер", "кик",
    "соси", "дно", "тильт", "тильтанул", "рак", "нууб", "нуб",
]

SPIKE_FACTOR = 3.0
WINDOW_SEC = 10
CLIP_BEFORE_SEC = 30
CLIP_AFTER_SEC = 40
MIN_CLIP_GAP_SEC = 60
MAX_CLIPS_PER_STREAM = 10

# Не резать стримеров, у которых сейчас в эфире меньше этого онлайна.
# Проверяется в live-режиме; для VODов (стрим уже прошёл) фильтр не применить.
MIN_VIEWERS = 5000

# Субтитры (subtitle_FIXED.py): караоке по словам, белый текст с жёлтой заливкой.
SUBTITLES = True
SUBS_STYLE = "tiktok"     # tiktok (караоке) / peakcut / classic
SUBS_FONTSIZE = 64        # размер шрифта на канвасе 1080x1920
SUBS_CENSOR = True        # маскировать маты звёздочками — безопаснее для TikTok

# Telegram: готовые клипы приходят прямо в чат (нужны GitHub-секреты
# TELEGRAM_BOT_TOKEN и TELEGRAM_CHAT_ID, иначе просто пропускается).
TELEGRAM_SEND = True

# Публикация на сайт (GitHub Releases + clips.json) — сайт на Pages показывает
# свежие клипы сам. Требует GH_TOKEN в окружении (в Actions есть по умолчанию).
SITE_PUBLISH = True

# ntfy: мгновенный пуш на телефон с клипом во вложении. Установи бесплатное
# приложение ntfy (App Store) → «Подписаться на топик» → введи NTFY_TOPIC.
NTFY_SEND = True
NTFY_TOPIC = "topnarezki-600a2beb79eedf26"

PROFANITY = [
    "блядь", "блять", "бля", "пиздец", "пизда", "пизд", "ебать", "ебан",
    "ебал", "ебло", "нахуй", "нахуя", "хуй", "хуя", "хуйня", "сука",
    "суки", "пидор", "пидр", "уеб", "уебище", "заеб", "заебал", "долбо",
    "долбоеб", "мудил", "мудак", "шлюх", "шалав", "тварь", "гнида",
    "ублюдок", "мразь", "дебил", "идиот",
]
