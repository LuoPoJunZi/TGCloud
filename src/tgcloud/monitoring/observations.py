"""Bounded, non-secret listener and transient-error observations; stdlib only."""

from __future__ import annotations

import json
import math
import sqlite3
import time
from collections import deque
from typing import Any

from tgcloud.domain.readiness_schema import (
    EVENT_LABELS,
    PER_KIND,
    listener_line,
    unknown_listener,
    validate_events,
    validate_listener,
)
from tgcloud.monitoring.gateway import REASONS as GATEWAY_REASONS

__all__ = [
    "BACKLOG_SECONDS",
    "EVENT_LABELS",
    "flow_summary",
    "idle_minutes",
    "listener_line",
    "listener_observation",
    "poll_stale",
    "pressure_summary",
    "queue_summary",
    "recent_events",
    "record_event",
    "sample_idle",
    "sample_queue",
    "schedule_summary",
    "unknown_listener",
    "validate_events",
    "validate_listener",
]

WINDOW = 86400
BACKLOG_SECONDS = 6 * 3600


def poll_stale(polled_at: float, next_retry: float, now: float, enabled_count: int) -> bool:
    age = now - polled_at
    return next_retry <= now and (polled_at <= 0 or age < 0 or age > max(180, enabled_count * 12))


def sample_idle(service: Any, pending: bool) -> None:
    """Track continuous inactivity only across fresh samples of an enabled scheduler."""
    now = time.monotonic()
    last = getattr(service, "_idle_sample", None)
    service._idle_sample = now
    store = getattr(service.db, "monitoring", None)
    if (
        store is None
        or not pending
        or service.download_tasks
        or service.upload_tasks
        or service.db.is_paused()
        or not service._destination_ready()
        or not store.has_due_transfer(time.time())
    ):
        service._idle_since = None
        return
    if (
        getattr(service, "_idle_since", None) is None
        or last is None
        or now - last > max(30, service.settings.control_interval * 3)
    ):
        service._idle_since = now


def idle_minutes(service: Any) -> int:
    since = getattr(service, "_idle_since", None)
    if since is None or service.download_tasks or service.upload_tasks or service.db.is_paused():
        return 0
    now = time.monotonic()
    last = getattr(service, "_idle_sample", None)
    if last is None or now - last > max(30, service.settings.control_interval * 3):
        return 0
    return int((now - since) // 60)


def schedule_summary(service: Any) -> str:
    store = getattr(service.db, "monitoring", None)
    if store is None:
        return ""
    events = store.controls()
    lines = [name + time.strftime(" %m-%d %H:%M UTC", time.gmtime(stamp)) for name, stamp in events[-2:]]
    guard = getattr(service, "gateway_guard", None)
    if guard is not None:
        reason = store.gateway_state().get("reason")
        if reason in GATEWAY_REASONS and service.db.is_paused():
            lines.append("网关保护：" + GATEWAY_REASONS[reason] + "，核对后 /resume")
        cache = "未采集" if guard.size is None else f"{guard.size / 2**30:.2f} GiB"
        lines.append(f"网关缓存 {cache} · 上传日志" + ("未采集" if guard.offsets is None else "监测中"))
    minutes = idle_minutes(service)
    if minutes >= 15:
        lines.append(f"有待处理任务但连续 {minutes} 分钟采样未见活动传输，请核对冷却、配额和资源")
    return "".join(line + "\n" for line in lines)


def flow_summary(service: Any) -> str:
    store = getattr(service.db, "monitoring", None)
    if store is None:
        return ""
    added, incoming, finished, outgoing = store.day_flow(time.time())
    net = incoming - outgoing
    return (
        f"近 24 小时新增 {added} 项 {incoming / 2**30:.2f} GiB · 完成 {finished} 项 {outgoing / 2**30:.2f} GiB"
        f"\n新增减完成 {net / 2**30:+.2f} GiB"
        + (" · 新增超过完成" if net > 0 else "")
    )


def pressure_summary(depth: int, hard: int) -> str:
    if hard <= 0:
        return ""
    if depth >= hard:
        return "已达上限，保留进度，请核对历史缺口"
    if depth * 100 >= 90 * hard:
        return "优先接收实时消息，暂停新增历史补拉"
    if depth * 100 >= 85 * hard:
        return "队列即将满载，请检查调度和限流"
    if depth * 100 >= 70 * hard:
        return "队列超过七成，请关注积压趋势"
    return ""


def sample_queue(service: Any, depth: int) -> None:
    store = getattr(service.db, "monitoring", None)
    minute = int(time.monotonic() // 60)
    samples = getattr(service, "_queue_samples", None)
    if samples is None:
        samples = service._queue_samples = deque(maxlen=61)
    if service.db.is_paused():
        samples.clear()
        return
    if samples and minute - samples[-1][0] > 1:
        samples.clear()
    if not samples or samples[-1][0] != minute:
        queued_bytes = store.queued_bytes() if (depth and store is not None) else 0
        samples.append((minute, depth, queued_bytes))


def queue_summary(service: Any) -> str:
    store = getattr(service.db, "monitoring", None)
    if store is None:
        return ""
    age = store.queue_age(time.time())
    minute = int(time.monotonic() // 60)
    depth = service.db.count_states(("queued",))
    samples = getattr(service, "_queue_samples", ())
    trend = next(
        (f" · 近 {minute - at} 分钟净变化 {depth - value:+d} 项"
         for at, value, _ in samples if 0 < minute - at <= 60),
        "",
    )
    if service.db.is_paused():
        return f"调度已暂停 · 最长排队 {age // 3600} 小时 {(age // 60) % 60} 分"
    queued = store.queued_bytes()
    trend += f"\n排队容量 {queued / 2**30:.2f} GiB"
    if depth and len(samples) >= 16 and 0 <= minute - samples[-1][0] <= 1:
        at, initial, volume = next(row for row in samples if minute - row[0] <= 60)
        decrease = volume - queued
        if decrease > 0 and initial - depth >= 3 and all(row[1] > 0 for row in samples):
            eta = math.ceil(queued * (minute - at) / decrease)
            trend += f" · 按容量净减少约 {eta} 分钟清空排队"
        elif decrease <= 0 or initial <= depth:
            trend += " · 排队未减少，暂不估时"
    warning = "⚠️ 队列积压 · " if age >= BACKLOG_SECONDS else ""
    if age >= 24 * 3600:
        trend += "\n排队已满 24 小时，请核对限流与监听队列中的已删除来源。"
    return f"{warning}最长排队 {age // 3600} 小时 {(age // 60) % 60} 分{trend}"


def listener_observation(service: Any, *, now: float | None = None) -> dict[str, Any]:
    now = time.time() if now is None else now
    value = unknown_listener()
    try:
        listener = service.listener
        store = getattr(service.db, "monitoring", None)
        if store is not None:
            enabled, cooldown, sources = store.listener_sample()
            value["enabled"] = enabled
            if not enabled:
                return value | {"state": "disabled"}
        else:
            with service.db._lock:
                row = service.db._conn.execute(
                    "SELECT value FROM service_meta WHERE key='listener_account'"
                ).fetchone()
                account = json.loads(row[0]) if row else {"enabled": False}
                if type(account.get("enabled")) is not bool:
                    return value
                value["enabled"] = account["enabled"]
                if not value["enabled"]:
                    return value | {"state": "disabled"}
                cooldown = account.get("cooldown_until", 0)
                sources = service.db._conn.execute(
                    "SELECT polled_at,next_retry,gap FROM listener_sources WHERE enabled=1 AND deleted=0 LIMIT 33"
                ).fetchall()
        if len(sources) > 32:
            return unknown_listener()
        value["sources"] = len(sources)
        ages = [now - row[0] if row[0] > 0 else -1 for row in sources]
        if any(not math.isfinite(age) for age in ages):
            return unknown_listener()
        value["poll_age_seconds"] = max((int(age) for age in ages), default=-1)
        value["stale_sources"] = sum(poll_stale(row[0], row[1], now, len(sources)) for row in sources)
        value["gap_sources"] = sum(bool(row[2]) for row in sources)
        value["retrying_sources"] = sum(row[1] > now for row in sources)
        tick = getattr(listener, "_last_loop_at", None)
        loop_age = time.monotonic() - tick if tick is not None else -1
        if not math.isfinite(loop_age) or tick is not None and loop_age < 0:
            return unknown_listener()
        value["loop_age_seconds"] = max(-1, int(loop_age))
        if type(cooldown) not in {int, float} or not math.isfinite(cooldown):
            return unknown_listener()
        value["cooldown_seconds"] = max(0, int(cooldown - now))
        client = listener.client
        if loop_age > 90:
            state = "stale"
        elif tick is None or not client or not client.is_connected():
            state = "cooldown" if value["cooldown_seconds"] else "connecting"
        elif value["cooldown_seconds"]:
            state = "cooldown"
        elif value["stale_sources"]:
            state = "stale"
        elif value["gap_sources"] or value["retrying_sources"]:
            state = "partial"
        else:
            state = "healthy"
        value["state"] = state
        return validate_listener(value) or unknown_listener()
    except (AttributeError, KeyError, TypeError, ValueError, OSError, sqlite3.Error):
        return unknown_listener()


def record_event(service: Any, kind: str) -> None:
    if kind not in EVENT_LABELS:
        return
    records = getattr(service, "_diagnostic_events", None)
    if not isinstance(records, dict):
        records = service._diagnostic_events = {}
    entry = records.setdefault(kind, {"times": deque(maxlen=PER_KIND), "evicted_at": 0})
    if len(entry["times"]) == PER_KIND:
        entry["evicted_at"] = entry["times"][0]
    entry["times"].append(time.time())


def recent_events(service: Any, *, now: float | None = None) -> dict[str, Any]:
    now = time.time() if now is None else now
    result = {}
    for key, entry in getattr(service, "_diagnostic_events", {}).items():
        if key not in EVENT_LABELS:
            continue
        times = [stamp for stamp in entry["times"] if 0 <= now - stamp <= WINDOW]
        if times:
            result[key] = {
                "count": len(times),
                "last_at": max(times),
                "bounded": 0 <= now - entry["evicted_at"] <= WINDOW,
            }
    return result
