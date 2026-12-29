"""Observe local CloudDrive2 metadata and task outcomes without probing the cloud."""
from __future__ import annotations

import asyncio
import os
import re
import shutil
import stat
import time
from collections import deque
from pathlib import Path
from typing import Any

GIB = 1024**3
REASONS: dict[str, str] = {
    "upstream": "CloudDrive2 持续报告上游上传失败",
    "cache": "CloudDrive2 缓存持续增长或磁盘余量不足",
    "writes": "连续 3 个任务上传失败",
}
# Only examine appended bytes. Do not retain filenames, URLs or log text.
UPLOAD = re.compile(rb"\bupload error\b", re.IGNORECASE)
ERROR = re.compile(
    rb"\bstatus\((?:401|403|5\d\d)\b|<Code>(?:SecurityTokenExpired|InvalidAccessKeyId|AccessDenied|CallbackFailed)</Code>",
    re.IGNORECASE,
)


def cache_sample(directory: Path) -> tuple[int, int]:
    total = 0
    with os.scandir(directory) as entries:
        for entry in entries:
            try:
                info = entry.stat(follow_symlinks=False)
            except FileNotFoundError:
                continue
            if stat.S_ISREG(info.st_mode):
                total += info.st_blocks * 512 if hasattr(info, "st_blocks") else info.st_size
    return total, shutil.disk_usage(directory).free


def log_sample(
    directory: Path, offsets: dict[tuple[int, int], int] | None
) -> tuple[dict[tuple[int, int], int], bool]:
    current: dict[tuple[int, int], int] = {}
    failure = False
    with os.scandir(directory) as entries:
        for entry in entries:
            if not entry.name.endswith(".log") or not entry.is_file(follow_symlinks=False):
                continue
            # DirEntry.stat can return zero device/inode on Windows.
            info = os.stat(entry.path, follow_symlinks=False)
            key = (info.st_dev, info.st_ino)
            end = info.st_size
            current[key] = end
            if offsets is None or offsets.get(key) == end:
                continue
            start = offsets.get(key, 0)
            if start > end:
                start = 0
            flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
            with os.fdopen(os.open(entry.path, flags), "rb") as stream:
                actual = os.fstat(stream.fileno())
                if not stat.S_ISREG(actual.st_mode) or (actual.st_dev, actual.st_ino) != key:
                    continue
                stream.seek(max(start, end - 131072))
                for line in stream.read(131072).splitlines():
                    if UPLOAD.search(line) and ERROR.search(line):
                        failure = True
                        break
    return current, failure


class GatewayGuard:
    def __init__(
        self, cache: Path = Path("/gateway-temp"), logs: Path = Path("/gateway-log")
    ) -> None:
        self.cache = cache
        self.logs = logs
        self.offsets: dict[tuple[int, int], int] | None = None
        self.samples: deque[tuple[float, int, int]] = deque(maxlen=21)
        self.errors: deque[float] = deque(maxlen=10)
        self.resumed: float | None = None
        self.retry: float = 0.0
        self.size: int | None = None

    def sample(self) -> tuple[bool | None, tuple[int, int] | None]:
        try:
            self.offsets, failed = log_sample(self.logs, self.offsets)
        except OSError:
            failed = None
            self.offsets = None
        try:
            cache: tuple[int, int] | None = cache_sample(self.cache)
        except OSError:
            cache = None
        return failed, cache

    def evaluate(
        self, now: float, failed: bool | None, cache: tuple[int, int] | None, settings: Any
    ) -> str | None:
        if failed:
            self.errors.append(now)
        if len(self.errors) >= 3 and now - self.errors[-3] <= 120:
            return "upstream"
        if cache is None:
            self.samples.clear()
            self.size = None
            return None
        size, free = cache
        self.size = size
        if self.samples and (size < self.samples[-1][1] or now - self.samples[-1][0] > 60):
            self.samples.clear()
        self.samples.append((now, size, free))
        if size < 256 * 1024**2:
            return None
        if len(self.samples) >= 3 and all(
            n >= GIB // 4 and available <= settings.min_free_disk_bytes
            for _, n, available in list(self.samples)[-3:]
        ):
            return "cache"
        start, initial, _ = self.samples[0]
        # A single large upload or a draining cache is normal.
        if now - start >= 120 and len({n for _, n, _ in self.samples}) >= 4:
            threshold = max(GIB, min(4 * GIB, settings.local_budget_bytes // 2))
            if size - initial >= GIB and (size >= threshold or free <= settings.min_free_disk_bytes + GIB):
                return "cache"
        return None

    async def tick(self, service: Any, now: float) -> None:
        store = getattr(service.db, "monitoring", None)
        if store is None:
            return
        state = store.gateway_state()
        if self.resumed != state.get("resumed"):
            self.samples.clear()
            self.errors.clear()
            self.offsets = None
            self.retry = 0.0
            self.resumed = state.get("resumed")
        failed, cache = await asyncio.to_thread(self.sample)
        self.size = cache[0] if cache else None
        if not service.db.is_paused():
            reason = self.evaluate(now, failed, cache, service.settings)
            if not reason and store.repeated_upload_failure(max(now - 600, self.resumed or 0)):
                reason = "writes"
            if not reason or not store.pause_gateway(reason, now, state):
                return
            state = store.gateway_state()
        reason = state.get("reason")
        if reason not in REASONS or state.get("delivered") or now < self.retry:
            return
        self.retry = now + 300
        size = f" · 缓存 {self.size / GIB:.2f} GiB" if self.size is not None else ""
        text = (
            f"⚠️ 网关保护 · 已暂停新转存\n{REASONS[reason]}{size}\n"
            "在途任务继续，排队任务保留。请检查网关上传记录、网盘授权和磁盘，确认恢复后发送 /resume。"
        )
        try:
            await asyncio.wait_for(
                service.client.send_message(service.settings.allowed_user_id, text), 10
            )
        except Exception:  # noqa: BLE001 - retry the alert, never restart a transfer
            service.log.warning("网关保护已暂停调度，管理员告警稍后重试")
        else:
            store.mark_gateway_alert(state)


async def run(service: Any) -> None:
    guard = GatewayGuard()
    service.gateway_guard = guard
    while not service._stop.is_set():
        try:
            await guard.tick(service, time.time())
        except Exception:  # noqa: BLE001 - observation failures are not upload failures
            service.log.warning("网关保护采样失败，稍后重试")
        try:
            await asyncio.wait_for(service._stop.wait(), timeout=15)
        except (TimeoutError, asyncio.TimeoutError):
            pass
