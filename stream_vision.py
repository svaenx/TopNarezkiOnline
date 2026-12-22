# -*- coding: utf-8 -*-
"""Кадры стрима для нейросети: нейросеть должна ВИДЕТЬ стрим.

1. low_playlist() — прямая ссылка на низкое качество VODа (360p/160p):
   дешёвая раскадровка без скачивания всего видео в полном качестве.
2. sample_frames() — 1 кадр каждые AI_FRAME_STEP_SEC секунд по всему VODу:
   ffmpeg читает HLS-плейлист и сохраняет кадры по сетке шага.
3. make_sheets() — листы-раскадровки: сетка кадров с таймкодами на каждом
   (чч:мм:сс), по 48 кадров (6x8) на лист. 8-часовой стрим = ~6 листов.
4. candidate_tiles() — крупные кадры возле каждого кандидата (3 кадра
   с шагом 15 c), чтобы нейросеть проверила момент вблизи.

Листы + кадры кандидатов отправляются нейросети одним запросом.
"""
import os
import subprocess

from config import AI_FRAME_STEP_SEC, AI_CANDIDATES

WORK = "work"
COLS = 6  # кадров в строке листа


def fmt_t(t: float) -> str:
    t = int(t)
    return f"{t//3600}:{(t%3600)//60:02d}:{t%60:02d}"


def low_playlist(vod_url: str) -> str | None:
    """URL низкокачественного варианта VODа (для дешёвой раскадровки)."""
    from yt import ytdlp
    try:
        r = ytdlp(["-g", "-f", "b[height<=360]/wv*", "--no-playlist", vod_url],
                  timeout=120)
        urls = [u for u in r.stdout.strip().splitlines() if u.startswith("http")]
        return urls[0] if urls else None
    except Exception as e:
        print(f"vision: плейлист не получен ({e})")
        return None


def sample_frames(playlist: str, duration: float, out_dir: str,
                  step: int = AI_FRAME_STEP_SEC) -> list[float]:
    """1 кадр каждые step секунд -> список времён кадров (сек от начала).

    playlist может быть и HLS-ссылкой, и локальным файлом (для тестов):
    ffmpeg обрабатывает оба одинаково.
    """
    os.makedirs(out_dir, exist_ok=True)
    pat = os.path.join(out_dir, "f%06d.jpg")
    subprocess.run(["ffmpeg", "-hide_banner", "-loglevel", "error",
                    "-t", str(max(1, int(duration) + 5)), "-i", playlist,
                    "-vf", f"fps=1/{int(step)},scale=320:-2", "-q:v", "7",
                    "-y", pat],
                   check=True, timeout=2400)
    n = len([f for f in os.listdir(out_dir) if f.endswith(".jpg")])
    return [i * step for i in range(n)]


def make_sheets(frame_dir: str, times: list[float],
                per_sheet: int = 48) -> list[str]:
    """Листы-раскадровки: сетка кадров, на каждом подписан таймкод."""
    from PIL import Image, ImageDraw, ImageFont
    files = sorted(f for f in os.listdir(frame_dir) if f.endswith(".jpg"))
    if not files:
        return []
    os.makedirs(WORK, exist_ok=True)
    try:
        font = ImageFont.load_default(size=16)
    except Exception:
        font = ImageFont.load_default()
    tiles_w = tiles_h = label_h = None
    sheets: list[str] = []
    for s in range(0, len(files), per_sheet):
        batch = files[s:s + per_sheet]
        imgs = [Image.open(os.path.join(frame_dir, f)) for f in batch]
        if tiles_w is None:
            tiles_w, tiles_h = imgs[0].size
            label_h = 20
        cols = COLS
        rows = (len(batch) + cols - 1) // cols
        sheet = Image.new("RGB", (cols * tiles_w, rows * (tiles_h + label_h)),
                          (14, 14, 18))
        draw = ImageDraw.Draw(sheet)
        for i, (im, f) in enumerate(zip(imgs, batch)):
            t = times[s + i] if s + i < len(times) else 0
            x, y = (i % cols) * tiles_w, (i // cols) * (tiles_h + label_h)
            draw.text((x + 3, y + 2), fmt_t(t), fill=(255, 215, 0), font=font)
            sheet.paste(im.resize((tiles_w, tiles_h)), (x, y + label_h))
        p = os.path.join(WORK, f"sheet_{len(sheets):02d}.jpg")
        sheet.save(p, quality=80)
        sheets.append(p)
        print(f"раскадровка: {os.path.basename(p)} ({len(batch)} кадров)")
    return sheets


def candidate_tiles(playlist: str, times: list[float], out_dir: str,
                    per_moment: int = 3) -> list[str]:
    """Крупные кадры возле каждого кандидата: от t-5 c, шаг ~15 c.

    Возвращает кадры в том же порядке, что и times (кандидат i -> свои файлы).
    """
    os.makedirs(out_dir, exist_ok=True)
    paths: list[str] = []
    for i, t in enumerate(times):
        try:
            outs = os.path.join(out_dir, f"c{i:02d}_%02d.jpg")
            subprocess.run(["ffmpeg", "-hide_banner", "-loglevel", "error",
                            "-ss", str(max(0, int(t) - 5)), "-i", playlist,
                            "-vf", "fps=1/15,scale=320:-2",
                            "-frames:v", str(per_moment), "-q:v", "7",
                            "-y", outs],
                           check=True, timeout=240)
            got = sorted(f for f in os.listdir(out_dir)
                         if f.startswith(f"c{i:02d}_") and f.endswith(".jpg"))
            paths += [os.path.join(out_dir, f) for f in got]
        except Exception as e:
            print(f"кадры кандидата {i}: {e}")
    return paths
