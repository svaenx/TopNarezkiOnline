# -*- coding: utf-8 -*-
"""Нейро-рейтинг моментов: LLM отбирает хайп и отбраковывает скуку.

Цепочка провайдеров (первый доступный побеждает):
1. GEMINI_API_KEY      — Google AI Studio, БЕСПЛАТНЫЙ ключ (aistudio.google.com),
                         тариф free = ~1500 запросов/день (gemini-2.0-flash).
2. OPENROUTER_API_KEY  — OpenRouter, бесплатные модели (Kimi K2: free,
                         deepseek и др. — openrouter.ai, ключ бесплатный).
3. Pollinations        — ключ вообще не нужен (text.pollinations.ai, free);
                         сейчас у них временно битый алиас — если починят,
                         нейросеть заработает сама, без ключей и VPN.
4. Без сети — эвристика по ключевым словам (как раньше).

Раннеры GitHub Actions находятся не в России, поэтому VPN не нужен: все
эндпоинты доступны из Actions напрямую.

Задача LLM: по всплескам чата решить, что это — ДРАКИ / ССОРЫ / ШУМ / СМЕХ /
ЧАТ / ЮМОР или СКУЧНО; выставить оценку 0-10; придумать короткое русское
название клипа и хэштеги. Любая ошибка сети/JSON -> тихий фоллбек на эвристику.
"""
import json
import os
import re

import requests

from config import MOMENT_CATEGORIES, CATEGORY_WEIGHTS, BORING_WORDS, TRIGGER_WORDS

CATS = list(MOMENT_CATEGORIES.keys()) + ["скучно"]
_TIMEOUT = 45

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
        top = (w.get("top") or [""])[0]
        out.append({"t": float(w.get("t") or 0), "cat": cat or "чат",
                    "title": "", "tags": [], "keep": cat != "скучно",
                    "score10": score10})
    return out

# ---------- вызовы LLM ----------

def _provider() -> tuple:
    """(имя, url, модель, ключ, формат)."""
    gem = os.environ.get("GEMINI_API_KEY", "").strip()
    ork = os.environ.get("OPENROUTER_API_KEY", "").strip()
    if gem:
        return ("gemini",
                "https://generativelanguage.googleapis.com/v1beta/models/"
                "gemini-2.0-flash:generateContent", "gemini-2.0-flash", gem,
                "gemini")
    if ork:
        return ("openrouter", "https://openrouter.ai/api/v1/chat/completions",
                "moonshotai/kimi-k2:free", ork, "openai")
    # бесплатный вариант вообще без ключа (сейчас у них временно битый алиас —
    # если починят, заработает сам; ошибки гасятся молча)
    return ("pollinations", "https://text.pollinations.ai/openai",
            "openai-fast", "", "openai")

PROMPT = """Ты редактор нарезок стримов. Вот моменты (всплески чата) со стрима
«{title}» канала {channel}. Для каждого момента i реши:
- cat: одна из {cats} — что происходит (драки/ссоры/шум=крики/смех/чат=хайп/юмор);
- keep: false, если момент СКУЧНЫЙ (вкачка, фарм, тишина, рутина) — не резать;
- score: 0-10, насколько момент смешной/яркий;
- title: короткое цепляющее название клипа на русском (до 45 символов, без кавычек);
- tags: 2-4 хэштега на русском без решётки.
Отвечай ТОЛЬКО JSON-массивом: [{{"i":0,"cat":"...","keep":true,"score":5,
"title":"...","tags":["..."]}}, ...]
Моменты:
{body}"""

def _build_body(windows: list) -> str:
    rows = []
    for i, w in enumerate(windows):
        msgs = [re.sub(r"\s+", " ", str(m))[:70] for m in (w.get("top") or [])[:6]]
        rows.append(json.dumps({"i": i, "t": int(w.get("t") or 0),
                                "score": round(float(w.get("score") or 0), 1),
                                "chat": msgs}, ensure_ascii=False))
    return "\n".join(rows) or "[]"

def _parse_json(text: str) -> list:
    text = re.sub(r"^```(json)?|```$", "", (text or "").strip(), flags=re.M).strip()
    m = re.search(r"\[.*\]", text, re.S)
    if not m:
        return []
    arr = json.loads(m.group(0))
    return [x for x in arr if isinstance(x, dict)]

def _ask_openai_style(url: str, model: str, key: str, body: str,
                      channel: str, title: str) -> list:
    headers = {"Content-Type": "application/json"}
    if key:
        headers["Authorization"] = f"Bearer {key}"
    r = requests.post(url, timeout=_TIMEOUT, headers=headers, json={
        "model": model, "temperature": 0.3, "max_tokens": 1600, "messages": [
            {"role": "user", "content": PROMPT.format(
                title=title or "стрим", channel=channel,
                cats=", ".join(CATS), body=body)}]})
    r.raise_for_status()
    return _parse_json(r.json()["choices"][0]["message"]["content"])

def _ask_gemini(url: str, key: str, body: str, channel: str, title: str) -> list:
    r = requests.post(f"{url}?key={key}", timeout=_TIMEOUT,
                      headers={"Content-Type": "application/json"}, json={
        "contents": [{"parts": [{"text": PROMPT.format(
            title=title or "стрим", channel=channel, cats=", ".join(CATS),
            body=body)}]}],
        "generationConfig": {"temperature": 0.3, "maxOutputTokens": 1600}})
    r.raise_for_status()
    parts = r.json()["candidates"][0]["content"]["parts"]
    return _parse_json("".join(p.get("text", "") for p in parts))

# ---------- публичный вход ----------

def available() -> str:
    return _provider()[0] or "эвристика"

def rank_moments(windows: list, channel: str = "", title: str = "") -> list:
    """windows: [{"t": сек, "score": вес, "top": [тексты]}] -> метаданные.

    Возвращает [{"t","cat","title","tags","keep","score10"}] — всегда полный
    список по числу окон (эвристика), уточнённый нейросетью, если та доступна.
    """
    wins = [w for w in windows if (w.get("t") or 0) >= 0]
    wins.sort(key=lambda w: -(w.get("score") or 0))
    wins = wins[:30]                       # лимит промпта
    result = _heuristic(wins)
    if not wins:
        return result
    name, url, model, key, _fmt = _provider()
    if not name:
        print(f"ai[{name}]: ключа нет -> эвристика ({len(result)} окон)")
        return result
    try:
        body = _build_body(wins)
        if name == "gemini":
            raw = _ask_gemini(url, key, body, channel, title)
        else:
            raw = _ask_openai_style(url, model, key, body, channel, title)
        got = {int(x.get("i")): x for x in raw if x.get("i") is not None
               and 0 <= int(x.get("i")) < len(wins)}
        fixed = 0
        for i, base in enumerate(result):
            x = got.get(i)
            if not x:
                continue
            if x.get("title"):
                base["title"] = str(x["title"])[:60]
            if x.get("tags"):
                base["tags"] = [re.sub(r"[^\wа-яё\-]", "", str(t)).lower()
                                for t in (x.get("tags") or [])][:4]
            if str(x.get("cat", "")).lower() in CATS:
                base["cat"] = str(x["cat"]).lower()
            if "keep" in x:
                base["keep"] = bool(x["keep"])
            try:
                base["score10"] = max(0, min(10, int(float(x.get("score", 0)))))
            except Exception:
                pass
            fixed += 1
        print(f"ai[{name}/{model}]: уточнено {fixed}/{len(result)} моментов")
    except Exception as e:
        print(f"ai[{name}]: не удался ({e}) -> остаётся эвристика")
    return result

def apply_to_moments(moments: list, ranked: list) -> list:
    """Применяет вердикт нейросети к моментам: скучное выкидываем, яркое
    усиливаем, прикладываем cat/title/tags."""
    ranked = sorted(ranked, key=lambda r: -(r.get("score10") or 0))
    used = set()
    for m in moments:
        m["ai_cat"], m["ai_title"], m["ai_tags"] = "", "", []
        best, best_dt = None, 61.0
        for r in ranked:
            if id(r) in used:
                continue
            dt = abs(float(m.get("t", 0)) - float(r.get("t", 0)))
            if dt < best_dt:
                best, best_dt = r, dt
        if best is None:
            continue
        used.add(id(best))
        m["ai_cat"] = best.get("cat") or ""
        m["ai_title"] = (best.get("title") or "").strip()
        m["ai_tags"] = best.get("tags") or []
        if not best.get("keep", True):
            m["score"] = float(m.get("score", 0)) * 0.25   # почти выкидываем
            m["boring"] = True
            continue
        s10 = float(best.get("score10") or 5)
        boost = 0.7 + 0.15 * s10                            # 0.7..2.2
        if m.get("ai_cat") in CATEGORY_WEIGHTS:
            boost *= 0.5 + CATEGORY_WEIGHTS[m["ai_cat"]] / 2.4
        m["score"] = float(m.get("score", 0)) * boost
    out = [m for m in moments if not m.get("boring")]
    return sorted(out, key=lambda m: -float(m.get("score", 0)))
