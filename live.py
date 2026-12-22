# -*- coding: utf-8 -*-
"""Live-режим: поймать хвост прямого эфира, найти моменты, нарезать."""
import subprocess, os
from yt import ytdlp, stream_url
from audio_analyzer import (volume_curve, find_volume_spikes, transcribe_words,
                            profanity_hits, score_moments, pick_clips, WORK)

LIVE_WINDOW_MIN = 30

def record_live(channel_url: str, minutes: int = LIVE_WINDOW_MIN) -> str | None:
    m3u8 = stream_url(channel_url)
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
    from cutter import cut_file_clips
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
