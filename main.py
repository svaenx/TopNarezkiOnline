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
from cutter import cut_clips, align_clips_to_paths
from config import (CLIP_AFTER_SEC, MIN_VIEWERS,
                    SUBTITLES, SUBS_STYLE, SUBS_FONTSIZE, SUBS_CENSOR, TELEGRAM_SEND,
                    PROFANITY,
                    AI_STRICT, AI_MIN_SCORE, AI_MAX_CLIPS, AI_VISION,
                    AI_FRAME_STEP_SEC, AI_CANDIDATES, AI_RERANK)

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

def build_stream_map(msgs: list, rms, marks: list, duration: float,
                     bucket: int = 60) -> list:
    """Карта ВСЕГО стрима по минутам для нейросети: чат, горячие слова категорий,
    скучные слова, громкость (крики), метки зрительских клипов.

    Нейросеть получает весь стрим целиком — даже минуты без всплесков, но с
    активным чатом или криками, — и сама решает, что резать. Пустые минуты
    (нет чата/криков/меток) в карту не пишем — экономим токены.
    """
    import numpy as np
    from config import MOMENT_CATEGORIES, CATEGORY_WEIGHTS, BORING_WORDS
    msgs = sorted(msgs or [], key=lambda m: float(m.get("t", 0)))
    last_msg = float(msgs[-1]["t"]) if msgs else 0.0
    dur = max(float(duration or 0), last_msg + 1.0, float(len(rms)))
    if dur > 4 * 3600:
        bucket = 120              # длинные стримы: шаг 2 мин (экономия токенов)
    base = float(np.median(rms[rms > 0])) if len(rms) else 0.0
    catw = {w.lower(): c for c, ws in MOMENT_CATEGORIES.items() for w in ws}
    boring = {w.lower() for w in BORING_WORDS}
    marks_t = [float(m["t"]) for m in (marks or [])]
    rows, p = [], 0
    for t0 in range(0, int(dur), bucket):
        chat, hot, bor = 0, {}, 0
        while p < len(msgs) and float(msgs[p]["t"]) < t0:
            p += 1
        q = p
        while q < len(msgs) and float(msgs[q]["t"]) < t0 + bucket:
            chat += 1
            for w in re.findall(r"[а-яёa-z]{3,}", str(msgs[q]["text"])):
                c = catw.get(w)
                if c:
                    hot[c] = hot.get(c, 0.0) + CATEGORY_WEIGHTS[c]
                elif w in boring:
                    bor += 1
            q += 1
        r_seg = rms[t0:t0 + bucket]
        r = float(np.max(r_seg)) if len(r_seg) else 0.0
        loud = round(r / base, 1) if base > 0 else 0.0
        near_mark = any(t0 - bucket < mk < t0 + bucket for mk in marks_t)
        if not chat and not hot and not near_mark and loud < 1.8:
            continue
        rows.append({"t": t0, "chat": chat,
                     "hot": dict(sorted(hot.items(), key=lambda kv: -kv[1])[:3]),
                     "boring": bor, "loud": loud, "clip": int(near_mark)})
    # добиваем карту «тихими» диапазонами: нейросеть видит ВЕСЬ стрим без дыр,
    # включая полную скуку — это тоже информация («здесь ничего не происходило»)
    filled, prev_end = [], 0

    def quiet_row(lo: int, hi: int) -> dict:
        seg = rms[lo:hi] if len(rms) else []
        gloud = round(float(np.max(seg)) / base, 1) if len(seg) and base > 0 else 0.0
        return {"t": lo, "quiet": max(1, int((hi - lo) // bucket)), "chat": 0,
                "hot": {}, "boring": 0, "loud": gloud, "clip": 0}

    for row in rows:
        if row["t"] > prev_end:
            filled.append(quiet_row(prev_end, row["t"]))
        filled.append(row)
        prev_end = row["t"] + bucket
    if prev_end < int(dur):
        filled.append(quiet_row(prev_end, int(dur)))
    return filled[:320]

# ---------- нейро-редактор (общий для VODов и хвостов эфира) ----------

def apply_ai(moments: list, wins: list, login: str, title: str,
             stream_map: list | None = None,
             frames: tuple | None = None) -> tuple[list, bool]:
    """Вердикт нейросети: текст по карте/кандидатам + (опц.) зрение + строгий отбор.

    moments: [{"t","score",...}], wins: окна-кандидаты, stream_map: карта минут
    ВСЕГО стрима, frames: (frames_dir, times, dur) — кадры для зрительской
    проверки кандидатов.
    Возвращает (moments, ai_ok). При AI_STRICT остаются ТОЛЬКО моменты с
    ai_keep=True и оценкой >= AI_MIN_SCORE (не более AI_MAX_CLIPS).
    """
    import ai_rank
    ai_ok = False
    ranked: list = []
    try:
        smap = stream_map or []
        if smap:
            print(f"Карта стрима для нейросети: {len(smap)} минут")
        ranked, extras = ai_rank.rank_moments(wins, login, title, stream_map=smap)
        ai_ok = bool(ai_rank.LAST_ENGINE)
        n_before = len(moments)
        moments = ai_rank.apply_to_moments(moments, ranked)
        # extra: моменты, найденные нейросетью на карте (без сигналов-кандидатов)
        for x in extras or []:
            if not any(abs(m["t"] - float(x["t"])) < 60 for m in moments):
                moments.append({"t": float(x["t"]),
                                "score": 40.0 + 3.0 * float(x.get("score10") or 5),
                                "ai_cat": x.get("cat") or "",
                                "ai_title": x.get("title") or "",
                                "ai_tags": x.get("tags") or [],
                                "ai_score10": float(x.get("score10") or 5),
                                **({"ai_sin": float(x["sin"])} if x.get("sin") else {}),
                                **({"ai_sout": float(x["sout"])} if x.get("sout") else {}),
                                "ai_keep": True, "ai_reviewed": False})
        for m in moments:
            if m.get("ai_reviewed"):
                m["ai_engine"] = ai_rank.LAST_ENGINE
        moments = sorted(moments, key=lambda m: -float(m.get("score", 0)))
        print(f"Нейро-фильтр: {n_before} -> {len(moments)} моментов "
              f"(движок: {ai_rank.LAST_ENGINE or 'эвристика'}; категории: "
              + ", ".join(sorted({m.get('ai_cat', '') for m in moments if m.get('ai_cat')})) + ")")
    except Exception as e:
        print(f"ai: пропущен ({e})")
        return ([], False) if AI_STRICT else (moments, False)

    if AI_STRICT and not ai_ok:
        print("AI-вердикт недоступен — аварийная публикация по эвристике ЗАПРЕЩЕНА")
        return [], False
    if AI_STRICT and AI_RERANK:
        moments = ai_rank.rerank_finalists(moments, login, title)
        finalists_n = sum(1 for m in moments if m.get("ai_reviewed")
                          and m.get("ai_keep")
                          and float(m.get("ai_score10") or 0) >= AI_MIN_SCORE)
        if finalists_n >= 2 and not ai_rank.LAST_RERANK_ENGINE:
            print("Сравнительный rerank недоступен — обработку повторим позже")
            return [], False

    # --- нейросеть смотрит КАДРЫ (если провайдер умеет зрение и кадры есть) ---
    if ai_ok and AI_VISION and ranked and frames and frames[1]:
        fdir, times, vdur = frames
        try:
            import shutil
            import stream_vision as sv
            vdur = float(vdur or 3600)
            ov_step = max(AI_FRAME_STEP_SEC, -(-int(vdur) // (8 * 48)))
            idx = sv.overview_grid(times, ov_step)
            sheets = sv.make_sheets(fdir, [times[k] for k in idx],
                                    files=[f"f{k + 1:06d}.jpg" for k in idx])[:8]
            cand = [m for m in moments][:min(AI_CANDIDATES, 6)]
            tiles = sv.frames_near(fdir, times,
                                   [float(m["t"]) for m in cand],
                                   os.path.join("work", "frames_cand"), per_moment=2)[:12]
            vres = ai_rank.vision_review(
                sheets, tiles,
                [{"i": i, "t": float(m["t"]), "cat": m.get("ai_cat") or "",
                  "title": m.get("ai_title") or ""} for i, m in enumerate(cand)],
                login, title)
            got = {int(v["i"]): v for v in (vres or [])
                   if isinstance(v, dict) and v.get("i") is not None}
            for i, m in enumerate(cand):
                v = got.get(i) or {}
                if "keep" in v:
                    m["ai_keep"] = bool(v["keep"])
                    if not m["ai_keep"]:
                        m["boring"] = True
                try:
                    if v.get("score") is not None:
                        m["ai_score10"] = max(0.0, min(10.0, float(v["score"])))
                except Exception:
                    pass
                if str(v.get("cat", "")).lower() in ai_rank.CATS:
                    m["ai_cat"] = str(v["cat"]).lower()
                if v.get("title"):
                    m["ai_title"] = str(v["title"])[:60]
            moments = sorted([m for m in moments if not m.get("boring")],
                             key=lambda m: -float(m.get("score", 0)))
            print(f"vision: проверено {len(got)}/{len(cand)} кандидатов по кадрам")
            shutil.rmtree(os.path.join("work", "frames_cand"), ignore_errors=True)
        except Exception as e:
            print(f"vision: пропущен ({e})")

    # --- СТРОГО: режем ТОЛЬКО лучшие моменты по мнению нейросети ---
    if ai_ok and AI_STRICT:
        strict = [m for m in moments
                  if m.get("ai_reviewed") and m.get("ai_keep")
                  and float(m.get("ai_score10") or 0) >= AI_MIN_SCORE
                  and float(m.get("ai_engagement") or 0) >= 6
                  and m.get("ai_standalone", True)]
        if strict:
            strict.sort(key=lambda m: (int(m.get("ai_rerank_position") or 999),
                                       -float(m.get("ai_score10") or 0)))
            strict = strict[:AI_MAX_CLIPS]
            print(f"Вердикт нейросети: режу ТОЛЬКО {len(strict)} лучших "
                  f"(порог {AI_MIN_SCORE}/10, кандидатов было {len(moments)})")
            moments = strict
        else:
            print("Нейросеть: достойных моментов на стриме нет — не нарезаем")
            moments = []
    return moments, ai_ok


def process_twitch_vod(url: str):
    import time as _time
    _t0 = _time.time()
    def _stage(name):
        print(f"[тайминг] {name}: {_time.time() - _t0:.0f} c")

    print(f"=== Twitch VOD: {url} ===")
    from chat_analyzer import (vod_id, vod_meta, fetch_messages,
                               find_chat_spikes, find_hype_spikes, clip_hype_marks)
    vid = vod_id(url)
    meta = vod_meta(vid) if vid else None
    login = (meta or {}).get("login") or ""
    title = (meta or {}).get("title") or ""
    dur = float((meta or {}).get("duration") or 0)
    if login:
        print(f"канал: {login} | {title[:70]}")

    # --- чтение стрима: если возможно, кадры для нейросети + звук ОДНИМ проходом
    # (последовательное чтение низкого качества — единственный надёжный путь) ---
    pl = None
    if AI_VISION:
        try:
            import stream_vision as sv
            pl = sv.low_playlist(url)
        except Exception as e:
            print(f"vision: плейлист не получен ({e})")
    fdir = os.path.join("work", "frames_all")
    times: list = []
    pcm_path = os.path.join("work", "audio.pcm")
    if pl:
        try:
            import stream_vision as sv
            times = sv.read_stream(pl, dur or 0, fdir, pcm_path)
        except Exception as e:
            print(f"vision: комбинированное чтение не удалось ({e}) -> только аудио")
            times = []
    if times:
        rms = volume_curve(pcm_path)
        _stage("чтение стрима (кадры+звук)")
    else:
        pcm = download_audio(url)
        rms = volume_curve(pcm)
        _stage("аудио")
    spikes = find_volume_spikes(rms)
    print(f"Крики/всплески громкости: {len(spikes)}")
    moments = score_moments(spikes, [])

    msgs: list = []
    hspikes, ends = [], []
    if vid:
        msgs = fetch_messages(vid)
        hspikes, ends = find_hype_spikes(msgs)
        print(f"Сообщений чата: {len(msgs)}, хайп-всплесков: {len(hspikes)}, "
              f"концов моментов: {len(ends)}")
        moments = merge_scores(moments, hspikes or find_chat_spikes(msgs), ends)
        _stage("чат VODа")

    marks = clip_hype_marks(login, vid) if login else []
    if marks:
        print(f"Зрительских клипов-меток: {len(marks)} -> "
              + ", ".join(f"{int(m['t'])//60}:{int(m['t'])%60:02d}"
                          f"(x{m['count']},★{m['views']})" for m in marks[:8]))
        moments = merge_clip_marks(moments, marks)

    # --- нейро-редактор: карта ВСЕГО стрима + вердикт по кандидатам ---
    import shutil
    smap = build_stream_map(msgs, rms, marks, dur)
    print(f"Карта стрима для нейросети: {len(smap)} минут "
          f"(стрим ~{int(dur or len(rms)) // 60} мин)")
    wins = build_windows(hspikes, moments, marks)
    from audio_analyzer import transcribe_candidate_windows
    wins = transcribe_candidate_windows(pcm_path, wins)
    frames = (fdir, times, dur or float(len(rms))) if times else None
    moments, ai_ok = apply_ai(moments, wins, login, title,
                              stream_map=smap, frames=frames)
    if AI_STRICT and not ai_ok:
        # Временный сбой провайдера НЕ должен навсегда отправлять VOD в done.
        # Если речи для анализа нет — это обоснованные «нет кандидатов», а не сбой.
        if any(str(w.get("transcript") or "").strip() for w in wins):
            print("VOD останется в очереди и будет обработан после восстановления AI")
            return None
        return url
    shutil.rmtree(fdir, ignore_errors=True)
    _stage("вердикт нейросети")

    clips = pick_clips(moments, rms=rms)
    print(f"Моментов отобрано: {len(clips)}")
    if not clips:
        return url   # обработан, просто без ярких моментов
    paths = cut_clips(url, clips)
    clips = align_clips_to_paths(paths, clips)
    _stage("нарезка")
    if paths:
        try:
            from vertical import verticalize
            paths = verticalize(paths, login,
                                [(c.get("ai_title") or "") for c in clips])
        except Exception as e:
            print(f"vertical: пропущен ({e})")
        try:
            from banner_github import bannerize
            # РЕЧЬ транскрибируем ДО баннера (голос рекламы не попадёт в субтитры),
            # баннер поверх, субтитры жжём последними — они всегда поверх баннера
            words = transcribe_clip_words(paths, clips)
            paths = bannerize(paths)          # RubUP в середине, со звуком
        except Exception as e:
            print(f"banner: пропущен ({e})")
            words = transcribe_clip_words(paths, clips)
    else:
        words = transcribe_clip_words(paths, clips)
    add_subtitles(paths, words, clips)
    _stage("вертикализация+субтитры")
    publish_site(paths, clips, words, vid, url, login, title)
    send_clips(paths)
    _stage("публикация")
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

def process_live_tail(login: str, title: str, from_sec: float, to_sec: float,
                      stream_started_ts: float | None = None, return_state: bool = False):
    """БЫСТРЫЙ ЦИКЛ: последние минуты ПРЯМОГО эфира -> готовые клипы.

    from_sec/to_sec — окно в секундах ОТ НАЧАЛА СТРИМА (elapsed). Хвост
    докачивается из HLS-истории (live.py.record_tail), моменты ищутся по
    крикам + меткам зрительских клипов, нейросеть смотрит кадры хвоста и
    решает, что резать (apply_ai). Возвращает число опубликованных клипов.
    """
    import shutil
    import subprocess
    import live as _live
    from audio_analyzer import volume_curve, find_volume_spikes, score_moments
    from cutter import cut_file_clips
    from config import TAIL_MAX_CLIPS, LIVE_TAIL_MIN

    live_state = {"end": float(from_sec), "wall": __import__("time").time()}
    def done(n):
        return (n, live_state) if return_state else n

    print(f"=== Хвост эфира {login}: {int(from_sec) // 60}:{int(from_sec) % 60:02d}"
          f"-{int(to_sec) // 60}:{int(to_sec) % 60:02d} от начала стрима ===")
    # HLS-история Twitch зажата до live-edge (~6 c) — «назад» не докачать,
    # поэтому пишем вперёд to_sec-from_sec секунд; конец файла = to_sec,
    # маркеры зрителей и дедуп-логика мапятся без изменений.
    path, record_wall_start = _live.record_edge(
        login, max(90.0, float(LIVE_TAIL_MIN) * 60.0,
                         float(to_sec) - float(from_sec)), return_meta=True)
    if not path:
        return done(0)
    try:
        from vertical import _probe
        _w, _h, dur = _probe(path)
    except Exception:
        dur = 0.0
    if dur < 90:
        print(f"Хвост слишком короткий ({dur:.0f} c) — пропускаю")
        return done(0)
    # Фактическое начало записи, а не заранее планируемый edge: иначе карточки
    # и метки live-клипов смещались примерно на длину всего файла.
    file_offset = (max(0.0, float(record_wall_start) - float(stream_started_ts))
                   if stream_started_ts else max(0.0, float(to_sec) - dur))
    live_state["end"] = file_offset + dur
    live_state["wall"] = float(record_wall_start) + dur
    start_rel = max(0.0, float(from_sec) - file_offset)  # пропуск перекрытия
    print(f"хвост: {dur:.0f} c файла, покрывает эфир с "
          f"{int(file_offset) // 60}:{int(file_offset) % 60:02d}")

    os.makedirs("work", exist_ok=True)
    pcm = os.path.join("work", "tail_audio.pcm")
    try:
        subprocess.run(["ffmpeg", "-hide_banner", "-loglevel", "error",
                        "-i", path, "-ac", "1", "-ar", "16000",
                        "-f", "s16le", "-y", pcm], check=True, timeout=300)
    except Exception as e:
        print(f"звук хвоста: {e}")
        return done(0)
    rms = volume_curve(pcm)
    spikes = find_volume_spikes(rms)
    print(f"Крики/всплески громкости: {len(spikes)}")
    moments = score_moments(spikes, [])
    # свежая часть файла: моменты из уже нарезанного прошлого не дублируем
    moments = [m for m in moments if float(m["t"]) >= start_rel]

    # метки зрителей: их клипы по ЭТОМУ стриму (смещение от начала эфира)
    marks: list = []
    try:
        from chat_analyzer import clip_hype_marks
        for m in clip_hype_marks(login, None, max_age_hours=6):
            t = float(m["t"]) - file_offset
            if t >= start_rel and t < dur:
                marks.append({"t": t, "count": m.get("count", 1),
                              "views": m.get("views", 0)})
        if marks:
            print(f"Зрительских клипов в хвосте: {len(marks)} -> "
                  + ", ".join(f"{int(m['t']) // 60}:{int(m['t']) % 60:02d}"
                              f"(x{m['count']},★{m['views']})" for m in marks[:8]))
            moments = merge_clip_marks(moments, marks)
    except Exception as e:
        print(f"метки зрителей: {e}")
    if not moments:
        print("Хвост без ярких моментов — не нарезаем")
        return done(0)

    # нейросеть смотрит кадры хвоста
    frames = None
    fdir = os.path.join("work", "frames_tail")
    try:
        import ai_rank as _ar
        import stream_vision as sv
        if _ar.vision_available():
            times = sv.frames_from_file(path, 5, fdir)
            frames = (fdir, times, dur)
    except Exception as e:
        print(f"кадры хвоста: {e}")
    wins = build_windows([], moments, marks)
    from audio_analyzer import transcribe_candidate_windows
    wins = transcribe_candidate_windows(pcm, wins)
    moments, _ai_ok = apply_ai(moments, wins, login, title,
                               stream_map=[], frames=frames)
    shutil.rmtree(fdir, ignore_errors=True)
    if not moments:
        return done(0)

    clips = pick_clips(moments, rms=rms)[:TAIL_MAX_CLIPS]
    print(f"Моментов отобрано из хвоста: {len(clips)}")
    if not clips:
        return done(0)
    paths = cut_file_clips(path, clips)
    clips = align_clips_to_paths(paths, clips)
    if not paths:
        return done(0)
    try:
        from vertical import verticalize
        paths = verticalize(paths, login,
                            [(c.get("ai_title") or "") for c in clips])
    except Exception as e:
        print(f"vertical: пропущен ({e})")
    try:
        from banner_github import bannerize
        words = transcribe_clip_words(paths, clips)   # речь до баннера
        paths = bannerize(paths)              # RubUP в середине, со звуком
    except Exception as e:
        print(f"banner: пропущен ({e})")
        words = transcribe_clip_words(paths, clips)
    add_subtitles(paths, words, clips)
    # на карточки сайта — времена ОТ НАЧАЛА СТРИМА (как у VODов)
    for c in clips:
        c["start"] = file_offset + float(c["start"])
        c["end"] = file_offset + float(c["end"])
    publish_site(paths, clips, words, None, "", login, title)
    send_clips(paths)
    return done(len(paths))


def _tail_now(url: str) -> int:
    """Быстрый хвост «прямо сейчас»: последние ~LIVE_TAIL_MIN минут эфира.

    Дублирует окно watcher'а, но не зависит от его state — для ручных
    запусков и деградаций GQL. Возвращает число опубликованных клипов."""
    import time as _t
    from datetime import datetime
    import requests as _rq
    from chat_analyzer import GQL_URL, _headers, channel_login
    from config import LIVE_TAIL_MIN
    login = channel_login(url)
    if not login:
        print("Не понял канал:", url)
        return 0
    st = {}
    try:
        q = '{ user(login: "%s") { stream { createdAt title } } }' % login
        r = _rq.post(GQL_URL, json={"query": q}, headers=_headers(), timeout=20)
        st = ((r.json().get("data") or {}).get("user") or {}).get("stream") or {}
    except Exception as e:
        print(f"GQL createdAt: {e}")
        return 0
    try:
        ts = datetime.fromisoformat(
            str(st.get("createdAt") or "").replace("Z", "+00:00")).timestamp()
    except Exception:
        print("GQL: не понял время начала эфира")
        return 0
    edge = max(180.0, (_t.time() - ts) - 45.0)      # отступ от live-edge
    start = max(0.0, edge - LIVE_TAIL_MIN * 60.0)
    if edge - start < 150:
        print("Эфир только начался — хвост подождёт следующего прогона")
        return 0
    return process_live_tail(login, str(st.get("title") or ""), start, edge,
                             stream_started_ts=ts)


def process_twitch_channel(url: str, skip_vods: tuple = ()):
    """Обрабатывает канал: live-хвост или первый необработанный VOD.

    Возвращает ссылку обработанного VODа (для дедупликации) или None.
    """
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
        # БЫСТРЫЙ хвост (~12 мин) вместо старой 30-минутной записи в реальном
        # времени: та растягивала прогон до ~80 минут и шла мимо нейросети.
        # process_live остаётся только для ручных экспериментов.
        print("В эфире! Быстрый хвост эфира (нейросеть смотрит кадры).")
        try:
            _tail_now(url)
        except Exception as e:
            print(f"быстрый хвост не удался ({e}) — канал пропущен")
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
    # предохранитель: молчащий сокет (120 с без ответа) рвётся сам —
    # прогон падает с ошибкой вместо вечного висения (см. watcher.py)
    import socket as _socket
    _socket.setdefaulttimeout(120)
    run_pipeline(sys.argv[1] if len(sys.argv) > 1 else "")
