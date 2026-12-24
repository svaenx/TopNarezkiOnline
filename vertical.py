# -*- coding: utf-8 -*-
"""Вертикальная нарезка 9:16: СТЕК-МАКЕТ «стример сверху + игра снизу».

Макет по РЕФЕРЕНСУ пользователя (идеальный клип, 2026-12-24):
1. ВЕРХ (~900 px = 47%): СТРИМЕР «на весь экран» — область вебки находится
   детектором лиц YuNet по кадрам клипа (крупное устойчивое лицо = вебка),
   регион увеличивается до плеч и заливает верхнюю полосу целиком.
2. НИЗ (900..1920 = 53%): ИГРА «НА ВЕСЬ ЭКРАН» — кадр стрима (срезана
   верхняя полоса оверлеев) масштабируется К ПОКРЫТИЮ полосы игры и
   центрируется-обрезается по краям. Пустых зон размытия внизу больше нет:
   как в референсе, нижняя половина занята игрой целиком.
3. Баннер/автор/тематика СВЕРХУ УБРАНЫ — только субтитры (караоке жжётся
   отдельно в subtitle_FIXED.py, на границе полос); баннер RubUP добавляет
   banner_github.py ПОСЛЕ вертикализации.
4. Нет лица во всём клипе (офсет без вебки) — игра центрируется «по вмещению»
   на размытом фоне.
5. Итог: 1080x1920, H.264 + faststart.

Если cv2/модель недоступны — упрощённый макет без полосы стримера,
нарезка не ломается.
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

# --- стек-макет ---
CAM_BAND_H = 900            # верхняя полоса: стример (вебка) «на весь экран»
GAME_TOP_CUT_FRAC = 0.08    # срез верхней полосы оверлеев стрима в полосе игры
GAME_BAND_GAP_Y = 900       # Y полосы игры (= CAM_BAND_H)

# Паддинг области вебки вокруг лица (лицо + плечи + фон комнаты)
CAM_W_PAD = 3.4             # ширина региона = ширина лица * это
CAM_H_PAD = 4.6             # высота региона = высота лица * это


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


# ---------- полезная зона кадра (letterbox) ----------

def content_box(path: str, samples: int = 12) -> tuple:
    """Горизонтальный диапазон (x0, x1) «живого» контента в кадре.

    Чёрные полосы letterbox по краям (медиана яркости колонки < 14) отсекаются:
    полоса игры больше не попадает в чёрноту, когда стример смотрит видео
    с полями. Не удалось определить — возвращается вся ширина (0, w).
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


# ---------- область вебки (детект лиц) ----------

def face_boxes(path: str, want: int = 10, max_tries: int = 40) -> list:
    """[(x, y, w, h, conf)] крупных лиц на выборочных кадрах клипа.

    Сэмплируем равномерно по клипу; для стека-макета нужна СТАТИЧНАЯ область
    вебки, поэтому просто собираем крупные лица — устойчивость выбирается
    медианами в webcam_box().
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
        total = int(cap.get(cv2.CAP_PROP_FRAME_COUNT) or 0)
        if total <= 0:
            return []
        step_frames = max(1, int(round(2.0 * fps)))       # кадр раз в ~2 c
        det = None
        boxes = []
        i = 0
        tries = 0
        while len(boxes) < want and tries < max_tries:
            idx = i * step_frames
            if idx >= total:
                break
            cap.set(cv2.CAP_PROP_POS_FRAMES, idx)
            ok, frame = cap.read()
            i += 1
            tries += 1
            if not ok or frame is None:
                continue
            if det is None:
                det = cv2.FaceDetectorYN.create(model, "",
                                                (frame.shape[1], frame.shape[0]),
                                                0.55, 0.3, 5000)
            det.setInputSize((frame.shape[1], frame.shape[0]))
            _, faces = det.detect(frame)
            if faces is None:
                continue
            for f in faces:
                conf = float(f[-1])
                if conf < 0.55:
                    continue
                fx, fy = float(f[0]), float(f[1])
                fw, fh = float(f[2]), float(f[3])
                if fw * fh < 0.004 * frame.shape[0] * frame.shape[1]:
                    continue            # лица из чата/миниатюры не вебка
                boxes.append((fx, fy, fw, fh, conf))
        return boxes
    except Exception as e:
        print(f"vertical: детект лиц не удался ({e})")
        return []
    finally:
        cap.release()


def webcam_box(path: str) -> tuple:
    """Область вебки (x, y, w, h) по крупному устойчивому лицу, либо None.

    Из всех детекций берём «кластер крупнейших» (>= 45% площади самого
    крупного лица) и строим по нему медианные координаты — случайные лица
    в игре/на заставках не сбивают регион. Регион расширяется до плеч.
    """
    boxes = face_boxes(path)
    if not boxes:
        return None
    w, h, dur = _probe(path)
    if not w or not h:
        return None
    max_area = max(b[2] * b[3] for b in boxes)
    cluster = [b for b in boxes if b[2] * b[3] >= 0.45 * max_area]
    fx = float(np.median([b[0] + b[2] / 2 for b in cluster]))
    fy = float(np.median([b[1] + b[3] / 2 for b in cluster]))
    fw = float(np.median([b[2] for b in cluster]))
    fh = float(np.median([b[3] for b in cluster]))
    reg_w = int(min(max(fw * CAM_W_PAD, 0.24 * w), 0.62 * w))
    reg_h = int(min(max(fh * CAM_H_PAD, 0.30 * h), 0.66 * h))
    x0 = int(max(0, min(fx - reg_w / 2, w - reg_w)))
    y0 = int(max(0, min(fy - reg_h / 2, h - reg_h)))
    print(f"vertical: вебка найдена ({len(cluster)} кадры), регион "
          f"{reg_w}x{reg_h}+{x0}+{y0} из {w}x{h}")
    return x0, y0, reg_w, reg_h


# ---------- основной вход ----------

def make_vertical(src: str, channel: str = "", title: str = "",
                  out: str = "") -> str:
    """Горизонтальный клип -> вертикальный 1080x1920: СТРИМЕР СВЕРХУ,
    ИГРА СНИЗУ. channel/title принимаются для совместимости вызовов,
    но больше НЕ рисуются на видео (только субтитры, без баннера).
    """
    w, h, dur = _probe(src)
    if not w or not h:
        return src
    out = out or (src[:-4] + ".v.mp4" if src.lower().endswith(".mp4") else src + ".v.mp4")
    tmp_dir = os.path.dirname(out)
    os.makedirs(tmp_dir, exist_ok=True)

    # --- полоса игры: полный кадр минус верхняя полоса оверлеев ---
    cut = int(h * GAME_TOP_CUT_FRAC)
    gh = h - cut
    # letterbox: если по бокам чёрные полосы — игра «живёт» в content box
    gx, gw = 0, w
    if cv2 is not None and _find_model():
        bx0, bx1 = content_box(src)
        if bx1 > bx0:
            gx, gw = bx0, bx1 - bx0
    # высота полосы игры: полный кадр (обрезанный сверху) масштабом к ширине
    gm_h = max(2, int(round(TARGET_W * gh / max(gw, 1) / 2)) * 2)
    gm_h = min(gm_h, TARGET_H - CAM_BAND_H - 40)

    # --- область вебки ---
    cam = None
    if cv2 is not None and _find_model() and w / h > 1.05:
        try:
            cam = webcam_box(src)
        except Exception as e:
            print(f"vertical: вебка не определена ({e})")

    # --- граф фильтров ---
    parts = []
    if cam:
        parts.append("[0:v]split=3[bsrc][csrc][gsrc]")
    else:
        parts.append("[0:v]split=2[bsrc][gsrc]")
    parts.append("[bsrc]scale=270:480:force_original_aspect_ratio=increase,"
                 "crop=270:480,boxblur=5:1,scale=%d:%d,eq=brightness=-0.05[bg]"
                 % (TARGET_W, TARGET_H))
    if cam:
        parts.append("[csrc]crop=%d:%d:%d:%d,scale=%d:%d:force_original_aspect_ratio="
                     "increase,crop=%d:%d[cam]" % (cam[2], cam[3], cam[0], cam[1],
                                                   TARGET_W, CAM_BAND_H,
                                                   TARGET_W, CAM_BAND_H))
        # ИГРА НА ВЕСЬ ЭКРАН (референс): масштаб к покрытию полосы игры
        # (900..1920) с центрированной обрезкой боков — пустых зон внизу нет
        game_band_h = TARGET_H - GAME_BAND_GAP_Y
        parts.append("[gsrc]crop=%d:%d:%d:%d,scale=%d:%d:force_original_aspect_ratio="
                     "increase,crop=%d:%d[gm]" % (gw, gh, gx, cut,
                                                  TARGET_W, game_band_h,
                                                  TARGET_W, game_band_h))
        parts.append("[bg][cam]overlay=0:0[b1]")
        parts.append("[b1][gm]overlay=0:%d[v]" % GAME_BAND_GAP_Y)
    else:
        # без вебки игра «по вмещению» на размытом фоне
        parts.append("[gsrc]crop=%d:%d:%d:%d,scale=%d:%d[gm]" % (gw, gh, gx, cut,
                                                                 TARGET_W, gm_h))
        gy = int((TARGET_H - gm_h) * 0.42)          # чуть выше центра
        parts.append("[bg][gm]overlay=0:%d[v]" % gy)
    fc = ";".join(parts)

    cmd = ["ffmpeg", "-y", "-loglevel", "error", "-i", src,
           "-filter_complex", fc,
           "-map", "[v]", "-map", "0:a?",
           "-c:v", "libx264", "-preset", "fast", "-crf", "26", "-r", "30",
           "-pix_fmt", "yuv420p", "-movflags", "+faststart", "-c:a", "copy", out]
    timeout = int(min(3300, max(900, dur * 45)))
    r = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
    if r.returncode != 0 or not os.path.exists(out) or os.path.getsize(out) < 100_000:
        print(f"vertical: ffmpeg fail {r.stderr[-300:]}")
        return src
    # итоговый файл кладём на место исходника — дальше субтитры поверх
    try:
        os.replace(out, src)
        final = src
    except Exception:
        pass
    return final


def verticalize(paths, channel: str = "", titles=None):
    """paths -> вертикальные (стек-макет). titles игнорируются: баннеров
    больше нет — только субтитры (совместимость вызовов)."""
    if isinstance(titles, str):                 # совместимость со старым вызовом
        titles = [titles]
    done = []
    for i, p in enumerate(paths):
        try:
            done.append(make_vertical(p, channel, ""))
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
