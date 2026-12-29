from __future__ import annotations

import asyncio
import os
import time
from pathlib import Path
from typing import Any

from tgcloud.domain.actors import task_actor
from tgcloud.domain.errors import (
    SourceAttachmentMissing,
    failure_kind,
    safe_failure,
)
from tgcloud.domain.naming import (
    safe_file_name,
)
from tgcloud.domain.states import FAILED_STATES
from tgcloud.listening import service as listening_service
from tgcloud.monitoring.watchdog import DownloadGuard, retry_sleep
from tgcloud.transfer.recovery import _emit_task_notice


async def _run_download_attempt(
    self: Any,
    task_id: int,
    task: dict[str, Any],
    source: Any,
    part_path: Path,
    final_path: Path,
    attempt: int,
) -> None:
    last_progress_at = 0.0
    guard = DownloadGuard(self, task_id)
    message = await guard.run(source.get_messages(int(task["chat_id"]), ids=int(task["message_id"])))
    if not message or not message.media:
        raise SourceAttachmentMissing()
    self._record_progress(task_id, "download", 0, reset=True)
    guard = DownloadGuard(self, task_id)

    def progress(received: int, total: int, *, active_guard=guard) -> None:
        nonlocal last_progress_at
        active_guard.advance(received)
        now = time.monotonic()
        if now - last_progress_at >= 1 or received >= total:
            self.db.update(task_id, downloaded_bytes=int(received))
            self._record_progress(task_id, "download", int(received))
            last_progress_at = now

    result = await guard.run(
        source.download_media(message, file=str(part_path), progress_callback=progress)
    )
    if not result or not part_path.is_file():
        raise RuntimeError("Telethon 没有生成下载文件")
    actual_size = part_path.stat().st_size
    if actual_size != int(task["file_size"]):
        raise RuntimeError(f"本地大小错误：{actual_size} != {task['file_size']}")
    # Persist the final path before the atomic rename. A crash
    # after the rename can then recover the completed file.
    self.db.transition(
        task_id,
        "downloaded",
        local_path=str(final_path),
        downloaded_bytes=actual_size,
    )
    os.replace(part_path, final_path)
    self.db.transition(
        task_id,
        "waiting_upload",
        local_path=str(final_path),
        downloaded_bytes=actual_size,
        download_retries=attempt,
        error=None,
        wait_reason=None,
        next_retry_at=0,
    )
    await _emit_task_notice(
        self, task_id, "downloaded",
        f"⬇️ 下载完成，等待上传\n任务：#{task_id}\n文件：{task['file_name']}",
    )


async def _handle_download_listener_error(
    self: Any,
    task_id: int,
    task: dict[str, Any],
    part_path: Path,
    exc: Any,
    rate_limited_type: type[Exception],
) -> bool:
    current = self.db.get(task_id)
    if not current or current["cancel_requested"] or current["state"] not in {"reserved", "downloading"}:
        return False
    if isinstance(exc, rate_limited_type) and self.db.defer_listener_download(
        task_id,
        sender_id=task["sender_id"],
        expected_updated_at=current["updated_at"],
        retry_after_seconds=exc.retry_after_seconds,
        maximum_attempts=min(3, self.settings.max_retries),
    ):
        # Persist retry count/time first. A restart cannot reset the
        # recovery budget; the next attempt starts from byte zero.
        try:
            part_path.unlink(missing_ok=True)
        except OSError:
            self.log.warning("任务 #%s 冷却已登记；不完整文件清理待下次核对", task_id)
        # Release the download slot only after durable requeue and local cleanup,
        # before awaiting slow notification delivery.
        downloads = getattr(self, "download_tasks", {})
        if downloads.get(task_id) is asyncio.current_task():
            downloads.pop(task_id, None)
            getattr(self, "_progress", {}).pop(task_id, None)
        await _emit_task_notice(
            self, task_id, "queued",
            f"⏳ 任务 #{task_id} 等待 Telegram 冷却结束后自动恢复；最多两次自动恢复，仍需通过资源与身份检查。",
        )
        return True
    live = self.db.get(task_id)
    if (
        not live
        or live["cancel_requested"]
        or live["updated_at"] != current["updated_at"]
        or live["state"] not in {"reserved", "downloading"}
    ):
        return False
    self.db.transition(
        task_id, "download_failed", local_path=None, error=str(exc), failure_kind=exc.failure_kind
    )
    try:
        part_path.unlink(missing_ok=True)
    except OSError as unlink_exc:
        self.log.warning("任务 #%s 清理临时下载文件失败：%s", task_id, type(unlink_exc).__name__)
    if exc.failure_kind == "rate_limited":
        await _emit_task_notice(
            self, task_id, "failed",
            f"⏳ 任务 #{task_id}：{exc}；本次自动恢复未执行或已达上限，请在冷却后核对重试。",
        )
    else:
        await _emit_task_notice(self, task_id, "failed", f"⚠️ 任务 #{task_id} 未能读取监听附件：{exc}")
    return False


def _handle_download_cancelled(
    self: Any, task_id: int, task: dict[str, Any], part_path: Path, final_path: Path
) -> None:
    current = self.db.get(task_id)
    if current and current["state"] not in {
        "cancelled", "completed", "confirmed", "cleanup_pending", *FAILED_STATES
    }:
        if final_path.is_file() and final_path.stat().st_size == int(task["file_size"]):
            self.db.transition(task_id, "waiting_upload", local_path=str(final_path))
        else:
            if not current.get("cancel_requested"):
                try:
                    part_path.unlink(missing_ok=True)
                except OSError as exc:
                    self.log.warning("任务 #%s 取消前清理临时文件失败：%s", task_id, type(exc).__name__)
            self.db.transition(task_id, "queued", local_path=None, downloaded_bytes=0)


@task_actor
async def _download_one(self: Any, task_id: int) -> None:
    task = self.db.get(task_id)
    if not task:
        return
    if task.get("transfer_mode") == "stream":
        await self._stream_one(task_id)
        return
    part_path = self.settings.download_dir / f"{task_id}.part"
    final_name = f"{task_id}-{safe_file_name(task['file_name'], str(task_id))}"
    final_path = self.settings.download_dir / final_name
    last_failure = None
    requeued = False
    try:
        source = listening_service.task_source(self, task)
        # download_retries remains the historical total. Cooldown restarts have
        # a separate durable budget and do not consume network attempts.
        attempts = int(task["download_retries"])
        deferrals_fn = getattr(self.db, "listener_deferrals", None)
        deferred = (
            min(attempts, int(deferrals_fn(task_id)))
            if attempts and callable(deferrals_fn) and task.get("read_identity", "bot") != "bot"
            else 0
        )
        for attempt in range(attempts, self.settings.max_retries + deferred):
            self.db.transition(
                task_id,
                "downloading",
                downloaded_bytes=0,
                download_retries=attempt,
                local_path=str(part_path),
                error=None,
                wait_reason=None,
            )
            try:
                part_path.unlink(missing_ok=True)
            except OSError as unlink_exc:
                self.log.warning("任务 #%s 开始下载前清理临时文件失败：%s", task_id, type(unlink_exc).__name__)
            try:
                await _run_download_attempt(self, task_id, task, source, part_path, final_path, attempt)
                return
            except asyncio.CancelledError:
                raise
            except listening_service.ListenerReadError as exc:
                requeued = await _handle_download_listener_error(
                    self, task_id, task, part_path, exc, listening_service.ListenerRateLimited
                )
                return
            except Exception as exc:  # noqa: BLE001 - retry external I/O
                self.recent_download_errors.append(time.time())
                self.log.warning(
                    "任务 #%s 下载第 %s 次失败：%s (%s)",
                    task_id, attempt + 1, type(exc).__name__, safe_failure(exc),
                )
                last_failure = safe_failure(exc)
                self.db.update(
                    task_id, download_retries=attempt + 1, error=last_failure, failure_kind=failure_kind(exc)
                )
                network_attempt = attempt + 1 - deferred
                if network_attempt < self.settings.max_retries:
                    await retry_sleep(self, task_id, min(60, 2 ** network_attempt))
        try:
            part_path.unlink(missing_ok=True)
        except OSError as exc:
            self.log.warning("任务 #%s 下载重试耗尽后清理临时文件失败：%s", task_id, type(exc).__name__)
        self.db.transition(
            task_id,
            "download_failed",
            local_path=None,
            error="下载重试次数已经用完" + ("；" + last_failure if last_failure else ""),
            wait_reason=None,
        )
        await _emit_task_notice(
            self, task_id, "failed",
            f"❌ 下载失败\n任务：#{task_id}\n不完整文件已清理，可使用 /retry 重新排队。",
        )
    except asyncio.CancelledError:
        if requeued:
            raise  # A new attempt may already own the partial file.
        _handle_download_cancelled(self, task_id, task, part_path, final_path)
        raise
    except Exception as exc:
        if requeued:
            self.log.warning("任务 #%s 已回队，通知未送达", task_id)
            return
        self.log.exception("任务 #%s 下载发生未处理异常", task_id)
        try:
            part_path.unlink(missing_ok=True)
        except OSError as unlink_exc:
            self.log.warning("任务 #%s 异常后清理临时文件失败：%s", task_id, type(unlink_exc).__name__)
        self.db.transition(task_id, "download_failed", local_path=None, error=safe_failure(exc))
