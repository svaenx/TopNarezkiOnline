# -*- coding: utf-8 -*-
"""Детектор хайпа в чате (v3, исправлен и доработан 2026-12-21).

Сильные стороны сохранены:
- фильтр ботов и команд (!song и т.п.)
- рейд-гард: волны «залетели/привет» не создают клип
- спамер урезан: от одного юзера максимум 2 сообщения в окне
- КАПС усиливает вес, ключевые слова из конфига
- пик события привязывается к истинному пику окна, а не к моменту детекта
Публичный API сохранён: HypeDetector(...), .feed(), .stop(), .manual_trigger(),
.check_idle(); события: ev.score, ev.ts, ev.top_messages, ev.idle; атрибут .smooth

Что было исправлено (было не так):
1. КРАШ: _maybe_event вызывал несуществующий self.baseline(...) вместо
   self._baseline(...) — детектор падал на первом же сообщении.
2. История окон (_hist) и baseline считались по time.time() (настенным часам),
   из-за этого детектор нельзя было использовать на ПЕРЕСКАЗЕ чата VODа —
   все 8 часов стрима «проигрываются» за секунды и baseline ломался.
   Теперь всё живёт во времени событий (live: это те же часы).
3. Поля item.weight игнорировались в оценке — теперь вес сообщения
   (например «КЛИП» = 2.6) реально учитывается в score.
4. IdleEvent заявлен в API, но нигде не порождался. Теперь момент,
   открытый хайпом, закрывается IdleEvent, когда чат молчит
   idle_min_minutes — это даёт клипам «конец» (начало = окно до пика).
5. Буфер сообщений держал 4 часа и пересканировался на каждом feed —
   на пересказе большого VODа это квадратичная сложность. Добавлено
   инкрементальное накопление окна (O(1) на сообщение) с фоллбеком
   на скан при неупорядоченных ts.
"""

from __future__ import annotations

import time
from collections import Counter, deque
from dataclasses import dataclass, field
from typing import Deque, Optional

MAX_PER_USER = 2          # сообщений от одного юзера в окне
RAID_DAMP = 0.2           # множитель при рейд-волне приветствий

BOT_NAMES = {
    "nightbot", "streamelements", "moobot", "streamlabs", "wizebot",
    "botrix", "fossabot", "coebot", "deepbot", "phantombot",
}
RAID_WORDS = ("залетел", "залетела", "залетели", "залетаю", "привет всем",
              "всем привет", "хай всем", "кто тут", "raided by", "raid от")


def _is_noise(user: str, text: str) -> bool:
    u = (user or "").strip().lower()
    t = (text or "").strip()
    if not t:
        return True
    if u in BOT_NAMES:
        return True
    if t.startswith(("!", "/")):
        return True
    if not any(c.isalpha() for c in t):   # чисто эмоуты/символы
        return True
    return False


@dataclass
class ChatItem:
    ts: float
    user: str
    text: str
    weight: float = 1.0
    flags: tuple = ()


@dataclass
class _DetectorEvent:
    ts: float
    score: float
    reason: str
    idle: bool = False
    top_messages: list = field(default_factory=list)


class IdleEvent(_DetectorEvent):
    def __init__(self, ts, score, end_ts, top_messages=None):
        super().__init__(ts, score, "idle", True, top_messages or [])
        self.end_ts = end_ts


class HypeDetector:
    def __init__(
        self,
        cfg: dict,
        channel: str,
        window: float = 5.0,
        baseline_floor: float = 0.12,
        baseline_spike: float = 2.2,
        min_users: int = 3,
        peak_anchor: float = 90.0,
        clip_requests: bool = True,
        fast_lane: bool = False,
        smooth: float = 0.45,
        base_cooldown: float = 180.0,
        max_per_hour: int = 6,
        keep: float = 4 * 3600.0,
        **_ignored,
    ):
        self.cfg = cfg or {}
        self.channel = channel
        self.window = max(1.0, float(window))
        self.baseline_floor = float(baseline_floor)
        self.baseline_spike = float(baseline_spike)
        self.min_users = int(min_users)
        self.peak_anchor = float(peak_anchor)
        self.clip_requests = bool(clip_requests)
        self.fast_lane = bool(fast_lane)
        self.smooth = float(smooth)
        self.base_cooldown = float(base_cooldown)
        self.max_per_hour = int(max_per_hour)
        self.keep = float(keep)               # сколько секунд чата держать в буфере

        self.idle_min_score = float(self._cfg_get("idle_min_score", 18.0))
        self.idle_min_msgs = int(self._cfg_get("idle_min_msgs", 8))
        self.idle_min_users = int(self._cfg_get("idle_min_users", 5))
        self.idle_min_minutes = float(self._cfg_get("idle_min_minutes", 12.0))
        self.keywords = self._cfg_get("keywords", {}) or {}

        self._buf: Deque[ChatItem] = deque()
        self._hist: Deque[tuple] = deque()       # (ts окна, score, users, msgs)
        self._cooldown_until = 0.0
        self._hour_marks: Deque[float] = deque()
        self._active_since: Optional[float] = None   # открыт ли «момент»
        self._last_clip_end = 0.0
        self._last_event_ts = 0.0
        self._last_msg_ts = 0.0

        # инкрементальный аккумулятор текущего окна (для пересказа VODа)
        self._acc_bucket: Optional[int] = None
        self._acc_score = 0.0
        self._acc_users: Counter = Counter()
        self._acc_msgs = 0
        self._acc_raid = 0

    def _cfg_get(self, key, default):
        per = (self.cfg.get("per_channel") or {}).get(self.channel) or {}
        if key in per:
            return per[key]
        return self.cfg.get(key, default)

    # ---------- вес и окна ----------

    def _weight(self, text: str) -> float:
        t = (text or "").lower()
        w = 0.15
        for k, kw in self.keywords.items():
            if k in t:
                w += float(kw)
        if t.isupper() and len(t) >= 4:
            w *= 1.5
        return w * 1.0

    def _window_stats(self, lo: float, hi: float):
        """(score, users, msgs) за [lo, hi) с анти-шумом (скан по буферу)."""
        per_user: dict[str, int] = {}
        score = 0.0
        users = set()
        msgs = 0
        raid_hits = 0
        for it in self._buf:
            if it.ts < lo or it.ts >= hi:
                continue
            if _is_noise(it.user, it.text):
                continue
            per_user[it.user] = per_user.get(it.user, 0) + 1
            if per_user[it.user] > MAX_PER_USER:
                continue
            msgs += 1
            users.add(it.user)
            score += self._weight(it.text) * (it.weight or 1.0)
            tl = (it.text or "").lower()
            if any(rw in tl for rw in RAID_WORDS):
                raid_hits += 1
        if msgs and len(users) >= 8 and raid_hits >= max(3, int(0.3 * msgs)):
            score *= RAID_DAMP
        return score, len(users), msgs

    def _acc_reset(self, bucket: int) -> None:
        self._acc_bucket = bucket
        self._acc_score = 0.0
        self._acc_users = Counter()
        self._acc_msgs = 0
        self._acc_raid = 0

    def _acc_add(self, it: ChatItem) -> None:
        """Добавить сообщение в аккумулятор текущего окна (с анти-шумом)."""
        if _is_noise(it.user, it.text):
            return
        if self._acc_users[it.user] >= MAX_PER_USER:
            return
        self._acc_users[it.user] += 1
        self._acc_msgs += 1
        self._acc_score += self._weight(it.text) * (it.weight or 1.0)
        tl = (it.text or "").lower()
        if any(rw in tl for rw in RAID_WORDS):
            self._acc_raid += 1

    def _acc_take(self):
        """Снять текущие (score, users, msgs) окна с рейд-гардом, не разрушая аккумулятор."""
        score, users, msgs = self._acc_score, len(self._acc_users), self._acc_msgs
        if msgs and users >= 8 and self._acc_raid >= max(3, int(0.3 * msgs)):
            score *= RAID_DAMP
        return score, users, msgs

    def _baseline(self, seconds: float, ts: Optional[float] = None):
        """(floor, spike) по истории окон в системе времени событий."""
        if ts is None:
            ts = time.time()
        vals = [s for (t0, s, u, m) in self._hist if ts - t0 <= seconds]
        if not vals:
            return self.baseline_floor, self.baseline_spike
        vals.sort()
        floor = max(self.baseline_floor, vals[len(vals) // 2])
        return floor, self.baseline_spike

    # ---------- публичный API ----------

    def feed(self, item) -> Optional[_DetectorEvent]:
        ts = float(getattr(item, "ts", time.time()))
        user = str(getattr(item, "user", ""))
        text = str(getattr(item, "text", ""))
        weight = float(getattr(item, "weight", 1.0) or 1.0)
        it = ChatItem(ts, user, text, weight)

        self._buf.append(it)
        while self._buf and ts - self._buf[0].ts > self.keep:
            self._buf.popleft()
        prev_ts = self._last_msg_ts
        self._last_msg_ts = ts

        # 1) пауза в чате закрывает предыдущий «момент»
        ev_idle = self._maybe_idle(ts, prev_ts)
        if ev_idle is not None:
            return ev_idle

        # 2) инкрементальные окна (порядок ts монотонный у чата VODа и live)
        bucket = int(ts // self.window)
        if self._acc_bucket is None:
            self._acc_reset(bucket)
        elif bucket > self._acc_bucket:
            # окно закрылось — фиксируем его статистику в историю
            score, users, msgs = self._acc_take()
            if msgs:
                self._hist.append((self._acc_bucket * self.window, score, users, msgs))
            while self._hist and ts - self._hist[0][0] > 3600:
                self._hist.popleft()
            self._acc_reset(bucket)
        elif bucket < self._acc_bucket:
            # запоздавшее сообщение — скан-фоллбек, не портим аккумулятор
            lo = ts - (ts % self.window)
            score, users, msgs = self._window_stats(lo, lo + self.window)
            return self._maybe_event(ts, score, users, msgs)

        self._acc_add(it)
        score, users, msgs = self._acc_take()
        ev = self._maybe_event(ts, score, users, msgs)
        if ev is not None:
            self._last_event_ts = ts
        return ev

    def _maybe_idle(self, ts: float, prev_ts: float) -> Optional[IdleEvent]:
        """Чат молчит idle_min_minutes после открытого момента -> IdleEvent."""
        opened = self._active_since or (self._last_clip_end or None)
        if not opened or not prev_ts:
            return None
        if ts - prev_ts < self.idle_min_minutes * 60:
            return None
        end = max(prev_ts, opened)
        ev = IdleEvent(ts=ts, score=0.0, end_ts=end,
                       top_messages=self.top_messages(end - 90, end))
        self._active_since = None
        self._last_clip_end = end
        self._last_event_ts = end
        return ev

    def check_idle(self, ts: Optional[float] = None) -> Optional[IdleEvent]:
        """Явно проверить затихание (конец пересказа / стоп live-потока)."""
        if ts is None:
            ts = (self._last_msg_ts or time.time()) + 1.0
        return self._maybe_idle(float(ts), self._last_msg_ts)

    def _maybe_event(self, ts, score, users, msgs):
        floor, spike = self._baseline(600.0, ts)
        strong = score >= floor * spike and score >= self.idle_min_score and users >= self.min_users

        if strong:
            self._active_since = self._active_since or ts

        if ts < self._cooldown_until:
            return None
        while self._hour_marks and ts - self._hour_marks[0] > 3600:
            self._hour_marks.popleft()
        if len(self._hour_marks) >= self.max_per_hour:
            return None

        if strong:
            # окно события включает текущий момент: у пересказа VOD весь
            # всплеск может сидеть на одной временной метке
            hi = ts + self.window
            anchor = self._peak_anchor(ts - self.peak_anchor, hi)
            self._cooldown_until = ts + self.base_cooldown
            self._hour_marks.append(ts)
            self._last_clip_end = ts
            self._last_event_ts = ts
            return _DetectorEvent(ts=anchor, score=score,
                                  reason="hype", top_messages=self.top_messages(ts - 90, hi))
        return None

    def _peak_anchor(self, lo: float, hi: float) -> float:
        best, best_ts = -1.0, hi
        bucket: dict[int, float] = {}
        for it in self._buf:
            if lo <= it.ts < hi and not _is_noise(it.user, it.text):
                b = int(it.ts // 2)
                bucket[b] = bucket.get(b, 0.0) + self._weight(it.text) * (it.weight or 1.0)
        if bucket:
            best_ts = max(bucket, key=lambda b: bucket[b]) * 2.0
        return best_ts

    def top_messages(self, start: float, end: float, limit: int = 8) -> list:
        msgs = [m for m in self._buf if start <= m.ts < end
                and not _is_noise(m.user, m.text)]
        msgs.sort(key=lambda m: self._weight(m.text) * (m.weight or 1.0), reverse=True)
        return msgs[:limit]

    def recent_messages(self, start: float, end: float) -> list:
        return [m for m in self._buf if start <= m.ts < end]

    def manual_trigger(self, reason: str = "manual") -> _DetectorEvent:
        ts = time.time()
        self._cooldown_until = ts + self.base_cooldown
        self._hour_marks.append(ts)
        self._active_since = ts
        self._last_clip_end = ts
        self._last_event_ts = ts
        return _DetectorEvent(ts=ts, score=0.0, reason=reason,
                              top_messages=self.top_messages(ts - 90, ts))

    def stop(self) -> None:
        pass
