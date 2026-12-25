# -*- coding: utf-8 -*-
"""Live-режим: хвосты прямых эфиров.

record_edge(): пишет ЖИВОЙ КРАЙ эфира заданное число секунд. HLS-история
Twitch зажата до ~6 c (плейлист пересоздаётся у live-edge), поэтому
«докачать назад» невозможно — клипы выходят с задержкой ~12 мин, зато
без пропусков и без авторизации.

record_tail(): старая попытка докачки из истории — оставлена, но история
больше не отдаётся, путь не используется.

record_live()/process_live(): старый путь «записать 30 минут в реальном
времени» — оставлен для ручных запусков с указанием канала.
"""
import os
import re
import subprocess
from urllib.parse import urljoin

import requests

from yt import ytdlp, stream_url
from audio_analyzer import (volume_curve, find_volume_spikes, transcribe_words,
                            profanity_hits, score_moments, pick_clips, WORK)

LIVE_WINDOW_MIN = 30
_UA = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64)"}


def _media_playlist(master_url: str) -> str | None:
    """URL медиа-плейлиста с наибольшим битрейтом из мастер-плейлиста."""
    try:
        r = requests.get(master_url, headers=_UA, timeout=20)
        r.raise_for_status()
        best, best_bw = None, -1
        lines = r.text.splitlines()
        for i, ln in enumerate(lines):
            if ln.startswith("#EXT-X-STREAM-INF"):
                m = re.search(r"BANDWIDTH=(\d+)", ln)
                bw = int(m.group(1)) if m else 0
                nxt = lines[i + 1].strip() if i + 1 < len(lines) else ""
                if nxt and not nxt.startswith("#") and bw > best_bw:
                    best, best_bw = nxt, bw
        if not best:
            return None
        return best if best.startswith("http") else urljoin(master_url, best)
    except Exception as e:
        print(f"hls: мастер не разобран ({e})")
        return None


def _history(playlist_url: str) -> tuple[list, float]:
    """Сегменты медиа-плейлиста: [(url, dur)], суммарная длительность истории."""
    r = requests.get(playlist_url, headers=_UA, timeout=20)
    r.raise_for_status()
    segs, total, cur = [], 0.0, None
    for ln in r.text.splitlines():
        ln = ln.strip()
        if ln.startswith("#EXTINF"):
            m = re.search(r"#EXTINF:([\d.]+)", ln)
            cur = float(m.group(1)) if m else 2.0
        elif ln and not ln.startswith("#"):
            if cur is not None:
                segs.append((ln, cur))
                total += cur
            cur = None
    return segs, total


def _as_url(target: str) -> str:
    """Логин или ссылка -> полный URL канала (yt-dlp голый логин не понимает:
    process_live_tail передаёт логин из watcher'а — без этого хвост не записывался)."""
    t = (target or "").strip()
    if t.startswith("http://") or t.startswith("https://"):
        return t
    return f"https://twitch.tv/{t}"


def record_edge(channel_url: str, want_sec: float, return_meta: bool = False):
    """Записывает want_sec секунд от ЖИВОГО КРАЯ эфира (HLS-история Twitch
    теперь ~6 c — писать можно только «вперёд»). Возвращает путь mp4 или None."""
    master = stream_url(_as_url(channel_url))
    if not master:
        print("live: поток не получен")
        return (None, 0.0) if return_meta else None
    want = max(60.0, min(float(want_sec), 16 * 60.0))
    os.makedirs(WORK, exist_ok=True)
    path = os.path.join(WORK, "live_tail.mp4")
    print(f"live: записываю {want / 60:.1f} мин с live-edge...")
    import time as _time
    record_started_wall = _time.time()
    try:
        subprocess.run(["ffmpeg", "-hide_banner", "-loglevel", "error",
                        "-i", master, "-t", str(int(want) + 10),
                        "-c", "copy", "-y", path],
                       timeout=int(want) + 180)
    except subprocess.TimeoutExpired:
        print("live: запись по таймауту (берём что есть)")
    if os.path.exists(path) and os.path.getsize(path) > 1_000_000:
        return (path, record_started_wall) if return_meta else path
    print("live: запись не удалась")
    return (None, record_started_wall) if return_meta else None


def record_tail(channel_url: str, want_sec: float) -> str | None:
    """Докачивает хвост эфира: последние want_sec секунд из истории HLS.

    ffmpeg открывает мастер-плейлист с live_start_index = -(N сегментов)
    — Twitch отдаёт последние сегменты плейлиста задним числом, дальше
    запись идёт в сторону live-edge. Возвращает путь mp4 или None.
    """
    master = stream_url(_as_url(channel_url))
    if not master:
        print("live: поток не получен")
        return None
    media = _media_playlist(master) or master
    try:
        segs, total = _history(media)
    except Exception as e:
        print(f"live: плейлист не прочитан ({e})")
        return None
    if not segs:
        return None
    want = float(want_sec)
    if want > total - 30.0:
        want = total - 30.0                    # не просить больше, чем есть
    if want < 90.0:
        print(f"live: истории мало ({total:.0f} c) — пропускаю")
        return None
    # от live-edge назад набираем want секунд
    acc, idx_start = 0.0, len(segs)
    for i in range(len(segs) - 1, -1, -1):
        acc += segs[i][1]
        if acc >= want:
            idx_start = i
            break
    n = len(segs) - idx_start
    os.makedirs(WORK, exist_ok=True)
    path = os.path.join(WORK, "live_tail.mp4")
    print(f"live: докачиваю хвост {want / 60:.1f} мин ({n} сегментов из {len(segs)})...")
    try:
        subprocess.run(["ffmpeg", "-hide_banner", "-loglevel", "error",
                        "-live_start_index", str(-n), "-i", master,
                        "-t", str(int(want) + 15), "-c", "copy", "-y", path],
                       timeout=int(want) + 300)
    except subprocess.TimeoutExpired:
        print("live: запись хвоста по таймауту (берём что есть)")
    if os.path.exists(path) and os.path.getsize(path) > 1_000_000:
        return path
    print("live: хвост не записался")
    return None


def cleanup(path: str) -> None:
    """Удаляет временные файлы хвоста (mp4 + .pcm)."""
    for p in (path, path + ".pcm", os.path.join(WORK, "tail_audio.pcm")):
        try:
            if p and os.path.exists(p):
                os.remove(p)
        except Exception:
            pass


# ---------- старый путь (ручные запуски) ----------

def record_live(channel_url: str, minutes: int = LIVE_WINDOW_MIN) -> str | None:
    m3u8 = stream_url(_as_url(channel_url))
    if not m3u8:
        return None
    os.makedirs(WORK, exist_ok=True)
    path = os.path.join(WORK, "live.mp4")
    subprocess.run(["ffmpeg", "-hide_banner", "-loglevel", "error",
                    "-i", m3u8, "-t", str(minutes * 60),
                    "-c", "copy", "-y", path],
                   check=True, timeout=minutes * 60 + 300)
    return path


def process_live(channel_url: str) -> list[str]:
    from cutter import cut_file_clips, align_clips_to_paths
    print("Стример в эфире, записываю хвост...")
    path = record_live(channel_url)
    if not path:
        print("Не удалось записать эфир"); return []
    pcm = os.path.join(WORK, "live_audio.pcm")
    subprocess.run(["ffmpeg", "-hide_banner", "-loglevel", "error",
                    "-i", path, "-ac", "1", "-ar", "16000",
                    "-f", "s16le", "-y", pcm], check=True)
    rms = volume_curve(pcm)
    spikes = find_volume_spikes(rms)
    words = transcribe_words(pcm, model_size="base")
    hits = profanity_hits(words)
    clips = pick_clips(score_moments(spikes, hits))
    print(f"Live: моментов найдено: {len(clips)}")
    paths = cut_file_clips(path, clips)
    clips = align_clips_to_paths(paths, clips)
    try:
        from main import add_subtitles, send_clips
        try:
            from vertical import verticalize
            from chat_analyzer import channel_login as _vl
            paths = verticalize(paths, _vl(channel_url) or "", "")
        except Exception as e:
            print(f"Live vertical: {e}")
        add_subtitles(paths, words, clips)
        try:
            from chat_analyzer import channel_login as _cl
            import site_publish as _sp
            _sp.publish_clips(paths, clips, words, _cl(channel_url) or "", "")
        except Exception as e:
            print(f"Публикация live-клипов: {e}")
        send_clips(paths)
    except Exception as e:
        print(f"Постобработка live: {e}")
    return paths
