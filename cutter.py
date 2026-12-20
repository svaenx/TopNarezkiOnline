# -*- coding: utf-8 -*-
"""Нарезка видео: качает только фрагменты по таймкодам через yt-dlp."""
import subprocess, os

def fmt(t: float) -> str:
    t = int(t); return f"{t//3600}:{(t%3600)//60:02d}:{t%60:02d}"

def cut_clips(vod_url: str, clips: list[dict], out_dir: str = "clips") -> list[str]:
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
