"""Narrow adapter for the pinned Telethon download RPC boundary.

Retry scoped file-chunk RPCs after short Telegram waits. Both native flood
types (including SDK-cached waits) keep the same offset and output stream.
Metadata and unrelated requests retain the durable-cooldown policy.
"""
from __future__ import annotations

import asyncio
from collections.abc import Callable
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from math import ceil
from time import monotonic
from typing import Any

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
                await asyncio.sleep(remaining)
                if gates.get(key) == (deadline, error_type):
                    gates.pop(key, None)  # Never clear a newer, longer wait.
                continue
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

    def __init__(self) -> None:
        self.cap = None
        self._last_reduction = None
        self._recover_after = 0.0

    def limited(self, total_window: int) -> None:
        now = monotonic()
        self._recover_after = now + self.RECOVER_INTERVAL
        # Concurrent chunks report the same wait. Do not halve once per task.
        if self._last_reduction is None or now - self._last_reduction >= self.REDUCE_INTERVAL:
            current = max(1, total_window)
            if self.cap is not None:
                current = min(current, self.cap)
            self.cap = max(1, current // 2)
            self._last_reduction = now

    def allowed(self, total_window: int) -> int:
        total_window = max(0, total_window)
        if self.cap is None or total_window == 0:
            return total_window
        now = monotonic()
        if now >= self._recover_after:
            self.cap += 1
            self._recover_after = now + self.RECOVER_INTERVAL
            if self.cap >= total_window:
                self.cap = None
                self._last_reduction = None
                return total_window
        return min(total_window, self.cap)
