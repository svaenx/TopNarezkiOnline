# -*- coding: utf-8 -*-
"""Кадры стрима для нейросети: нейросеть должна ВИДЕТЬ стрим.

Принцип: ОДНА последовательная вычитка низкокачественного потока (360p/160p)
— единственный путь, который надёжно работает и на обычных, и на muted-VODах
Twitch (любые seek по HLS у Twitch ломаются: ffmpeg зависает на битых
сегментах, yt-dlp --download-sections отдаёт пустые файлы).

1. low_playlist() — прямая ссылка на низкое качество VODа.
2. sample_frames_grid() — последовательное чтение потока, кадр каждые ~15-20 c
   (мелкая сетка, до 2000 кадров на стрим).
3. overview_grid() + make_sheets() — обзорная раскадровка всего стрима:
   листы по 48 кадров (6x8) с таймкодом на каждом. 8-часовой стрим = ~7 листов.
4. frames_near() — крупные кадры кандидатов из той же сетки (до 3 кадров
   возле каждого момента), нейросеть проверяет момент вблизи.

Листы + кадры кандидатов отправляются нейросети одним запросом.
"""
import os
import subprocess

from config import AI_FRAME_STEP_SEC

WORK = "work"
COLS = 6          # кадров в строке листа
FINE_STEP = 15    # базовый шаг мелкой сетки кадров, c
MAX_FRAMES = 2000 # потолок кадров на стрим (крупные стримы -> крупнее шаг)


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
    """Последовательное чтение потока, кадр каждые step секунд.

    playlist может быть и HLS-ссылкой, и локальным файлом (для тестов):
    ffmpeg обрабатывает оба одинаково. Возвращает список времён кадров,
    файлы называются f000001.jpg, f000002.jpg, ... (порядок = порядок times).
    """
    os.makedirs(out_dir, exist_ok=True)
    pat = os.path.join(out_dir, "f%06d.jpg")
    subprocess.run(["ffmpeg", "-hide_banner", "-loglevel", "error",
                    "-t", str(max(1, int(duration) + 5)), "-i", playlist,
                    "-vf", f"fps=1/{int(step)},scale=320:-2", "-q:v", "7",
                    "-strict", "unofficial", "-pix_fmt", "yuvj420p",
                    "-y", pat],
                   check=True, timeout=2400)
    files = sorted(f for f in os.listdir(out_dir) if f.endswith(".jpg"))
    return [i * step for i in range(len(files))]


def read_stream(playlist: str, duration: float, frames_dir: str,
                pcm_path: str, fine: int = FINE_STEP) -> list[float]:
    """Одна последовательная вычитка низкого качества: кадры сетки + PCM 16k.

    Вместо отдельного скачивания аудио (~330МБ) и отдельного чтения кадров
    (~1ГБ) — один проход ~410МБ, вдвое быстрее. Возвращает времена кадров;
    файлы f000001.jpg... в frames_dir + PCM в pcm_path.
    """
    os.makedirs(frames_dir, exist_ok=True)
    step = fine
    if duration and duration / step > MAX_FRAMES:
        step = max(fine, int(duration / MAX_FRAMES) + 1)
    pat = os.path.join(frames_dir, "f%06d.jpg")
    subprocess.run(["ffmpeg", "-hide_banner", "-loglevel", "error",
                    "-t", str(max(1, int(duration) + 5)), "-i", playlist,
                    "-map", "0:v:0", "-vf", f"fps=1/{int(step)},scale=320:-2",
                    "-q:v", "7", "-strict", "unofficial", "-pix_fmt", "yuvj420p",
                    pat,
                    "-map", "0:a:0", "-ac", "1", "-ar", "16000",
                    "-f", "s16le", pcm_path],
                   check=True, timeout=2400)
    files = sorted(f for f in os.listdir(frames_dir) if f.endswith(".jpg"))
    print(f"кадры+звук: {len(files)} кадров (шаг {step} c), один проход")
    return [i * step for i in range(len(files))]


def sample_frames_grid(playlist: str, duration: float, out_dir: str,
                       fine: int = FINE_STEP) -> list[float]:
    """Мелкая сетка кадров всего стрима (шаг ~15 c, для длинных стримов крупнее)."""
    step = fine
    if duration and duration / step > MAX_FRAMES:
        step = max(fine, int(duration / MAX_FRAMES) + 1)
    times = sample_frames(playlist, duration, out_dir, step)
    print(f"кадры стрима: {len(times)} шт (шаг {step} c)")
    return times


def frames_from_file(path: str, step: int, out_dir: str) -> list[float]:
    """Кадры из ГОТОВОГО файла (хвост прямого эфира) с шагом step секунд.

    Никакого HLS: файл уже скачан, ffmpeg просто разгребает его.
    Возвращает времена кадров (от начала файла); файлы f000001.jpg...
    """
    os.makedirs(out_dir, exist_ok=True)
    pat = os.path.join(out_dir, "f%06d.jpg")
    subprocess.run(["ffmpeg", "-hide_banner", "-loglevel", "error",
                    "-i", path, "-vf", f"fps=1/{int(step)},scale=320:-2",
                    "-q:v", "7", "-y", pat],
                   check=True, timeout=600)
    files = sorted(f for f in os.listdir(out_dir) if f.endswith(".jpg"))
    return [i * step for i in range(len(files))]


def overview_grid(times: list[float], target_step: int = AI_FRAME_STEP_SEC) -> list[int]:
    """Индексы кадров обзорной раскадровки (шаг ~target_step c по мелкой сетке)."""
    if len(times) < 2:
        return list(range(len(times)))
    fine = max(1.0, float(times[1]) - float(times[0]))
    k = max(1, int(round(target_step / fine)))
    return list(range(0, len(times), k))


def make_sheets(frame_dir: str, times: list[float],
                files: list[str] | None = None,
                per_sheet: int = 48) -> list[str]:
    """Листы-раскадровки: сетка кадров, на каждом подписан таймкод.

    times/files — пары «кадр -> время». Если files не задан, берутся все
    jpg из frame_dir по порядку (для тестов).
    """
    from PIL import Image, ImageDraw, ImageFont
    if files is None:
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
        tbatch = times[s:s + per_sheet]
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
            t = tbatch[i] if i < len(tbatch) else 0
            x, y = (i % cols) * tiles_w, (i // cols) * (tiles_h + label_h)
            draw.text((x + 3, y + 2), fmt_t(t), fill=(255, 215, 0), font=font)
            sheet.paste(im.resize((tiles_w, tiles_h)), (x, y + label_h))
        p = os.path.join(WORK, f"sheet_{len(sheets):02d}.jpg")
        sheet.save(p, quality=80)
        sheets.append(p)
        print(f"раскадровка: {os.path.basename(p)} ({len(batch)} кадров)")
    return sheets


def frames_near(frame_dir: str, times: list[float], targets: list[float],
                out_dir: str, per_moment: int = 1,
                window: float = 75.0) -> list[str]:
    """Крупные кадры кандидатов из уже снятой сетки (никаких новых вычиток).

    Для кандидата i берутся до per_moment ближайших кадров сетки в пределах
    window секунд; на кадр выжигается подпись «кандидат i», чтобы нейросеть
    связала картинку с моментом. Возвращает c{i:02d}_{j:02d}.jpg.
    """
    os.makedirs(out_dir, exist_ok=True)
    paths: list[str] = []
    from PIL import Image, ImageDraw, ImageFont
    try:
        font = ImageFont.load_default(size=18)
    except Exception:
        font = ImageFont.load_default()
    for i, t in enumerate(targets):
        order = sorted(range(len(times)), key=lambda k: abs(float(times[k]) - float(t)))
        picked = sorted(k for k in order[:per_moment]
                        if abs(float(times[k]) - float(t)) <= window)
        for j, k in enumerate(picked, 1):
            src = os.path.join(frame_dir, f"f{k + 1:06d}.jpg")
            if not os.path.exists(src):
                continue
            dst = os.path.join(out_dir, f"c{i:02d}_{j:02d}.jpg")
            im = Image.open(src)
            d = ImageDraw.Draw(im)
            d.rectangle([0, 0, im.width, 22], fill=(120, 0, 0))
            d.text((4, 2), f"candidate {i} | t={fmt_t(t)}", fill=(255, 255, 255),
                   font=font)
            im.save(dst, quality=85)
            paths.append(dst)
        if not picked:
            print(f"кадры кандидата {i}: возле {fmt_t(t)} нет кадров сетки")
    return paths
