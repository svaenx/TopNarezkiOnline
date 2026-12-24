# -*- coding: utf-8 -*-
"""Вертикальная нарезка 9:16: трекинг лица (YuNet) + баннер сверху.

Что делает make_vertical():
1. Определяет «полезную зону» кадра (content box): чёрные полосы letterbox
   и статичные поля в расчёт не берутся — камера больше не «улетает» в чёрное.
2. Детект лица стримера (face_detection_yunet_2023mar.onnx) по кадрам раз в
   секунду. Лицо выбирается с ПРЕЕМСТВЕННОСТЬЮ (близкое к предыдущему), а не
   просто самое большое — случайные лица в игре/чате не сбивают кадр.
3. Кривая кадрирования: медленная EMA + ОГРАНИЧЕНИЕ СКОРОСТИ перемещения
   (примерно полширины окна в секунду) — когда стример двигает камеру, кадр
   плавно едет за ним, а не «уносит» рывком.
4. Нет лица (экран игры) — держим позицию 10 с, потом плавно к центру
   полезной зоны.
5. Баннер сверху: ТОЛЬКО @канал жёлтым (тематика и название момента не
   показываются — по просьбе пользователя).
6. Итог: 1080x1920, H.264 + faststart — готово для субтитров и TikTok.

Если cv2/модель недоступны — простой центр-кроп, нарезка не ломается.
"""
import os
import subprocess

import numpy as np

try:
    import cv2
except Exception:                       # cv2 нет — работаем без трекинга
    cv2 = None

TARGET_W, TARGET_H = 1080, 1920
MODEL_NAME = "face_detection_yunet_2023mar.onnx"
FONT_REL = os.path.join("assets", "fonts", "Montserrat-ExtraBold.ttf")
BANNER_Y = 42

YELLOW = (255, 212, 0)                  # BGR-нет, PIL RGB: (255,212,0)
YELLOW_RGB = (255, 212, 0)
WHITE_RGB = (245, 245, 245)
PILL_RGB = (14, 14, 18)

EMA_KEEP = 0.82                         # вес прошлой позиции (плавность)
HOLD_NO_FACE = 10.0                     # сколько секунд держать позицию без лица
GLIDE_BACK = 15.0                       # секунд плавного возврата к центру
RATE_PX_PER_SEC = 0.55                  # макс. скорость кадра (доли crop_w в сек)
TOP_CUT_FRAC = 0.08                     # срезать верх исходного кадра: там живут
#                                оверлеи стрима (алерты, кнопки «жми и вступай»),
#                                которые висели в вертикальном клипе «лишним текстом»


def _probe(path):
    import json
    r = subprocess.run(["ffprobe", "-v", "error", "-select_streams", "v:0",
                        "-show_entries", "stream=width,height,duration,avg_frame_rate",
                        "-of", "json", path], capture_output=True, text=True, timeout=60)
    st = (json.loads(r.stdout or "{}").get("streams") or [{}])[0]
    try:
        dur = float(st.get("duration") or 0)
    except Exception:
        dur = 0.0
    return int(st.get("width") or 0), int(st.get("height") or 0), dur


def _find_model():
    here = os.path.dirname(os.path.abspath(__file__))
    for p in (os.path.join(here, MODEL_NAME), MODEL_NAME,
              os.path.join(here, "assets", "models", MODEL_NAME)):
        if os.path.exists(p):
            return p
    return ""


def _find_font(size):
    here = os.path.dirname(os.path.abspath(__file__))
    for p in (os.path.join(here, FONT_REL), FONT_REL,
              "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf"):
        if os.path.exists(p):
            try:
                from PIL import ImageFont
                return ImageFont.truetype(p, size)
            except Exception:
                pass
    from PIL import ImageFont
    return ImageFont.load_default()


# ---------- баннер ----------

def build_banner(channel: str, title: str = "", out: str = "") -> str:
    """Плашка 1080 px: ТОЛЬКО @канал жёлтым, скруглённая подложка.

    По просьбе пользователя тематика/название момента на баннере НЕ
    показываются (title принимается для совместимости вызовов, но
    игнорируется). Пусто -> только @канал.
    """
    from PIL import Image, ImageDraw

    os.makedirs(os.path.dirname(out) or ".", exist_ok=True)
    name = "@" + (channel or "twitch").strip()
    name = name[:24]
    topic = ""                # тематика/название момента убраны по просьбе пользователя
    if len(topic) > 42:
        topic = topic[:41].rstrip() + "…"

    f_name = _find_font(46)
    f_topic = _find_font(38)
    pad_x, pad_y = 34, 20
    gap = 12

    tmp = Image.new("RGBA", (8, 8))
    d = ImageDraw.Draw(tmp)
    nb = d.textbbox((0, 0), name, font=f_name)
    tb = d.textbbox((0, 0), topic, font=f_topic) if topic else (0, 0, 0, 0)
    w_name = nb[2] - nb[0]
    w_topic = tb[2] - tb[0]

    line_w = w_name + w_topic + (gap if w_topic else 0)
    W = min(1040, line_w + pad_x * 2)
    line_h = max(nb[3] - nb[1], tb[3] - tb[1] if topic else 0)
    H = line_h + pad_y * 2 + (8 if w_topic else 0)

    img = Image.new("RGBA", (W, H), (0, 0, 0, 0))
    d = ImageDraw.Draw(img)
    d.rounded_rectangle([0, 0, W - 1, H - 1], radius=H // 2,
                        fill=PILL_RGB + (196,))
    x = (W - line_w) // 2
    cy = pad_y + (line_h - (nb[3] - nb[1])) // 2 - nb[1]
    d.text((x, cy), name, font=f_name, fill=YELLOW_RGB + (255,))
    if w_topic:
        x2 = x + w_name + gap
        cy2 = pad_y + (line_h - (tb[3] - tb[1])) // 2 - tb[1]
        d.text((x2, cy2), topic, font=f_topic, fill=WHITE_RGB + (255,))
    img.save(out)
    return out


# ---------- полезная зона кадра (letterbox) ----------

def content_box(path: str, samples: int = 12) -> tuple:
    """Горизонтальный диапазон (x0, x1) «живого» контента в кадре.

    Чёрные полосы letterbox по краям (медиана яркости колонки < 14) отсекаются:
    crop больше не попадает в чёрноту, когда стример смотрит видео с полями.
    Не удалось определить — возвращается вся ширина (0, w).
    """
    w, h, dur = _probe(path)
    if not w or not h or cv2 is None:
        return 0, w
    cap = cv2.VideoCapture(path)
    if not cap.isOpened():
        return 0, w
    try:
        cols_acc: list = []
        fps = cap.get(cv2.CAP_PROP_FPS) or 25.0
        total = int(cap.get(cv2.CAP_PROP_FRAME_COUNT) or 0) or max(int(dur * fps), samples)
        idxs = [int(total * k / samples) for k in range(samples)]
        got = 0
        for i, idx in enumerate(idxs):
            if i and i % 3:                  # читаем каждый 3-й индекс — быстрее
                continue
            cap.set(cv2.CAP_PROP_POS_FRAMES, min(idx, max(total - 1, 0)))
            ok, frame = cap.read()
            if not ok or frame is None:
                continue
            gray = cv2.cvtColor(frame, cv2.COLOR_BGR2GRAY)
            cols_acc.append(gray.mean(axis=0))
            got += 1
        if not got:
            return 0, w
        med = np.median(np.vstack(cols_acc), axis=0)     # яркость колонок
        dark = med < 14.0
        if not dark.any():
            return 0, w
        # чёрные поля обязаны быть КРАЙНИМИ (сначала слева, потом справа);
        # чёрнота в середине кадра — это контент, не трогаем
        x0 = int(np.argmax(~dark))
        x1 = int(w - np.argmax(~dark[::-1]) - 1)
        box = x1 - x0
        if box < 0 or box >= w - 8:                      # полос нет/они узкие
            return 0, w
        x0 = max(0, x0 - 6)
        x1 = min(w - 1, x1 + 6)
        print(f"vertical: content box {x0}..{x1} из {w} "
              f"(letterbox {(w - box) // 2} px с боков)")
        return x0, x1
    except Exception as e:
        print(f"vertical: content box не определён ({e})")
        return 0, w
    finally:
        cap.release()


# ---------- трекинг лица ----------

def face_centers(path: str, step: float = 1.0, max_samples: int = 300):
    """[(t, rel_x 0..1)] центра лица стримера; лица нет -> rel_x None.

    Выбор лица с преемственностью: из «крупных» лиц (>=35% площади самого
    крупного) берём то, что ближе к прошлой позиции — камера стримера не
    «перескакивает» на случайные лица в игре, чате или на видео.
    """
    model = _find_model()
    if cv2 is None or not model:
        return []
    cap = cv2.VideoCapture(path)
    if not cap.isOpened():
        return []
    try:
        fps = cap.get(cv2.CAP_PROP_FPS) or 25.0
        fps = max(fps, 1.0)
        det = None
        step_frames = max(1, int(round(step * fps)))
        out = []
        prev_cx = None                    # прошлый центр выбранного лица (px)
        i = 0
        while len(out) < max_samples:
            ok = cap.grab()
            if not ok:
                break
            if i % step_frames:
                i += 1
                continue
            ok, frame = cap.retrieve()
            if not ok or frame is None:
                break
            if det is None:
                det = cv2.FaceDetectorYN.create(model, "",
                                                (frame.shape[1], frame.shape[0]),
                                                0.55, 0.3, 5000)
            det.setInputSize((frame.shape[1], frame.shape[0]))
            _, faces = det.detect(frame)
            w_frame = frame.shape[1]
            best = None
            if faces is not None:
                cands = []
                for f in faces:
                    if float(f[-1]) < 0.55:
                        continue
                    area = float(f[2]) * float(f[3])
                    cx = float(f[0]) + float(f[2]) / 2.0
                    cands.append((area, cx))
                if cands:
                    max_area = max(a for a, _ in cands)
                    pool = [(a, cx) for a, cx in cands if a >= 0.35 * max_area]
                    if prev_cx is not None:
                        # преемственность: штраф за дальность от прошлой позиции
                        def sc(item):
                            a, cx = item
                            d = abs(cx - prev_cx) / (0.22 * w_frame)
                            return a / (1.0 + d * d)
                        best = max(pool, key=sc)
                    else:
                        best = max(pool, key=lambda it: it[0])
                    prev_cx = best[1]
            out.append((i / fps, best[1] / w_frame if best else None))
            i += 1
        return out
    finally:
        cap.release()


def crop_curve(samples, dur, src_w, crop_w, cmd_step=0.4,
               box=(0, None)):
    """Список (t, x_left) для sendcmd: EMA + удержание + возврат к центру
    полезной зоны + ОГРАНИЧЕНИЕ СКОРОСТИ (камера едет плавно, не «уносит»)."""
    if dur <= 0:
        return []
    # box — КРАЯ полезного контента [x0, x1]; окно crop лежит в
    # [x0, x1-crop_w]. box=(0,None) -> вся ширина кадра.
    bx0, bx1 = box[0], (src_w if box[1] is None else box[1])
    lo = float(max(0, bx0))
    hi = float(max(bx1 - crop_w, lo))
    center = (lo + hi) / 2.0
    cur = None                       # EMA центра лица (px)
    pts = []                         # (t, cur_x_center)
    for t, rel in samples:
        if rel is not None:
            x = rel * src_w
            cur = x if cur is None else cur * EMA_KEEP + x * (1 - EMA_KEEP)
        pts.append((t, cur))
    if not pts:
        return []

    def at(t):
        prev = None
        for tt, cx in pts:
            if tt >= t - 1e-6:
                return cx if cx is not None else (prev if prev is not None else None)
            prev = cx if cx is not None else prev
        return prev

    raw = []
    t = 0.0
    hold_since = None
    while t <= dur + 1e-6:
        cx = at(t)
        if cx is None:
            # нет лица: держим последнюю позицию HOLD_NO_FACE c,
            # потом плавно к центру полезной зоны (GLIDE_BACK c)
            if hold_since is None:
                hold_since = t
            idle = t - hold_since
            base = (pts[-1][1] if pts[-1][1] is not None else center) \
                if any(p[1] is not None for p in pts) else center
            k = min(1.0, max(0.0, (idle - HOLD_NO_FACE) / GLIDE_BACK))
            cx = base * (1 - k) + center * k
        else:
            hold_since = None
        raw.append((t, cx))
        t += cmd_step
    # ограничение скорости: кадр перемещается максимум RATE_PX_PER_SEC*crop_w/с
    max_step = RATE_PX_PER_SEC * crop_w * cmd_step
    out = []
    prev_x = None
    for t, cx in raw:
        x_left = min(max(cx - crop_w / 2.0, lo), hi)
        if prev_x is not None:
            d = x_left - prev_x
            if d > max_step:
                x_left = prev_x + max_step
            elif d < -max_step:
                x_left = prev_x - max_step
            x_left = min(max(x_left, lo), hi)
        prev_x = x_left
        out.append((t, int(round(x_left))))
    # дедуп одинаковых соседних команд (меньше строк csv — быстрее sendcmd)
    dedup = []
    for k, (t, x) in enumerate(out):
        if dedup and k + 1 < len(out) and out[k + 1][1] == x:
            continue
        dedup.append((t, x))
    if dedup and dedup[-1][1] != out[-1][1]:
        dedup.append(out[-1])
    return dedup


# ---------- основной вход ----------

def make_vertical(src: str, channel: str = "", title: str = "",
                  out: str = "") -> str:
    """Горизонтальный клип -> вертикальный 1080x1920 с баннером.

    title — название МОМЕНТА (от нейросети); тематика стрима не показывается.
    """
    w, h, dur = _probe(src)
    if not w or not h:
        return src
    out = out or (src[:-4] + ".v.mp4" if src.lower().endswith(".mp4") else src + ".v.mp4")
    # верхний срез: убираем полосу с оверлеями стрима, остальное — 9:16
    crop_h = max(int(h * (1 - TOP_CUT_FRAC)), h * 3 // 4)
    crop_w = min(int(round(crop_h * 9 / 16)), w)
    top = h - crop_h

    tmp_dir = os.path.dirname(out)
    os.makedirs(tmp_dir, exist_ok=True)

    # Баннер
    banner = os.path.join(tmp_dir, f"banner_{os.path.basename(src)}.png")
    try:
        build_banner(channel, title, banner)
    except Exception as e:
        print(f"vertical: баннер не собран ({e})")
        banner = ""

    # Кривая кадра (sendcmd) — только если есть cv2, модель и смысл
    box = content_box(src) if (cv2 is not None and _find_model()) else (0, None)
    box = (box[0], box[1] if box[1] is not None else None)
    samples = face_centers(src) if (cv2 is not None and _find_model()) else []
    cmds_csv = ""
    if samples:
        curve = crop_curve(samples, dur, w, crop_w, box=box)
        bx0, bx1 = box[0], (box[1] if box[1] is not None else w)
        mid_default = int((w - crop_w) / 2)
        if len(curve) >= 3 and any(abs(x - mid_default) > crop_w * 0.12
                                   for _, x in curve):
            cmds_csv = os.path.join(tmp_dir, f"cmds_{os.path.basename(src)}.csv")
            with open(cmds_csv, "w") as f:
                for t, x in curve:
                    f.write(f"{t:.2f} crop x {x};\n")

    pre = f"sendcmd=f={cmds_csv}," if cmds_csv else ""
    fc = (f"[0:v]{pre}crop=w={crop_w}:h={crop_h}:x={int((w - crop_w) / 2)}:y={top},"
          f"scale={TARGET_W}:{TARGET_H}:flags=lanczos[base]")
    if banner:
        fc += f";[1:v]format=rgba[ban];[base][ban]overlay=(W-w)/2:{BANNER_Y}[v]"
        maps = ["-map", "[v]", "-map", "0:a?"]
        inputs = ["-i", src, "-i", banner]
    else:
        fc += "[v]"
        maps = ["-map", "[v]", "-map", "0:a?"]
        inputs = ["-i", src]

    cmd = ["ffmpeg", "-y", "-loglevel", "error"] + inputs + [
        "-filter_complex", fc] + maps + [
        "-c:v", "libx264", "-preset", "fast", "-crf", "26", "-r", "30",
        "-pix_fmt", "yuv420p", "-movflags", "+faststart", "-c:a", "copy", out]
    r = subprocess.run(cmd, capture_output=True, text=True, timeout=900)
    if r.returncode != 0 or not os.path.exists(out) or os.path.getsize(out) < 100_000:
        print(f"vertical: ffmpeg fail {r.stderr[-300:]}")
        return src
    # итоговый файл кладём на место исходника — дальше субтитры поверх
    try:
        os.replace(out, src)
        final = src
        if banner and os.path.exists(banner):
            os.remove(banner)
        if cmds_csv and os.path.exists(cmds_csv):
            os.remove(cmds_csv)
    except Exception:
        pass
    return final


def verticalize(paths, channel: str = "", titles=None):
    """paths -> вертикальные. titles: название момента для каждого клипа
    (список той же длины; None -> только @канал)."""
    if isinstance(titles, str):                 # совместимость со старым вызовом
        titles = [titles]
    done = []
    for i, p in enumerate(paths):
        t = (titles[i] if titles and i < len(titles) else "") or ""
        try:
            done.append(make_vertical(p, channel, t))
        except Exception as e:
            print(f"vertical {os.path.basename(p)}: {e} — остаётся как есть")
            done.append(p)
    return done


if __name__ == "__main__":
    import sys
    src = sys.argv[1]
    ch = sys.argv[2] if len(sys.argv) > 2 else ""
    tt = sys.argv[3] if len(sys.argv) > 3 else ""
    res = make_vertical(src, ch, tt)
    print("OK:", res)
