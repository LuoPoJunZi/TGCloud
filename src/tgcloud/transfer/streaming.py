from __future__ import annotations

import asyncio
import time
from pathlib import Path
from typing import Any

from tgcloud.domain.actors import task_actor
from tgcloud.domain.errors import (
    RemoteReviewRequired,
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
from tgcloud.storage.policies import policy_for
from tgcloud.storage.rclone import MoveUncertainError
from tgcloud.transfer.recovery import _emit_task_notice


async def _finalize_stream_remote(
    self: Any,
    task_id: int,
    task: dict[str, Any],
    remote_path: str,
    safe_name: str,
    local_path: Path | None = None,
) -> None:
    final_remote = remote_path
    if remote_path.startswith(".uploading-"):
        async with self._finalize_lock:
            current = self.db.get(task_id) or task
            final_remote = str(current.get("remote_final_path") or "")
            if not final_remote:
                final_remote = await self._choose_remote_final(safe_name, task_id)
            elif await self.rclone.exists(final_remote):
                raise RemoteReviewRequired("预留正式路径已经存在；保留数据，等待复核")
            self.db.transition(
                task_id,
                "finalizing",
                remote_path=final_remote,
                remote_temp_path=remote_path,
                remote_final_path=final_remote,
            )
            await self.rclone.move(remote_path, final_remote)
    final_size = await self.rclone.remote_size(final_remote)
    if final_size != int(task["file_size"]):
        raise RemoteReviewRequired(
            f"流式改名后远端大小错误：{final_size} != {task['file_size']}"
        )
    await self._complete_cloud_receive(
        task_id, task, local_path, final_remote
    )


async def _begin_remote_write(
    self: Any,
    task_id: int,
    task: dict[str, Any],
    safe_name: str,
    state: str,
    remote_temp: str,
    **fields: Any,
) -> str:
    return await policy_for(self.settings).begin(
        self, task_id, task, safe_name, state, remote_temp, **fields,
    )




async def _abort_stream(stream_ref: list[Any]) -> None:
    if stream_ref[0] is not None:
        await stream_ref[0].abort()
        stream_ref[0] = None


async def _run_stream_attempt(
    self: Any,
    task_id: int,
    task: dict[str, Any],
    source: Any,
    safe_name: str,
    remote_temp: str,
    attempt: int,
    stream_ref: list[Any],
) -> None:
    complete, staging = await self._resume_remote(task_id, task, None, safe_name)
    if complete:
        return
    guard = DownloadGuard(self, task_id)
    message = await guard.run(source.get_messages(int(task["chat_id"]), ids=int(task["message_id"])))
    if not message or not message.media:
        raise SourceAttachmentMissing()
    remote_write = await self._begin_remote_write(
        task_id,
        task,
        safe_name,
        "streaming",
        staging or remote_temp,
        transfer_mode="stream",
        local_path=None,
        downloaded_bytes=0,
        uploaded_bytes=0,
        download_retries=attempt,
        error=None,
        wait_reason=None,
    )
    stream = await self.rclone.open_upload_stream(remote_write, int(task["file_size"]))
    stream_ref[0] = stream
    last_progress_at = 0.0
    guard = DownloadGuard(self, task_id)

    def progress(received: int, total: int, *, guard=guard) -> None:
        nonlocal last_progress_at
        guard.advance(received)
        now = time.monotonic()
        if now - last_progress_at >= 1 or received >= total:
            self.db.update(
                task_id,
                downloaded_bytes=int(received),
                uploaded_bytes=int(received),
            )
            self._record_progress(task_id, "stream", int(received))
            last_progress_at = now

    self._record_progress(task_id, "stream", 0, reset=True)
    await guard.run(
        source.download_media(message, file=guard.stream(stream), progress_callback=progress)
    )
    streamed_size = stream.tell()
    if streamed_size != int(task["file_size"]):
        raise RuntimeError(f"流式读取大小错误：{streamed_size} != {task['file_size']}")
    await stream.finish()
    self.db.transition(task_id, "verifying")
    remote_size = await self.rclone.remote_size(remote_write)
    if 0 <= remote_size < int(task["file_size"]):
        raise OSError("远端流式临时写入未完成")
    if remote_size != int(task["file_size"]):
        raise RemoteReviewRequired(f"流式远端大小错误：{remote_size} != {task['file_size']}")
    await self._finalize_stream_remote(task_id, task, remote_write, safe_name)


async def _handle_stream_listener_error(self: Any, task_id: int, exc: Any, stream_ref: list[Any]) -> None:
    await _abort_stream(stream_ref)
    current = self.db.get(task_id)
    if not current or current["cancel_requested"] or current["state"] not in {"reserved", "streaming"}:
        return
    self.db.transition(
        task_id, "download_failed", local_path=None, error=str(exc), failure_kind=exc.failure_kind
    )
    if exc.failure_kind == "rate_limited":
        await _emit_task_notice(
            self, task_id, "failed",
            f"⏳ 任务 #{task_id}：{exc}；流式远端现场已保留，请在冷却后核对恢复。",
        )
    else:
        await _emit_task_notice(
            self, task_id, "failed",
            f"⚠️ 任务 #{task_id} 未能读取监听附件：{exc}；已有远端现场保留供核对。",
        )


async def _handle_stream_move_uncertain(
    self: Any, task_id: int, exc: Exception, stream_ref: list[Any]
) -> None:
    await _abort_stream(stream_ref)
    self.db.transition(
        task_id,
        "download_failed",
        error=safe_failure(exc),
        failure_kind="remote_conflict",
        verification_method=None,
        verified_at=None,
        wait_reason="WebDAV 改名结果未确认；停止自动重试并保留远端现场",
    )
    await _emit_task_notice(
        self, task_id, "failed",
        f"❌ WebDAV 改名结果未确认，任务 #{task_id} 已停止自动重试。"
        "请先核对远端临时文件与目标文件。",
    )


async def _handle_stream_cancelled(self: Any, task_id: int, stream_ref: list[Any]) -> None:
    await _abort_stream(stream_ref)
    current = self.db.get(task_id)
    recorded_remote = str(current.get("remote_path") or "") if current else ""
    if current and current["state"] not in {
        "cancelled", "cleanup_pending", "completed", "confirmed", *FAILED_STATES
    }:
        self.db.transition(
            task_id,
            "queued",
            local_path=None,
            remote_path=recorded_remote or None,
            downloaded_bytes=0,
            uploaded_bytes=0,
            wait_reason="流式任务已暂停并自动重新排队",
        )


@task_actor
async def _stream_one(self: Any, task_id: int) -> None:
    task = self.db.get(task_id)
    if not task:
        return
    safe_name = safe_file_name(task["file_name"], f"task-{task_id}.bin")
    remote_temp = self.db.staging_name(task_id, safe_name)
    stream_ref: list[Any] = [None]
    last_failure = None
    try:
        source = listening_service.task_source(self, task)
        attempts = int(task["download_retries"])
        deferrals_fn = getattr(self.db, "listener_deferrals", None)
        deferred = (
            min(attempts, int(deferrals_fn(task_id)))
            if attempts and callable(deferrals_fn) and task.get("read_identity", "bot") != "bot"
            else 0
        )
        for attempt in range(attempts, self.settings.max_retries + deferred):
            try:
                await _run_stream_attempt(
                    self, task_id, task, source, safe_name, remote_temp, attempt, stream_ref
                )
                return
            except asyncio.CancelledError:
                raise
            except listening_service.ListenerReadError as exc:
                await _handle_stream_listener_error(self, task_id, exc, stream_ref)
                return
            except MoveUncertainError as exc:
                await _handle_stream_move_uncertain(self, task_id, exc, stream_ref)
                return
            except Exception as exc:  # noqa: BLE001 - retry external I/O
                await _abort_stream(stream_ref)
                if await self._hold_transfer_failure(task_id, exc, stream=True):
                    return
                # Unknown remote results are reconciled on the next attempt;
                # never discard a possibly recoverable staging object here.
                self.recent_download_errors.append(time.time())
                self.recent_upload_errors.append(time.time())
                self.log.warning("任务 #%s 流式传输第 %s 次失败：%s", task_id, attempt + 1, safe_failure(exc))
                last_failure = safe_failure(exc)
                self.db.update(task_id, download_retries=attempt + 1, error=last_failure, failure_kind=failure_kind(exc))
                network_attempt = attempt + 1 - deferred
                if network_attempt < self.settings.max_retries:
                    await retry_sleep(self, task_id, min(120, 3 ** network_attempt))
        current = self.db.get(task_id) or task
        retained_remote = str(current.get("remote_path") or "")
        self.db.transition(
            task_id,
            "download_failed",
            local_path=None,
            remote_path=retained_remote or None,
            error=(
                "流式传输重试次数已经用完"
                + ("；" + last_failure if last_failure else "")
                + "；使用 /retry 可重新开始"
            ),
            wait_reason=None,
        )
        await _emit_task_notice(
            self, task_id, "failed",
            f"❌ 流式传输失败\n任务：#{task_id}\n"
            "大文件不会占用本地任务额度，可使用 /retry 重新开始。",
        )
    except asyncio.CancelledError:
        await _handle_stream_cancelled(self, task_id, stream_ref)
        raise
    except Exception as exc:
        await _abort_stream(stream_ref)
        self.log.exception("任务 #%s 流式传输发生未处理异常", task_id)
        self.db.transition(task_id, "download_failed", local_path=None, error=safe_failure(exc))
