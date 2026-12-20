# -*- coding: utf-8 -*-
"""Детект моментов по АУДИО стрима: громкость/крики + маты через whisper.
Работает для YouTube и Twitch одинаково. Чат — только усилитель (Twitch)."""
import subprocess, os, json
import numpy as np
from config import PROFANITY, CLIP_BEFORE_SEC, CLIP_AFTER_SEC, MIN_CLIP_GAP_SEC, MAX_CLIPS_PER_STREAM

WORK = "work"

def download_audio(vod_url: str) -> str:
    """Качает только звук стрима в wav 16kHz mono."""
    os.makedirs(WORK, exist_ok=True)
    raw = os.path.join(WORK, "audio.pcm")
    subprocess.run([
        "yt-dlp", "-f", "ba", "-o", "-", vod_url,
        "|", "ffmpeg"  # заглушка, реальный пайп ниже
    ], shell=False, capture_output=True)  # не используем, для ясности
    # корректный вариант: yt-dlp -> ffmpeg через shell
    cmd = (f'yt-dlp -f ba -o - "{vod_url}" | '
           f'ffmpeg -hide_banner -loglevel error -i pipe:0 '
           f'-ac 1 -ar 16000 -f s16le -y "{raw}"')
    subprocess.run(cmd, shell=True, check=True, timeout=5400)
    return raw

def volume_curve(pcm_path: str, sr: int = 16000, win: int = 1) -> np.ndarray:
    """RMS громкости для каждой секунды."""
    data = np.fromfile(pcm_path, dtype=np.int16).astype(np.float32) / 32768.0
    n = len(data) // sr
    rms = np.sqrt((data[:n*sr].reshape(n, sr) ** 2).mean(axis=1))
    return rms

def find_volume_spikes(rms: np.ndarray, factor: float = 2.2, min_rms: float = 0.05) -> list[dict]:
    """Секунды с криком/смехом/ором — сильный всплеск громкости."""
    base = np.percentile(rms, 70)          # фоновая громкость
    spikes = []
    i = 0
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

def transcribe_words(pcm_path: str, model_size: str = "small") -> list[dict]:
    """Whisper: слова с таймкодами. Возвращает [{t0, t1, word}]."""
    from faster_whisper import WhisperModel
    model = WhisperModel(model_size, device="cpu", compute_type="int8")
    wav = os.path.join(WORK, "audio.wav")
    subprocess.run(["ffmpeg", "-hide_banner", "-loglevel", "error",
                    "-f", "s16le", "-ar", "16000", "-ac", "1",
                    "-i", pcm_path, "-y", wav], check=True)
    segments, _ = model.transcribe(wav, language="ru",
                                   word_timestamps=True, vad_filter=True)
    words = []
    for seg in segments:
        for w in (seg.words or []):
            words.append({"t0": w.start, "t1": w.end,
                          "word": w.word.lower().strip()})
    return words

def profanity_hits(words: list[dict]) -> list[dict]:
    """Слова из PROFANITY -> таймкоды."""
    hits = []
    for w in words:
        if any(p in w["word"] for p in PROFANITY):
            hits.append({"t": w["t0"], "word": w["word"]})
    return hits

def score_moments(vol_spikes: list[dict], hits: list[dict]) -> list[dict]:
    """Складываем сигналы: крик + рядом мат = жирный момент."""
    moments = []
    for s in vol_spikes:
        near = sum(1 for h in hits if abs(h["t"] - s["t"]) < 20)
        moments.append({"t": s["t"], "score": s["peak"] * 10 + near * 15,
                        "shout": True, "profanity_near": near})
    for h in hits:
        if not any(abs(m["t"] - h["t"]) < 20 for m in moments):
            moments.append({"t": h["t"], "score": 15.0,
                            "shout": False, "profanity_near": 1})
    moments.sort(key=lambda m: -m["score"])
    return moments

def pick_clips(moments: list[dict]) -> list[dict]:
    clips = []
    for m in moments:
        start, end = max(0, m["t"] - CLIP_BEFORE_SEC), m["t"] + CLIP_AFTER_SEC
        if any(not (end < c["start"] - MIN_CLIP_GAP_SEC or
                    start > c["end"] + MIN_CLIP_GAP_SEC) for c in clips):
            continue
        clips.append({"start": start, "end": end, "score": round(m["score"], 1)})
        if len(clips) >= MAX_CLIPS_PER_STREAM:
            break
    return clips

def find_moments_audio(vod_url: str, model_size: str = "small") -> list[dict]:
    """Полный аудио-прогон: звук -> крики + маты -> лучшие клипы."""
    pcm = download_audio(vod_url)
    rms = volume_curve(pcm)
    spikes = find_volume_spikes(rms)
    print(f"Крики/всплески громкости: {len(spikes)}")
    words = transcribe_words(pcm, model_size)
    print(f"Слов распознано: {len(words)}")
    hits = profanity_hits(words)
    print(f"Матов найдено: {len(hits)}")
    json.dump(words, open(os.path.join(WORK, "words.json"), "w"),
              ensure_ascii=False)
    return pick_clips(score_moments(spikes, hits))
