# -*- coding: utf-8 -*-
"""Нейро-редактор: смотрит ВЕСЬ стрим и решает, что резать.

Что видит нейросеть:
1. КАРТА всего стрима по минутам — чат, горячие слова категорий, громкость
   (крики), метки зрительских клипов. Целиком весь стрим, не только топы.
2. КАНДИДАТЫ — всплески чата/аудио с примерами сообщений.
3. КАДРЫ (если провайдер умеет зрение) — раскадровка всего стрима с таймкодами
   + крупные кадры возле каждого кандидата (stream_vision.py).

Вердикт: по каждому кандидату категория (драки/ссоры/шум/смех/чат/юмор/скучно),
keep, оценка 0-10, цепляющее русское название и хэштеги. Моменты с keep=false
или оценкой ниже AI_MIN_SCORE НЕ режутся (AI_STRICT в config.py) — нарезаются
ТОЛЬКО лучшие моменты по мнению нейросети. Дополнительно нейросеть может
выбрать до 3 моментов прямо с карты (extra), которых нет среди кандидатов.

Провайдеры (первый доступный побеждает, перебор до первого успеха):
1. GEMINI_API_KEY      — Google AI Studio, бесплатный ключ (aistudio.google.com),
                         gemini-2.0-flash: ~1500 запросов/день, зрение + 1M контекст.
2. OPENROUTER_API_KEY  — Kimi K2:free (текст) + gemini-2.0-flash-exp:free (зрение).
3. Pollinations        — без ключей (text.pollinations.ai), только текст;
                         у них бывают битые алиасы и лимит 1 ответ/45 c — если
                         починят, заработает сам, без ключей и VPN.
4. Без сети            — эвристика по ключевым словам (как раньше).

Важно: GitHub Models (бесплатная нейросеть через GITHUB_TOKEN) GitHub закрыл
30.07.2026 — больше не провайдер.

Раннеры GitHub Actions не в России — все эндпоинты доступны напрямую, VPN не нужен.
"""
import base64
import json
import os
import re
import time

import requests

from config import (MOMENT_CATEGORIES, CATEGORY_WEIGHTS, BORING_WORDS,
                    TRIGGER_WORDS, AI_MIN_SCORE)

CATS = list(MOMENT_CATEGORIES.keys()) + ["скучно"]
_TIMEOUT = 90
GEMINI_URL = ("https://generativelanguage.googleapis.com/v1beta/models/"
              "gemini-2.0-flash:generateContent")
LAST_ENGINE = None  # имя провайдера, если нейросеть реально ответила

# ---------- провайдеры ----------

def _providers() -> list:
    gem = os.environ.get("GEMINI_API_KEY", "").strip()
    ork = os.environ.get("OPENROUTER_API_KEY", "").strip()
    gh = (os.environ.get("GH_TOKEN") or os.environ.get("GITHUB_TOKEN") or "").strip()
    out = []
    if gem:
        out.append({"name": "gemini", "kind": "gemini", "url": GEMINI_URL,
                    "model": "gemini-2.0-flash", "key": gem, "vision": True})
    if ork:
        or_url = "https://openrouter.ai/api/v1/chat/completions"
        out.append({"name": "openrouter", "kind": "openai", "url": or_url,
                    "model": os.environ.get("OPENROUTER_MODEL",
                                            "moonshotai/kimi-k2:free"),
                    "key": ork, "vision": False})
        out.append({"name": "openrouter-vision", "kind": "openai", "url": or_url,
                    "model": os.environ.get("OPENROUTER_VISION_MODEL",
                                            "google/gemini-2.0-flash-exp:free"),
                    "key": ork, "vision": True})
    if gh:
        # GitHub Models закрыт GitHub'ом 30.07.2026 (эндпоинт отвечает заглушкой
        # "OK") — токен не используем; оставлен комментарий для истории.
        pass
    out.append({"name": "pollinations", "kind": "openai",
                "url": "https://text.pollinations.ai/openai",
                "model": "openai-fast", "key": "", "vision": False,
                "aliases": ["openai-fast", "openai", "gpt-4o-mini"]})
    return out


def _pick(vision: bool = False) -> dict | None:
    for p in _providers():
        if not vision or p["vision"]:
            return p
    return None


def available() -> str:
    return (_pick() or {}).get("name") or "эвристика"


def vision_available() -> bool:
    return _pick(vision=True) is not None

# ---------- эвристика (всегда доступна) ----------

def _heuristic(windows: list) -> list:
    out = []
    for w in windows:
        text = " ".join(w.get("top") or []).lower()
        cat, best = "", 0
        for c, words in MOMENT_CATEGORIES.items():
            n = sum(text.count(k) for k in words)
            if n > best:
                cat, best = c, n
        boring = sum(text.count(k) for k in BORING_WORDS)
        if boring > best or not best:
            cat = "скучно" if boring else ""
        score10 = min(10, round((w.get("score") or 0) / 8 + best * 0.6))
        out.append({"t": float(w.get("t") or 0), "cat": cat or "чат",
                    "title": "", "tags": [], "keep": cat != "скучно",
                    "score10": score10})
    return out

# ---------- парсинг ответов ----------

def _parse_any(text: str) -> tuple[list, list]:
    """Ответ LLM -> (verdicts, extra). Форматы: {"verdicts":[..],"extra":[..]}
    или старый голый массив."""
    text = re.sub(r"^```(json)?|```$", "", (text or "").strip(), flags=re.M).strip()
    mo = re.search(r"\{.*\}", text, re.S)
    ma = re.search(r"\[.*\]", text, re.S)
    # берём то, что начинается раньше: массив не должен «съедаться» объектом внутри
    if mo and ma:
        m = mo if mo.start() < ma.start() else ma
    else:
        m = mo or ma
    if not m:
        return [], []
    try:
        data = json.loads(m.group(0))
    except Exception:
        return [], []
    if isinstance(data, list):
        return [x for x in data if isinstance(x, dict)], []
    if isinstance(data, dict):
        v = [x for x in (data.get("verdicts") or []) if isinstance(x, dict)]
        e = [x for x in (data.get("extra") or []) if isinstance(x, dict)]
        return v, e
    return [], []


def _norm_tags(tags) -> list:
    out = []
    for t in (tags or [])[:4]:
        t = re.sub(r"[^\wа-яё\-]", "", str(t)).lower()
        if t:
            out.append(t)
    return out


def _norm_extras(extras: list, wins: list) -> list:
    """Extra-выборы нейросети с карты: чистые поля, до 3 шт, не дубли кандидатов."""
    out = []
    for x in extras or []:
        try:
            t = float(x.get("t") or -1)
        except Exception:
            continue
        if t < 0 or any(abs(t - float(w.get("t") or 0)) < 90 for w in wins):
            continue
        cat = str(x.get("cat") or "").lower()
        if cat not in CATS:
            cat = ""
        try:
            s10 = max(0, min(10, int(float(x.get("score", 5)))))
        except Exception:
            s10 = 5
        out.append({"t": t, "cat": cat or "чат", "score10": s10,
                    "title": str(x.get("title") or "")[:60],
                    "tags": _norm_tags(x.get("tags")), "keep": True})
        if len(out) >= 3:
            break
    return out

# ---------- промпты ----------

PROMPT = """Ты главный редактор нарезок стримов. Стрим «{title}» канала {channel}.
Ниже два блока:
1) КАРТА СТРИМА по минутам: t=сек начала минуты, chat=сообщений за минуту,
   hot=горячие слова категорий с суммарным весом, boring=скучные слова,
   loud=громкость относительно средней (2.0+ = кричат от эмоций), clip=1 если
   зрители нарезали здесь клип.
2) КАНДИДАТЫ — всплески чата/аудио с примерными сообщениями (score — вес всплеска).

Задача: найти ТОЛЬКО самые яркие моменты ({cats}). Момент скучный
(вкачка, фарм, тишина, рутина, афк) -> keep=false. score 0-10 — насколько
момент смешной/яркий/хайповый. Для КАЖДОГО кандидата i верни cat (одна из
{cats}), keep, score, title (цепляющее русское название до 45 символов, без
кавычек), tags (2-4 хэштега на русском без решётки). Если на карте минута
с большим chat/loud или clip=1, рядом с которой (±90 c) нет кандидата, добавь
её в extra (не более 3): {{"t": сек, "cat": "...", "score": 0-10, "title": "...",
"tags": ["..."]}}.
Отвечай ТОЛЬКО JSON без пояснений:
{{"verdicts":[{{"i":0,"cat":"...","keep":true,"score":7,"title":"...","tags":["..."]}}],
"extra":[{{"t":5400,"cat":"смех","score":8,"title":"...","tags":["..."]}}]}}

{body}"""

PROMPT_VISION = """Ты редактор нарезок стримов. Вот РАСКАДРОВКА ВСЕГО стрима
«{title}» канала {channel}: на каждом кадре подписан таймкод чч:мм:сс. Затем идут
КРУПНЫЕ кадры возле кандидатов — на каждом сверху подписано «candidate i» и время.
Проверь каждого кандидата ГЛАЗАМИ по его крупному кадру (и по раскадровке):
- keep=false, если кадры пустые: заставка, афк, статичный экран без событий;
- score 0-10: насколько момент яркий (движение, эмоции, драка, смех, хайп);
- можно поправить cat и title.
Кандидаты:
{body}
Отвечай ТОЛЬКО JSON без пояснений, перечисли ВСЕ кандидаты:
{{"verdicts":[{{"i":0,"keep":true,"score":7,"cat":"смех","title":"..."}}]}}"""

# ---------- тело запроса ----------

def _build_body(windows: list, stream_map: list, max_map_rows: int = 320) -> str:
    lines = []
    if stream_map:
        lines.append("КАРТА СТРИМА (по минутам):")
        for r in stream_map[:max_map_rows]:
            bits = [f"t={int(r['t'])}"]
            if r.get("chat"):
                bits.append(f"chat={r['chat']}")
            if r.get("hot"):
                bits.append("hot=" + ",".join(
                    f"{k}:{v:g}" for k, v in list(r["hot"].items())[:3]))
            if r.get("boring"):
                bits.append(f"boring={r['boring']}")
            if r.get("loud"):
                bits.append(f"loud={r['loud']}")
            if r.get("clip"):
                bits.append("clip=1")
            lines.append(" ".join(bits))
    lines.append(f"КАНДИДАТЫ ({len(windows)}):")
    for i, w in enumerate(windows):
        msgs = [re.sub(r"\s+", " ", str(m))[:70] for m in (w.get("top") or [])[:6]]
        lines.append(json.dumps({"i": i, "t": int(w.get("t") or 0),
                                 "score": round(float(w.get("score") or 0), 1),
                                 "chat": msgs}, ensure_ascii=False))
    return "\n".join(lines)

# ---------- вызовы LLM ----------

def _b64(path: str) -> str:
    with open(path, "rb") as fh:
        return base64.b64encode(fh.read()).decode()


def _ask_gemini(url: str, key: str, body: str, channel: str, title: str,
                images: list | None = None) -> str:
    parts: list = [{"text": body}]
    for p in (images or [])[:20]:
        parts.append({"inline_data": {"mime_type": "image/jpeg", "data": _b64(p)}})
    r = requests.post(f"{url}?key={key}", timeout=_TIMEOUT,
                      headers={"Content-Type": "application/json"}, json={
        "contents": [{"parts": parts}],
        "generationConfig": {"temperature": 0.3, "maxOutputTokens": 2400}})
    if r.status_code >= 400:
        raise RuntimeError(f"HTTP {r.status_code}: {r.text[:200]}")
    cparts = r.json()["candidates"][0]["content"]["parts"]
    return "".join(p.get("text", "") for p in cparts)


def _ask_openai_style(url: str, model: str, key: str, body: str,
                      channel: str, title: str, images: list | None = None,
                      aliases: list | None = None) -> str:
    """OpenAI-совместимый вызов. aliases: запасные имена модели (у бесплатных
    шлюзов типа Pollinations алиасы бывают битыми — перебираем по очереди)."""
    headers = {"Content-Type": "application/json", "Accept": "application/json"}
    if key:
        headers["Authorization"] = f"Bearer {key}"
    if images:
        content: list = [{"type": "text", "text": body}]
        for p in images[:20]:
            content.append({"type": "image_url",
                            "image_url": {"url": "data:image/jpeg;base64," + _b64(p)}})
        messages = [{"role": "user", "content": content}]
    else:
        messages = [{"role": "user", "content": body}]
    last_err = ""
    for mdl in (aliases or [model]):
        try:
            r = requests.post(url, timeout=_TIMEOUT, headers=headers, json={
                "model": mdl, "temperature": 0.3, "max_tokens": 2400,
                "messages": messages})
        except Exception as e:
            last_err = f"{e}"
            print(f"ai: [{mdl}] сеть: {last_err[:120]}")
            continue
        if r.status_code < 400:
            try:
                return r.json()["choices"][0]["message"]["content"]
            except Exception as e:
                last_err = f"не-JSON ответ ({e}): {r.text[:120]!r}"
                print(f"ai: [{mdl}] {last_err}")
                continue
        last_err = f"HTTP {r.status_code} [{mdl}]: {r.text[:160]}"
        print(f"ai: {last_err}")
    raise RuntimeError(last_err)


def _rate_limited(e: Exception) -> bool:
    s = str(e)
    return "402" in s or "429" in s or "FREE_LIMIT" in s or "rate" in s.lower()

# ---------- публичный вход: текстовый вердикт по всему стриму ----------

def rank_moments(windows: list, channel: str = "", title: str = "",
                 stream_map: list | None = None) -> tuple[list, list]:
    """windows: [{"t": сек, "score": вес, "top": [тексты]}], stream_map: карта минут.

    Возвращает (ranked, extras):
      ranked: [{"t","cat","title","tags","keep","score10"}] по кандидатам;
      extras: до 3 моментов, найденных нейросетью на карте, без кандидатов.
    LAST_ENGINE = имя провайдера, если нейросеть реально ответила (иначе None).

    Провайдеры перебираются по цепочке до первого успешного ответа.
    """
    global LAST_ENGINE
    LAST_ENGINE = None
    wins = [w for w in windows if (w.get("t") or 0) >= 0]
    wins.sort(key=lambda w: -(w.get("score") or 0))
    wins = wins[:30]                       # лимит промпта
    result = _heuristic(wins)
    if not wins:
        return result, []
    for p in _providers():
        max_rows = 160 if p["name"] == "pollinations" else 320
        body = PROMPT.format(title=title or "стрим", channel=channel,
                             cats=", ".join(CATS),
                             body=_build_body(wins, stream_map or [], max_rows))
        raw = None
        for attempt in (1, 2):
            try:
                if p["kind"] == "gemini":
                    raw = _ask_gemini(p["url"], p["key"], body, channel, title)
                else:
                    raw = _ask_openai_style(p["url"], p["model"], p["key"],
                                            body, channel, title,
                                            aliases=p.get("aliases"))
                break
            except Exception as e:
                if attempt == 1 and _rate_limited(e):
                    print(f"ai[{p['name']}]: лимит бесплатных запросов, жду 50 с...")
                    time.sleep(50)
                    continue
                print(f"ai[{p['name']}/{p['model']}]: не удался ({str(e)[:160]})")
                break
        if raw is None:
            continue                       # следующий провайдер цепочки
        verdicts, extras = _parse_any(raw)
        if not verdicts:
            print(f"ai[{p['name']}]: пустой/невалидный ответ -> следующий провайдер")
            continue
        got = {int(x["i"]): x for x in verdicts
               if x.get("i") is not None and 0 <= int(x["i"]) < len(wins)}
        for i, base in enumerate(result):
            x = got.get(i)
            if not x:
                continue
            if x.get("title"):
                base["title"] = str(x["title"])[:60]
            if x.get("tags"):
                base["tags"] = _norm_tags(x["tags"])
            if str(x.get("cat", "")).lower() in CATS:
                base["cat"] = str(x["cat"]).lower()
            if "keep" in x:
                base["keep"] = bool(x["keep"])
            try:
                base["score10"] = max(0, min(10, int(float(x.get("score", 0)))))
            except Exception:
                pass
        extras = _norm_extras(extras, wins)
        LAST_ENGINE = p["name"]
        print(f"ai[{p['name']}/{p['model']}]: вердикт по {len(got)}/{len(result)} "
              f"кандидатам + {len(extras)} моментов с карты")
        return result, extras
    print("ai: ни один провайдер не ответил -> эвристика")
    return result, []

# ---------- зрение: нейросеть смотрит кадры ----------

def vision_review(sheet_paths: list, tile_paths: list, cands: list,
                  channel: str = "", title: str = "") -> list | None:
    """Кандидаты: [{"i","t","cat","title"}]. Возврат вердиктов по кадрам
    [{"i","keep","score","cat","title"}] или None (зрение недоступно/ошибка).
    Vision-провайдеры перебираются по цепочке до первого успеха."""
    if not sheet_paths and not tile_paths:
        return None
    body = "\n".join(json.dumps(
        {"i": c.get("i"), "t": int(c.get("t") or 0), "cat": c.get("cat") or "",
         "title": c.get("title") or ""}, ensure_ascii=False) for c in cands)
    text = PROMPT_VISION.format(title=title or "стрим", channel=channel, body=body)
    images = list(sheet_paths) + list(tile_paths)
    print(f"vision: отправляю {len(images)} изображений "
          f"(листов: {len(sheet_paths)}, кадров кандидатов: {len(tile_paths)})")
    for p in (x for x in _providers() if x["vision"]):
        try:
            if p["kind"] == "gemini":
                raw = _ask_gemini(p["url"], p["key"], text, channel, title, images)
            else:
                raw = _ask_openai_style(p["url"], p["model"], p["key"], text,
                                        channel, title, images)
            v, _e = _parse_any(raw)
            if not v:
                print(f"vision[{p['name']}]: пустой ответ -> следующий провайдер")
                continue
            print(f"vision[{p['name']}/{p['model']}]: вердикт по {len(v)} кандидатам")
            return v
        except Exception as e:
            print(f"vision[{p['name']}]: не удалось ({str(e)[:140]}) -> следующий")
    print("vision: ни один провайдер не смог — остаётся текстовый вердикт")
    return None

# ---------- применение вердикта ----------

def apply_to_moments(moments: list, ranked: list) -> list:
    """Прикладывает вердикт нейросети к моментам: скучное выкидываем, яркое
    усиливаем, прикладываем cat/title/tags + флаги ai_keep/ai_score10 для
    строгого режима."""
    ranked = sorted(ranked, key=lambda r: -(r.get("score10") or 0))
    used = set()
    for m in moments:
        m.setdefault("ai_cat", "")
        m.setdefault("ai_title", "")
        m.setdefault("ai_tags", [])
        best, best_dt = None, 91.0
        for r in ranked:
            if id(r) in used:
                continue
            dt = abs(float(m.get("t", 0)) - float(r.get("t", 0)))
            if dt < best_dt:
                best, best_dt = r, dt
        if best is None:
            continue
        used.add(id(best))
        if best.get("cat"):
            m["ai_cat"] = best["cat"]
        m["ai_title"] = (best.get("title") or m["ai_title"]).strip()
        m["ai_tags"] = best.get("tags") or m["ai_tags"]
        m["ai_score10"] = float(best.get("score10") or 5)
        m["ai_keep"] = bool(best.get("keep", True))
        if not m["ai_keep"]:
            m["score"] = float(m.get("score", 0)) * 0.25   # почти выкидываем
            m["boring"] = True
            continue
        boost = 0.7 + 0.15 * float(m["ai_score10"])        # 0.7..2.2
        if m.get("ai_cat") in CATEGORY_WEIGHTS:
            boost *= 0.5 + CATEGORY_WEIGHTS[m["ai_cat"]] / 2.4
        m["score"] = float(m.get("score", 0)) * boost
    out = [m for m in moments if not m.get("boring")]
    return sorted(out, key=lambda m: -float(m.get("score", 0)))
