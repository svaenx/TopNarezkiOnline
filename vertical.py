# -*- coding: utf-8 -*-
"""Вертикальная нарезка 9:16 с АДАПТИВНЫМ макетом (по требованию пользователя).

По содержимому клипа детектор лиц YuNet выбирает один из трёх макетов:

1. FACE_FULL — «только лицо»: вебка занимает весь кадр (крупное лицо в
   центре, вокруг него статичная комната — движения игры нет). Экран НЕ
   делим: лицо целиком на 9:16 — вертикальный кроп по центру лица на всю
   высоту кадра, без полосы игры и без «разрезания» лица на две полосы.
2. SPLIT — лицо + игра (стандартный случай): СТЕК-МАКЕТ по РЕФЕРЕНСУ
   пользователя. ВЕРХ (~900 px = 47%): СТРИМЕР — область вебки находится
   детектором и заливает верхнюю полосу целиком; НИЗ (900..1920 = 53%):
   ИГРА «на весь экран» — кадр стрима (срезана верхняя полоса оверлеев)
   масштабируется К ПОКРЫТИЮ полосы игры с центрированной обрезкой боков.
3. NO_FACE — вебки нет во всём клипе: игра центрируется «по вмещению»
   на размытом фоне.

Субтитры (караоке) жгутся отдельно в subtitle_FIXED.py поверх готового
вертикального видео; баннер RubUP добавляет banner_github.py ПОСЛЕ
вертикализации. Итог: 1080x1920, H.264 + faststart.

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

# --- стек-макет (лицо + игра) ---
CAM_BAND_H = 900            # верхняя полоса: стример (вебка) «на весь экран»
GAME_TOP_CUT_FRAC = 0.08    # срез верхней полосы оверлеев стрима в полосе игры
GAME_BAND_GAP_Y = 900       # Y полосы игры (= CAM_BAND_H)

# Паддинг области вебки вокруг лица (лицо + плечи + фон комнаты)
CAM_W_PAD = 3.4             # ширина региона = ширина лица * это
CAM_H_PAD = 4.6             # высота региона = высота лица * это

# --- распознавание макета «только лицо / лицо+игра» ---
FACE_FULL_FRAC = 0.16       # лицо крупное: ширина И высота лица >= 16% кадра
FACE_FULL_CENTER = 0.22     # лицо не в углу: |cx - W/2| <= 22% ширины кадра
MOTION_CALM = 0.08          # вокруг лица статика: средний std кадров вне лица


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


# ---------- выбор макета: только лицо / лицо+игра / без лица ----------

def analyze_layout(path: str) -> dict:
    """Определить макет клипа по содержимому: face_full / split / no_face.

    Сэмплируем кадр раз в ~2 c; YuNet ищет КРУПНЕЙШЕЕ лицо каждого кадра.
    Лицо считается «на весь кадр», если оно крупное (>= FACE_FULL_FRAC ширины
    и высоты кадра), держится в центральной части и вокруг него СТАТИЧНАЯ
    картинка (мало движения вне лица — комната, а не игра). Движение вокруг
    лица означает игру/контент -> стек «стример сверху / игра снизу».
    Возвращает {"mode": ..., "face": (cx, cy, fw, fh) | None}.
    """
    model = _find_model()
    if cv2 is None or not model:
        return {"mode": "no_face", "face": None}
    cap = cv2.VideoCapture(path)
    if not cap.isOpened():
        return {"mode": "no_face", "face": None}
    try:
        fps = cap.get(cv2.CAP_PROP_FPS) or 25.0
        fps = max(fps, 1.0)
        total = int(cap.get(cv2.CAP_PROP_FRAME_COUNT) or 0)
        if total <= 0:
            return {"mode": "no_face", "face": None}
        step_frames = max(1, int(round(2.0 * fps)))
        det = None
        smalls = []                 # кадры 64x36 для оценки движения
        faces_per_frame = []        # крупнейшее лицо кадра (cx, cy, fw, fh)
        src_wh = None
        i = 0
        while i * step_frames < total and i < 40:
            cap.set(cv2.CAP_PROP_POS_FRAMES, i * step_frames)
            ok, frame = cap.read()
            i += 1
            if not ok or frame is None:
                continue
            H, W = frame.shape[:2]
            src_wh = (W, H)
            smalls.append(cv2.resize(frame, (64, 36),
                                     interpolation=cv2.INTER_AREA)
                          .astype(np.float32) / 255.0)
            if det is None:
                det = cv2.FaceDetectorYN.create(model, "", (W, H),
                                                0.55, 0.3, 5000)
            det.setInputSize((W, H))
            _, faces = det.detect(frame)
            best = None
            if faces is not None:
                for f in faces:
                    if float(f[-1]) < 0.55:
                        continue
                    fw, fh = float(f[2]), float(f[3])
                    if fw * fh < 0.004 * H * W:
                        continue
                    if best is None or fw * fh > best[2] * best[3]:
                        best = (float(f[0]) + fw / 2, float(f[1]) + fh / 2,
                                fw, fh)
            faces_per_frame.append(best)
        if not smalls or not src_wh:
            return {"mode": "no_face", "face": None}
        W, H = src_wh
        found = [b for b in faces_per_frame if b]
        if not found:
            print("vertical: макет — лицо не найдено, игра «по вмещению»")
            return {"mode": "no_face", "face": None}
        fw = float(np.median([b[2] for b in found]))
        fh = float(np.median([b[3] for b in found]))
        cx = float(np.median([b[0] for b in found]))
        cy = float(np.median([b[1] for b in found]))
        # движение вне лица: попиксельный std по кадрам; в маске закрыт
        # прямоугольник лица с запасом 1.6x — меряем «остальной» кадр
        stack = np.stack(smalls)                    # T x 36 x 64
        std_map = stack.std(axis=0)                 # 36 x 64
        sx, sy = 64.0 / W, 36.0 / H
        x0 = max(0, int((cx - fw * 1.6) * sx))
        x1 = min(64, int((cx + fw * 1.6) * sx) + 1)
        y0 = max(0, int((cy - fh * 1.6) * sy))
        y1 = min(36, int((cy + fh * 1.6) * sy) + 1)
        mask = np.ones(std_map.shape, dtype=bool)
        mask[max(0, y0):min(36, y1), max(0, x0):min(64, x1)] = False
        motion_out = float(std_map[mask].mean()) if mask.any() else 0.0
        big = fw >= FACE_FULL_FRAC * W and fh >= FACE_FULL_FRAC * H
        centered = abs(cx - W / 2) <= FACE_FULL_CENTER * W
        print(f"vertical: макет — лицо {fw:.0f}x{fh:.0f} ({fw / W:.0%} ширины), "
              f"движение вокруг {motion_out:.3f}")
        if big and centered and motion_out < MOTION_CALM:
            print("vertical: ЛИЦО НА ВЕСЬ КАДР — целое лицо на 9:16, без деления")
            return {"mode": "face_full", "face": (cx, cy, fw, fh)}
        print("vertical: ЛИЦО + ИГРА/КОНТЕНТ — стек «стример сверху / игра снизу»")
        return {"mode": "split", "face": None}
    except Exception as e:
        print(f"vertical: анализ макета не удался ({e})")
        return {"mode": "no_face", "face": None}
    finally:
        cap.release()


# ---------- основной вход ----------

def make_vertical(src: str, channel: str = "", title: str = "",
                  out: str = "") -> str:
    """Горизонтальный клип -> вертикальный 1080x1920.

    Макет выбирается по содержимому (analyze_layout):
    только лицо -> целое лицо на экран (кроп по центру лица, без деления);
    лицо + игра -> стек «стример сверху / игра снизу»;
    без вебки -> игра по вмещению на размытом фоне.
    channel/title принимаются для совместимости вызовов, но НЕ рисуются.
    """
    w, h, dur = _probe(src)
    if not w or not h:
        return src
    out = out or (src[:-4] + ".v.mp4" if src.lower().endswith(".mp4") else src + ".v.mp4")
    tmp_dir = os.path.dirname(os.path.abspath(out))
    os.makedirs(tmp_dir, exist_ok=True)

    have_cv = cv2 is not None and _find_model() and w / h > 1.05
    mode, face_c = "no_face", None
    if have_cv:
        try:
            lay = analyze_layout(src)
            mode, face_c = lay["mode"], lay.get("face")
        except Exception as e:
            print(f"vertical: анализ макета не удался ({e})")

    def _bg_part(tag_src: str) -> str:
        return ("[%s]scale=270:480:force_original_aspect_ratio=increase,"
                "crop=270:480,boxblur=5:1,scale=%d:%d,eq=brightness=-0.05[bg]"
                % (tag_src, TARGET_W, TARGET_H))

    parts = []
    if mode == "face_full" and face_c:
        # --- ЛИЦО НА ВЕСЬ ЭКРАН: вертикальный кроп по центру лица ---
        fx, fy, fw, fh = face_c
        cw = max(int(round(h * 9 / 16)), int(min(fw * 1.35, w)))
        cw = min(cw, w)
        cx = int(max(0, min(fx - cw / 2, w - cw)))
        if cw <= int(round(h * 9 / 16)) + 4:
            # лицо помещается в 9:16 полной высоты — заливаем экран целиком
            parts.append("[0:v]crop=%d:%d:%d:0,scale=%d:%d:flags=lanczos,"
                         "crop=%d:%d[v]" % (cw, h, cx, TARGET_W, TARGET_H,
                                            TARGET_W, TARGET_H))
        else:
            # экстремально широкое лицо — вписываем целиком на размытый фон
            parts.append("[0:v]split=2[bsrc][reg]")
            parts.append(_bg_part("bsrc"))
            parts.append("[reg]crop=%d:%d:%d:0,scale=%d:%d:"
                         "force_original_aspect_ratio=decrease:flags=lanczos[regf]"
                         % (cw, h, cx, TARGET_W, TARGET_H))
            parts.append("[bg][regf]overlay=(main_w-overlay_w)/2:"
                         "(main_h-overlay_h)/2[v]")
    else:
        # --- стек «стример сверху / игра снизу» или игра без вебки ---
        cam = None
        if mode == "split" and have_cv:
            try:
                cam = webcam_box(src)
            except Exception as e:
                print(f"vertical: вебка не определена ({e})")
        cut = int(h * GAME_TOP_CUT_FRAC)
        gh = h - cut
        gx, gw = 0, w
        if have_cv:
            bx0, bx1 = content_box(src)
            if bx1 > bx0:
                gx, gw = bx0, bx1 - bx0
        gm_h = max(2, int(round(TARGET_W * gh / max(gw, 1) / 2)) * 2)
        gm_h = min(gm_h, TARGET_H - CAM_BAND_H - 40)
        if cam:
            parts.append("[0:v]split=3[bsrc][csrc][gsrc]")
            parts.append(_bg_part("bsrc"))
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
            parts.append("[0:v]split=2[bsrc][gsrc]")
            parts.append(_bg_part("bsrc"))
            parts.append("[gsrc]crop=%d:%d:%d:%d,scale=%d:%d[gm]" % (gw, gh, gx, cut,
                                                                     TARGET_W, gm_h))
            gy = int((TARGET_H - gm_h) * 0.42)          # чуть выше центра
            parts.append("[bg][gm]overlay=0:%d[v]" % gy)
    fc = ";".join(parts)

    cmd = ["ffmpeg", "-y", "-nostdin", "-loglevel", "error", "-i", src,
           "-filter_complex", fc,
           "-map", "[v]", "-map", "0:a?",
           "-c:v", "libx264", "-preset", "fast", "-crf", "26", "-r", "30",
           "-pix_fmt", "yuv420p", "-movflags", "+faststart", "-c:a", "copy", out]
    timeout = int(min(3300, max(900, dur * 45)))
    r = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
    size_ok = os.path.exists(out) and os.path.getsize(out) >= 100_000
    if r.returncode != 0 or not size_ok:
        sz = os.path.getsize(out) if os.path.exists(out) else 0
        print(f"vertical: ffmpeg fail (rc={r.returncode}, size={sz}) "
              f"{r.stderr[-300:]}")
        return src
    # итоговый файл кладём на место исходника — дальше субтитры поверх
    try:
        os.replace(out, src)
        final = src
    except Exception:
        pass
    return final


def verticalize(paths, channel: str = "", titles=None):
    """paths -> вертикальные клипы с адаптивным макетом. titles игнорируются:
    баннеров больше нет — только субтитры (совместимость вызовов)."""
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
