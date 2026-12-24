# -*- coding: utf-8 -*-
"""Баннер RubUP внутри вертикальной нарезки (файл banner.mp4 рядом с программой).

По образцу референса пользователя («идеальный клип»):
  * баннер появляется ОДИН РАЗ в середине клипа: start = (dur - banner_dur)/2
    — «крючок» и финал момента остаются чистыми;
  * НАКЛАДЫВАЕТСЯ на вертикальный холст 1080x1920: левый край, зона на
    границе полосы стримера и игры (примерно как в референсе);
  * ширина баннера ~42% экрана (455 px) — заметен, но не закрывает игру;
  * звук СТРИМА глушится на время баннера, играет ЗВУК САМОГО ролика
    баннера (правило рекламодателя: нарезка на паузе, баннер со звуком);
  * клипы короче 20 c — баннер не показывается (нечего смотреть);
  * баннера нет (файл не найден) — нарезка продолжается как есть.

Вызывается ПОСЛЕ verticalize и ДО сжигания субтитров.
"""
import os
import subprocess

BANNER_FILE = "banner.mp4"
# геометрия на холсте 1080x1920 (замерено по референсу пользователя)
TARGET_W = 1080
BANNER_W = 455             # ~42% ширины (замер референса: 40%)
BANNER_X = 30              # левый край с небольшим отступом
BANNER_Y = 700             # низ полосы стримера / верх полосы игры
MIN_CLIP_DUR = 20.0        # короче — баннер не вставляем


def _probe(path: str) -> tuple:
    """(w, h, dur) видео."""
    import json
    r = subprocess.run(["ffprobe", "-v", "error", "-select_streams", "v:0",
                        "-show_entries", "stream=width,height",
                        "-show_entries", "format=duration",
                        "-of", "json", str(path)], capture_output=True,
                       text=True, timeout=60)
    try:
        d = json.loads(r.stdout or "{}")
        st = (d.get("streams") or [{}])[0]
        dur = float(d.get("format", {}).get("duration") or 0)
        return int(st.get("width") or 0), int(st.get("height") or 0), dur
    except Exception:
        return 0, 0, 0.0


def banner_path(base_dir: str = "") -> str:
    base = base_dir or os.path.dirname(os.path.abspath(__file__))
    for p in (os.path.join(base, BANNER_FILE), BANNER_FILE):
        if os.path.isfile(p):
            return p
    return ""


def add_banner(src: str, out: str = "") -> str:
    """Вставить баннер в вертикальный клип (середина, левый край, со звуком).

    Возвращает путь к готовому файлу (out) или src при любой неудаче —
    нарезка не ломается."""
    out = out or (src[:-4] + ".ban.mp4" if src.lower().endswith(".mp4") else src + ".ban.mp4")
    bp = banner_path()
    if not bp:
        print("banner: banner.mp4 не найден — пропускаю")
        return src
    w, h, dur = _probe(src)
    bw, bh, bdur = _probe(bp)
    if not w or not h or not dur:
        return src
    if dur < MIN_CLIP_DUR:
        print(f"banner: клип {dur:.0f} c < {MIN_CLIP_DUR:.0f} c — баннер не вставляю")
        return src
    if not bdur or bdur >= dur - 4:
        bdur = min(bdur or 6.0, dur / 3)
    start = max(0.0, (dur - bdur) / 2.0)          # середина клипа
    ms = int(round(start * 1000))

    bh_w = BANNER_W
    bh_h = int(round(BANNER_W * bh / max(bw, 1)) // 2 * 2)
    bx = BANNER_X
    by = max(0, min(BANNER_Y, h - bh_h - 40))
    end_s = start + bdur

    fc = (
        # видеодорожки: баннер сдвигаем на нужную секунду
        f"[1:v]scale={bh_w}:{bh_h},setpts=PTS-STARTPTS+{start:.3f}/TB[bv];"
        # звук стрима глушится на время показа баннера
        f"[0:a]volume=0:enable='between(t,{start:.3f},{end_s:.3f})'[sa];"
        # звук баннера сдвигаем и микшируем поверх (без нормализации)
        f"[1:a]aresample=44100,adelay={ms}|{ms}[ba];"
        f"[0:v][bv]overlay={bx}:{by}:enable='between(t,{start:.3f},{end_s:.3f})'[v];"
        f"[sa][ba]amix=inputs=2:duration=first:dropout_transition=0:normalize=0[a]"
    )
    cmd = ["ffmpeg", "-y", "-loglevel", "error",
           "-i", src, "-i", bp,
           "-filter_complex", fc,
           "-map", "[v]", "-map", "[a]",
           "-c:v", "libx264", "-preset", "fast", "-crf", "26",
           "-pix_fmt", "yuv420p", "-movflags", "+faststart",
           "-c:a", "aac", "-b:a", "128k", "-shortest", out]
    timeout = int(min(1800, max(600, dur * 40)))
    try:
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
        if r.returncode != 0 or not os.path.exists(out) or os.path.getsize(out) < 100_000:
            print(f"banner: ffmpeg fail {r.stderr[-300:]}")
            return src
        os.replace(out, src)
        print(f"banner: показ на {start:.1f}-{end_s:.1f} c "
              f"({bh_w}x{bh_h}+{bx}+{by}), звук баннера вместо стрима")
        return src
    except Exception as e:
        print(f"banner: ошибка {e} — клип без баннера")
        return src


def bannerize(paths) -> list:
    """paths -> клипы с баннером RubUP в середине (один показ на клип)."""
    done = []
    for p in paths:
        try:
            done.append(add_banner(p))
        except Exception as e:
            print(f"banner {os.path.basename(p)}: {e} — остаётся как есть")
            done.append(p)
    return done


if __name__ == "__main__":
    import sys
    print("OK:", add_banner(sys.argv[1], sys.argv[2] if len(sys.argv) > 2 else ""))
