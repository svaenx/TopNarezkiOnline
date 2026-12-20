# -*- coding: utf-8 -*-
"""Twitch GQL: чат VODа, всплески активности, список стримов канала."""
import re, time, requests, collections
from config import TRIGGER_WORDS

CLIENT_ID = "kimne78kx3ncx6brgo4mv6wki5h1ko"
GQL_URL = "https://gql.twitch.tv/gql"
Q_COMMENTS = """query Comments($videoID: ID!, $cursor: String) {
  video(id: $videoID) { comments(first: 100, after: $cursor) {
    edges { node { contentOffsetSeconds comment { fragments { text } } } cursor }
    pageInfo { hasNextPage } } } }"""
Q_VIDEOS = """query Videos($login: String!, $cursor: String) {
  user(login: $login) { videos(first: 5, type: ARCHIVE, sort: TIME, after: $cursor) {
    edges { node { id title lengthSeconds } }
    pageInfo { hasNextPage } } } }"""

def _post(query: str, variables: dict) -> dict:
    r = requests.post(GQL_URL, json={"query": query, "variables": variables},
                      headers={"Client-ID": CLIENT_ID}, timeout=30)
    return r.json()

def vod_id(url: str) -> str | None:
    m = re.search(r"twitch\.tv/videos/(\d+)", url)
    return m.group(1) if m else None

def channel_login(url: str) -> str | None:
    m = re.search(r"twitch\.tv/([a-z0-9_]+)", url, re.I)
    if m and m.group(1) not in ("videos", "directory", "p"):
        return m.group(1)
    return None

def fetch_messages(vod: str) -> list[dict]:
    """Все сообщения чата VODа: [{t (сек), text}]."""
    out, cursor = [], None
    for _ in range(5000):
        j = _post(Q_COMMENTS, {"videoID": vod, "cursor": cursor})
        vid = (j.get("data") or {}).get("video")
        if not vid:
            raise RuntimeError("Twitch GQL: " + str(j)[:200])
        edges = vid["comments"]["edges"]
        if not edges:
            break
        for e in edges:
            n = e["node"]
            text = "".join(fr["text"] for fr in n["comment"]["fragments"])
            if text.strip():
                out.append({"t": int(n["contentOffsetSeconds"]),
                            "text": text.lower()})
        cursor = edges[-1]["cursor"]
        if not vid["comments"]["pageInfo"]["hasNextPage"]:
            break
        time.sleep(0.15)
    return out

def channel_vods(login: str) -> list[dict]:
    """Прошедшие трансляции канала: [{id, title, length}]."""
    j = _post(Q_VIDEOS, {"login": login, "cursor": None})
    vids = (((j.get("data") or {}).get("user") or {}).get("videos") or {})
    return [{"id": e["node"]["id"], "title": e["node"]["title"],
             "length": e["node"]["lengthSeconds"]}
            for e in vids.get("edges", [])]

def _is_caps(msg: str) -> bool:
    """Сообщение ЗАГЛАВНЫМИ без причины = ор в чате."""
    letters = [c for c in msg if c.isalpha()]
    return len(letters) >= 4 and all(c.isupper() for c in letters)

def find_chat_spikes(events: list[dict], window: int = 10,
                     factor: float = 3.0, min_count: int = 5) -> list[dict]:
    """Всплески чата: поток сообщений + триггеры + капс = вес момента."""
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
            spikes.append({"t": t0, "weight": n + trig * 3 + caps * 2})
    return spikes
