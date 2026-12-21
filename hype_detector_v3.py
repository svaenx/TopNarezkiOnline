"""Детектор хайпа в чате (совместим с pipeline.py текущей main-ветки).

Добавлено 2026-12-20 (анти-скука):
- фильтр ботов и команд (!song и т.п.)
- рейд-гард: волны «залетели/привет» не создают клип
- спамер урезан: от одного юзера максимум 2 сообщения в окне
Публичный API сохранён: HypeDetector(...), .feed(), .stop(), .manual_trigger(),
события: ev.score, ev.ts, ev.top_messages, ev.idle; атрибут .smooth
"""

from __future__ import annotations

import time
from collections import deque
from dataclasses import dataclass, field
from typing import Deque, Iterable, Optional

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

        self.idle_min_score = float(self._cfg_get("idle_min_score", 18.0))
        self.idle_min_msgs = int(self._cfg_get("idle_min_msgs", 8))
        self.idle_min_users = int(self._cfg_get("idle_min_users", 5))
        self.idle_min_minutes = float(self._cfg_get("idle_min_minutes", 12.0))
        self.keywords = self._cfg_get("keywords", {}) or {}

        self._buf: Deque[ChatItem] = deque()
        self._hist: Deque[tuple] = deque()       # (win_start, score, users, msgs)
        self._cooldown_until = 0.0
        self._hour_marks: Deque[float] = deque()
        self._active_since: Optional[float] = None
        self._last_clip_end = 0.0
        self._last_event_ts = 0.0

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
        """(score, users, msgs) за [lo, hi) с анти-шумом."""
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
            score += self._weight(it.text)
            tl = (it.text or "").lower()
            if any(rw in tl for rw in RAID_WORDS):
                raid_hits += 1
        if msgs and len(users) >= 8 and raid_hits >= max(3, int(0.3 * msgs)):
            score *= RAID_DAMP
        return score, len(users), msgs

    def _baseline(self, seconds: float):
        """(floor, spike) по истории окон."""
        now = time.time()
        vals = [s for (t0, s, u, m) in self._hist if now - t0 <= seconds]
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
        self._buf.append(ChatItem(ts, user, text, weight))
        while self._buf and ts - self._buf[0].ts > 4 * 3600:
            self._buf.popleft()

        now = time.time()
        win_start = ts - (ts % self.window)
        score, users, msgs = self._window_stats(win_start, win_start + self.window)
        self._hist.append((now, score, users, msgs))
        while self._hist and now - self._hist[0][0] > 3600:
            self._hist.popleft()

        ev = self._maybe_event(ts, score, users, msgs)
        if ev is not None:
            self._last_event_ts = ts
        return ev

    def _maybe_event(self, ts, score, users, msgs):
        floor, spike = self.baseline(600.0)
        strong = score >= floor * spike and score >= self.idle_min_score and users >= self.min_users

        if strong:
            self._active_since = self._active_since or ts
        else:
            self._active_since = None

        cooldown = self.base_cooldown
        if ts < self._cooldown_until:
            return None
        while self._hour_marks and ts - self._hour_marks[0] > 3600:
            self._hour_marks.popleft()
        if len(self._hour_marks) >= self.max_per_hour:
            return None

        if strong:
            anchor = self._peak_anchor(ts - self.peak_anchor, ts)
            self._cooldown_until = ts + cooldown
            self._hour_marks.append(ts)
            self._last_clip_end = ts
            return _DetectorEvent(ts=anchor, score=score,
                                  reason="hype", top_messages=self.top_messages(ts - 90, ts))
        return None

    def _peak_anchor(self, lo: float, hi: float) -> float:
        best, best_ts = -1.0, hi
        bucket: dict[int, float] = {}
        for it in self._buf:
            if lo <= it.ts < hi and not _is_noise(it.user, it.text):
                b = int(it.ts // 2)
                bucket[b] = bucket.get(b, 0.0) + self._weight(it.text)
        if bucket:
            best_ts = max(bucket, key=lambda b: bucket[b]) * 2.0
        return best_ts

    def top_messages(self, start: float, end: float, limit: int = 8) -> list:
        msgs = [m for m in self._buf if start <= m.ts < end
                and not _is_noise(m.user, m.text)]
        msgs.sort(key=lambda m: self._weight(m.text), reverse=True)
        return msgs[:limit]

    def recent_messages(self, start: float, end: float) -> list:
        return [m for m in self._buf if start <= m.ts < end]

    def manual_trigger(self, reason: str = "manual") -> _DetectorEvent:
        ts = time.time()
        self._cooldown_until = ts + self.base_cooldown
        self._hour_marks.append(ts)
        return _DetectorEvent(ts=ts, score=0.0, reason=reason,
                              top_messages=self.top_messages(ts - 90, ts))

    def stop(self) -> None:
        pass
