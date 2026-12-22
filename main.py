# -*- coding: utf-8 -*-
"""Нарезальщик Twitch: VOD (звук + чат) и live-хвосты.

Конвейер VODа:
1. звук -> кривая громкости -> крики + whisper -> маты (сигналы момента)
2. чат VODа -> HypeDetector (хайп-всплески) + концы моментов (чат затих)
3. слияние сигналов -> топ моментов -> нарезка (начало за 30 с до пика,
   хвост продлевается до «затихания» момента — клипы получаются
   законченными: с началом и с концом)
4. на клипы выжигаются караоке-субтитры (subtitle_FIXED.py, белый + жёлтый)
5. клипы публикуются: сайт на Pages (Release + clips.json) + ntfy-пуш
6. готовые клипы уходят в Telegram (если заданы секреты)
"""
import os
import re
import sys
from audio_analyzer import (volume_curve, find_volume_spikes, score_moments,
                            pick_clips, transcribe_clip_words)
from downloader import download_audio, live_url, latest_twitch_vods
from cutter import cut_clips
from config import (CLIP_AFTER_SEC, MIN_VIEWERS,
                    SUBTITLES, SUBS_STYLE, SUBS_FONTSIZE, SUBS_CENSOR, TELEGRAM_SEND,
                    PROFANITY)

def is_twitch(url: str) -> bool:
    return "twitch.tv" in url

def merge_scores(audio_moments: list, chat_spikes: list, chat_ends: tuple = ()) -> list:
    moments = [dict(m) for m in audio_moments]
    for s in chat_spikes:
        near = [m for m in moments if abs(m["t"] - s["t"]) < 30]
        if near:
            near[0]["score"] += s["weight"] * 1.5
        else:
            moments.append({"t": s["t"], "score": float(s["weight"])})
    # конец момента (чат затих): хвост клипа дотягиваем до затихания
    for m in moments:
        for e in chat_ends:
            if m["t"] <= e <= m["t"] + CLIP_AFTER_SEC * 3:
                m["end"] = max(float(m.get("end") or 0), e)
    return sorted(moments, key=lambda m: -m["score"])

def audio_moments(url: str, model_size: str = "base") -> list:
    pcm, words, hits = analyze_audio(url, model_size)
    rms = volume_curve(pcm)
    spikes = find_volume_spikes(rms)
    print(f"Крики: {len(spikes)}, слов: {len(words)}, матов: {len(hits)}")
    return score_moments(spikes, hits)

def analyze_audio(url: str, model_size: str = "base") -> tuple:
    """Скачивает звук и возвращает (pcm_path, words, profanity_hits)."""
    pcm = download_audio(url)
    words = transcribe_words(pcm, model_size)
    hits = profanity_hits(words)
    return pcm, words, hits

# ---------- субтитры ----------

_PROF_SORTED = sorted(PROFANITY, key=len, reverse=True)

def _censor(text: str) -> str:
    if not SUBS_CENSOR:
        return text
    for p in _PROF_SORTED:
        if p in text:
            text = text.replace(p, p[0] + "***")
    return text

def _cues_from_words(words: list, w0: float, w1: float,
                     max_words: int = 3, max_gap: float = 0.6, max_dur: float = 2.5) -> list:
    """Собирает слова в реплики (до 3 слов) и сдвигает к времени клипа."""
    cues = []
    cur: dict | None = None
    for w in words:
        t0, t1 = float(w["t0"]), float(w["t1"])
        if t1 < w0 or t0 > w1:
            continue
        if cur is None:
            cur = {"start": t0, "end": t1, "words": [str(w["word"])]}
        elif (len(cur["words"]) < max_words
              and t0 - cur["end"] <= max_gap
              and (t1 - cur["start"]) <= max_dur):
            cur["words"].append(str(w["word"]))
            cur["end"] = t1
        else:
            cues.append(cur)
            cur = {"start": t0, "end": t1, "words": [str(w["word"])]}
        if t1 >= w1:
            break
    if cur:
        cues.append(cur)
    segs = []
    for c in cues:
        text = _censor(" ".join(c["words"]).strip())
        if not text:
            continue
        segs.append(type("S", (), {
            "start": max(0.0, c["start"] - w0),
            "end": max(0.2, c["end"] - w0),
            "text": text})())
    return segs

def add_subtitles(paths: list, words: list, clips: list) -> list:
    if not SUBTITLES or not paths:
        return []
    import subtitle_FIXED
    sub_cfg = {"style": SUBS_STYLE, "burn": True, "vertical": True,
               "fontsize": SUBS_FONTSIZE, "max_words": 3}
    done = []
    for path, c in zip(paths, clips):
        try:
            cues = _cues_from_words(words, float(c["start"]), float(c["end"]))
            if not cues:
                print(f"Субтитры {os.path.basename(path)}: речи не найдено, пропуск")
                continue
            meta = subtitle_FIXED.make_subtitles_meta(path, {}, sub_cfg, path + ".ass", segs=cues)
            print(f"Субтитры {os.path.basename(path)}: стиль={meta.get('style')} "
                  f"выжжено={meta.get('burned')}")
            done.append(path)
        except Exception as e:
            print(f"Субтитры {path}: ошибка {e}")
    return done

def send_clips(paths: list) -> None:
    if not TELEGRAM_SEND or not paths:
        return
    try:
        from uploader import BOT_TOKEN, CHAT_ID, send_clip
        if not BOT_TOKEN or not CHAT_ID:
            print("Telegram не настроен (секреты не заданы) — клипы останутся в артефактах")
            return
        for p in paths:
            try:
                send_clip(p, "нарезка момента")
            except Exception as e:
                print(f"Telegram, клип {p}: {e}")
    except Exception as e:
        print(f"Telegram: {e}")

# ---------- сценарии ----------

def merge_clip_marks(moments: list, marks: list) -> list:
    """Клипы зрителей = готовые метки хайпа (момент уже отобран толпой).

    Вес: 22 базово + 1.5 за просмотр (до 20) + 8 за каждый доп. клип рядом.
    Ближайшее аудио/чат-окно усиливается, иначе создаётся новое.
    """
    moments = [dict(m) for m in moments]
    for mk in marks:
        score = 22.0 + min(float(mk.get("views", 0)), 20.0) * 1.5 + (float(mk.get("count", 1)) - 1) * 8.0
        near = [m for m in moments if abs(m["t"] - mk["t"]) < 30]
        if near:
            near[0]["score"] += score * 0.6
        else:
            moments.append({"t": float(mk["t"]), "score": score})
    return sorted(moments, key=lambda m: -m["score"])

def build_windows(spikes_chat: list, moments_audio: list, marks: list) -> list:
    """Окна для нейросети: чат-хайп + аудио-всплески + клипы зрителей."""
    wins = []
    for s in spikes_chat or []:
        wins.append({"t": float(s.get("t", 0)), "score": float(s.get("weight", 0)),
                     "top": list(s.get("top") or [])})
    for m in moments_audio or []:
        wins.append({"t": float(m.get("t", 0)), "score": float(m.get("score", 0)),
                     "top": []})
    for mk in marks or []:
        wins.append({"t": float(mk.get("t", 0)),
                     "score": 22.0 + min(float(mk.get("views", 0)), 20.0) * 1.5,
                     "top": []})
    # дедуп близких окон (< 45 c) — оставляем с большим score
    wins.sort(key=lambda w: -w["score"])
    out = []
    for w in wins:
        if all(abs(w["t"] - o["t"]) >= 45 for o in out):
            out.append(w)
    return out

def process_twitch_vod(url: str):
    print(f"=== Twitch VOD: {url} ===")
    from chat_analyzer import (vod_id, vod_meta, fetch_messages,
                               find_chat_spikes, find_hype_spikes, clip_hype_marks)
    vid = vod_id(url)
    meta = vod_meta(vid) if vid else None
    login = (meta or {}).get("login") or ""
    title = (meta or {}).get("title") or ""
    if login:
        print(f"канал: {login} | {title[:70]}")

    # --- быстрая фаза: громкость без whisper (транскрипция только клипов) ---
    pcm = download_audio(url)
    rms = volume_curve(pcm)
    spikes = find_volume_spikes(rms)
    print(f"Крики/всплески громкости: {len(spikes)}")
    moments = score_moments(spikes, [])

    hspikes, ends = [], []
    if vid:
        msgs = fetch_messages(vid)
        hspikes, ends = find_hype_spikes(msgs)
        print(f"Сообщений чата: {len(msgs)}, хайп-всплесков: {len(hspikes)}, "
              f"концов моментов: {len(ends)}")
        moments = merge_scores(moments, hspikes or find_chat_spikes(msgs), ends)

    marks = clip_hype_marks(login, vid) if login else []
    if marks:
        print(f"Зрительских клипов-меток: {len(marks)} -> "
              + ", ".join(f"{int(m['t'])//60}:{int(m['t'])%60:02d}"
                          f"(x{m['count']},★{m['views']})" for m in marks[:8]))
        moments = merge_clip_marks(moments, marks)

    # --- нейро-рейтинг: драки/ссоры/шум/смех/чат/юмор, скучное -> в корзину ---
    try:
        import ai_rank
        wins = build_windows(hspikes, moments, marks)
        ranked = ai_rank.rank_moments(wins, login, title)
        n_before = len(moments)
        moments = ai_rank.apply_to_moments(moments, ranked)
        print(f"Нейро-фильтр: {n_before} -> {len(moments)} моментов "
              f"(движок: {ai_rank.available()}; категории: "
              + ", ".join(sorted({m.get('ai_cat','') for m in moments if m.get('ai_cat')})) + ")")
    except Exception as e:
        print(f"ai: пропущен ({e})")

    clips = pick_clips(moments)
    print(f"Моментов отобрано: {len(clips)}")
    if not clips:
        return url   # обработан, просто без ярких моментов
    paths = cut_clips(url, clips)
    if paths:
        try:
            from vertical import verticalize
            paths = verticalize(paths, login, title)
        except Exception as e:
            print(f"vertical: пропущен ({e})")
    # whisper только по коротким клипам (в ~20 раз быстрее полной транскрипции)
    words = transcribe_clip_words(paths, clips)
    add_subtitles(paths, words, clips)
    publish_site(paths, clips, words, vid, url, login, title)
    send_clips(paths)
    return url if paths else None

def publish_site(paths: list, clips: list, words: list, vid: str | None,
                 vod_url: str = "", channel: str = "", title: str = ""):
    """Заливает клипы в Release, обновляет clips.json (сайт на Pages), ntfy."""
    try:
        import site_publish
        login, vtitle = channel, title
        if not login:
            try:
                from chat_analyzer import vod_meta
                meta = vod_meta(vid) if vid else None
                if meta:
                    login, vtitle = meta.get("login") or "", meta.get("title") or ""
            except Exception:
                pass
        if not login:
            m = re.search(r"twitch\.tv/([a-z0-9_]+)", vod_url or "", re.I)
            login = (m.group(1) if m and m.group(1) != "videos" else "") or "twitch"
        site_publish.publish_clips(paths, clips, words, login, vtitle)
    except Exception as e:
        print(f"Публикация на сайт пропущена: {e}")

def process_twitch_channel(url: str, skip_vods: tuple = ()):
    """Обрабатывает канал: live-хвост или первый необработанный VOD.

    Возвращает ссылку обработанного VODа (для дедупликации) или None.
    """
    from live import process_live
    from chat_analyzer import channel_login, is_too_small
    login = channel_login(url)
    if not login:
        print(f"Не понял ссылку: {url}")
        return None
    print(f"=== Twitch-канал: {login} ===")
    if is_too_small(login):
        print(f"{login}: онлайн меньше {MIN_VIEWERS} — канал пропущен")
        return None
    if live_url(url):
        print("В эфире! Live-режим.")
        process_live(url)
        return None
    vods = latest_twitch_vods(url)
    print(f"Найдено стримов: {len(vods)}")
    for v in vods:
        if v in skip_vods:
            continue
        return process_twitch_vod(v)
    print("Все свежие VODы уже нарезаны")
    return None

def run_pipeline(targets: str, skip_vods: tuple = ()):
    processed = []
    for t in targets.replace(",", " ").split():
        t = t.strip()
        if not t:
            continue
        try:
            if not is_twitch(t):
                print(f"Пропуск (не Twitch): {t}")
                continue
            if "/videos/" in t:
                v = process_twitch_vod(t)
                if v:
                    processed.append(v)
            else:
                v = process_twitch_channel(t, skip_vods)
                if v:
                    processed.append(v)
        except Exception as e:
            print(f"Ошибка по {t}: {e}")
    return processed

if __name__ == "__main__":
    run_pipeline(sys.argv[1] if len(sys.argv) > 1 else "")
