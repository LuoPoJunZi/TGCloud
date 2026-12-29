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
from tgcloud.monitoring.observations import sample_idle, sample_queue
from tgcloud.monitoring.progress import sample_concurrency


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
            listener = getattr(self, "listener", None)
            if listener is not None and getattr(listener, "download_backoff", None) is not None:
                listener.download_backoff.tick(self.download_window.value)
            (self.settings.data_dir / "resource-heartbeat").touch()
            try:
                readiness.publish(self, counts, used_local_bytes=used_local_bytes)
                sample_concurrency(self)
                sample_queue(self, counts.get("queued", 0))
                if hasattr(self.db, "monitoring"):
                    pending = any(counts.get(state) for state in ("queued", "downloaded", "waiting_upload"))
                    sample_idle(self, pending)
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


def _listener_order(owner: Any, batch: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Round-robin sources within the ready set, regularly giving the oldest item priority."""
    if len(batch) < 2:
        return batch
    groups: dict[Any, list[dict[str, Any]]] = {}
    for row in batch:
        groups.setdefault(row.get("source_id"), []).append(row)
    keys = list(groups)
    previous = getattr(owner, "_last_listener_source", None)
    if previous in keys:
        split = keys.index(previous) + 1
        keys = keys[split:] + keys[:split]
    turn = int(getattr(owner, "_listener_turn", 0))
    limited = getattr(getattr(getattr(owner, "listener", None), "download_backoff", None), "cap", None) == 1
    if turn % 4 == 0:
        first = batch[0].get("source_id")
        keys.remove(first)
        keys.insert(0, first)
    result: list[dict[str, Any]] = []
    while keys:
        for key in keys:
            rows = groups[key]
            phase = (turn // len(keys)) if len(keys) % 2 == 0 else 0
            small = 0 if (turn % 4 == 0 and not result) else (turn + phase + len(result)) % 2
            # On small-file turns favour fresh attempts; aging turns remain strictly oldest-first.
            prefer_small = bool(small or (limited and turn % 4 and not result))
            choice = min(rows, key=lambda t: (int(t.get("download_retries", 0) or 0), int(t["file_size"]))) if prefer_small else rows[0]
            rows.remove(choice)
            result.append(choice)
        keys = [k for k in keys if groups[k]]
    return result


def _queued_batches(self: Any, states: tuple[str, ...]) -> Iterator[list[dict[str, Any]]]:
    listener = getattr(self, "listener", None)
    if states == ("queued",) and getattr(listener, "inbox", None) is not None:
        # Existing manual pages remain keyset-paginated independently of listener bursts.
        cursor = 0
        while True:
            manual = self.db.list_states(
                states, limit=200, ready_only=True, after_id=cursor, listener_only=False
            )
            if not manual:
                break
            cursor = int(manual[-1]["id"])
            yield manual
            if len(manual) < 200:
                break
        soft, _ = listener.inbox.limits()
        deadline = float(getattr(listener, "chunk_until", 0.0) or 0.0)
        if deadline > time.time():
            # One status refresh per wait, without re-sorting a blocked queue every tick.
            if getattr(self, "_reported_chunk_until", None) != deadline:
                blocked = self.db.list_states(states, limit=soft, ready_only=True, listener_only=True)
                if blocked:
                    yield blocked
                    self._reported_chunk_until = deadline
            return
        ready = self.db.list_states(states, limit=soft, ready_only=True, listener_only=True)
        if ready:
            ordered = _listener_order(self, ready)
            previous = getattr(self, "_last_listener_source", None)
            next_head = getattr(self.db, "next_listener_head", None)
            if (
                callable(next_head)
                and len(ready) == soft
                and previous is not None
                and int(getattr(self, "_listener_turn", 0)) % 4
                and deadline <= time.time()
            ):
                head = next_head(previous)
                if head and int(head["id"]) > int(ready[-1]["id"]):
                    # The extra candidate must never move the overflow cursor.
                    yield [head | {"_fair_head": True}]
            yield ordered
        return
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


def _download_finished(self: Any, task_id: int, done: asyncio.Task[None]) -> None:
    if self.download_tasks.get(task_id) is done:
        self.download_tasks.pop(task_id, None)
        self._progress.pop(task_id, None)


def _upload_finished(self: Any, task_id: int, done: asyncio.Task[None]) -> None:
    if self.upload_tasks.get(task_id) is done:
        self.upload_tasks.pop(task_id, None)
        self._progress.pop(task_id, None)
    release = getattr(self.db, "release_quota_slot", None)
    if callable(release):
        try:
            release(task_id)
        except Exception:
            self.log.warning("释放任务 #%s 上传并发名额失败", task_id, exc_info=True)


def _process_download_batch(self: Any, batch: list[dict[str, Any]], state: dict[str, Any]) -> bool:
    account_state: dict[str, Any] | None = None
    listener_active: int | None = None
    listener_limit: int | None = None
    for task in batch:
        if state["available_slots"] <= 0:
            return False
        task_id = int(task["id"])
        is_listener = task.get("read_identity", "bot") != "bot"
        if is_listener and not task.get("_fair_head"):
            state["listener_batch_len"] += 1
            state["listener_max_id"] = max(state["listener_max_id"], task_id)
        if task_id in self.download_tasks:
            continue
        if is_listener:
            listener = getattr(self, "listener", None)
            if account_state is None:
                account_state = listener_account.state(self.db)
            if listener is None or listener.client is None or not account_state["enabled"]:
                self.db.set_wait_reason(task_id, "等待监听账号授权或连接；手动任务继续调度", states=("queued",))
                state["listener_blocked"] = True
                continue
            if account_state.get("cooldown_until", 0) > time.time():
                self.db.set_wait_reason(task_id, "等待监听账号冷却结束；手动任务继续调度", states=("queued",))
                state["listener_blocked"] = True
                continue
            if float(getattr(listener, "chunk_until", 0.0) or 0.0) > time.time():
                if not str(task.get("wait_reason") or "").startswith(("监听分块等待", "监听下载限速")):
                    self.db.set_wait_reason(task_id, "监听分块等待，手动任务继续调度", states=("queued",))
                state["listener_blocked"] = True
                continue
            backoff = getattr(listener, "download_backoff", None)
            if backoff is not None:
                if listener_active is None:
                    listener_active = sum(
                        (self.db.get(active_id) or {}).get("read_identity", "bot") != "bot"
                        for active_id in self.download_tasks
                    )
                if listener_limit is None:
                    try:
                        listener_limit = backoff.allowed(self.download_window.value, active=listener_active)
                    except TypeError:
                        listener_limit = backoff.allowed(self.download_window.value)
                if listener_active >= listener_limit:
                    reason = "监听下载限速，等待并发名额恢复；手动任务继续调度"
                    if task.get("wait_reason") != reason:
                        self.db.set_wait_reason(task_id, reason, states=("queued",))
                    state["listener_blocked"] = True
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
            if is_listener:
                state["listener_per_task_skip"] = True
            continue
        async_task = asyncio.create_task(
            self._download_one(task_id), name=f"download-{task_id}"
        )
        self.download_tasks[task_id] = async_task
        if is_listener:
            turn = int(getattr(self, "_listener_turn", 0))
            if turn % 4 != 0:
                self._last_listener_source = task.get("source_id")
            self._listener_turn = turn + 1
            if listener_active is not None:
                listener_active += 1
        async_task.add_done_callback(
            lambda done, tid=task_id: _download_finished(self, tid, done)
        )
        state["available_slots"] -= 1
    return True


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
    if available_slots <= 0:
        self._resource_pause_reason = "等待下载并发窗口；请查看内存、目的端与活动任务"
        return
    state: dict[str, Any] = {
        "available_slots": available_slots,
        "listener_blocked": False,
        "listener_per_task_skip": False,
        "listener_max_id": 0,
        "listener_batch_len": 0,
    }
    for batch in self._queued_batches(("queued",)):
        await asyncio.sleep(0)
        if not self._sample_fresh() or not self._destination_ready() or self.db.is_paused():
            return
        if not _process_download_batch(self, batch, state):
            return
    listener = getattr(self, "listener", None)
    if (
        state["available_slots"] > 0
        and getattr(listener, "inbox", None) is not None
        and not state["listener_blocked"]
        and state["listener_per_task_skip"]
    ):
        soft, hard = listener.inbox.limits()
        if state["listener_batch_len"] >= soft and hard > soft:
            # One rotating overflow page per tick, never scan 5,000 rows on each miss.
            after_id = max(state["listener_max_id"], int(getattr(self, "_overflow_after", 0)))
            extra = self.db.list_states(
                ("queued",),
                limit=soft,
                ready_only=True,
                after_id=after_id,
                listener_only=True,
            )
            if not extra:
                self._overflow_after = 0
                return
            self._overflow_after = int(extra[-1]["id"]) if len(extra) == soft else 0
            await asyncio.sleep(0)
            if not self._sample_fresh() or not self._destination_ready() or self.db.is_paused():
                return
            _process_download_batch(self, _listener_order(self, extra), state)


def _launch_upload(self: Any, task_id: int) -> None:
    task = asyncio.create_task(self._upload_one(task_id), name=f"upload-{task_id}")
    self.upload_tasks[task_id] = task
    task.add_done_callback(lambda done, tid=task_id: _upload_finished(self, tid, done))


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
            if float(current.get("next_retry_at") or 0) > time.time():
                continue
            if (
                float(current.get("next_retry_at") or 0) > 0
                and current["state"] == "waiting_upload"
                and current.get("failure_kind") in {"server", "network"}
                and self.destination_last_checked <= float(current.get("updated_at") or 0)
            ):
                # A cached success from before the outage cannot authorize another attempt.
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
