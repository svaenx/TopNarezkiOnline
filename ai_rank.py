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
1. OPENROUTER_API_KEY — бесплатный тариф (50 запросов/день на весь ключ):
   • текст: z-ai/glm-5.3 + запасные nemotron/openrouter/free. Идёт ПЕРВЫМ,
     пока бюджета >= 3: Pollinations оценивает только часть кандидатов
     (в продакшене 3/26) — вердикт получается неполный и слабый.
   • зрение: particle-ai/particle-1:free + алиасы (gemma-4-31b, nemotron-3.5-super-vl,
     gemma-4-26b). Дневной лимит AI_DAILY_LIMIT считается в state.json
     (ai_budget) — текст 1 запрос + зрение 1 запрос на прогон, при остатке
     < 3 текст уходит на бесплатный Pollinations, зрение сохраняется.
   • видео-файлы (mp4) на бесплатном тарифе ЗАКРЫТЫ (нужен баланс $1) —
     смотрим КАДРЫ (раскадровка + крупные кадры кандидатов), это бесплатно.
2. Pollinations        — без ключей (text.pollinations.ai), только текст;
                         запасной, когда бюджет OpenRouter исчерпан.
3. GEMINI_API_KEY      — Google AI Studio (если пользователь получит ключ):
                         gemini-2.0-flash, зрение, свой лимит.
4. Без сети            — эвристика по ключевым словам (как раньше).

Важно: GitHub Models (бесплатная нейросеть через GITHUB_TOKEN) GitHub закрыл
30.07.2026 — больше не провайдер. Модель google/gemini-2.0-flash-exp:free и
moonshotai/kimi-k2:free ушли из бесплатного списка OpenRouter — не использовать.

Раннеры GitHub Actions не в России — все эндпоинты доступны напрямую, VPN не нужен.
"""
import base64
import json
import os
import re
import time

import requests

from config import (MOMENT_CATEGORIES, CATEGORY_WEIGHTS, BORING_WORDS,
                    TRIGGER_WORDS, AI_MIN_SCORE, AI_REQUIRE_TRANSCRIPT,
                    GEMINI_MODEL)

CATS = list(MOMENT_CATEGORIES.keys()) + ["скучно"]
_TIMEOUT = 150          # reasoning-модели думают дольше обычных
GEMINI_URL = ("https://generativelanguage.googleapis.com/v1beta/models/"
              + os.environ.get("GEMINI_MODEL", GEMINI_MODEL) + ":generateContent")
LAST_ENGINE = None  # имя провайдера, если нейросеть реально ответила
LAST_RERANK_ENGINE = None

# --- дневной бюджет бесплатных запросов OpenRouter (50/день на весь ключ) ---
# считаем в state.json -> переживает между прогонами; лимит чуть меньше 50,
# чтобы оставить запас на ручные проверки.
AI_DAILY_LIMIT = int(os.environ.get("AI_DAILY_LIMIT", "46"))
_OR_FREE_DAILY = int(os.environ.get("OR_FREE_DAILY", "50"))  # лимит free-тарифа OpenRouter
_STATE_FILE = "state.json"


def _budget_read() -> dict:
    try:
        b = (json.load(open(_STATE_FILE)) or {}).get("ai_budget")
        if isinstance(b, dict):
            return b
    except Exception:
        pass
    return {"date": "", "used": 0}


def _or_usage_daily(key: str) -> int | None:
    """Реальный расход ДНЕВНЫХ БЕСПЛАТНЫХ запросов ключа по данным OpenRouter
    (/auth/key -> free_model_daily_requests.used).

    ВАЖНО: поле usage_daily — это потраченные деньги за день, для бесплатных
    моделей оно всегда 0 и квоту НЕ показывает. Реальный счётчик free-запросов
    лежит в free_model_daily_requests { used, limit } (50/день).
    Счётчик в state.json теряется, если прогон убит до коммита состояния —
    API даёт истину."""
    try:
        r = requests.get("https://openrouter.ai/api/v1/auth/key",
                         headers={"Authorization": f"Bearer {key}"}, timeout=15)
        if r.status_code < 400:
            d = (r.json() or {}).get("data") or {}
            fm = d.get("free_model_daily_requests") or {}
            if isinstance(fm, dict) and fm.get("limit"):
                global _OR_LIMIT_REAL
                _OR_LIMIT_REAL = int(fm.get("limit") or _OR_FREE_DAILY)
                return int(fm.get("used") or 0)
    except Exception:
        pass
    return None


_OR_LIMIT_REAL = _OR_FREE_DAILY   # реальный лимит free-запросов (обновляется по API)


def budget_left() -> int:
    """Сколько бесплатных запросов OpenRouter осталось сегодня (UTC-день).

    Берём минимум из двух счётчиков: свой в state.json (без сети) и реальный
    расход ключа по API — если state потерялся, спасёт API-сверка."""
    b = _budget_read()
    today = time.strftime("%Y-%m-%d", time.gmtime())
    if b.get("date") != today:
        state_left = AI_DAILY_LIMIT
    else:
        try:
            used = int(b.get("used") or 0)
        except Exception:
            used = 0
        state_left = max(0, AI_DAILY_LIMIT - used)
    ork = os.environ.get("OPENROUTER_API_KEY", "").strip()
    if not ork:
        return state_left
    real = _or_usage_daily(ork)
    if real is None:
        return state_left
    return min(state_left, max(0, _OR_LIMIT_REAL - real))


def budget_spend(n: int = 1) -> None:
    """Списать n успешных запросов (читаем-меняем-пишем state.json)."""
    today = time.strftime("%Y-%m-%d", time.gmtime())
    st = {}
    try:
        st = json.load(open(_STATE_FILE))
    except Exception:
        st = {}
    b = st.get("ai_budget") if isinstance(st.get("ai_budget"), dict) else {}
    if b.get("date") != today:
        b = {"date": today, "used": 0}
    try:
        b["used"] = int(b.get("used") or 0) + int(n)
    except Exception:
        b["used"] = int(n)
    st["ai_budget"] = b
    try:
        json.dump(st, open(_STATE_FILE, "w"), ensure_ascii=False)
    except Exception:
        pass

# ---------- провайдеры ----------

# бесплатные модели OpenRouter (проверены 2026-12-24 через /api/v1/models
# с реальным ключом: openrouter/free удалён из каталога — не использовать):
# у бесплатных моделей бывает rate-limit upstream — идём к следующей по алиасам
_OR_VISION = ["particle-ai/particle-1:free", "google/gemma-4-31b-it:free",
              "nvidia/nemotron-3.5-super-vl:free", "google/gemma-4-26b-a4b-it:free",
              "nvidia/nemotron-3-nano-omni-30b-a3b-reasoning:free"]
# текстовые: сначала обычные instruct-модели, reasoning (медленные, жгут
# max_tokens на размышления) — в конце
_OR_TEXT = ["z-ai/glm-5.3:free", "nvidia/nemotron-3-ultra-550b-a55b:free",
            "nvidia/nemotron-3.5-lightning:free", "~z-ai/glm-latest:free"]


def _providers() -> list:
    gem = os.environ.get("GEMINI_API_KEY", "").strip()
    ork = os.environ.get("OPENROUTER_API_KEY", "").strip()
    poll = {"name": "pollinations", "kind": "openai",
            "url": "https://text.pollinations.ai/openai",
            "model": "openai-fast", "key": "", "vision": False,
            "aliases": ["openai-fast", "openai", "gpt-4o-mini"]}
    if not ork or budget_left() <= 0:
        out = [poll]
    else:
        or_url = "https://openrouter.ai/api/v1/chat/completions"
        or_text = {"name": "openrouter", "kind": "openai", "url": or_url,
                   "model": os.environ.get("OPENROUTER_MODEL", _OR_TEXT[0]),
                   "aliases": _OR_TEXT, "key": ork, "vision": False}
        or_vis = {"name": "openrouter-vision", "kind": "openai", "url": or_url,
                  "model": os.environ.get("OPENROUTER_VISION_MODEL",
                                          _OR_VISION[0]),
                  "aliases": _OR_VISION, "key": ork, "vision": True}
        if budget_left() >= 3:
            # ключ есть и бюджета хватает (текст 1 + зрение 1 запрос):
            # КАЧЕСТВО ОТБОРА важнее — текст OpenRouter ПЕРВЫМ,
            # Pollinations (он отвечает лишь по нескольким кандидатам
            # из 26 — наблюдалось в продакшене) — запасной.
            out = [or_text, poll, or_vis]
        else:
            # мало бюджета: текст бесплатно, остаток бережём под зрение
            out = [poll, or_text, or_vis]
    if gem:
        out.append({"name": "gemini", "kind": "gemini", "url": GEMINI_URL,
                    "model": os.environ.get("GEMINI_MODEL", GEMINI_MODEL), "key": gem, "vision": True})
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
        has_speech = bool(str(w.get("transcript") or "").strip())
        keep = cat != "скучно" and (has_speech or not AI_REQUIRE_TRANSCRIPT)
        out.append({"t": float(w.get("t") or 0), "cat": cat or "чат",
                    "title": "", "tags": [], "keep": keep,
                    "score10": score10, "reviewed": False,
                    "transcript": str(w.get("transcript") or "")})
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


def _clamp(v, lo, hi, default):
    try:
        return float(min(hi, max(lo, float(v))))
    except Exception:
        return float(default)


def _norm_sin_sout(x: dict) -> tuple:
    """sin/sout из вердикта -> (сек до пика, сек после).

    ДЛИНА КЛИПА жёстко 25-35 c (просьба пользователя): sin 5-15 (короткая
    завязка), sout 10-20 (развязка). Итог всё равно зажимается в pick_clips."""
    sin = _clamp(x.get("sin"), 5, 15, 12.0) if x.get("sin") is not None else None
    sout = _clamp(x.get("sout"), 10, 20, 18.0) if x.get("sout") is not None else None
    return sin, sout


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
        sin, sout = _norm_sin_sout(x)
        out.append({"t": t, "cat": cat or "чат", "score10": s10,
                    "sin": sin, "sout": sout,
                    "title": str(x.get("title") or "")[:60],
                    "tags": _norm_tags(x.get("tags")), "keep": True})
        if len(out) >= 3:
            break
    return out

# ---------- промпты ----------

PROMPT = """Ты главный редактор виральных нарезок русскоязычных стримов. Стрим «{title}» канала {channel}.

Ниже два блока:
1) КАРТА СТРИМА: t=секунды, chat=активность, hot=реакции, boring=рутина,
loud=относительная громкость, clip=зрительский клип.
2) КАНДИДАТЫ: t=пик, score=технический вес, chat=реакции зрителей,
speech=РАСПОЗНАННАЯ РЕЧЬ С ТАЙМКОДАМИ и контекстом до/после пика.

Оценивай СОДЕРЖАНИЕ, а не громкость и не один только чат. Для каждого кандидата:
- keep=false: рутина, фарм, приветствия, АФК, непонятный обрывок, нет события,
  шутка/история не имеет смысла без стрима, нет кульминации или развязки;
- keep=true только если момент самодостаточен и содержит яркий хук, юмор,
  конфликт, сильную эмоцию, неожиданную ситуацию или понятное действие;
- chat и loud лишь подтверждают реакцию, но не делают скучный разговор хорошим;
- если speech пуст, keep=false. Не выдумывай слова и события;
- score строго: большинство 0–6, 7 — хороший, 8–10 — действительно сильный;
- engagement 0–10: сила первых секунд + кульминация + желание досмотреть;
- standalone=true только если клип понятен без пояснений;
- quote — короткая ДОСЛОВНАЯ цитата из speech, без выдуманного текста;
- reason — честная причина выбора до 140 символов;
- title — конкретное русское название до 45 символов по содержанию, не «Смешной момент»;
- sin=секунды ДО пика (5–15), sout=ПОСЛЕ (10–20), сумма 25–35. Выбирай границы
  по началу завязки и завершению мысли, а не механически по пику чата.

Верни вердикт по КАЖДОМУ i без пропусков. Отвечай ТОЛЬКО JSON:
{{"verdicts":[{{"i":0,"cat":"{cats}","keep":true,"score":8,"engagement":8,
"standalone":true,"sin":10,"sout":20,"title":"...","tags":["..."],
"quote":"...","reason":"..."}}],"extra":[]}}

{body}"""

PROMPT_RERANK = """Ты шеф-редактор Shorts/TikTok. Сравни финалистов ОДНОГО стрима
«{title}» канала {channel} и упорядочи их от лучшего к худшему.
Для каждого есть распознанная речь, оценка и технические сигналы. Сравнивай:
крючок в первые секунды, самодостаточность, юмор/конфликт/эмоцию, кульминацию,
развязку и желание досмотреть. Штрафуй рутину, обрывки и моменты, где интересен
только чат. Не выдумывай содержимое. Верни ВСЕ индексы ровно один раз, только JSON:
{{"order":[2,0,1]}}

ФИНАЛИСТЫ:
{body}"""

PROMPT_VISION = """Ты редактор нарезок стримов. Вот РАСКАДРОВКА ВСЕГО стрима
«{title}» канала {channel}: на каждом кадре подписан таймкод чч:мм:сс. Затем идут
КРУПНЫЕ кадры возле кандидатов — на каждом сверху подписано «candidate i» и время.
Проверь каждого кандидата ГЛАЗАМИ по его крупному кадру (и по раскадровке):
- keep=false, если кадры пустые: заставка, афк, статичный экран без событий;
- score 0-10: насколько момент яркий (движение, эмоции, драка, смех, хайп);
- можно поправить cat и title;
- sin: за сколько секунд ДО кандидата начинается клип (5-15, короткая завязка),
  sout: сколько секунд ПОСЛЕ длится развязка (10-20). ДЛИНА КЛИПА 25-35 c:
  sin + sout около 30 — клип законченный, от завязки до успокоения,
  без внезапного обрыва.
Кандидаты:
{body}
Отвечай ТОЛЬКО JSON без пояснений, перечисли ВСЕ кандидаты:
{{"verdicts":[{{"i":0,"keep":true,"score":7,"sin":10,"sout":20,"cat":"смех","title":"..."}}]}}"""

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
                                 "chat": msgs,
                                 "speech": str(w.get("transcript") or "")[:2400]}, ensure_ascii=False))
    return "\n".join(lines)

def _feedback_context(channel: str) -> str:
    """Примеры «топ/скучно» от редактора для следующего AI-отбора."""
    try:
        data = json.load(open("feedback.json", encoding="utf-8"))
        items = data.get("items") if isinstance(data, dict) else []
        ch = re.sub(r"[^a-z0-9_]", "", (channel or "").lower())
        own = [x for x in items or [] if ch and ch in re.sub(
            r"[^a-z0-9_]", "", str(x.get("channel") or "").lower())]
        if not own:
            return ""
        pos = [x for x in own if float(x.get("v") or 0) > 0][-4:]
        neg = [x for x in own if float(x.get("v") or 0) < 0][-6:]
        lines = ["ОЦЕНКИ ГЛАВНОГО РЕДАКТОРА (учиться, не копировать):"]
        for label, group in (("ИНТЕРЕСНО", pos), ("СКУЧНО", neg)):
            for x in group:
                text = str(x.get("title") or x.get("caption") or "")[:150]
                reason = str(x.get("reason") or "")[:100]
                if text:
                    lines.append(f"- {label}: {text}" + (f" — {reason}" if reason else ""))
        return "\n".join(lines) + "\n" if len(lines) > 1 else ""
    except Exception:
        return ""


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
        "generationConfig": {"temperature": 0.2, "maxOutputTokens": 6000,
                             "responseMimeType": "application/json"}})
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
                "model": mdl, "temperature": 0.2, "max_tokens": 6000,
                "messages": messages})
        except Exception as e:
            last_err = f"{e}"
            print(f"ai: [{mdl}] сеть: {last_err[:120]}")
            continue
        if r.status_code < 400:
            try:
                msg = r.json()["choices"][0]["message"] or {}
                content = msg.get("content")
                if not content and msg.get("reasoning"):
                    # reasoning-модели: финальный JSON иногда только в reasoning
                    content = str(msg["reasoning"])[-4000:]
                if not content:
                    raise ValueError("пустой content")
                return content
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
    if AI_REQUIRE_TRANSCRIPT:
        wins = [w for w in wins if str(w.get("transcript") or "").strip()]
    wins.sort(key=lambda w: -(w.get("score") or 0))
    wins = wins[:30]                       # лимит промпта
    result = _heuristic(wins)
    if not wins:
        return result, []
    for p in _providers():
        max_rows = 160 if p["name"] == "pollinations" else 320
        body = PROMPT.format(title=title or "стрим", channel=channel,
                             cats=", ".join(CATS),
                             body=_feedback_context(channel) + _build_body(wins, stream_map or [], max_rows))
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
        # слабое покрытие: модель оценила меньше половины кандидатов —
        # вердикт неполный, остальное добирала бы эвристика (в продакшене
        # Pollinations дал 3/26) -> пробуем следующего провайдера
        if len(got) * 5 < len(wins) * 4:
            print(f"ai[{p['name']}]: покрытие {len(got)}/{len(wins)} кандидатов "
                  f"— слабо, пробую следующего провайдера")
            continue
        for i, base in enumerate(result):
            x = got.get(i)
            if not x:
                continue
            if x.get("title"):
                base["title"] = str(x["title"])[:60]
            if x.get("tags"):
                base["tags"] = _norm_tags(x["tags"])
            sin, sout = _norm_sin_sout(x)
            if sin is not None:
                base["sin"] = sin
            if sout is not None:
                base["sout"] = sout
            if str(x.get("cat", "")).lower() in CATS:
                base["cat"] = str(x["cat"]).lower()
            if "keep" in x:
                base["keep"] = bool(x["keep"])
            try:
                base["score10"] = max(0, min(10, int(float(x.get("score", 0)))))
                base["reviewed"] = True
                base["engagement"] = _clamp(x.get("engagement"), 0, 10, 0)
                base["standalone"] = bool(x.get("standalone", True))
                base["reason"] = str(x.get("reason") or "")[:180]
                base["quote"] = str(x.get("quote") or "")[:240]
            except Exception:
                pass
        extras = _norm_extras(extras, wins)
        LAST_ENGINE = p["name"]
        if p.get("key"):
            budget_spend(1)                # успешный запрос -> списываем квоту
        print(f"ai[{p['name']}/{p['model']}]: вердикт по {len(got)}/{len(result)} "
              f"кандидатам + {len(extras)} моментов с карты (квота: {budget_left()})")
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
    if budget_left() <= 0:
        print("vision: дневная квота бесплатных запросов исчерпана — зрение пропускаем")
        return None
    for p in (x for x in _providers() if x["vision"]):
        try:
            if p["kind"] == "gemini":
                raw = _ask_gemini(p["url"], p["key"], text, channel, title, images)
            else:
                raw = _ask_openai_style(p["url"], p["model"], p["key"], text,
                                        channel, title, images,
                                        aliases=p.get("aliases"))
            v, _e = _parse_any(raw)
            if not v:
                print(f"vision[{p['name']}]: пустой ответ -> следующий провайдер")
                continue
            if p.get("key"):
                budget_spend(1)
            print(f"vision[{p['name']}/{p['model']}]: вердикт по {len(v)} кандидатам "
                  f"(квота: {budget_left()})")
            return v
        except Exception as e:
            print(f"vision[{p['name']}]: не удалось ({str(e)[:140]}) -> следующий")
    print("vision: ни один провайдер не смог — остаётся текстовый вердикт")
    return None

def rerank_finalists(moments: list, channel: str = "", title: str = "") -> list:
    """Сравнивает лучших кандидатов между собой, а не по абсолютным оценкам."""
    global LAST_RERANK_ENGINE
    LAST_RERANK_ENGINE = None
    finalists = [m for m in moments if m.get("ai_reviewed") and m.get("ai_keep")
                 and float(m.get("ai_score10") or 0) >= AI_MIN_SCORE]
    finalists.sort(key=lambda m: -float(m.get("ai_score10") or 0))
    finalists = finalists[:12]
    if len(finalists) < 2:
        return moments
    body = "\n".join(json.dumps({
        "i": i, "t": int(m.get("t") or 0), "score": m.get("ai_score10"),
        "engagement": m.get("ai_engagement", 0),
        "speech": str(m.get("ai_transcript") or "")[:1800]
    }, ensure_ascii=False) for i, m in enumerate(finalists))
    prompt = PROMPT_RERANK.format(title=title or "стрим", channel=channel, body=body)
    for p in _providers():
        raw = None
        try:
            if p["kind"] == "gemini":
                raw = _ask_gemini(p["url"], p["key"], prompt, channel, title)
            else:
                raw = _ask_openai_style(p["url"], p["model"], p["key"], prompt,
                                        channel, title, aliases=p.get("aliases"))
            mo = re.search(r"\{.*\}", raw or "", re.S)
            data = json.loads(mo.group(0)) if mo else {}
            order = data.get("order") or []
            if sorted(order) != list(range(len(finalists))):
                raise ValueError(f"неверный порядок: {order}")
            for pos, idx in enumerate(order, 1):
                finalists[int(idx)]["ai_rerank_position"] = pos
            LAST_RERANK_ENGINE = p["name"]
            if p.get("key"):
                budget_spend(1)
            print(f"rerank[{p['name']}]: сравнил {len(finalists)} финалистов")
            break
        except Exception as e:
            print(f"rerank[{p['name']}]: {str(e)[:140]} -> следующий")
    return sorted(moments, key=lambda m: (
        int(m.get("ai_rerank_position") or 999),
        -float(m.get("ai_score10") or 0)))


# ---------- применение вердикта ----------

def apply_to_moments(moments: list, ranked: list) -> list:
    """Прикладывает вердикт нейросети к моментам: скучное выкидываем, яркое
    усиливаем, прикладываем cat/title/tags + флаги ai_keep/ai_score10 для
    строгого режима."""
    used = set()
    for m in sorted(moments, key=lambda x: float(x.get("t") or 0)):
        m.setdefault("ai_cat", "")
        m.setdefault("ai_title", "")
        m.setdefault("ai_tags", [])
        best, best_dt = None, 46.0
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
        m["ai_score10"] = float(best.get("score10") or 0)
        m["ai_keep"] = bool(best.get("keep", False))
        m["ai_reviewed"] = bool(best.get("reviewed", False))
        m["ai_transcript"] = str(best.get("transcript") or "")
        m["ai_engagement"] = float(best.get("engagement") or 0)
        m["ai_standalone"] = bool(best.get("standalone", True))
        m["ai_reason"] = str(best.get("reason") or "")
        m["ai_quote"] = str(best.get("quote") or "")
        # логические границы клипа от нейросети (сек до пика / сек после)
        if best.get("sin") is not None:
            m["ai_sin"] = _clamp(best["sin"], 5, 15, 12.0)
        if best.get("sout") is not None:
            m["ai_sout"] = _clamp(best["sout"], 10, 20, 18.0)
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
