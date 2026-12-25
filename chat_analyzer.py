# -*- coding: utf-8 -*-
"""Twitch GQL: чат VODа, всплески активности, зрители в эфире.

Хайп-детектор: сообщения VODа пересказываются через HypeDetector (hype_detector_v3.py)
— с фильтром ботов, лимитом спама от одного юзера и рейд-гардом. Пауза в чате
порождает IdleEvent — «конец момента», он продлевает хвост клипа, чтобы нарезка
получалась законченной (начало = 30 с до пика, конец = до затихания чата).
"""
import re, time, requests, collections, secrets as _secrets
from config import (TRIGGER_WORDS, MIN_VIEWERS, MOMENT_CATEGORIES,
                    CATEGORY_WEIGHTS, BORING_WORDS)

CLIENT_ID = "kimne78kx3ncx6brgo4mv6wki5h1ko"
GQL_URL = "https://gql.twitch.tv/gql"
Q_COMMENTS = """query Comments($videoID: ID!, $cursor: Cursor) {
  video(id: $videoID) { comments(first: 100, after: $cursor) {
    edges { node { contentOffsetSeconds commenter { login } message { fragments { text } } } cursor }
    pageInfo { hasNextPage } } } }"""

Q_VIEWERS = """query StreamMeta($login: String!) {
  user(login: $login) { stream { viewersCount } } }"""

Q_STREAM = """query StreamMeta($login: String!) {
  user(login: $login) { stream { viewersCount title } } }"""

Q_VOD = """query VodMeta($videoID: ID!) {
  video(id: $videoID) { title lengthSeconds owner { login } } }"""

Q_CLIPS = """query Clips($login: String!, $period: ClipsPeriod!) {
  user(login: $login) { clips(first: 60, criteria: { period: $period }) {
    edges { node { videoOffsetSeconds video { id } viewCount } } } } }"""

CLIPS_PERIODS = ("LAST_DAY", "LAST_WEEK")

def _headers() -> dict:
    return {"Client-ID": CLIENT_ID,
            "Device-ID": _secrets.token_hex(16)}

def vod_id(url: str) -> str | None:
    m = re.search(r"twitch\.tv/videos/(\d+)", url)
    return m.group(1) if m else None

def channel_login(url: str) -> str | None:
    m = re.search(r"twitch\.tv/([a-z0-9_]+)", url, re.I)
    if m and m.group(1) not in ("videos", "directory", "p"):
        return m.group(1)
    return None

def fetch_messages(vod: str) -> list[dict]:
    """Все сообщения чата VODа: [{t (сек), user, text}]."""
    out, cursor = [], None
    for _ in range(5000):
        r = requests.post(GQL_URL,
            json={"query": Q_COMMENTS,
                  "variables": {"videoID": vod, "cursor": cursor}},
            headers=_headers(), timeout=30)
        j = r.json()
        vid = (j.get("data") or {}).get("video")
        if vid is None:
            raise RuntimeError("Twitch GQL ответ: " + str(j)[:400])
        comments = vid.get("comments")
        if comments is None:
            # временный сбой/лимит Twitch: подождать и повторить страницу
            time.sleep(2.0)
            r = requests.post(GQL_URL,
                json={"query": Q_COMMENTS,
                      "variables": {"videoID": vod, "cursor": cursor}},
                headers=_headers(), timeout=30)
            vid = ((r.json().get("data") or {}).get("video") or {})
            comments = vid.get("comments")
            if comments is None:
                break
        edges = comments["edges"]
        if not edges:
            break
        for e in edges:
            n = e["node"]
            text = "".join(fr["text"] for fr in (n.get("message") or {}).get("fragments") or [])
            if text.strip():
                out.append({"t": int(n["contentOffsetSeconds"]),
                            "user": ((n.get("commenter") or {}).get("login") or "anon").lower(),
                            "text": text.lower()})
        cursor = edges[-1]["cursor"]
        if not vid["comments"]["pageInfo"]["hasNextPage"]:
            break
        time.sleep(0.15)
    return out

def stream_viewers(login: str) -> int | None:
    """Сколько зрителей сейчас у канала (None — не в эфире/ошибка)."""
    try:
        r = requests.post(GQL_URL,
            json={"query": Q_VIEWERS, "variables": {"login": login}},
            headers=_headers(), timeout=15)
        st = ((r.json().get("data") or {}).get("user") or {}).get("stream")
        return int(st["viewersCount"]) if st else None
    except Exception:
        return None

def stream_meta(login: str) -> dict | None:
    """Эфир канала: {"live", "viewers", "title"} (None — не в эфире/ошибка)."""
    try:
        r = requests.post(GQL_URL,
            json={"query": Q_STREAM, "variables": {"login": login}},
            headers=_headers(), timeout=15)
        st = ((r.json().get("data") or {}).get("user") or {}).get("stream")
        if not st:
            return {"live": False, "viewers": 0, "title": ""}
        return {"live": True, "viewers": int(st.get("viewersCount") or 0),
                "title": str(st.get("title") or "")}
    except Exception:
        return None

def vod_meta(vod: str) -> dict | None:
    """Метаданные VODа: канал, название стрима, длительность."""
    try:
        r = requests.post(GQL_URL,
            json={"query": Q_VOD, "variables": {"videoID": vod}},
            headers=_headers(), timeout=15)
        v = ((r.json().get("data") or {}).get("video") or {})
        if not v:
            return None
        return {"login": (((v.get("owner") or {}).get("login")) or "").lower(),
                "title": str(v.get("title") or ""),
                "duration": float(v.get("lengthSeconds") or 0)}
    except Exception:
        return None

def is_too_small(login: str) -> bool:
    """True, если канал в эфире, но онлайна меньше MIN_VIEWERS (не резать мелкие)."""
    v = stream_viewers(login)
    return v is not None and v < MIN_VIEWERS

def clip_hype_marks(login: str, video_id: str | None = None,
                    max_age_hours: int = 24) -> list[dict]:
    """Метки хайпа от зрителей: где нарезали клипы (смещение + просмотры).

    Зрительский клип — самый сильный сигнал «здесь было интересно»: момент
    уже отобран толпой. Возвращает [{"t": сек, "count": клипов, "views": просмотры}],
    близкие смещения (±90 с) кластеризуются в один момент.
    """
    try:
        marks = []
        for period in CLIPS_PERIODS[:1 if max_age_hours <= 24 else 2]:
            r = requests.post(GQL_URL,
                json={"query": Q_CLIPS,
                      "variables": {"login": login, "period": period}},
                headers=_headers(), timeout=20)
            edges = ((((r.json().get("data") or {}).get("user") or {})
                      .get("clips") or {}).get("edges")) or []
            for e in edges:
                n = e.get("node") or {}
                off = n.get("videoOffsetSeconds")
                if off is None or int(off) < 0:
                    continue
                if video_id and str((n.get("video") or {}).get("id")) != str(video_id):
                    continue
                marks.append({"t": int(off), "views": int(n.get("viewCount") or 0)})
            if marks:
                break
        if not marks:
            return []
        marks.sort(key=lambda m: m["t"])
        out: list[dict] = []
        for m in marks:
            if out and m["t"] - out[-1]["t"] <= 90:
                out[-1]["count"] += 1
                out[-1]["views"] += m["views"]
            else:
                out.append({"t": m["t"], "count": 1, "views": m["views"]})
        return out
    except Exception as e:
        print(f"clips: {e}")
        return []

def _is_caps(msg: str) -> bool:
    letters = [c for c in msg if c.isalpha()]
    return len(letters) >= 4 and all(c.isupper() for c in letters)

def find_hype_spikes(events: list[dict], cooldown: float = 180.0) -> tuple[list, list]:
    """Пересказ чата через HypeDetector.

    Возвращает (spikes, ends):
      spikes: [{"t": сек пика, "weight": score, "top": [тексты]}]
      ends:   [сек] — концы моментов (чат затих после хайпа).
    """
    from hype_detector_v3 import HypeDetector
    if not events:
        return [], []
    # слова интересных категорий весят больше (драки/ссоры/смех/юмор — то,
    # что должно попадать в клипы), скучные слова (фарм/вкачка/скучно)
    # наоборот гасят момент — «без скучных отрезков»
    kw = {w.lower(): 1.0 for w in TRIGGER_WORDS}
    for cat, words in (MOMENT_CATEGORIES or {}).items():
        wgt = float(CATEGORY_WEIGHTS.get(cat, 1.0))
        for w in words:
            kw[w.lower()] = wgt
    for w in BORING_WORDS:
        kw[w.lower()] = -1.2
    det = HypeDetector({"keywords": kw},
                       channel="vod-replay", window=10.0,
                       base_cooldown=cooldown, max_per_hour=12,
                       keep=15 * 60.0)
    spikes, ends = [], []
    last_t = 0.0
    for m in sorted(events, key=lambda x: x["t"]):
        last_t = float(m["t"])
        # просьба «КЛИП» — классический сигнал момента, даём большой вес
        w = 2.6 if ("клип" in m["text"] or "clip" in m["text"]) else 1.0
        ev = det.feed(type("M", (), {"ts": last_t, "user": m.get("user", "anon"),
                                     "text": m["text"], "weight": w})())
        if ev is None:
            continue
        if getattr(ev, "idle", False):
            end_ts = float(getattr(ev, "end_ts", 0) or ev.ts)
            if end_ts > 0:
                ends.append(end_ts)
        else:
            spikes.append({"t": float(ev.ts), "weight": float(ev.score),
                           "top": [x.text for x in (ev.top_messages or [])]})
    fin = det.check_idle(last_t + 13 * 60)
    if fin is not None:
        ends.append(float(getattr(fin, "end_ts", 0) or fin.ts))
    return spikes, ends

def find_chat_spikes(events: list[dict], window: int = 10,
                     factor: float = 3.0, min_count: int = 5) -> list[dict]:
    """Фоллбек: простой подсчёт сообщений + триггеры + капс."""
    if not events:
        return []
    counts = collections.Counter(e["t"] // window for e in events)
    avg = sum(counts.values()) / max(len(counts), 1)
    spikes = []
    for win, n in counts.items():
        if avg > 0 and n >= max(avg * factor, min_count):
            t0 = win * window
            msgs = [e for e in events if t0 <= e["t"] < t0 + window]
            trig = sum(1 for m in msgs
                       if any(w in m["text"] for w in TRIGGER_WORDS))
            caps = sum(1 for m in msgs if _is_caps(m["text"]))
            boring = sum(1 for m in msgs
                         if any(w in m["text"].lower() for w in BORING_WORDS))
            spikes.append({"t": t0,
                           "weight": max(0.0, n + trig * 3 + caps * 2 - boring * 8)})
    return spikes
