from __future__ import annotations

import math
import time
from collections import deque
from typing import Any

DISPLAY_SAMPLE_TTL = 5


def _record_progress(
    self: Any, task_id: int, stage: str, count: int, speed: float | None = None, *, reset: bool = False,
) -> None:
    if not hasattr(self, "_progress"):
        self._progress = {}
    now = time.monotonic()
    old = self._progress.get(task_id)
    if reset or not old or old["stage"] != stage or count < old["bytes"]:
        old = {"stage": stage, "bytes": 0, "at": now, "started": now}
    if stage in ("stream", "download") and count > old["bytes"]:
        # Aggregate progress deltas only. Retries are real traffic, not completed bytes.
        delta = count - old["bytes"]
        self._received_total = getattr(self, "_received_total", 0) + delta
        rates = getattr(self, "_download_samples", None)
        if rates is None:
            rates = self._download_samples = deque(maxlen=3601)
            self._traffic_since = getattr(self, "_traffic_since", now)
        if not rates or rates[-1][0] != int(now):
            rates.append([int(now), 0])
        rates[-1][1] += delta
    measured = (max(0, count - old["bytes"]) / (now - old["at"])) if now > old["at"] else None
    value = speed if speed is not None else measured
    self._progress[task_id] = {
        "stage": stage, "bytes": count, "at": now, "started": old["started"],
        "speed": value if isinstance(value, (int, float)) and math.isfinite(value) and value >= 0 else None,
    }


def sample_concurrency(service: Any) -> None:
    """Attribute bytes only to uninterrupted samples at the same active count."""
    now = time.monotonic()
    active = len(service.download_tasks)
    total = getattr(service, "_received_total", 0)
    previous = getattr(service, "_traffic_sample", None)
    service._traffic_sample = (now, active, total)
    if previous is None:
        service._parallel_samples = deque(maxlen=3601)
        if not hasattr(service, "_traffic_since"):
            service._traffic_since = now
        return
    then, old_count, old_total = previous
    if active and active == old_count and 0 < now - then <= max(10, service.settings.control_interval * 3):
        service._parallel_samples.append((now, active, now - then, total - old_total))


def parallel_summary(service: Any, now: float) -> str:
    groups: dict[int, tuple[float, int]] = {}
    for stamp, active, elapsed, size in getattr(service, "_parallel_samples", ()):
        if stamp > now - 3600:
            seconds, received = groups.get(active, (0.0, 0))
            groups[active] = (seconds + elapsed, received + size)
    rates = [
        f"{active} 路 {size / seconds / 2**20:.2f} MiB/s"
        for active, (seconds, size) in sorted(groups.items())
        if seconds >= 60
    ]
    return "近 1 小时并发采样：" + " · ".join(rates) + "\n" if rates else ""


def traffic_summary(service: Any) -> str:
    now = time.monotonic()
    samples = getattr(service, "_download_samples", ())
    seconds = min(3600.0, max(0.0, now - getattr(service, "_traffic_since", now)))
    if not samples or seconds < 1:
        return ""

    def total(span: int) -> int:
        return sum(size for at, size in samples if now - span < at <= now)

    rates = " · ".join(
        f"{period // 60} 分钟 {total(period) / min(period, seconds) / 2**20:.2f} MiB/s"
        for period in (300, 900)
    )
    return (
        f"下载均速 {rates}\n近 1 小时下载 {total(3600) / 2**30:.2f} GiB（含重试"
        + (f"，已采样 {int(seconds)} 秒" if seconds < 3600 else "")
        + "）\n"
        + parallel_summary(service, now)
    )


def _stage_rate(self: Any, stage: str) -> float:
    # Preserve the scheduler's existing numeric API and 20-second observation
    # window. An unavailable display sample must not break resource control.
    return sum(p["speed"] for p in getattr(self, "_progress", {}).values()
               if p["stage"] == stage and 0 <= time.monotonic() - p["at"] <= 20
               and isinstance(p.get("speed"), (int, float)) and math.isfinite(p["speed"]) and p["speed"] >= 0)


def sample_rate(progress: dict | None, *, now: float | None = None) -> float | None:
    if not progress:
        return None
    now = time.monotonic() if now is None else now
    speed = progress.get("speed")
    if (not 0 <= now - progress["at"] <= DISPLAY_SAMPLE_TTL
            or not isinstance(speed, (int, float)) or not math.isfinite(speed) or speed < 0):
        return None
    return float(speed)


def dashboard_rates(service: Any, counts: dict[str, Any], *, sender_id: int | None = None) -> tuple[float | None, float | None]:
    """Task rates, not NIC rates. Incomplete active totals stay unknown, not zero."""
    progress = getattr(service, "_progress", {})
    downloads = getattr(service, "download_tasks", {})
    uploads = getattr(service, "upload_tasks", {})
    active_ids = set(downloads) | set(uploads)
    values: dict[str, list[float | None]] = {"download": [], "upload": [], "stream": []}
    now = time.monotonic()
    for task_id in set(progress) | active_ids:
        task = service.db.get(task_id)
        if sender_id is not None and (not task or task["sender_id"] != sender_id):
            continue
        state = task.get("state") if task else None
        record = progress.get(task_id)
        if state == "streaming":
            stage = "stream"
        elif state in {"downloading", "uploading"}:
            stage = "download" if state == "downloading" else "upload"
        elif state in {"queued", "reserved"} and task_id in downloads:
            stage = "stream" if task.get("transfer_mode") == "stream" else "download"
        elif state in {"downloaded", "waiting_upload"} and task_id in uploads:
            stage = "upload"
        elif task is None and task_id in active_ids:
            stage = record["stage"] if record else "download" if task_id in downloads else "upload"
        else:
            continue  # Verification, cleanup and finished tasks are not byte transfer.
        if stage in values:
            values[stage].append(sample_rate(record, now=now) if record and record["stage"] == stage else None)
    for stage, state in (("download", "downloading"), ("upload", "uploading"), ("stream", "streaming")):
        if counts.get(state, 0) > len(values[stage]):
            values[stage].append(None)  # DB says active, but no live observation.
    def total(stage):
        samples = values[stage] + values["stream"]
        return None if any(value is None for value in samples) else sum(samples)
    return total("download"), total("upload")
