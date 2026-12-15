from __future__ import annotations

import asyncio
import time
from typing import Any

from tgcloud.domain.ports import DestinationProbe
from tgcloud.monitoring.observations import record_event

TRANSIENT_FAILURE_THRESHOLD = 2
FAST_RECHECK_SECONDS = 5.0
RECOVERY_BACKOFF_SECONDS = (5.0, 10.0, 20.0)
IMMEDIATE_FAILURE_KINDS = frozenset({"unauthorized", "permission", "rate_limited"})


def _next_probe_delay(self: Any) -> float:
    interval = float(getattr(getattr(self, "settings", None), "remote_health_interval", 30) or 30)
    cooldown = float(getattr(self, "_destination_next_probe_at", 0.0) or 0.0) - time.monotonic()
    if cooldown > 0:
        return cooldown
    if bool(getattr(self, "destination_healthy", False)):
        if int(getattr(self, "_destination_transient_failures", 0) or 0) > 0:
            return min(interval, FAST_RECHECK_SECONDS)
        return interval
    attempts = int(getattr(self, "_destination_recovery_attempts", 0) or 0)
    if attempts <= 0:
        return min(interval, RECOVERY_BACKOFF_SECONDS[0])
    index = attempts - 1
    if index < len(RECOVERY_BACKOFF_SECONDS):
        return min(interval, RECOVERY_BACKOFF_SECONDS[index])
    return interval


def _record_probe_success(
    self: Any,
    scope: str,
    detail: str,
    *,
    was_healthy: bool,
    had_transient: bool,
    ever_checked: bool,
) -> None:
    self.destination_healthy = True
    self.destination_scope = scope
    self.destination_error = detail
    self.destination_failure_kind = ""
    self.destination_last_checked = time.time()
    self._destination_rate_limit_failures = 0
    self._destination_next_probe_at = 0.0
    self._destination_transient_failures = 0
    self._destination_recovery_attempts = 0
    self._destination_ever_checked = True
    if (not was_healthy and ever_checked) or had_transient:
        self.log.info(
            "%s WebDAV 健康检查已恢复正常",
            getattr(self, "destination_label", "CloudDrive2"),
        )


def _record_transient_failure(
    self: Any,
    scope: str,
    detail: str,
    failure_kind: str,
    *,
    was_healthy: bool,
) -> None:
    self._destination_ever_checked = True
    self._destination_rate_limit_failures = 0
    transient = int(getattr(self, "_destination_transient_failures", 0) or 0) + 1
    self._destination_transient_failures = transient
    kind = "server" if failure_kind == "server" else "network"
    record_event(self, "destination_" + kind)
    if was_healthy and transient < TRANSIENT_FAILURE_THRESHOLD:
        self.log.warning(
            "%s WebDAV 瞬时探测异常（%d/%d），暂保持就绪并将在 %.0f 秒后快速复检：%s",
            getattr(self, "destination_label", "CloudDrive2"),
            transient,
            TRANSIENT_FAILURE_THRESHOLD,
            FAST_RECHECK_SECONDS,
            detail,
        )
        return
    self.destination_healthy = False
    self.destination_scope = scope
    self.destination_error = detail
    self.destination_failure_kind = failure_kind
    self.destination_last_checked = time.time()
    self._destination_recovery_attempts = int(getattr(self, "_destination_recovery_attempts", 0) or 0) + 1


def _record_immediate_failure(self: Any, scope: str, detail: str, failure_kind: str) -> None:
    self._destination_ever_checked = True
    self._destination_transient_failures = 0
    self._destination_recovery_attempts = 0
    self.destination_healthy = False
    self.destination_scope = scope
    self.destination_error = detail
    self.destination_failure_kind = failure_kind
    self.destination_last_checked = time.time()
    if failure_kind == "rate_limited":
        failures = int(getattr(self, "_destination_rate_limit_failures", 0) or 0) + 1
        self._destination_rate_limit_failures = failures
        cooldown = min(600, max(60, 60 * (2 ** (failures - 1))))
        self._destination_next_probe_at = time.monotonic() + cooldown
    else:
        self._destination_rate_limit_failures = 0
        interval = float(getattr(getattr(self, "settings", None), "remote_health_interval", 30) or 30)
        self._destination_next_probe_at = time.monotonic() + max(60.0, interval)
    kind = "authentication" if failure_kind == "unauthorized" else failure_kind
    kind = kind if kind in {"authentication", "permission", "rate_limited", "server"} else "network"
    record_event(self, "destination_" + kind)


async def _probe_destination_once(self: Any, *, respect_cooldown: bool = False) -> None:
    lock = getattr(self, "_destination_probe_lock", None)
    if lock is None:
        lock = asyncio.Lock()
        self._destination_probe_lock = lock
    async with lock:
        if respect_cooldown and float(getattr(self, "_destination_next_probe_at", 0.0) or 0.0) > time.monotonic():
            return
        was_healthy = bool(getattr(self, "destination_healthy", False))
        had_transient = int(getattr(self, "_destination_transient_failures", 0) or 0) > 0
        ever_checked = bool(getattr(self, "_destination_ever_checked", False))
        try:
            probe_method = getattr(self.rclone, "probe", None)
            if callable(probe_method):
                probe = await asyncio.wait_for(probe_method(), 30)
            else:
                accessible = await asyncio.wait_for(self.rclone.healthy(), 30)
                probe = DestinationProbe(
                    accessible,
                    "unknown",
                    "目录探测通过，不代表可写"
                    if accessible else "目录访问失败，请核对凭据与网络",
                )
            accessible = bool(probe.accessible)
            scope = probe.scope
            detail = probe.detail
            failure_kind = getattr(probe, "failure_kind", "")
        except (TimeoutError, asyncio.TimeoutError):
            accessible = False
            scope = "unknown"
            detail = "目录探测超时"
            failure_kind = "network"
        except Exception:
            accessible = False
            scope = "unknown"
            detail = "目录探测异常，请查看本机最近日志"
            failure_kind = "network"
            self.log.exception("目的端探测异常")

        if accessible:
            _record_probe_success(
                self,
                scope,
                detail,
                was_healthy=was_healthy,
                had_transient=had_transient,
                ever_checked=ever_checked,
            )
            return
        if failure_kind in IMMEDIATE_FAILURE_KINDS:
            _record_immediate_failure(self, scope, detail, failure_kind)
            return
        _record_transient_failure(
            self,
            scope,
            detail,
            failure_kind,
            was_healthy=was_healthy,
        )


async def _destination_loop(self: Any) -> None:
    while not self._stop.is_set():
        await self._probe_destination_once(respect_cooldown=True)
        delay = _next_probe_delay(self)
        try:
            await asyncio.wait_for(self._stop.wait(), timeout=delay)
        except (TimeoutError, asyncio.TimeoutError):
            pass
