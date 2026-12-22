# -*- coding: utf-8 -*-
"""Детект моментов по АУДИО: громкость/крики + маты через whisper."""
import subprocess, os, json
import numpy as np
from config import PROFANITY, CLIP_BEFORE_SEC, CLIP_AFTER_SEC, MIN_CLIP_GAP_SEC, MAX_CLIPS_PER_STREAM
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

def transcribe_words(pcm_path: str, model_size: str = "base") -> list[dict]:
    from faster_whisper import WhisperModel
    model = WhisperModel(ensure_model(model_size), device="cpu", compute_type="int8")
    wav = os.path.join(WORK, "audio.wav")
    subprocess.run(["ffmpeg", "-hide_banner", "-loglevel", "error",
                    "-f", "s16le", "-ar", "16000", "-ac", "1",
                    "-i", pcm_path, "-y", wav], check=True)
    segments, _ = model.transcribe(wav, language="ru",
                                   word_timestamps=True, vad_filter=True)
    return [{"t0": w.start, "t1": w.end, "word": w.word.lower().strip()}
            for seg in segments for w in (seg.words or [])]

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

def pick_clips(moments: list[dict]) -> list[dict]:
    clips = []
    for m in moments:
        start, end = max(0, m["t"] - CLIP_BEFORE_SEC), m["t"] + CLIP_AFTER_SEC
        # «конец момента» из чата (чат затих): продлеваем хвост,
        # но не более чем в 3 раза дальше стандартного окна
        tail = min(float(m.get("end") or 0), m["t"] + CLIP_AFTER_SEC * 3)
        end = max(end, tail)
        if any(not (end < c["start"] - MIN_CLIP_GAP_SEC or
                    start > c["end"] + MIN_CLIP_GAP_SEC) for c in clips):
            continue
        clips.append({"start": start, "end": end, "score": round(m["score"], 1),
                      **{k: m[k] for k in ("ai_cat", "ai_title", "ai_tags")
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
                          model_size: str = "base") -> list[dict]:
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
