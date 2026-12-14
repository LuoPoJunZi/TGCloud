from __future__ import annotations

import asyncio
import shutil
import time
from collections import deque
from collections.abc import Iterator
from typing import Any

from tgcloud.domain.states import SCHEDULING_STATES
from tgcloud.listening import account as listener_account
from tgcloud.monitoring import readiness


def _sample_fresh(self: Any) -> bool:
    return bool(self.snapshot and 0 <= time.time() - self.snapshot.sampled_at
                <= max(10, self.settings.control_interval * 3))


def _destination_ready(self: Any) -> bool:
    return (self.destination_healthy and 0 <= time.time() - self.destination_last_checked
            <= self.settings.remote_health_interval + 45)


def _stream_count(self: Any) -> int:
    return sum(1 for task_id in self.download_tasks
               if (self.db.get(task_id) or {}).get("transfer_mode") == "stream")


def _errors_in_last_minute(self: Any, errors: deque[float]) -> int:
    cutoff = time.time() - 60
    while errors and errors[0] < cutoff:
        errors.popleft()
    return len(errors)


async def _enforce_disk_emergency(self: Any) -> None:
    if (
        not self.snapshot
        or self.snapshot.disk_free > self.settings.min_free_disk_bytes
        or not self.download_tasks
    ):
        return
    active = list(self.download_tasks.items())
    self.log.error(
        "磁盘已触及安全线，暂停 %s 个下载并清理不完整文件",
        len(active),
    )
    for _, task in active:
        task.cancel()
    await asyncio.gather(
        *(task for _, task in active),
        return_exceptions=True,
    )
    requeued = 0
    for task_id, _ in active:
        current = self.db.get(task_id)
        if current and current["state"] == "queued":
            self.db.update(
                task_id,
                downloaded_bytes=0,
                wait_reason="磁盘触及安全线，已自动暂停并重新排队",
            )
            requeued += 1
    if requeued:
        await self._notify(
            f"⚠️ 磁盘触及安全线，已暂停 {requeued} 个下载并重新排队；"
            "空间恢复后会自动继续。"
        )


async def _resource_loop(self: Any) -> None:
    while not self._stop.is_set():
        try:
            self.snapshot = self.monitor.sample()
            await self._enforce_disk_emergency()
            counts = self.db.counts(states=SCHEDULING_STATES)
            used_local_bytes = self.db.used_local_bytes()
            streams = self._stream_count()
            download_demand = bool(
                self.download_tasks
                or counts.get("queued")
                or counts.get("reserved")
                or counts.get("downloading")
                or counts.get("streaming")
            )
            upload_demand = bool(
                self.upload_tasks
                or counts.get("downloaded")
                or counts.get("waiting_upload")
                or counts.get("cleanup_pending")
                or counts.get("uploading")
                or counts.get("verifying")
                or counts.get("finalizing")
                or streams
            )
            self.download_window.update(
                self.snapshot,
                recent_errors=self._errors_in_last_minute(
                    self.recent_download_errors
                ),
                destination_healthy=self._destination_ready(),
                demand_present=download_demand,
                throughput=self._stage_rate("download") + self._stage_rate("stream"),
                active_count=len(self.download_tasks),
                backlog_pressure=used_local_bytes >= self.settings.local_budget_bytes * 0.8,
            )
            self.upload_window.update(
                self.snapshot,
                recent_errors=self._errors_in_last_minute(
                    self.recent_upload_errors
                ),
                destination_healthy=self._destination_ready(),
                demand_present=upload_demand,
                throughput=self._stage_rate("upload") + self._stage_rate("stream"),
                active_count=len(self.upload_tasks) + streams,
            )
            (self.settings.data_dir / "resource-heartbeat").touch()
            try:
                readiness.publish(self, counts, used_local_bytes=used_local_bytes)
            except Exception:  # noqa: BLE001 - optional diagnostics must not change scheduling decisions
                # A diagnostic export must never change scheduling decisions.
                if not getattr(self, "_readiness_warning", False):
                    self.log.warning("业务就绪观察记录暂不可用；不影响原调度逻辑")
                self._readiness_warning = True
            else:
                self._readiness_warning = False
        except Exception:
            self.snapshot = None
            self.log.exception("资源控制循环异常")
        await asyncio.sleep(self.settings.control_interval)


async def _scheduler_loop(self: Any) -> None:
    while not self._stop.is_set():
        try:
            # Drain retained files first; streaming also consumes upload slots.
            await self._start_uploads()
            await self._start_downloads()
            (self.settings.data_dir / "heartbeat").touch()
        except Exception:
            self.log.exception("调度循环异常")
        await asyncio.sleep(1)


def _queued_batches(self: Any, states: tuple[str, ...]) -> Iterator[list[dict[str, Any]]]:
    after_id = 0
    while True:
        batch = self.db.list_states(
            states,
            limit=200,
            ready_only=True,
            after_id=after_id,
        )
        if not batch:
            return
        # A bounded listener backlog must not jump ahead of manual transfers
        # in the same existing keyset page. Preserve the original cursor.
        after_id = int(batch[-1]["id"])
        yield sorted(batch, key=lambda task: (task.get("read_identity", "bot") != "bot", task["id"]))


async def _start_downloads(self: Any) -> None:
    if not self.destination_healthy or not self._sample_fresh() or not self._destination_ready():
        self._resource_pause_reason = "等待目的端检查或资源采样就绪；未开始下载"
        return
    if self.db.is_paused():
        self._resource_pause_reason = "调度已暂停；恢复后继续处理排队任务"
        return
    if self.snapshot.memory_available < self.settings.memory_hard_min_bytes:
        self._resource_pause_reason = "可用内存低于下载保护门槛；等待内存恢复"
        return
    if self.snapshot.filesystems and any(free <= self.settings.min_free_disk_bytes
                                        for _, free in self.snapshot.filesystems):
        self._resource_pause_reason = "暂存/数据库/日志/配置所在文件系统触及安全线；暂停新下载"
        return
    self._resource_pause_reason = ""
    available_slots = self.download_window.value - len(self.download_tasks)
    listener_active = None
    if available_slots <= 0:
        self._resource_pause_reason = "等待下载并发窗口；请查看内存、目的端与活动任务"
        return
    for batch in self._queued_batches(("queued",)):
        await asyncio.sleep(0)
        if not self._sample_fresh() or not self._destination_ready() or self.db.is_paused():
            return
        for task in batch:
            if available_slots <= 0:
                return
            task_id = int(task["id"])
            if task_id in self.download_tasks:
                continue
            if task.get("read_identity", "bot") != "bot":
                listener = getattr(self, "listener", None)
                account_state = listener_account.state(self.db)
                if (listener is None or listener.client is None or not account_state["enabled"]
                        or account_state.get("cooldown_until", 0) > time.time()):
                    self.db.set_wait_reason(task_id, "等待监听账号授权、连接或冷却结束；手动任务继续调度", states=("queued",))
                    continue
                backoff = getattr(listener, "download_backoff", None)
                if backoff is not None:
                    allowed = backoff.allowed(self.download_window.value)
                    if allowed < self.download_window.value:
                        if listener_active is None:
                            listener_active = sum(
                                (self.db.get(active_id) or {}).get("read_identity", "bot") != "bot"
                                for active_id in self.download_tasks
                            )
                        if listener_active >= allowed:
                            self.db.set_wait_reason(task_id, "监听下载限速，等待并发名额恢复；手动任务继续调度", states=("queued",))
                            continue
            reserved, reason = self.db.reserve(
                task_id,
                budget_bytes=self.settings.local_budget_bytes,
                current_free_bytes=min(self.snapshot.disk_free, shutil.disk_usage(self.settings.download_dir).free),
                minimum_free_bytes=self.settings.min_free_disk_bytes,
                stream_slot_available=len(self.upload_tasks) + self._stream_count() < self.upload_window.value,
            )
            if not reserved:
                self.log.debug("任务 #%s 暂不放行：%s", task_id, reason)
                continue
            async_task = asyncio.create_task(
                self._download_one(task_id), name=f"download-{task_id}"
            )
            self.download_tasks[task_id] = async_task
            if listener_active is not None and task.get("read_identity", "bot") != "bot":
                listener_active += 1
            async_task.add_done_callback(
                lambda _, tid=task_id: self.download_tasks.pop(tid, None)
            )
            async_task.add_done_callback(lambda _, tid=task_id: self._progress.pop(tid, None))
            available_slots -= 1


def _launch_upload(self: Any, task_id: int) -> None:
    task = asyncio.create_task(self._upload_one(task_id), name=f"upload-{task_id}")
    self.upload_tasks[task_id] = task
    task.add_done_callback(lambda _: self.upload_tasks.pop(task_id, None))
    task.add_done_callback(lambda _: self._progress.pop(task_id, None))


async def _start_uploads(self: Any) -> None:
    if not self._sample_fresh():
        return
    destination_ready = self.destination_healthy and self._destination_ready()
    streams = self._stream_count()
    available_slots = self.upload_window.value - len(self.upload_tasks) - streams if destination_ready else 0
    can_check_source = available_slots > 0 or (not destination_ready and not self.upload_tasks and streams == 0)
    if can_check_source and not self.db.is_paused() and self.snapshot.memory_available >= self.settings.memory_hard_min_bytes:
        for pending in self.db.list_states(("retained_cleanup_pending",), ready_only=True, limit=len(self.upload_tasks) + 1):
            if pending["id"] not in self.upload_tasks:
                _launch_upload(self, pending["id"])
                available_slots -= 1
                break
    if not destination_ready or available_slots <= 0:
        return
    states = (("cleanup_pending",) if self.db.is_paused()
              else ("cleanup_pending", "waiting_upload", "downloaded", "upload_failed_retained"))
    for batch in self._queued_batches(states):
        await asyncio.sleep(0)
        if not self._sample_fresh() or not self._destination_ready():
            return
        for task in batch:
            if available_slots <= 0:
                return
            task_id = int(task["id"])
            current = self.db.get(task_id)
            if not current or current.get("cancel_requested") or current["state"] not in states:
                continue
            if self.db.is_paused() and task["state"] != "cleanup_pending":
                continue
            if task_id in self.upload_tasks:
                continue
            admit = getattr(self.db, "admit_upload", None)
            if admit and not admit(task_id):
                self.db.set_wait_reason(task_id, "等待个人并发额度", states=("waiting_upload", "downloaded"))
                continue
            _launch_upload(self, task_id)
            available_slots -= 1
