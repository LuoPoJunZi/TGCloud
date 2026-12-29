from __future__ import annotations

import asyncio
import hashlib
import secrets
from pathlib import Path
from typing import Any

from tgcloud.domain.actors import current_user
from tgcloud.domain.classification import check_scope
from tgcloud.domain.errors import (
    RemoteReviewRequired,
    local_copy_complete,
    needs_review,
    unfinished_staging_path,
)
from tgcloud.domain.states import FAILED_STATES
from tgcloud.monitoring.watchdog import DownloadGuard


async def _resume_remote(
    self: Any, task_id: int, task: dict[str, Any], local_path: Path | None,
    safe_name: str,
) -> tuple[bool, str | None]:
    current = self.db.get(task_id) or task
    try:
        check_scope(current, self.settings)
    except ValueError as exc:
        raise RemoteReviewRequired("WebDAV 基础目录变化，需人工核对") from exc
    legacy = str(current.get("remote_path") or "")
    final = str(current.get("remote_final_path") or
                (legacy if legacy and not legacy.startswith(".uploading-") else ""))
    temp = str(current.get("remote_temp_path") or
               (legacy if legacy.startswith(".uploading-") else ""))
    if final and await self.rclone.exists(final):
        if await self.rclone.remote_size(final) != int(task["file_size"]):
            raise RemoteReviewRequired("记录的正式文件大小不符；停止覆盖并保留本地数据")
        await self._complete_cloud_receive(task_id, task, local_path, final)
        return True, None
    if temp and await self.rclone.exists(temp):
        size = await self.rclone.remote_size(temp)
        if size == int(task["file_size"]):
            await self._finalize_stream_remote(task_id, task, temp, safe_name, local_path)
            return True, None
        usable_source = (self._local_complete(current) if local_path is not None
                         else current.get("transfer_mode") == "stream")
        if (0 <= size < int(task["file_size"]) and usable_source
                and unfinished_staging_path(current) == temp and not final):
            # The previous name remains available for orphan inspection after completion.
            return False, f".uploading-{task_id}-{secrets.token_hex(6)}.part"
        raise RemoteReviewRequired("远端临时文件大小异常；保留现场，请核对后恢复")
    return False, unfinished_staging_path(current)


class _AttachmentDigest:
    def __init__(self) -> None:
        self.digest = hashlib.sha256()
        self.size = 0

    async def write(self, chunk: bytes) -> int:
        self.digest.update(chunk)
        self.size += len(chunk)
        return len(chunk)

    def tell(self) -> int:
        return self.size

    def flush(self) -> None:
        return None


def _local_digest(path: Path) -> bytes:
    digest = hashlib.sha256()
    with path.open("rb") as reader:
        for chunk in iter(lambda: reader.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.digest()


async def _release_retained_copy(self: Any, task: dict[str, Any]) -> None:
    task_id = task["id"]
    reason = "三次补传失败，Telegram 原附件无法确认可重新下载；已保留 VPS 副本"
    try:
        path = Path(task["local_path"])
        if not (path.resolve().is_relative_to(self.settings.download_dir.resolve())
                and not path.is_symlink()):
            raise ValueError("暂存路径无法核实")
        try:
            before = path.stat()
        except FileNotFoundError:
            before = None
        if before is not None:
            if not local_copy_complete(task, self.settings.download_dir):
                raise ValueError("暂存文件无法核验")
            guard = DownloadGuard(self, task_id)
            from tgcloud.listening.service import task_source

            source = task_source(self, task)
            message = await guard.run(source.get_messages(task["chat_id"], ids=task["message_id"]))
            if not message or not message.media:
                raise ValueError("Telegram 原附件不可读")
            original = _AttachmentDigest()
            guard = DownloadGuard(self, task_id)
            await guard.run(source.download_media(
                message, file=guard.stream(original),
                progress_callback=lambda received, _: guard.advance(received),
            ))
            if original.size != task["file_size"] or original.digest.digest() != await asyncio.to_thread(_local_digest, path):
                raise ValueError("原附件与本地副本不一致")
            reason = "Telegram 原附件可重新下载，但 VPS 暂存清理失败；已保留本地记录"
            current = self.db.get(task_id)
            if (not current or current["state"] != "retained_cleanup_pending" or current.get("cancel_requested")
                    or current["updated_at"] != task["updated_at"]):
                return
            after = path.stat()
            if (path.is_symlink() or not path.resolve().is_relative_to(self.settings.download_dir.resolve())
                    or (before.st_dev, before.st_ino, before.st_size, before.st_mtime_ns)
                    != (after.st_dev, after.st_ino, after.st_size, after.st_mtime_ns)):
                raise ValueError("核对期间本地文件发生变化")
            path.unlink()
    except Exception:  # noqa: BLE001 - failed source or local I/O must keep the VPS copy
        self.db.transition(task_id, "upload_failed_retained", wait_reason=reason, next_retry_at=0)
        await self._notify(f"⚠️ 任务 #{task_id}：{reason}。")
        return
    self.db.transition(
        task_id, "upload_failed_released", local_path=None, downloaded_bytes=0,
        next_retry_at=0, wait_reason="三次补传失败；VPS 暂存已清理，可使用 /retry 重新下载",
    )
    await self._notify(f"任务 #{task_id} 的 VPS 暂存已清理，可用 /retry {task_id} 重新下载。")


def _local_complete(self: Any, task: dict[str, Any]) -> bool:
    return local_copy_complete(task, self.settings.download_dir)


async def _emit_task_notice(self: Any, task_id: int, stage: str, text: str) -> None:
    handler = getattr(self, "_notify_task_event", None)
    if callable(handler):
        await handler(task_id, stage, text)
    else:
        await self._notify(text)

def _retry_task(self: Any, task: dict[str, Any]) -> bool:
    task_id = int(task["id"])
    if (task_id in getattr(self, "_cancelling", set())
            or task_id in self.download_tasks or task_id in self.upload_tasks):
        return False
    task = self.db.get(task_id) or task
    actor = current_user(self.settings.allowed_user_id)
    if task.get("sender_id") != actor or needs_review(task):
        return False
    state = task["state"]
    if task.get("cancel_requested"):
        if state in FAILED_STATES:
            return self.db.requeue(
                task_id,
                sender_id=actor,
                expected_updated_at=task["updated_at"],
                local_complete=self._local_complete(task),
                clear_cancel=True,
            )
        # Non-failed state interrupted by cancel_requested: withdraw cancellation intent cleanly.
        self.db.update(task_id, cancel_requested=0)
        self.db.recover(self.settings.download_dir, task_id=task_id)
        task = self.db.get(task_id) or task
        state = task["state"]
    if state in FAILED_STATES:
        return self.db.requeue(
            task_id, sender_id=actor,
            expected_updated_at=task["updated_at"], local_complete=self._local_complete(task),
        )
    return state in {"queued", "waiting_upload"}
