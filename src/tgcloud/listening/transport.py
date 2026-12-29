"""Narrow adapter for the pinned Telethon download RPC boundary.

Retry scoped file-chunk RPCs after short Telegram waits. Both native flood
types (including SDK-cached waits) keep the same offset and output stream.
Metadata and unrelated requests retain the durable-cooldown policy.
"""
from __future__ import annotations

import asyncio
from collections import deque
from collections.abc import Callable
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from math import ceil
from time import monotonic
from typing import Any
from weakref import ref

from telethon import TelegramClient
from telethon.errors import FloodPremiumWaitError, FloodWaitError
from telethon.tl.functions.upload import GetCdnFileRequest, GetFileRequest

FLOOD_WAITS = (FloodWaitError, FloodPremiumWaitError)
MAX_CHUNK_WAITS = 5
MAX_CHUNK_WAIT_SECONDS = 60


@dataclass(frozen=True)
class _DownloadScope:
    task: asyncio.Task[Any] | None
    validate: Callable[[], None]
    waiting: Callable[[int], None]


_scope: ContextVar[_DownloadScope | None] = ContextVar("listener_download", default=None)


@contextmanager
def download_scope(validate: Callable[[], None], waiting: Callable[[int], None]) -> Any:
    token = _scope.set(_DownloadScope(asyncio.current_task(), validate, waiting))
    try:
        yield
    finally:
        _scope.reset(token)


class ListeningClient(TelegramClient):
    async def _call(
        self,
        sender: Any,
        request: Any,
        ordered: bool = False,
        flood_sleep_threshold: int | None = None,
    ) -> Any:
        # Telethon's iter_download calls _call with the exported DC/CDN sender.
        # Overriding __call__ would miss that path. The pinned SDK is exercised
        # offline with its real download_media iterator in the regression suite.
        scope = _scope.get()
        scoped = (scope is not None and scope.task is asyncio.current_task()
                  and isinstance(request, (GetFileRequest, GetCdnFileRequest)))
        if not scoped:
            return await super()._call(sender, request, ordered=ordered,
                                       flood_sleep_threshold=flood_sleep_threshold)
        # Telethon may surface a cached premium wait as ordinary FloodWaitError.
        # Honour either type only inside an authorized file/CDN download scope;
        # preserve the server delay and the existing per-chunk wait bounds.
        gates = getattr(self, "_premium_download_gates", None)
        if gates is None:
            gates = self._premium_download_gates = {}
        key = request.CONSTRUCTOR_ID
        waits = waited = 0
        paced = False
        while True:
            deadline, error_type = gates.get(key, (0, FloodPremiumWaitError))
            remaining = max(0, ceil(deadline - monotonic()))
            if waits or remaining:
                scope.validate()
            if remaining:
                if waits >= MAX_CHUNK_WAITS or waited + remaining > MAX_CHUNK_WAIT_SECONDS:
                    raise error_type(request=request, capture=remaining)
                scope.waiting(remaining)
                waits += 1
                waited += remaining
                paced = False
                await asyncio.sleep(remaining)
                if gates.get(key) == (deadline, error_type):
                    gates.pop(key, None)  # Never clear a newer, longer wait.
                continue
            if waits and not paced:
                # Spread simultaneous resumptions, never delay an unthrottled RPC.
                now = monotonic()
                previous, next_at = getattr(self, "_chunk_resume", (None, now))
                resume = now if previous is None or previous() is scope.task else max(now, next_at)
                self._chunk_resume = (ref(scope.task), resume + 0.15)
                paced = True
                if resume > now:
                    await asyncio.sleep(resume - now)
                    continue  # Revalidate identity, cancellation and any newer gate.
            try:
                return await super()._call(
                    sender, request, ordered=ordered, flood_sleep_threshold=0,
                )
            except FLOOD_WAITS as exc:
                seconds = max(1, exc.seconds)
                candidate = monotonic() + seconds
                if candidate >= gates.get(key, (0, type(exc)))[0]:
                    gates[key] = (candidate, type(exc))
                # Next iteration waits, or leaves the long-wait cooldown to
                # CheckedSource. No byte or file handle has been rewound.


class DownloadBackoff:
    """Account-local admission cap; never cancel an already running transfer."""
    REDUCE_INTERVAL = 30
    RECOVER_INTERVAL = 60
    SUSTAINED_SECONDS = 300
    PROBE_INTERVAL = 600

    def __init__(self) -> None:
        self.cap: int | None = None
        self._last_reduction: float | None = None
        self._recover_after: float = 0.0
        self._samples: deque[list[int]] = deque(maxlen=61)
        self._blocked: deque[list[float]] = deque(maxlen=301)
        self._waits: deque[list[int]] = deque(maxlen=61)
        self._trial: tuple[int, int, float] | None = None
        self._since: float = monotonic()
        self._next_probe: float = self._since + self.SUSTAINED_SECONDS
        self._sustained_trial: bool = False
        self._last_wait: float | None = None
        self.last_trial: tuple[int, int, int, str] | None = None
        self._trial_waits: int = 0
        self._proven: tuple[int, int, float] | None = None

    def progress(self, amount: int) -> None:
        second = int(monotonic())
        if not self._samples or self._samples[-1][0] != second:
            self._samples.append([second, 0])
        self._samples[-1][1] += amount

    def recent(self) -> tuple[int, int, int]:
        now = monotonic()
        start = max(self._since, now - 60)
        received = sum(n for stamp, n in self._samples if stamp >= int(start))
        waits = [(count, duration) for stamp, count, duration in self._waits if stamp >= int(start)]
        return int(received / max(1.0, now - start)), sum(c for c, _ in waits), sum(n for _, n in waits)

    def wait_share(self) -> float:
        now = monotonic()
        start = max(self._since, now - 300)
        blocked = sum(max(0.0, min(end, now) - max(begin, start)) for begin, end in self._blocked)
        return blocked / max(1.0, now - start)

    def limited(self, total_window: int, seconds: int = 0, *, cooldown_seconds: int = 0) -> None:
        now = monotonic()
        if self._last_wait is None or now - self._last_wait >= self.RECOVER_INTERVAL or cooldown_seconds:
            self._next_probe = max(self._next_probe, now + cooldown_seconds + self.SUSTAINED_SECONDS)
        self._last_wait = now
        duration = max(seconds, cooldown_seconds)
        if duration:
            if self._blocked and self._blocked[-1][1] >= now:
                self._blocked[-1][1] = max(self._blocked[-1][1], now + duration)
            else:
                self._blocked.append([now, now + duration])
        if seconds:
            if not self._waits or self._waits[-1][0] != int(now):
                self._waits.append([int(now), 0, 0])
            self._waits[-1][1] += 1
            self._waits[-1][2] += seconds
        self._recover_after = max(
            self._recover_after,
            now + max(0, int(cooldown_seconds)) + self.RECOVER_INTERVAL,
        )
        if self._trial:
            # A sustained trial measures throughput including the enforced pauses.
            # A long or account-wide wait always ends it immediately.
            if self._sustained_trial and not cooldown_seconds and 0 < seconds <= 15:
                return
            self._sustained_trial = False
            previous = self._trial[0]
            self.last_trial = (previous, self._trial[1], self.recent()[0], "限流中止")
            self.cap = min(self.cap, previous) if self.cap is not None else previous
            self._trial = None
            self._last_reduction = now
            return
        # Keep a measured improvement across short waits, but recheck it
        # every minute. A new account cooldown always takes precedence.
        if self._proven:
            rate, count, expiry = self._proven
            if not cooldown_seconds and 0 < seconds <= 15 and self.cap is not None:
                if now < expiry:
                    return
                measured, waits, _ = self.recent()
                if measured >= rate * 0.9 and waits <= count:
                    self._proven = (rate, count, now + self.RECOVER_INTERVAL)
                    return
            self._proven = None
        # Concurrent chunks report the same wait. Do not halve once per task.
        if self._last_reduction is None or now - self._last_reduction >= self.REDUCE_INTERVAL:
            current = max(1, total_window)
            if self.cap is not None:
                current = min(current, self.cap)
            self.cap = max(1, current // 2)
            self._last_reduction = now

    def allowed(self, total_window: int, *, active: int | None = None) -> int:
        total_window = max(0, total_window)
        if self.cap is None or total_window == 0:
            return total_window
        now = monotonic()
        if self._trial and now >= self._trial[2]:
            previous, baseline, _ = self._trial
            self._trial = None
            self._sustained_trial = False
            measured, count, _ = self.recent()
            rollback = measured * 10 < baseline * 11 or count > self._trial_waits
            if not rollback and count:
                self._proven = (measured, count, now + self.RECOVER_INTERVAL)
            self.last_trial = (previous, baseline, measured, "回退" if rollback else "保留")
            if rollback:
                self.cap = previous
            elif self.cap >= total_window and not count:
                self.cap = None
                self._last_reduction = None
                self._recover_after = 0.0
                return total_window
            self._recover_after = max(self._recover_after, now + self.RECOVER_INTERVAL)
        if (
            not self._trial
            and active == self.cap
            and self.cap < total_window
            and now >= self._next_probe
            and now < self._recover_after
        ):
            rate, count, seconds = self.recent()
            if rate > 0 and count >= 2 and seconds < 60 and all(
                duration <= 15 for ts, _, duration in self._waits if ts >= int(now - 60)
            ):
                self._trial_waits = count
                self._trial = (self.cap, rate, now + self.RECOVER_INTERVAL)
                self._proven = None
                self._sustained_trial = True
                self._next_probe = now + self.PROBE_INTERVAL
                self.cap += 1
                self._recover_after = now + self.RECOVER_INTERVAL
        if (
            not self._trial
            and self.cap < total_window
            and active == self.cap
            and self._recover_after - 30 <= now < self._recover_after
        ):
            rate, count, seconds = self.recent()
            if rate > 0 and count == 1 and seconds <= 5:
                self._trial_waits = count
                self._trial = (self.cap, rate, now + 60)
                self._proven = None
                self.cap += 1
                self._recover_after = now + 60
        if now >= self._recover_after:
            steps = 1 + int((now - self._recover_after) // self.RECOVER_INTERVAL)
            self._proven = None
            self.cap += steps
            self._recover_after += steps * self.RECOVER_INTERVAL
            if self.cap >= total_window:
                self.cap = None
                self._last_reduction = None
                return total_window
        return min(total_window, self.cap)

    def tick(self, total_window: int) -> None:
        self.allowed(total_window)
