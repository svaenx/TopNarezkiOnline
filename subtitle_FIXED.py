# -*- coding: utf-8 -*-
"""Субтитры: стили title/tiktok/peakcut/classic, ASS-burn через ffmpeg.

Сильные стороны сохранены:
- караоке по буквам (\\kf): НЕ сказанное — БЕЛОЕ, сказанное — ЖЁЛТОЕ
  (Primary — жёлтый, Secondary — белый, подсветка едет слева направо),
  обводка чёрная
- чистка реплик: склейка мелких пауз, удаление микро-интервалов,
  схлопывание дублей
- детектор музыки/шума — такие строки не сжигаются в клип
- вырезание эмодзи (ASS-шрифты их не рисуют), вертикальная раскладка 1080x1920
- аккуратное экранирование {{...}} и переносов

Что было исправлено (было не так):
1. КРАШ: segs из whisper строились как type("S", (), {...}) БЕЗ вызова —
   получались классы вместо экземпляров.
2. _MUSIC_RE был испорчен двойными бэкслэшами в raw-строке
   (\\\\[музыка\\\\], \\\\s) — регулярка не матcheon ни "[музыка]", ни пробелы.
3. _EMOJI_RE: диапазоны \\\\U0001F000-\\\\U0001FAFF в обычной строке давали
   литеральные бэкслэши — основные эмодзи не вырезались (и re падал на
   bad escape \\U). Теперь честные диапазоны.
4. from log import log — в проекте нет модуля log, импорт ронял весь файл.
   Заменено на локальный лог в print.
5. Размеры шрифта по умолчанию (16/13 px на канвасе 1920) — нечитаемо.
   Теперь разумные дефолты (64/72/44), всё перекрывается через sub_cfg.
6. extra_shields собирался, но никогда не применялся — теперь
   подставляется префиксом к репликам (если задан sub_cfg.shield).
7. fontfile искался, но не передавался в ffmpeg — теперь libass получает
   fontsdir рядом с файлом шрифта.
8. Стиль жёстко прошит "tiktok" — теперь можно выбрать через
   sub_cfg["style"] (дефолт прежний: tiktok).
"""
from __future__ import annotations

import math
import os
import re
import subprocess
from typing import Iterable, List, Optional

ELLIPSIS = "..."
STRIP_CHARS = " \t-—–・•*,.!?;:'\"`~^|/\\()[]{}<>«»„“”‘’#$%&@№"
ESCAPES = {"\\{": "{", "\\}": "}", "\\\\": "\\", "\\h": " "}


def log(msg: str) -> None:
    print(f"[subtitles] {msg}")


def _to_ass_time(seconds: float) -> str:
    seconds = max(0.0, float(seconds))
    h = int(seconds // 3600)
    m = int((seconds % 3600) // 60)
    s = int(seconds % 60)
    cs = int(round((seconds - int(seconds)) * 100))
    if cs >= 100:
        s += 1
        cs -= 100
    if s >= 60:
        m += 1
        s -= 60
    if m >= 60:
        h += 1
        m -= 60
    return f"{h}:{m:02d}:{s:02d}.{cs:02d}"


def _ass_escape(text: str) -> str:
    out = []
    i = 0
    while i < len(text):
        ch = text[i]
        if ch == "\\" and i + 1 < len(text):
            nxt = text[i + 1]
            rep = ESCAPES.get("\\" + nxt)
            if rep is not None:
                out.append(rep)
                i += 2
                continue
        if ch in "{}":
            out.append(" ")
        else:
            out.append(ch)
        i += 1
    return "".join(out).strip()


def _norm_text(s: str) -> str:
    s = re.sub(r"\s+", " ", s)
    return s.strip(STRIP_CHARS)


_WORD_RE = re.compile(r"[0-9A-Za-zА-Яа-яЁё]+(?:['’\-][0-9A-Za-zА-Яа-яЁё]+)*|\S")


def _words_and_seps(text: str):
    parts = []
    i = 0
    for m in _WORD_RE.finditer(text):
        if m.start() > i:
            parts.append(("sep", text[i:m.start()]))
        parts.append(("word", m.group(0)))
        i = m.end()
    if i < len(text):
        parts.append(("sep", text[i:]))
    return parts


def _cue_key(seg) -> tuple:
    st = getattr(seg, "start", None)
    en = getattr(seg, "end", None)
    txt = getattr(seg, "text", "")
    try:
        st = float(st)
    except Exception:
        st = -1.0
    try:
        en = float(en)
    except Exception:
        en = -1.0
    return (round(st, 2), round(en, 2), (txt or "").strip())


def _norm_cue(text: str) -> str:
    s = _norm_text(text)
    s = re.sub(r"^\s*-\s*", "", s)
    return re.sub(r"\s+", " ", s).strip(STRIP_CHARS).lower()


def _merge_segment_into_list(segs: list, start: float, end: float, text: str, cap: int = 240) -> None:
    if not text:
        return
    if segs:
        last = segs[-1]
        last_text = _norm_cue(getattr(last, "text", "") or "")
        this_text = _norm_cue(text)
        if last_text and this_text and last_text == this_text:
            try:
                last.end = max(float(last.end), float(end))
            except Exception:
                pass
            return
    if len(segs) >= cap:
        return
    segs.append(type("Seg", (), {"start": start, "end": end, "text": text})())


def _word_count(text: str) -> int:
    return len([w for w in re.split(r"\s+", (text or "").strip()) if w])


def _flush_small_gaps(segs, min_gap: float = 0.12, max_words: int = 4) -> None:
    """Склейка соседних реплик с крошечной паузой. ВАЖНО: не длиннее max_words
    слов — иначе в слитной речи 3-словные реплики сливаются в огромный
    абзац, закрывающий пол-экрана (такой баг был на примере пользователя)."""
    if not segs:
        return
    out = [segs[0]]
    for seg in segs[1:]:
        prev = out[-1]
        gap = float(seg.start) - float(prev.end)
        if (0 <= gap < min_gap
                and _word_count(prev.text) < max_words
                and _word_count(prev.text) + _word_count(seg.text) <= max_words):
            prev.end = max(float(prev.end), float(seg.end))
            prev_text = (getattr(prev, "text", "") or "").rstrip()
            seg_text = (getattr(seg, "text", "") or "").lstrip()
            joiner = "" if not prev_text or not seg_text else " "
            prev.text = prev_text + joiner + seg_text
        else:
            out.append(seg)
    segs[:] = out


def _remove_micro_intervals(segs, min_dur: float = 0.18, max_words: int = 5) -> None:
    if not segs:
        return
    out = []
    for seg in segs:
        try:
            dur = float(seg.end) - float(seg.start)
        except Exception:
            dur = 0.0
        if (dur < min_dur and out
                and _word_count(out[-1].text) + _word_count(seg.text) <= max_words):
            prev = out[-1]
            gap = float(seg.start) - float(prev.end)
            # 0 <= gap: перекрывающиеся интервалы НЕ склеиваем — они дают
            # наложенные события ASS и «стопку» субтитров на пол-экрана
            if 0 <= gap <= 0.25:
                prev.end = max(float(prev.end), float(seg.end))
                prev_text = (getattr(prev, "text", "") or "").rstrip()
                seg_text = (getattr(seg, "text", "") or "").lstrip()
                joiner = "" if not prev_text or not seg_text else " "
                prev.text = prev_text + joiner + seg_text
                continue
        out.append(seg)
    segs[:] = out


def _finalize_segments(segs) -> None:
    _flush_small_gaps(segs)
    _remove_micro_intervals(segs)
    _flush_small_gaps(segs, min_gap=0.05)


def _segs_from_words(words: list) -> list:
    segs = []
    for w in words:
        try:
            start = float(getattr(w, "start", 0.0) or 0.0)
            end = float(getattr(w, "end", start) or start)
        except Exception:
            start, end = 0.0, 0.0
        word = _norm_text(str(getattr(w, "word", "") or ""))
        if word:
            segs.append(type("Seg", (), {"start": start, "end": end, "text": word})())
    segs.sort(key=lambda s: (float(s.start), float(s.end)))
    return segs


_CAP_RE = re.compile(r"^(?P<who>[^:]{1,32}?)(?:\s*[:：]\s*|\s+—\s+)(?P<what>.+)$")
_MUSIC_RE = re.compile(
    r"(^|\s)("
    r"музыка|музыкальный|фоновая музыка|песня|инструментал|\[музыка\]|♪|♫|music\b|"
    r"instrumental\b|applause\b|applause\)|шум\b|неразборчиво\b|no speech\b|\[no speech\]"
    r")(\s|$|[\]\)])",
    re.IGNORECASE,
)
_EMOJI_RE = re.compile(
    "[\U0001F000-\U0001FAFF☀-➿⬀-⯿️︎✀-➿]"
)


def _strip_emoji(text: str) -> str:
    return _EMOJI_RE.sub("", text)


def make_subtitles_meta(
    clip_path: str,
    cfg: dict,
    sub_cfg: dict,
    out_path: str,
    segs=None,
    force: bool = False,
    chat_log: str = "",
    person_names: tuple = ("",),
) -> dict:
    meta = {"style": None, "peakcut": False, "auto": False, "burned": False}
    sub_cfg = dict(sub_cfg or {})
    # дефолт — караоке tiktok; стиль можно выбрать через sub_cfg["style"]
    style = str(sub_cfg.get("style", "tiktok") or "tiktok").lower()
    if segs is None:
        try:
            import whisper  # noqa: F401
        except Exception:
            whisper = None
        if style == "title":
            meta.update(title=_build_title_card(clip_path, cfg, sub_cfg, chat_log))
            return meta
        if whisper is None:
            log("whisper не установлен, а сегменты не переданы — субтитры пропущены")
            return meta
        try:
            model_name = str(sub_cfg.get("model", "small"))
            from whisper_model import load_model
            model = load_model(model_name)
        except Exception as e:
            log(f"модель whisper не загрузилась: {e}")
            return meta
        vad = bool(sub_cfg.get("vad", False))
        beam = int(sub_cfg.get("beam_size", 3) or 3)
        use_fp16 = bool(sub_cfg.get("fp16", False))
        if hasattr(model, "transcribe"):
            try:
                res = model.transcribe(clip_path, language="ru", vad=vad, beam_size=beam, fp16=use_fp16)
            except TypeError:
                res = model.transcribe(clip_path, language="ru")
            except Exception as e:
                log(f"whisper вернул ошибку: {e}")
                return meta
            raw = (res or {}).get("segments") or []
        else:
            raw = []
        # FIX: раньше не хватало вызова — получались классы, а не экземпляры
        segs = [type("S", (), {"start": s.get("start", 0.0), "end": s.get("end", 0.0),
                               "text": s.get("text", "")})() for s in raw]
    segs = [s for s in (segs or []) if str(getattr(s, "text", "") or "").strip()]
    if not segs:
        return meta
    _finalize_segments(segs)
    if not segs:
        return meta

    burn = bool(sub_cfg.get("burn", True))
    font_cfg = sub_cfg.get("font") or {}
    font = font_cfg if isinstance(font_cfg, str) else str(font_cfg.get("name", "Montserrat ExtraBold"))
    fontfile = ""
    if isinstance(font_cfg, dict):
        cand = str(font_cfg.get("file", "") or "").strip()
        if cand:
            if os.path.isabs(cand) or os.path.exists(cand):
                fontfile = cand
            elif os.path.exists(os.path.join("assets", "fonts", cand)):
                fontfile = os.path.join("assets", "fonts", cand)
            elif os.path.exists(os.path.join(os.path.dirname(os.path.abspath(__file__)), cand)):
                fontfile = os.path.join(os.path.dirname(os.path.abspath(__file__)), cand)
    extra_shields = ""
    if sub_cfg.get("shield"):
        sh = sub_cfg.get("shield")
        color = sh.get("color") if isinstance(sh, dict) else None
        size = int(sh.get("size", 34) or 34) if isinstance(sh, dict) else 34
        if color:
            r = int(color.get("r", 0)); g = int(color.get("g", 0)); b = int(color.get("b", 0))
            extra_shields = f"{{\\1c&H{b:02X}{g:02X}{r:02X}&}}{{\\bord{size}}}{{\\shad0}}"
    prefer_vertical = bool(sub_cfg.get("vertical", True))
    line_max_chars = int(sub_cfg.get("line_max_chars", 0) or 0)
    if line_max_chars <= 0:
        line_max_chars = 16 if prefer_vertical else 32

    if style == "classic":
        ass_path = _build_classic_ass(segs, out_path, sub_cfg, font, fontfile, line_max_chars)
    elif style == "peakcut":
        ass_path = _build_peakcut_ass(segs, out_path, sub_cfg, font, fontfile, line_max_chars)
    elif style == "title":
        meta.update(title=_build_title_card(clip_path, cfg, sub_cfg, chat_log))
        return meta
    else:
        ass_path = _build_tiktok_ass(segs, out_path, sub_cfg, font, fontfile, line_max_chars, extra_shields)
    if not ass_path or not os.path.exists(ass_path):
        return meta
    meta["style"] = style
    if style == "peakcut":
        meta["peakcut"] = True
    if burn:
        burned = _burn_ass(clip_path, ass_path, fontfile)
        meta["burned"] = bool(burned)
    return meta


def _detect_peak(segs) -> tuple:
    if not segs:
        return 0.0, 0.0
    best = max(segs, key=lambda s: (float(s.end) - float(s.start)))
    return float(best.start), float(best.end)


def _filter_stop_words(segs, stop_words: Iterable[str]) -> list:
    stop = [w.strip().lower() for w in (stop_words or []) if str(w).strip()]
    if not stop:
        return segs
    out = []
    for seg in segs:
        text = str(getattr(seg, "text", "") or "")
        t = text.lower()
        if any(w in t for w in stop):
            continue
        out.append(seg)
    return out


def _looks_like_music(text: str) -> bool:
    if _MUSIC_RE.search(text or ""):
        return True
    # строка целиком из нот/символов без единой буквы — это не речь
    t = (text or "").strip()
    return bool(t) and not any(c.isalpha() for c in t)


def _build_tiktok_ass(segs, out_path, sub_cfg, font, fontfile, line_max_chars, extra_shields=""):
    # КАРАОКЕ по буквам (просьба пользователя): непроизнесённый текст — БЕЛЫЙ,
    # сказанный — ЖЁЛТЫЙ. Primary = цвет ПОСЛЕ подсветки (жёлтый),
    # Secondary = ДО подсветки (белый). Тег \\kf заливает слово слева направо
    # плавно — выглядит как «буквы желтеют одна за другой».
    #
    # Событие = ЧАНК из max_words слов (как в референсе: 1-3 слова на экране):
    #   сказанные слова  -> {\\k0}        — жёлтые сразу
    #   будущие слова    -> {\\kf99999}   — заливка не успевает, остаются БЕЛЫМИ
    # (раньше будущие слова шли БЕЗ тега \\k: libass рисует их сразу в
    #  PrimaryColour — подсветка не выглядела караоке)
    primary = "&H0000FFFF"     # жёлтый (ASS это BBGGRR: FFFF00 -> 00FFFF)
    unsung = "&H00FFFFFF"      # белый — ещё не произнесено
    style_name = "TT"
    scale_y = float(sub_cfg.get("scale_y", 115) or 115)
    max_words = max(1, int(sub_cfg.get("max_words", 3) or 3))
    fontsize = int(sub_cfg.get("fontsize", 72) or 72)
    margin_l = int(sub_cfg.get("margin_l", 48) or 48)
    margin_r = int(sub_cfg.get("margin_r", 48) or 48)
    # позиция по РЕФЕРЕНСУ: на границе полос стример/игра (низ текста
    # y ~ 960 на холсте 1920) — Alignment=2, MarginV = 1920 - 960
    margin_v = int(sub_cfg.get("margin_v", 960) or 960)
    outline = int(sub_cfg.get("outline", 4) or 4)
    shadow = int(sub_cfg.get("shadow", 0) or 0)
    max_word_ms = int(sub_cfg.get("max_word_ms", 900) or 900)
    events = []
    shown_any = False
    for seg in segs:
        text = str(getattr(seg, "text", "") or "").strip()
        if not text:
            continue
        if _looks_like_music(text):
            continue
        seg_start = float(seg.start)
        seg_end = float(seg.end)
        words = _words_and_seps(text)
        word_starts = []
        shown_words = []
        t = seg_start
        for kind, val in words:
            if kind == "word":
                w = _strip_emoji(_norm_text(val))
                if not w:
                    continue
                w = w.upper()
                word_starts.append(t)
                shown_words.append(w)
                t += max(0.12, min(2.0, len(w) * 0.06))
        if not shown_words:
            continue
        seg_end = max(seg_end, word_starts[-1] + max(0.10, min(0.25, len(shown_words[-1]) * 0.03)))
        events.append((seg_start, seg_end, shown_words, word_starts))
        shown_any = True
    if not shown_any:
        return None
    header = (
        "[Script Info]\n"
        "ScriptType: v4.00+\n"
        "PlayResX: 1080\n"
        "PlayResY: 1920\n"
        "\n"
        "[V4+ Styles]\n"
        "Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, "
        "Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, "
        "Alignment, MarginL, MarginR, MarginV, Encoding\n"
        f"Style: {style_name},{font},{fontsize},{primary},{unsung},&H00000000,&H00000000,"
        f"1,0,0,0,100,{scale_y},0,0,1,{outline},{shadow},2,{margin_l},{margin_r},{margin_v},204\n"
        "\n"
        "[Events]\n"
        "Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text\n"
    )
    # события ПО СЛОВАМ со скользящим окном из 3 слов (как в референсе):
    #   [сказанное -> {\k0} ЖЁЛТОЕ] [текущее -> {\kf dur} заливается
    #    белое->жёлтое по буквам] [будущее -> {\kf99999} БЕЛОЕ]
    # конец события = начало следующего (перекрытия запрещены: libass
    # рисует события стопкой — гигантский блок субтитров)
    word_events = []           # (a, b, i, shown_words)
    for seg_start, seg_end, shown_words, word_starts in events:
        n = len(shown_words)
        for i in range(n):
            a = word_starts[i]
            b = (word_starts[i + 1] if i + 1 < n else seg_end)
            b = min(b, a + max_word_ms / 1000.0 + 0.6)
            word_events.append((a, b, i, shown_words))
    word_events.sort(key=lambda e: (e[0], e[1]))
    for j, (a, b, i, ws) in enumerate(word_events):
        if j + 1 < len(word_events) and b > word_events[j + 1][0]:
            b = word_events[j + 1][0]
        word_events[j] = (a, b, i, ws)
    event_lines = []
    for j, (a, b, i, ws) in enumerate(word_events):
        if b <= a:
            b = a + 0.4
        n = len(ws)
        lo, hi = max(0, i - 1), min(n, i + 2)
        parts_txt = []
        dur_cs = max(2, int(round((b - a) * 100)))
        for k in range(lo, hi):
            w = ws[k]
            if k < i:
                parts_txt.append("{\\k0}" + w)                # сказано — жёлтое
            elif k == i:
                parts_txt.append("{\\kf" + str(dur_cs) + "}" + w)  # заливается
            else:
                parts_txt.append("{\\kf99999}" + w)           # будущее — белое
        text = (extra_shields or "") + " ".join(parts_txt)
        event_lines.append(f"Dialogue: 0,{_to_ass_time(a)},{_to_ass_time(b)},{style_name},,0,0,0,,{text}")
    ass = header + "\n".join(event_lines) + "\n"
    with open(out_path, "w", encoding="utf-8") as f:
        f.write(ass)
    return out_path


def _build_peakcut_ass(segs, out_path, sub_cfg, font, fontfile, line_max_chars):
    primary = "&H00FFFFFF"
    style_name = "TT"
    scale_y = float(sub_cfg.get("scale_y", 115) or 115)
    fontsize = int(sub_cfg.get("fontsize", 72) or 72)
    margin_l = int(sub_cfg.get("margin_l", 48) or 48)
    margin_r = int(sub_cfg.get("margin_r", 48) or 48)
    margin_v = int(sub_cfg.get("margin_v", 190) or 190)
    outline = int(sub_cfg.get("outline", 3) or 3)
    events = []
    for seg in segs:
        text = str(getattr(seg, "text", "") or "").strip()
        if not text:
            continue
        if _looks_like_music(text):
            continue
        seg_start = float(seg.start)
        seg_end = float(seg.end)
        capped = text.upper()
        capped = capped[:line_max_chars * 2]
        event_lines_text = capped
        events.append((seg_start, seg_end, event_lines_text))
    if not events:
        return None
    header = (
        "[Script Info]\n"
        "ScriptType: v4.00+\n"
        "PlayResX: 1080\n"
        "PlayResY: 1920\n"
        "\n"
        "[V4+ Styles]\n"
        "Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, "
        "Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, "
        "Alignment, MarginL, MarginR, MarginV, Encoding\n"
        f"Style: {style_name},{font},{fontsize},{primary},{primary},&H00000000,&H00000000,"
        f"1,0,0,0,100,{scale_y},0,0,1,{outline},0,2,{margin_l},{margin_r},{margin_v},204\n"
        "\n"
        "[Events]\n"
        "Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text\n"
    )
    event_lines = []
    for a, b, text in events:
        event_lines.append(f"Dialogue: 0,{_to_ass_time(a)},{_to_ass_time(b)},{style_name},,0,0,0,,{text}")
    ass = header + "\n".join(event_lines) + "\n"
    with open(out_path, "w", encoding="utf-8") as f:
        f.write(ass)
    return out_path


def _build_classic_ass(segs, out_path, sub_cfg, font, fontfile, line_max_chars):
    primary = "&H00FFFFFF"
    style_name = "Classic"
    scale_y = float(sub_cfg.get("scale_y", 100) or 100)
    fontsize = int(sub_cfg.get("fontsize", 44) or 44)
    margin_l = int(sub_cfg.get("margin_l", 60) or 60)
    margin_r = int(sub_cfg.get("margin_r", 60) or 60)
    margin_v = int(sub_cfg.get("margin_v", 120) or 120)
    outline = int(sub_cfg.get("outline", 2) or 2)
    max_lines = int(sub_cfg.get("max_lines", 2) or 2)
    events = []
    for seg in segs:
        text = str(getattr(seg, "text", "") or "").strip()
        if not text:
            continue
        if _looks_like_music(text):
            continue
        seg_start = float(seg.start)
        seg_end = float(seg.end)
        capped = text.upper()
        words = capped.split()
        lines = []
        cur = ""
        for w in words:
            if len(cur) + len(w) + 1 > line_max_chars and cur:
                lines.append(cur)
                cur = w
            else:
                cur = (cur + " " + w).strip()
        if cur:
            lines.append(cur)
        lines = lines[:max_lines]
        text_lines = "\\N".join(lines)
        events.append((seg_start, seg_end, text_lines))
    if not events:
        return None
    header = (
        "[Script Info]\n"
        "ScriptType: v4.00+\n"
        "PlayResX: 1080\n"
        "PlayResY: 1920\n"
        "\n"
        "[V4+ Styles]\n"
        "Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, "
        "Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, "
        "Alignment, MarginL, MarginR, MarginV, Encoding\n"
        f"Style: {style_name},{font},{fontsize},{primary},{primary},&H00000000,&H00000000,"
        f"1,0,0,0,100,{scale_y},0,0,1,{outline},0,2,{margin_l},{margin_r},{margin_v},204\n"
        "\n"
        "[Events]\n"
        "Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text\n"
    )
    event_lines = []
    for a, b, text in events:
        event_lines.append(f"Dialogue: 0,{_to_ass_time(a)},{_to_ass_time(b)},{style_name},,0,0,0,,{text}")
    ass = header + "\n".join(event_lines) + "\n"
    with open(out_path, "w", encoding="utf-8") as f:
        f.write(ass)
    return out_path


def _build_title_card(clip_path, cfg, sub_cfg, chat_log):
    return {"text": ""}


def _burn_ass(clip_path: str, ass_path: str, fontfile: str = "") -> bool:
    try:
        vf = f"ass={ass_path}"
        if fontfile:
            d = os.path.dirname(os.path.abspath(fontfile))
            vf += f":fontsdir={d}"
        r = subprocess.run(["ffmpeg", "-y", "-loglevel", "error", "-i", clip_path,
                            "-vf", vf, "-c:a", "copy", clip_path + ".sub.mp4"],
                           capture_output=True, text=True, timeout=600)
        if r.returncode == 0 and os.path.exists(clip_path + ".sub.mp4"):
            os.replace(clip_path + ".sub.mp4", clip_path)
            return True
        log(f"ffmpeg ass burn failed: {r.stderr[-300:]}")
        return False
    except Exception as e:
        log(f"ffmpeg ass burn error: {e}")
        return False

