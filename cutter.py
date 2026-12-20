# -*- coding: utf-8 -*-
"""Нарезка видео: из файла или докачкой фрагментов с YouTube."""
import subprocess, os

def fmt(t: float) -> str:
    t = int(t); return f"{t//3600}:{(t%3600)//60:02d}:{t%60:02d}"

def cut_file_clips(video_path: str, clips: list[dict],
                   out_dir: str = "clips") -> list[str]:
    """Режет уже скачанный файл (для live-режима)."""
    os.makedirs(out_dir, exist_ok=True)
    paths = []
    for i, c in enumerate(clips, 1):
        out = os.path.join(out_dir, f"clip_{i:02d}_{int(c['start'])}s.mp4")
        subprocess.run([
            "ffmpeg", "-hide_banner", "-loglevel", "error",
            "-ss", fmt(c["start"]), "-i", video_path,
            "-t", fmt(c["end"] - c["start"]),
            "-c", "copy", "-y", out],
            check=True, timeout=300)
        if os.path.getsize(out) > 100_000:
            print(f"OK: {out}")
            paths.append(out)
    return paths

def cut_clips(vod_url: str, clips: list[dict], out_dir: str = "clips") -> list[str]:
    """Качает только нужные фрагменты VODа через yt-dlp."""
    os.makedirs(out_dir, exist_ok=True)
    paths = []
    for i, c in enumerate(clips, 1):
        out = os.path.join(out_dir, f"clip_{i:02d}_{int(c['start'])}s.mp4")
        section = f"*{fmt(c['start'])}-{fmt(c['end'])}"
        r = subprocess.run([
            "yt-dlp", "-f", "bv*[height<=720]+ba/b[height<=720]",
            "--download-sections", section,
            "--force-keyframes-at-cuts",
            "--merge-output-format", "mp4",
            "-o", out, "--no-playlist", vod_url],
            capture_output=True, text=True, timeout=1800)
        if os.path.exists(out) and os.path.getsize(out) > 100_000:
            print(f"OK: {out} ({os.path.getsize(out)//1024} KB)")
            paths.append(out)
        else:
            print(f"FAIL фрагмента {i}: {r.stderr[-400:]}")
    return paths
