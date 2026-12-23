# -*- coding: utf-8 -*-
"""Скачивание: аудио дорожки, URL эфира, список стримов канала."""
import subprocess, os
from yt import ytdlp, stream_url

WORK = "work"

def download_audio(url: str) -> str:
    """Качает звук в pcm 16kHz mono -> путь к файлу."""
    os.makedirs(WORK, exist_ok=True)
    raw = os.path.join(WORK, "audio.pcm")
    r = ytdlp(["-f", "ba", "--no-playlist",
               "-o", os.path.join(WORK, "src.%(ext)s"), url], timeout=5400)
    src = next((os.path.join(WORK, f) for f in os.listdir(WORK)
                if f.startswith("src.")), None)
    if not src:
        raise RuntimeError("аудио не скачалось: " + r.stderr[-300:])
    subprocess.run(["ffmpeg", "-hide_banner", "-loglevel", "error",
                    "-i", src, "-ac", "1", "-ar", "16000",
                    "-f", "s16le", "-y", raw], check=True)
    return raw

def live_url(channel_url: str) -> str | None:
    """URL потока, если канал сейчас в эфире."""
    return stream_url(channel_url)

def latest_twitch_vods(channel_url: str, count: int = 3) -> list[str]:
    """Последние VODы канала через Twitch GQL.

    yt-dlp flat-playlist по /videos теперь периодически отдаёт 0 стримов
    (Twitch закрыл выдачу для ботов без cookies) — GQL работает стабильно.
    """
    import requests
    import secrets as _secrets
    from chat_analyzer import channel_login
    login = channel_login(channel_url)
    if not login:
        return []
    q = """query Vods($login: String!, $count: Int!) {
      user(login: $login) { videos(first: $count, type: ARCHIVE) {
        edges { node { id } } } } }"""
    try:
        r = requests.post(
            "https://gql.twitch.tv/gql",
            json={"query": q, "variables": {"login": login, "count": count}},
            headers={"Client-ID": "kimne78kx3ncx6brgo4mv6wki5h1ko",
                     "Device-ID": _secrets.token_hex(16)},
            timeout=20)
        edges = ((((r.json().get("data") or {}).get("user") or {})
                  .get("videos") or {}).get("edges")) or []
        out = [f"https://www.twitch.tv/videos/{e['node']['id']}"
               for e in edges if (e.get("node") or {}).get("id")]
        if not out:
            print(f"vods[{login}]: GQL вернул пусто")
        return out
    except Exception as e:
        print(f"vods[{login}]: GQL не удался ({e}) -> yt-dlp")
        # фоллбек на старый способ
        r = ytdlp(["--flat-playlist", "--print", "%(id)s",
                   "--playlist-end", str(count), channel_url + "/videos"],
                  timeout=120)
        return [f"https://www.twitch.tv/videos/{i}"
                for i in r.stdout.split() if i.isdigit()]
