# -*- coding: utf-8 -*-
"""Автослежка: БЫСТРЫЙ ЦИКЛ по эфирам + догон VODов.

Новый порядок прогона (клипы выходят каждые ~10-15 минут):

1. Пакетный запрос GQL: кто из каналов сейчас в эфире (один запрос на все).
2. Если есть живые каналы — докачиваем ХВОСТ эфира (последние
   LIVE_TAIL_MIN минут из HLS-истории Twitch), нейросеть смотрит кадры,
   нарезаем 1-3 клипа и публикуем сразу. Между прогонами ~15 минут,
   окно хвоста двигается вперёд (state.json live_tail).
   Эфиры чередуются по очереди (round-robin), чтобы никто не голодал.
3. Если эфиров нет — догоняем VODы (первый необработанный), как раньше.

state.json (done + live_tail) коммитится workflow-ом между прогонами.
"""
import json, os, socket, time
from datetime import datetime, timezone

import requests

# Сетевой предохранитель: молчащий сокет (120 с без ответа) рвётся сам —
# прогон падает с ошибкой и перезапускается цепочкой/cron'ом, а не висит
# до ручной отмены. ffmpeg не задет (это подпроцессы, не сокеты).
socket.setdefaulttimeout(120)

from config import (STREAMERS, LIVE_TAIL_MIN, LIVE_MIN_VIEWERS, LIVE_MAX_PER_RUN)
from main import process_twitch_channel, process_live_tail
from chat_analyzer import GQL_URL, _headers, channel_login
from downloader import live_url

STATE_FILE = "state.json"
KEEP_DONE = 300   # сколько последних обработанных VODов помнить
TIME_BUDGET_MIN = float(os.environ.get("CLIP_TIME_BUDGET_MIN", "25"))  # минут на прогон

Q_LIVE_BATCH = ""  # строится в live_status()


def ai_quota_gate() -> bool:
    """Железный гейт дневной квоты нейросети: OpenRouter free = 50 запросов/день.

    Пользователь: «когда заканчиваются дневные запросы OpenRouter —
    перестаёт резать». Проверяем ПЕРЕД КАЖДЫМ VOD/хвостом: остаток 0 →
    нарезка останавливается до завтра (UTC), уже готовые клипы продолжают
    показываться на сайте. Запасной Pollinations при исчерпанной квоте
    не используется — без нейро-вердикта мусор не нарезаем."""
    try:
        import ai_rank
        left = ai_rank.budget_left()
        if left <= 0:
            print("НЕЙРО-КВОТА ИСЧЕРПАНА (50 запросов/день OpenRouter) — "
                  "нарезка остановлена до завтра (UTC). Сайт продолжает "
                  "показывать уже готовые клипы.")
            _publish_ai_meta()
            return False
        print(f"Нейро-квота: осталось {left} запросов на сегодня")
        return True
    except Exception as e:
        print(f"ai_quota_gate: {e} — нарезка остановлена до восстановления проверки")
        return False


def _publish_ai_meta() -> None:
    """Обновить meta.ai в clips.json (остаток квоты) — workflow закоммитит."""
    try:
        import ai_rank, site_publish
        site_publish.update_ai_meta("clips.json")
    except Exception:
        pass


def load_state():
    if os.path.exists(STATE_FILE):
        try:
            st = json.load(open(STATE_FILE))
            if isinstance(st, dict):
                st.setdefault("ai_budget", {"date": "", "used": 0})
                return st
        except Exception:
            pass
    return {"done": [], "ai_budget": {"date": "", "used": 0}}


def save_state(st):
    # НЕ затирать ai_budget, который ai_rank обновил посреди прогона
    try:
        cur = json.load(open(STATE_FILE))
        if isinstance(cur, dict) and isinstance(cur.get("ai_budget"), dict):
            st["ai_budget"] = cur["ai_budget"]
    except Exception:
        pass
    json.dump(st, open(STATE_FILE, "w"), ensure_ascii=False)


def all_channels() -> list:
    """СТРОГО список пользователя: config.STREAMERS + subscriptions.json
    "channels". auto_channels НЕ смотрятся — нарезаем только то, что в
    списке на сайте (кнопка «Каналы»), никаких «кого попало»."""
    out = list(STREAMERS)
    try:
        subs = json.load(open("subscriptions.json"))
        for c in (subs.get("channels") or []):
            if "twitch.tv" in str(c):
                out.append(str(c).strip())
    except Exception:
        pass
    seen, uniq = set(), []
    for c in out:
        if c and c not in seen:
            seen.add(c); uniq.append(c)
    return uniq


def live_status(logins: list) -> dict:
    """Один пакетный GQL-запрос: {login: {"viewers", "started_at", "title"}}.

    Только для каналов, которые сейчас в эфире; остальные отсутствуют в ответе.
    """
    logins = [l for l in logins if l]
    if not logins:
        return {}
    out = {}
    # ЖЕЛЕЗО Twitch GQL: не больше 15 корневых алиасов на запрос. Батч из 25
    # получал HTTP 400, тело ошибки парсилось как пустые данные — и прогон
    # молча уходил в старый 30-минутный путь. Режем на чанки по 15.
    for cs in range(0, len(logins), 15):
        chunk = logins[cs:cs + 15]
        parts = [f'u{i}: user(login: "{lg}") {{ login stream {{ viewersCount createdAt title }} }}'
                 for i, lg in enumerate(chunk)]
        q = "{" + " ".join(parts) + "}"
        for attempt in (1, 2):
            try:
                r = requests.post(GQL_URL, json={"query": q}, headers=_headers(),
                                  timeout=20)
                r.raise_for_status()
                data = (r.json().get("data") or {})
            except Exception as e:
                print(f"GQL live-статус: {e}")
                data = {}
            for i, lg in enumerate(chunk):
                st = ((data.get(f"u{i}") or {}).get("stream"))
                if st:
                    out[lg] = {"viewers": int(st.get("viewersCount") or 0),
                               "started_at": str(st.get("createdAt") or ""),
                               "title": str(st.get("title") or "")}
            if data:
                break
            if attempt == 1:
                print("GQL live-статус: пустой ответ, повтор через 5 c...")
                time.sleep(5)
    if not out:
        print("GQL live-статус: Twitch не ответил — эфиры считаем неизвестными")
    return out


def _started_ts(iso: str) -> float | None:
    try:
        return datetime.fromisoformat(iso.replace("Z", "+00:00")).timestamp()
    except Exception:
        return None


def process_live_channels(live: dict, logins: list, st: dict, started: float) -> int:
    """Быстрый цикл: хвосты эфиров. Возвращает число обработанных эфиров."""
    tails = st.setdefault("live_tail", {})
    # приоритет = порядок каналов, но чередуем: последний обработанный идёт в конец
    last = st.get("live_rr") or ""
    last_idx = (logins.index(last) + 1) if last in logins else 0
    order = [l for l in logins if l in live]
    order.sort(key=lambda l: (logins.index(l) - last_idx) % max(len(logins), 1))
    done_n = 0
    for login in order:
        if done_n >= LIVE_MAX_PER_RUN:
            break
        if time.time() - started > TIME_BUDGET_MIN * 60 * 0.6 and done_n > 0:
            print("Тайм-бюджет быстрого цикла — остальные эфиры в следующем прогоне")
            break
        info = live[login]
        if info.get("viewers", 0) < LIVE_MIN_VIEWERS:
            print(f"{login}: онлайн {info.get('viewers')} < {LIVE_MIN_VIEWERS} — пропускаю")
            continue
        ts = _started_ts(info.get("started_at") or "")
        prev = tails.get(login) or {}
        if ts and prev.get("stream") != info.get("started_at"):
            prev = {"stream": info.get("started_at"), "end": 0.0}
            tails[login] = prev
        now_wall = time.time()
        last_wall = float(prev.get("wall") or 0)
        if last_wall and now_wall - last_wall < 150:
            print(f"{login}: с прошлой записи мало времени — в следующем прогоне")
            continue
        elapsed = (now_wall - ts) if ts else \
            (float(prev.get("end") or 0) + LIVE_TAIL_MIN * 60)
        edge = elapsed - 45.0
        # end — фактический конец прошлой записи. Новая запись начинается от
        # текущего live-edge, а start_at лишь отсекает перекрытие внутри файла.
        start_at = max(0.0, float(prev.get("end") or 0.0))
        if not start_at:
            start_at = max(0.0, edge - LIVE_TAIL_MIN * 60.0)
            if edge < 150:
                print(f"{login}: эфир только начался — ждём")
                continue
        if not ai_quota_gate():
            return done_n
        try:
            n, actual = process_live_tail(
                login, info.get("title") or "", start_at, edge,
                stream_started_ts=ts, return_state=True)
            prev["end"] = max(float(prev.get("end") or 0), float(actual.get("end") or 0))
            prev["wall"] = float(actual.get("wall") or time.time())
            st["live_rr"] = login
            done_n += 1
            save_state(st)
            print(f"{login}: хвост обработан, клипов: {n}")
        except Exception as e:
            print(f"хвост {login}: ошибка {e}")
    return done_n


def backfill_vods(channels: list, st: dict, started: float) -> int:
    """Догон VODов: один необработанный VOD за прогон (укладывается в цикл)."""
    live = live_status([channel_login(c) for c in channels])
    # деградация: GQL не ответил — точечная проверка каждого канала, иначе
# живой канал уходил в старый 30-минутный путь записи
    degraded = not live
    done = st.setdefault("done", [])
    for ch in channels:
        login = channel_login(ch)
        if not login:
            continue
        if login in live or (degraded and live_url(ch)):
            print(f"{login}: сейчас в эфире — хвост заберёт быстрый цикл")
            continue
        if not ai_quota_gate():
            return 0
        try:
            vod = process_twitch_channel(ch, skip_vods=tuple(done))
            if vod:
                done.append(vod)
                del done[:-KEEP_DONE]
                save_state(st)
                return 1
        except Exception as e:
            print(f"Ошибка по {ch}: {e}")
    print("Все свежие VODы уже нарезаны")
    return 0


if __name__ == "__main__":
    started = time.time()
    st = load_state()
    channels = all_channels()
    logins = [channel_login(c) for c in channels]
    status = live_status(logins)
    if status:
        print("В эфире: " + ", ".join(
            f"{l}({s['viewers']})" for l, s in status.items()))
    n = process_live_channels(status, logins, st, started)
    if n == 0:
        backfill_vods(channels, st, started)
    save_state(st)
    # шапка сайта — только каналы из списка; остаток нейро-квоты — честный
    try:
        import site_publish
        if os.path.exists("clips.json"):
            site_publish.sync_channel_list("clips.json")
            site_publish.update_ai_meta("clips.json")
    except Exception as _e:
        print(f"meta sync: {_e}")
    print(f"Слежка завершена: эфиров обработано за прогон: {n}")
