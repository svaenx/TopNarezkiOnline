# -*- coding: utf-8 -*-
"""Нарезка видео: из файла или докачкой фрагментов."""
import subprocess, os
from yt import ytdlp

def fmt(t: float) -> str:
    t = int(t); return f"{t//3600}:{(t%3600)//60:02d}:{t%60:02d}"

def cut_file_clips(video_path: str, clips: list[dict], out_dir: str = "clips",
                   reencode: bool = True) -> list[str]:
    """Резка из готового файла. reencode=True: точные границы (старт ровно
    с запрошенной секунды, не с ближайшего ключевого кадра — иначе у клипов
    «нет начала»). Дороже по CPU, но клипы короткие."""
    os.makedirs(out_dir, exist_ok=True)
    paths = []
    for i, c in enumerate(clips, 1):
        out = os.path.join(out_dir, f"clip_{i:02d}_{int(c['start'])}s.mp4")
        dur = max(1.0, float(c["end"]) - float(c["start"]))
        # таймаут зависит от длины клипа (длинные клипы — до 30 мин)
        tmo = int(min(3300, max(600, dur * 12)))
        if reencode:
            r = subprocess.run(["ffmpeg", "-hide_banner", "-loglevel", "error",
                                "-ss", fmt(c["start"]), "-i", video_path,
                                "-t", fmt(dur),
                                "-c:v", "libx264", "-preset", "veryfast",
                                "-crf", "25", "-c:a", "aac", "-y", out],
                               capture_output=True, text=True, timeout=tmo)
        else:
            r = subprocess.run(["ffmpeg", "-hide_banner", "-loglevel", "error",
                                "-ss", fmt(c["start"]), "-i", video_path,
                                "-t", fmt(c["end"] - c["start"]),
                                "-c", "copy", "-y", out],
                               capture_output=True, text=True, timeout=300)
        if r.returncode == 0 and os.path.getsize(out) > 100_000:
            print(f"OK: {out}")
            c["_path"] = out
            paths.append(out)
        else:
            print(f"FAIL фрагмента {i}: {r.stderr[-300:]}")
    return paths

def align_clips_to_paths(paths: list[str], clips: list[dict]) -> list[dict]:
    """Возвращает кандидатов строго в порядке успешно созданных файлов.

    Без этого после сбоя первого скачивания второй клип получал субтитры и
    карточку первого из-за zip(paths, clips) в последующих этапах.
    """
    by_path = {c.get("_path"): c for c in clips if c.get("_path")}
    return [by_path[p] for p in paths if p in by_path]


def cut_clips(vod_url: str, clips: list[dict], out_dir: str = "clips") -> list[str]:
    os.makedirs(out_dir, exist_ok=True)
    paths = []
    for i, c in enumerate(clips, 1):
        out = os.path.join(out_dir, f"clip_{i:02d}_{int(c['start'])}s.mp4")
        section = f"*{fmt(c['start'])}-{fmt(c['end'])}"
        args = ["-f", "bv*[height<=1080]+ba/b[height<=1080]",
                "--download-sections", section,
                "--force-keyframes-at-cuts",
                "--merge-output-format", "mp4",
                "-o", out, "--no-playlist", vod_url]
        # длинные секции качаются дольше — таймаут по длительности
        r = ytdlp(args, timeout=int(min(3300, max(1800, (c["end"] - c["start"]) * 6))))
        if os.path.exists(out) and os.path.getsize(out) > 100_000:
            print(f"OK: {out} ({os.path.getsize(out)//1024} KB)")
            c["_path"] = out
            paths.append(out)
        else:
            print(f"FAIL фрагмента {i}: {r.stderr[-400:]}")
    return paths
