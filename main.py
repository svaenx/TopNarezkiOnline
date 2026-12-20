# -*- coding: utf-8 -*-
"""Нарезальщик Twitch: VOD (звук + чат) и live-хвосты."""
import sys
from audio_analyzer import (volume_curve, find_volume_spikes, transcribe_words,
                            profanity_hits, score_moments, pick_clips)
from downloader import download_audio, live_url, latest_twitch_vods
from cutter import cut_clips

def is_twitch(url: str) -> bool:
    return "twitch.tv" in url

def merge_scores(audio_moments: list, chat_spikes: list) -> list:
    moments = [dict(m) for m in audio_moments]
    for s in chat_spikes:
        near = [m for m in moments if abs(m["t"] - s["t"]) < 30]
        if near:
            near[0]["score"] += s["weight"] * 1.5
        else:
            moments.append({"t": s["t"], "score": float(s["weight"])})
    return sorted(moments, key=lambda m: -m["score"])

def audio_moments(url: str, model_size: str = "base") -> list:
    pcm = download_audio(url)
    rms = volume_curve(pcm)
    spikes = find_volume_spikes(rms)
    words = transcribe_words(pcm, model_size)
    hits = profanity_hits(words)
    print(f"Крики: {len(spikes)}, слов: {len(words)}, матов: {len(hits)}")
    return score_moments(spikes, hits)

def process_twitch_vod(url: str):
    print(f"=== Twitch VOD: {url} ===")
    moments = audio_moments(url)
    from chat_analyzer import vod_id, fetch_messages, find_chat_spikes
    vid = vod_id(url)
    if vid:
        msgs = fetch_messages(vid)
        spikes = find_chat_spikes(msgs)
        print(f"Сообщений чата: {len(msgs)}, всплесков: {len(spikes)}")
        moments = merge_scores(moments, spikes)
    clips = pick_clips(moments)
    print(f"Моментов отобрано: {len(clips)}")
    if clips:
        cut_clips(url, clips)

def process_twitch_channel(url: str):
    from live import process_live
    from chat_analyzer import channel_login
    login = channel_login(url)
    print(f"=== Twitch-канал: {login} ===")
    if live_url(url):
        print("В эфире! Live-режим.")
        process_live(url)
    else:
        vods = latest_twitch_vods(url)
        print(f"Найдено стримов: {len(vods)}")
        if vods:
            process_twitch_vod(vods[0])
        else:
            print("Стримы не найдены (может, саб-онли или их правда нет)")

def run_pipeline(targets: str):
    for t in targets.replace(",", " ").split():
        t = t.strip()
        if not t:
            continue
        try:
            if not is_twitch(t):
                print(f"Пропуск (не Twitch): {t}")
                continue
            if "/videos/" in t:
                process_twitch_vod(t)
            else:
                process_twitch_channel(t)
        except Exception as e:
            print(f"Ошибка по {t}: {e}")

if __name__ == "__main__":
    run_pipeline(sys.argv[1])
