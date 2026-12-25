# -*- coding: utf-8 -*-
"""Публикация готовых клипов: GitHub Releases + clips.json + ntfy.

Что делает publish_clips():
1. Для каждого клипа: превью (ffmpeg), размер, подпись из распознанной речи.
2. Заливает mp4 в Release с тегом "auto" (создаёт при первом запуске).
3. Дописывает карточки в clips.json (новые сверху), старые подрезает.
4. Обновляет meta.channels (кто в эфире, зрители, название стрима) по GQL.
5. Пушит последний клип в ntfy (телефон получает уведомление с видео).
6. Удаляет самые старые ассеты Release, чтобы репозиторий не разрастался.

Всё максимально устойчиво: любая сетевая ошибка не ломает нарезку — клипы
всё равно остаются в артефактах workflow, а попытка повторится в следующий раз.
"""
import base64
import calendar
import datetime as _dt
import json
import os
import re
import subprocess
import time

import requests

from config import NTFY_SEND, NTFY_TOPIC, SITE_PUBLISH, MAX_CLIPS_PER_STREAM, TRIGGER_WORDS

REPO = os.environ.get("GITHUB_REPOSITORY", "svaenx/TopNarezkiOnline")
TOKEN = os.environ.get("GH_TOKEN") or os.environ.get("GITHUB_TOKEN") or ""
API = "https://api.github.com"
RELEASE_TAG = "auto"
# Карточки сайта играют/качают из ветки cdn через raw.githubusercontent.com
# (CORS:* и inline-воспроизведение), а не из Releases (attachment + без CORS).
RAW_BASE = f"https://raw.githubusercontent.com/{REPO}/cdn"
KEEP_ASSETS = 60          # сколько последних клипов хранить в Release
KEEP_IN_JSON = 40         # сколько карточек держать в clips.json
NTFY_MAX_BYTES = 14 * 1024 * 1024   # безопасный размер вложения ntfy

def _h(extra: dict | None = None) -> dict:
    h = {"Accept": "application/vnd.github+json"}
    if TOKEN:
        h["Authorization"] = f"Bearer {TOKEN}"
    return dict(h or {}, **(extra or {}))

# ---------- превью и подпись ----------

def _real_duration(path: str) -> float:
    try:
        r = subprocess.run(["ffprobe", "-v", "error", "-show_entries",
                            "format=duration", "-of", "default=nw=1:nk=1", path],
                           capture_output=True, text=True, timeout=30)
        return float(r.stdout.strip())
    except Exception:
        return 0.0

def make_thumb(path: str, duration: float) -> str:
    """Кадр из середины клипа -> data:image/jpeg;base64,... (для карточки)."""
    try:
        real = _real_duration(path)
        at = max(0.5, min(float(duration) * 0.4, real * 0.9)) if real > 0 else 0.5
        out = path + ".thumb.jpg"
        cmd = ["ffmpeg", "-hide_banner", "-loglevel", "error",
               "-ss", f"{at:.2f}", "-i", path, "-frames:v", "1",
               "-vf", "scale=270:-2,format=yuvj420p", "-q:v", "7", "-y", out]
        subprocess.run(cmd, check=True, timeout=60)
        if not os.path.exists(out) or os.path.getsize(out) < 500:
            subprocess.run(cmd[0:2] + cmd[7:], check=True, timeout=60)
        b = open(out, "rb").read()
        os.remove(out)
        return "data:image/jpeg;base64," + base64.b64encode(b).decode()
    except Exception as e:
        print(f"thumb {path}: {e}")
        return ""

def make_caption(cues_texts: list, display: str) -> str:
    """Первая осмысленная реплика клипа + ссылка на канал."""
    for t in cues_texts:
        t = (t or "").strip()
        if len(t) >= 12:
            return f"«{t[:110]}» — {display}"
    return f"Нарезка момента — {display}"

def _clean(word: str) -> str:
    return str(word).strip().strip(",.!?;:\"'«»").lower()

def cues_texts_from_words(words: list, w0: float, w1: float, limit: int = 4) -> list:
    """Грубые реплики клипа (по 3-5 слов) — для подписи карточки."""
    seq = [ _clean(w["word"]) for w in words
            if float(w["t1"]) >= w0 and float(w["t0"]) <= w1 and _clean(w["word"]) ]
    out, cur = [], []
    for wd in seq:
        cur.append(wd)
        if len(cur) >= 4 or wd.endswith(("!", "?")):
            out.append(" ".join(cur)); cur = []
        if len(out) >= limit:
            break
    if cur and len(out) < limit:
        out.append(" ".join(cur))
    return out

# ---------- GitHub Release ----------

def get_or_create_release() -> dict | None:
    try:
        r = requests.get(f"{API}/repos/{REPO}/releases/tags/{RELEASE_TAG}", headers=_h(), timeout=30)
        if r.status_code == 200:
            return r.json()
        if r.status_code != 404:
            print(f"release GET: HTTP {r.status_code}")
            return None
        r = requests.post(f"{API}/repos/{REPO}/releases", headers=_h(), timeout=30,
            json={"tag_name": RELEASE_TAG, "name": "Готовые клипы",
                  "body": "Автоматические нарезки. Свежие сверху на сайте.",
                  "draft": False, "prerelease": False})
        if r.status_code in (201, 200):
            return r.json()
        print(f"release POST: HTTP {r.status_code} {r.text[:200]}")
    except Exception as e:
        print(f"release: {e}")
    return None

def upload_asset(release: dict, path: str, name: str) -> str | None:
    """Заливает файл в Release, возвращает ссылку для скачивания."""
    try:
        url = release["upload_url"].split("{")[0] + f"?name={name}"
        r = requests.post(url, headers=_h({"Content-Type": "video/mp4"}),
                          data=open(path, "rb").read(), timeout=1800)
        if r.status_code == 201:
            return r.json().get("browser_download_url")
        # ассет уже есть (повторный прогон) — просто отдаём ссылку
        if r.status_code == 422:
            return f"https://github.com/{REPO}/releases/download/{RELEASE_TAG}/{name}"
        print(f"upload {name}: HTTP {r.status_code} {r.text[:200]}")
    except Exception as e:
        print(f"upload {name}: {e}")
    return None

def trim_release_assets(release: dict) -> None:
    """Оставляет в Release только KEEP_ASSETS свежих ассетов."""
    try:
        assets = release.get("assets") or []
        if len(assets) <= KEEP_ASSETS:
            return
        for a in sorted(assets, key=lambda x: x.get("created_at", ""))[:-KEEP_ASSETS]:
            requests.delete(f"{API}/repos/{REPO}/releases/assets/{a['id']}",
                            headers=_h(), timeout=60)
    except Exception as e:
        print(f"trim assets: {e}")

# ---------- clips.json ----------

def load_clips_json() -> dict:
    try:
        return json.load(open("clips.json"))
    except Exception:
        return {"updated": "", "meta": {"mode": "github", "channels": []}, "clips": []}

def save_clips_json(data: dict) -> None:
    json.dump(data, open("clips.json", "w"), ensure_ascii=False)

def build_clip_entry(path: str, clip: dict, words: list, channel: str,
                     display: str, title: str, url: str | None,
                     created: int | None = None) -> dict:
    size = os.path.getsize(path) if os.path.exists(path) else 0
    dur = max(0.0, float(clip.get("end", 0)) - float(clip.get("start", 0)))
    name = os.path.basename(path)
    created = int(created or time.time())
    cues = cues_texts_from_words(words, float(clip.get("start", 0)), float(clip.get("end", 0)))
    tags = [f"#{channel}", "#twitch", "#клипы", "#стрим"]
    # нейро-категория момента -> хэштег (#драки/#ссоры/#смех/#юмор/...)
    cat = str(clip.get("ai_cat") or "").strip()
    if cat and cat != "чат":
        tags.append("#" + cat)
    for t in clip.get("ai_tags") or []:
        t = str(t).strip()
        if t and t not in tags:
            tags.append("#" + t)
    tags += ["#хайп", "#fyp", "#рек"]
    if title:
        for pat, tg in GAME_TAGS:
            if re.search(pat, title.lower()):
                tags.append("#" + tg)
    # название карточки: нейро-название, если придумал, иначе название стрима
    card_title = str(clip.get("ai_title") or "").strip() or (title or "")
    return {
        "id": f"{created}_{channel}_{int(clip.get('start', 0))}",
        "file": name,
        "url": f"{RAW_BASE}/clips/{name}",
        # запасной источник — ассет Release (если файла нет в ветке cdn,
        # сайт переключится на него, а не покажет «не грузится»)
        "rel": url or "",
        "thumb": f"{RAW_BASE}/thumbs/{name.replace('.mp4', '.jpg')}",
        "size": size,
        "duration": round(dur, 1),
        "channel": channel,
        "display": display,
        "platform": "twitch",
        "title": card_title[:80],
        "score": (round(float(clip["ai_score10"]) * 10, 1)
                  if clip.get("ai_score10") is not None else float(clip.get("score", 0))),
        "raw_score": float(clip.get("score", 0)),
        "ai": {
            "engine": str(clip.get("ai_engine") or ""),
            "score": float(clip.get("ai_score10") or 0),
            "engagement": float(clip.get("ai_engagement") or 0),
            "reason": str(clip.get("ai_reason") or ""),
            "quote": str(clip.get("ai_quote") or ""),
            "reviewed": bool(clip.get("ai_reviewed")),
        },
        "hashtags": tags,
        "caption": make_caption(cues, display),
        "src": "",
        "start": int(clip.get("start", 0)),
        "created": created,
        "gh": True,
    }

GAME_TAGS = [
    ["gta|гта|grand theft", "gta5"],
    ["cs2|counter|кс2|ксго|контр", "cs2"],
    ["dota|дота", "dota2"],
    ["minecraft|майнкрафт", "майнкрафт"],
    ["valorant|валорант", "valorant"],
    ["rust| раст", "rust"],
    ["tarkov|тарков", "тарков"],
    ["stalker|сталкер", "сталкер"],
    ["world of warcraft| wow |вов", "wow"],
    ["марвел|marvel", "marvel"],
]

def add_entries(data: dict, entries: list) -> dict:
    seen = {c.get("id") for c in data.get("clips", [])}
    fresh = [e for e in entries if e["id"] not in seen]
    data["clips"] = (fresh + data.get("clips", []))[:KEEP_IN_JSON]
    data["updated"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    return data


def _feed_login(c) -> str:
    try:
        s = str(c.get("channel") or "").strip().lower()
        return s
    except Exception:
        return ""


def filter_feed_by_list(data: dict) -> dict:
    """СТРОГО по списку пользователя: в ленте сайта остаются только клипы
    каналов из subscriptions.json "channels" + config.STREAMERS.
    Клипы авто-каналов (ghostik, dunduk, alohadancetv, zloyn, …) вычищаются —
    «по моему списку строго должно быть»."""
    allowed = set()
    for c in subscriptions_channels():
        s = str(c).strip().lower()
        s = re.sub(r"^https?://(www\.)?twitch\.tv/", "", s).strip("/")
        if s:
            allowed.add(s)
    clips = data.get("clips", [])
    kept = [c for c in clips if _feed_login(c) in allowed
            and ((c.get("ai") or {}).get("reviewed")
                 or float(c.get("score") or 0) >= 10)]
    dropped = len(clips) - len(kept)
    if dropped:
        print(f"лента: убрано {dropped} клипов вне списка или без AI/с низким score")
    data["clips"] = kept
    return data


def update_ai_meta(path: str = "clips.json") -> None:
    """Записать остаток дневной квоты нейросети в clips.json -> meta.ai.
    Сайт показывает честное состояние: «осталось N из 50 запросов».
    Вызывается и при остановке нарезки (гейт квоты), и при публикации."""
    try:
        import ai_rank
        data = {}
        try:
            data = json.load(open(path)) or {}
        except Exception:
            return
        if not isinstance(data, dict) or "clips" not in data:
            return
        today = time.strftime("%Y-%m-%d", time.gmtime())
        daily = int(getattr(ai_rank, "_OR_LIMIT_REAL", ai_rank._OR_FREE_DAILY))
        # честные числа: сначала реальный счётчик OpenRouter, потом свой в state
        ork = os.environ.get("OPENROUTER_API_KEY", "").strip()
        real_used = ai_rank._or_usage_daily(ork) if ork else None
        if real_used is not None:
            used = int(real_used)
        else:
            b = ai_rank._budget_read()
            used = int(b.get("used") or 0) if b.get("date") == today else 0
        # момент сброса дневного лимита OpenRouter — полночь UTC.
        # Сайт показывает «сброс через ЧЧ:ММ:СС» по этому времени.
        now_utc = _dt.datetime.utcnow()
        reset_dt = (_dt.datetime(now_utc.year, now_utc.month, now_utc.day)
                    + _dt.timedelta(days=1))
        data.setdefault("meta", {})["ai"] = {
            "left": int(ai_rank.budget_left()),
            "daily": daily,
            "used": used,
            "date": today,
            "reset_ts": int(calendar.timegm(reset_dt.timetuple())),
            "reset_iso": reset_dt.strftime("%Y-%m-%dT%H:%M:%SZ"),
        }
        data["updated"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
        json.dump(data, open(path, "w"), ensure_ascii=False)
        print(f"meta.ai: осталось {data['meta']['ai']['left']} из "
              f"{data['meta']['ai']['daily']} запросов нейросети")
    except Exception as e:
        print(f"update_ai_meta: {e}")


def sync_channel_list(path: str = "clips.json") -> None:
    """Синхронизировать meta.channels со СТРОГИМ списком пользователя (без сети).

    Каналы вне списка исчезают из шапки сайта, у своих сохраняется последний
    live-статус до следующей публикации (refresh_channel_meta обновит).
    Вызывается в конце каждого прогона watcher'а."""
    try:
        data = json.load(open(path)) or {}
        if "clips" not in data:
            return
        names = []
        for c in subscriptions_channels():
            s = str(c).strip().lower()
            s = re.sub(r"^https?://(www\.)?twitch\.tv/", "", s).strip("/")
            if s and s not in names:
                names.append(s)
        cur = {c.get("name"): c for c in data.get("meta", {}).get("channels", [])}
        meta_ch = []
        for n in names:
            old = cur.get(n)
            if isinstance(old, dict):
                meta_ch.append(old)          # сохраняем live/viewers/title
            else:
                meta_ch.append({"name": n, "display": f"twitch.tv/{n}",
                                "platform": "twitch", "live": False,
                                "viewers": 0, "title": ""})
        dropped = len(data.get("meta", {}).get("channels", [])) - len(meta_ch)
        if dropped > 0:
            print(f"meta.channels: убрано {dropped} каналов вне списка")
        data.setdefault("meta", {})["channels"] = meta_ch
        json.dump(data, open(path, "w"), ensure_ascii=False)
    except Exception as e:
        print(f"sync_channel_list: {e}")

# ---------- каналы в meta ----------

def refresh_channel_meta(data: dict, channels: list) -> dict:
    """Кто в эфире / сколько зрителей / название стрима — для верхней ленты."""
    try:
        from chat_analyzer import stream_meta
        meta_ch = []
        for ch in channels:
            login = re.sub(r"^https?://(www\.)?twitch\.tv/", "", ch).strip("/").lower()
            if not login or "/" in login:
                continue
            try:
                st = stream_meta(login) or {}
            except Exception:
                st = {}
            meta_ch.append({"name": login, "display": f"twitch.tv/{login}",
                            "platform": "twitch", "live": bool(st.get("live")),
                            "viewers": int(st.get("viewers") or 0),
                            "title": st.get("title") or ""})
        if meta_ch:
            data.setdefault("meta", {})["mode"] = "github"
            data["meta"]["channels"] = meta_ch
    except Exception as e:
        print(f"channel meta: {e}")
    return data

def subscriptions_channels() -> list:
    """СТРОГО список пользователя: subscriptions.json "channels" (сайт может
    менять) + config.STREAMERS. auto_channels НЕ учитываются."""
    out = []
    try:
        subs = json.load(open("subscriptions.json"))
        out += [c for c in (subs.get("channels") or [])]
    except Exception:
        pass
    try:
        from config import STREAMERS
        out += list(STREAMERS)
    except Exception:
        pass
    seen, uniq = set(), []
    for c in out:
        c = str(c).strip()
        if c and c not in seen:
            seen.add(c); uniq.append(c)
    return uniq

# ---------- ntfy ----------

def _hdr(s: str) -> str:
    """HTTP-заголовки не умеют кириллицу (latin-1) — кодируем по RFC 2047
    (?utf-8?B?...?=), ntfy её разворачивает обратно в UTF-8."""
    s = str(s or "")
    try:
        s.encode("latin-1")
        return s
    except UnicodeEncodeError:
        b64 = base64.b64encode(s.encode("utf-8")).decode("ascii")
        return f"?utf-8?B?{b64}?="

def ntfy_push(path: str, caption: str) -> None:
    if not NTFY_SEND or not NTFY_TOPIC or not path:
        return
    try:
        if os.path.getsize(path) > NTFY_MAX_BYTES:
            # видео крупное — шлём текстовое уведомление
            requests.post(f"https://ntfy.sh/{NTFY_TOPIC}",
                          data=caption.encode("utf-8"), timeout=60,
                          headers={"Title": _hdr("Новый клип"),
                                   "Tags": "video"})
            return
        name = os.path.basename(path)
        try:
            name.encode("latin-1")
        except UnicodeEncodeError:
            name = name.encode("ascii", "ignore").decode() or "clip.mp4"
        r = requests.put(f"https://ntfy.sh/{NTFY_TOPIC}",
                         data=open(path, "rb").read(), timeout=600,
                         headers={"Filename": name,
                                  "Title": _hdr(caption[:150]),
                                  "Tags": "video",
                                  "Priority": "default"})
        print(f"ntfy: HTTP {r.status_code}")
    except Exception as e:
        print(f"ntfy: {e}")

# ---------- главный вход ----------

def publish_clips(paths: list, clips: list, words: list,
                  channel: str, title: str = "") -> None:
    """Всё сразу: Release, clips.json, ntfy. Ошибки не ломают нарезку."""
    if not SITE_PUBLISH or not paths:
        return
    try:
        display = f"twitch.tv/{channel}"
        release = get_or_create_release() if TOKEN else None
        entries = []
        for p, c in zip(paths, clips):
            created = int(time.time()) + len(entries)
            name = f"{created}_{channel}_{int(c.get('start', 0))}s.mp4"
            url = upload_asset(release, p, name) if release else None
            entries.append(build_clip_entry(p, c, words, channel, display,
                                            title, url, created))
        data = load_clips_json()
        data = add_entries(data, entries)
        data = filter_feed_by_list(data)
        data = refresh_channel_meta(data, subscriptions_channels())
        save_clips_json(data)          # сначала основное содержимое ленты
        update_ai_meta("clips.json")   # потом остаток квоты читает свежий файл
        print(f"clips.json: карточек всего {len(data['clips'])}")
        trim_release_assets(release) if release else None
        ntfy_push(paths[0], entries[0]["caption"] if entries else "Новый клип")
    except Exception as e:
        print(f"publish: {e}")
