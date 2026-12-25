# -*- coding: utf-8 -*-
"""Детект моментов по АУДИО: громкость/крики + маты через whisper."""
import subprocess, os, json
import numpy as np
from config import (PROFANITY, CLIP_BEFORE_SEC, CLIP_AFTER_SEC, MIN_CLIP_GAP_SEC,
                    MAX_CLIPS_PER_STREAM, WHISPER_CLIP_MODEL, CLIP_MIN_SEC, CLIP_MAX_SEC,
                    AI_TRANSCRIBE_CANDIDATES, AI_TRANSCRIBE_BEFORE,
                    AI_TRANSCRIBE_AFTER)
from downloader import download_audio

WORK = "work"

def volume_curve(pcm_path: str, sr: int = 16000) -> np.ndarray:
    data = np.fromfile(pcm_path, dtype=np.int16).astype(np.float32) / 32768.0
    n = len(data) // sr
    return np.sqrt((data[:n*sr].reshape(n, sr) ** 2).mean(axis=1))

def find_volume_spikes(rms: np.ndarray, factor: float = 2.2, min_rms: float = 0.05) -> list[dict]:
    base = np.percentile(rms, 70)
    spikes, i = [], 0
    while i < len(rms):
        if rms[i] > max(base * factor, min_rms):
            j = i
            while j < len(rms) and rms[j] > base * 1.3:
                j += 1
            spikes.append({"t": i, "peak": float(rms[i:j].max()), "dur": j - i})
            i = j
        else:
            i += 1
    return spikes

MODEL_FILES = ["config.json", "generation_config.json", "model.bin",
               "tokenizer.json", "vocabulary.txt"]

def ensure_model(model_size: str = "base") -> str:
    """Качает модель whisper напрямую (обход багов huggingface_hub).

    Необязательные файлы (generation_config.json и т.п.) могут отсутствовать
    у некоторых размеров модели — их отсутствие не критично.
    """
    import requests
    d = os.path.join(WORK, f"whisper-{model_size}")
    if os.path.exists(os.path.join(d, "model.bin")):
        return d
    os.makedirs(d, exist_ok=True)
    base = f"https://huggingface.co/Systran/faster-whisper-{model_size}/resolve/main"
    for f in MODEL_FILES:
        try:
            r = requests.get(f"{base}/{f}", stream=True, timeout=300)
            if r.status_code == 404 and f != "model.bin":
                print(f"модель: {f} отсутствует (не критично), пропускаю")
                continue
            r.raise_for_status()
        except requests.RequestException:
            if f == "model.bin":
                raise
            print(f"модель: {f} не скачался (не критично), пропускаю")
            continue
        with open(os.path.join(d, f), "wb") as fh:
            for chunk in r.iter_content(1 << 20):
                fh.write(chunk)
        print(f"модель: {f} скачан")
    return d

def transcribe_words(pcm_path: str, model_size: str = WHISPER_CLIP_MODEL) -> list[dict]:
    from faster_whisper import WhisperModel
    model = WhisperModel(ensure_model(model_size), device="cpu", compute_type="int8")
    wav = os.path.join(WORK, "audio.wav")
    subprocess.run(["ffmpeg", "-hide_banner", "-loglevel", "error",
                    "-f", "s16le", "-ar", "16000", "-ac", "1",
                    "-i", pcm_path, "-y", wav], check=True)
    # condition_on_previous_text=False: без него whisper «залипает» и повторяет
    # одну галлюцинацию по всему клипу (та самая «МЕНЯ НЕ ВАЛИТСЯ»).
    # initial_prompt настраивает модель на разговорную речь стрима.
    segments, _ = model.transcribe(
        wav, language="ru", word_timestamps=True, vad_filter=True,
        condition_on_previous_text=False,
        initial_prompt="Разговорный русский стрим, живая речь со сленгом.")
    out = []
    for seg in segments:
        for w in (seg.words or []):
            word = (w.word or "").lower().strip()
            # мусорные «слова» (галлюцинации: одиночные символы, иностранные вставки)
            letters = sum(1 for c in word if c.isalpha())
            if letters < 1:
                continue
            if letters == 1 and word not in ("а", "и", "в", "с", "к", "у", "о", "я", "а"):
                continue
            out.append({"t0": w.start, "t1": w.end, "word": word})
    return out

def transcribe_candidate_windows(pcm_path: str, windows: list[dict],
                                 limit: int = AI_TRANSCRIBE_CANDIDATES,
                                 model_size: str = WHISPER_CLIP_MODEL) -> list[dict]:
    """Распознаёт речь ДО AI-отбора, одной загрузкой Whisper.

    Берёт сильные кандидаты плюс равномерное покрытие хвоста списка. В каждое
    окно входит контекст до/после пика, поэтому модель оценивает историю, а не
    набор сообщений чата. Whisper принимает numpy-массив — временные файлы и
    повторная загрузка модели для каждого окна не нужны.
    """
    from faster_whisper import WhisperModel
    if not windows or limit <= 0:
        return windows
    ordered = sorted(windows, key=lambda w: -float(w.get("score") or 0))
    strong_n = min(len(ordered), max(1, int(limit * 0.75)))
    selected = ordered[:strong_n]
    selected_ids = {id(w) for w in selected}
    rest = sorted((w for w in ordered[strong_n:] if id(w) not in selected_ids),
                  key=lambda w: float(w.get("t") or 0))
    slots = max(0, limit - len(selected))
    if rest and slots:
        # Равномерные позиции без повторов: хороший, но не громкий момент тоже
        # получает шанс попасть в семантический отбор.
        idxs = sorted({min(len(rest) - 1, int((i + 0.5) * len(rest) / slots))
                       for i in range(slots)})
        selected.extend(rest[i] for i in idxs)
    selected = selected[:limit]
    total = os.path.getsize(pcm_path) // 2
    pcm = np.memmap(pcm_path, dtype=np.int16, mode="r", shape=(total,))
    model = WhisperModel(ensure_model(model_size), device="cpu", compute_type="int8")
    sr = 16000
    for i, w in enumerate(selected, 1):
        t = max(0.0, float(w.get("t") or 0))
        lo = max(0.0, t - AI_TRANSCRIBE_BEFORE)
        hi = min(total / sr, t + AI_TRANSCRIBE_AFTER)
        if hi - lo < 4:
            w["transcript"] = ""
            continue
        audio = np.asarray(pcm[int(lo * sr):int(hi * sr)], dtype=np.float32) / 32768.0
        try:
            segments, _ = model.transcribe(
                audio, language="ru", word_timestamps=False, vad_filter=True,
                beam_size=2, condition_on_previous_text=False,
                initial_prompt="Разговорный русский стрим, живая речь со сленгом.")
            parts = []
            for seg in segments:
                text = " ".join(str(seg.text or "").split())
                if text:
                    stamp = int(lo + float(seg.start))
                    parts.append(f"[{stamp}] {text}")
            w["transcript"] = "\n".join(parts)[:2400]
            w["context_start"] = lo
            w["context_end"] = hi
            print(f"speech[{i}/{len(selected)}] t={int(t)}: "
                  f"{len(w['transcript'])} символов")
        except Exception as e:
            w["transcript"] = ""
            print(f"speech[{i}/{len(selected)}] t={int(t)}: {e}")
    return windows


def profanity_hits(words: list[dict]) -> list[dict]:
    return [{"t": w["t0"], "word": w["word"]} for w in words
            if any(p in w["word"] for p in PROFANITY)]

def score_moments(vol_spikes: list[dict], hits: list[dict]) -> list[dict]:
    moments = [{"t": s["t"], "score": s["peak"] * 10 +
                sum(1 for h in hits if abs(h["t"] - s["t"]) < 20) * 15}
               for s in vol_spikes]
    for h in hits:
        if not any(abs(m["t"] - h["t"]) < 20 for m in moments):
            moments.append({"t": h["t"], "score": 15.0})
    return sorted(moments, key=lambda m: -m["score"])

def _quiet_start(rms: np.ndarray, peak: int, cand_start: int, base: float) -> int:
    """Логическое начало: последняя «тихая точка» перед пиком.

    Сканируем назад от peak-8 к cand_start; если находим окно 2 c, где звук
    ниже 1.2*базы (пауза перед действием) — начинаем от него: у клипа
    появляется естественное начало, а не «середина фразы».
    """
    n = len(rms)
    # ищем в двойном окне: сцена может начинаться раньше, чем peak-30
    lo = max(0, int(cand_start) - CLIP_BEFORE_SEC)
    hi = max(lo, min(int(peak) - 8, n - 3))
    i = hi
    while i >= lo:
        seg = rms[i:min(i + 2, n)]
        if len(seg) and float(np.max(seg)) < base * 1.2:
            return max(lo, min(i + 1, int(peak) - 6))
        i -= 1
    return lo


def _quiet_end(rms: np.ndarray, peak: int, cand_end: int, cap: int,
               base: float) -> int:
    """Логический конец: первая пауза после пика (4 c тишины < 1.35*базы).

    Хвост тянем до затихания действия (максимум до cap — конца по чату),
    а не обрываем ровно через CLIP_AFTER_SEC — у клипа появляется завершение.
    """
    n = len(rms)
    lo = max(int(peak) + 12, int(cand_end) - 25)
    hi = min(int(cap), n - 4)
    if hi <= lo:
        return min(max(int(cand_end), int(peak) + 10), int(cap))
    i = lo
    while i <= hi:
        seg = rms[i:min(i + 4, n)]
        if len(seg) and float(np.max(seg)) < base * 1.35:
            return min(i + 3, int(cap))
        i += 1
    return int(cap)


def pick_clips(moments: list[dict], rms: np.ndarray | None = None) -> list[dict]:
    """Моменты -> окна клипов. Если дан rms (кривая громкости), границы
    подгоняются под реальные паузы: начало = тихая точка перед пиком,
    конец = затихание действия (или затихание чата, что позже)."""
    base = None
    if rms is not None and len(rms):
        pos = rms[rms > 0]
        if len(pos):
            # 25-й процентиль = уровень «пауз»: устойчив даже когда шум
            # занимает большую часть стрима (медиана съезжала в шум)
            base = float(np.percentile(pos, 25))
    clips = []
    for m in moments:
        # логические границы от нейросети (sin = сек до пика, sout = сек после):
        # клип открывается с завязки и закрывается на развязке. ДЛИНА КЛИПА
        # жёстко 25-35 c (просьба пользователя): итог зажимается ниже.
        before = CLIP_BEFORE_SEC
        after = CLIP_AFTER_SEC
        if m.get("ai_sin") is not None:
            try:
                before = float(min(15.0, max(5.0, float(m["ai_sin"]))))
            except Exception:
                pass
        if m.get("ai_sout") is not None:
            try:
                after = float(min(20.0, max(10.0, float(m["ai_sout"]))))
            except Exception:
                pass
        start, end = max(0, m["t"] - before), m["t"] + after
        # «конец момента» из чата (чат затих): продлеваем хвост,
        # но не дальше жёсткого лимита длины
        tail = min(float(m.get("end") or 0), m["t"] + after)
        end = max(end, tail)
        if base and rms is not None and len(rms):
            start = _quiet_start(rms, m["t"], start, base)
            end = _quiet_end(rms, m["t"], end, end, base)
        # ЖЁСТКАЯ длина 25-35 c: если длиннее — подрезаем (старт двигаем
        # максимум до пик-15, чтобы завязка осталась); если короче — дотягиваем
        if end - start > CLIP_MAX_SEC:
            s2 = end - CLIP_MAX_SEC
            if s2 >= m["t"] - 15.0:
                start = s2
            else:
                end = start + CLIP_MAX_SEC
        if end - start < CLIP_MIN_SEC:
            end = start + CLIP_MIN_SEC
        if any(not (end < c["start"] - MIN_CLIP_GAP_SEC or
                    start > c["end"] + MIN_CLIP_GAP_SEC) for c in clips):
            continue
        clips.append({"start": start, "end": end, "score": round(m["score"], 1),
                      **{k: m[k] for k in ("ai_cat", "ai_title", "ai_tags", "ai_score10",
                             "ai_engagement", "ai_reason", "ai_quote",
                             "ai_transcript", "ai_engine", "ai_reviewed",
                             "ai_rerank_position")
                         if m.get(k)}})
        if len(clips) >= MAX_CLIPS_PER_STREAM:
            break
    return clips

def find_moments_audio(url: str, model_size: str = "base") -> list[dict]:
    pcm = download_audio(url)
    rms = volume_curve(pcm)
    spikes = find_volume_spikes(rms)
    print(f"Крики/всплески громкости: {len(spikes)}")
    words = transcribe_words(pcm, model_size)
    print(f"Слов распознано: {len(words)}")
    hits = profanity_hits(words)
    print(f"Матов найдено: {len(hits)}")
    json.dump(words, open(os.path.join(WORK, "words.json"), "w"), ensure_ascii=False)
    return pick_clips(score_moments(spikes, hits))

def transcribe_clip_words(clip_paths: list[str], clips: list[dict],
                          model_size: str = WHISPER_CLIP_MODEL) -> list[dict]:
    """Whisper ТОЛЬКО по нарезанным клипам (вместо всего VODа).

    Это ускоряет прогон в ~20 раз: вместо 2-4 часов транскрипции 8-часового
    стрима — по ~15-25 секунд на каждый минутный клип. Времена слов сдвигаются
    к абсолютному времени VODа (t0 += start), как будто распознали весь стрим —
    субтитры и подписи работают без изменений.
    """
    import subprocess as _sp
    words: list[dict] = []
    for path, c in zip(clip_paths, clips):
        if not os.path.exists(path):
            continue
        start = float(c.get("start", 0))
        pcm_clip = path + ".pcm"
        try:
            _sp.run(["ffmpeg", "-hide_banner", "-loglevel", "error",
                     "-i", path, "-ac", "1", "-ar", "16000",
                     "-f", "s16le", "-y", pcm_clip], check=True, timeout=180)
            w = transcribe_words(pcm_clip, model_size)
            shifted = [{"t0": x["t0"] + start, "t1": x["t1"] + start,
                        "word": x["word"]} for x in w]
            words.extend(shifted)
            print(f"whisper[{os.path.basename(path)}]: {len(shifted)} слов")
        except Exception as e:
            print(f"whisper[{path}]: {e}")
        finally:
            if os.path.exists(pcm_clip):
                os.remove(pcm_clip)
    words.sort(key=lambda x: x["t0"])
    print(f"Слов распознано (по клипам): {len(words)}")
    return words
