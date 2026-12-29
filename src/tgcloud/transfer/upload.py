from __future__ import annotations

import asyncio
import time
from pathlib import Path
from typing import Any

from tgcloud.domain.actors import task_actor
from tgcloud.domain.classification import check_scope, safe_directory
from tgcloud.domain.errors import (
    RemoteReviewRequired,
    failure_kind,
    local_copy_complete,
    needs_review,
    safe_failure,
)
from tgcloud.domain.naming import (
    safe_file_name,
)
from tgcloud.domain.states import FAILED_STATES, RETAINED_UPLOAD_DELAYS, can_transition
from tgcloud.storage.rclone import MoveUncertainError
from tgcloud.transfer.recovery import _emit_task_notice, _release_retained_copy


async def _choose_remote_final(self: Any, file_name: str, task_id: int) -> str:
    task = self.db.get(task_id) or {}
    check_scope(task, self.settings)
    directory = safe_directory(task.get("target_directory", ""))
    if directory:
        await self.rclone.ensure_directory(directory)
    def in_directory(name):
        return directory + "/" + name if directory else name
    def claimed(path: str) -> bool:
        check = getattr(getattr(self, "db", None), "remote_claimed", None)
        return bool(check and check(path, task_id))

    if not claimed(in_directory(file_name)) and not await self.rclone.exists(in_directory(file_name)):
        return in_directory(file_name)
    path = Path(file_name)
    candidate = in_directory(f"{path.stem} (task-{task_id}){path.suffix}")
    suffix = 2
    while claimed(candidate) or await self.rclone.exists(candidate):
        candidate = in_directory(f"{path.stem} (task-{task_id}-{suffix}){path.suffix}")
        suffix += 1
    return candidate


def _defer_retained_upload(self: Any, task_id: int, error: str, kind: str | None, *, failed_copy: bool = False) -> bool:
    task = self.db.get(task_id)
    root = getattr(self.settings, "download_dir", None)
    if (not task or root is None or task.get("cancel_requested") or kind == "remote_conflict"
            or task.get("remote_final_path") or needs_review(task)
            or not local_copy_complete(task, root)):
        return False
    is_pinned = getattr(self.db, "is_retained_pinned", None)
    if callable(is_pinned) and is_pinned(task_id):
        self.db.transition(
            task_id, "upload_failed_retained",
            error=error, failure_kind=kind, next_retry_at=0,
            wait_reason="已永久保留本地副本，不再自动清理",
        )
        return True
    attempts = task.get("retained_upload_attempts") or 0
    expired = failed_copy and attempts >= len(RETAINED_UPLOAD_DELAYS)
    delay = RETAINED_UPLOAD_DELAYS[min(attempts, len(RETAINED_UPLOAD_DELAYS) - 1)]
    self.db.transition(
        task_id, "retained_cleanup_pending" if expired else "upload_failed_retained",
        retained_upload_attempts=attempts, error=error, failure_kind=kind,
        next_retry_at=0 if expired else time.time() + delay,
        wait_reason=("3 次延期重传失败；等待核对 Telegram 原附件" if expired
                     else f"本地文件保留，约 {delay // 60} 分钟后自动补传"),
    )
    return True


async def _hold_transfer_failure(self: Any, task_id: int, exc: Exception, *, stream: bool = False) -> bool:
    kind = failure_kind(exc)
    if kind not in {"remote_conflict", "authentication", "permission", "rate_limited"}:
        return False
    if not stream and _defer_retained_upload(self, task_id, safe_failure(exc), kind):
        await _emit_task_notice(
            self, task_id, "failed",
            f"⚠️ 任务 #{task_id} 上传暂未完成\n{safe_failure(exc)}\n本地副本已保留，等待自动补传。",
        )
        return True
    self.db.transition(
        task_id, "download_failed" if stream else "upload_failed_retained",
        error=safe_failure(exc), failure_kind=kind,
        verification_method=None, verified_at=None,
        wait_reason="已停止自动重试；请查看任务详情选择恢复操作", next_retry_at=0,
    )
    await _emit_task_notice(
        self, task_id, "failed",
        f"⚠️ 任务 #{task_id} 需要处理\n{safe_failure(exc)}\n使用 /task {task_id} 查看详情。",
    )
    return True


async def _complete_cloud_receive(
    self: Any,
    task_id: int,
    task: dict[str, Any],
    local_path: Path | None,
    final_remote: str,
) -> None:
    current = self.db.get(task_id) or task
    temp = str(current.get("remote_temp_path") or "")
    if temp and temp != final_remote and await self.rclone.exists(temp):
        await self.rclone.remove(temp)
        if await self.rclone.exists(temp):
            raise RuntimeError("改名后临时文件仍存在；保留本地副本等待安全清理")
    # Persist the verified remote result before deleting the local copy.
    # A restart between these operations can then resume cleanup without
    # re-uploading or creating a duplicate remote file.
    self.db.transition(
        task_id,
        "cleanup_pending",
        remote_path=final_remote,
        remote_final_path=final_remote,
        remote_temp_path=None,
        uploaded_bytes=int(task["file_size"]),
        verification_method="size", verified_at=time.time(), failure_kind=None,
        error=None,
        wait_reason="远端文件已校验，正在清理 VPS 本地副本",
        next_retry_at=0,
    )
    if local_path is not None:
        try:
            local_path.unlink(missing_ok=True)
        except OSError as exc:
            self.db.update(
                task_id,
                error=f"远端已接收，但 VPS 本地文件暂时无法清理：{exc}"[:1000],
                wait_reason="远端已接收；等待自动重试清理 VPS 本地副本",
                next_retry_at=time.time() + 60,
            )
            self.log.warning("任务 #%s 的本地副本清理失败：%s", task_id, exc)
            return
    self.db.transition(
        task_id,
        "completed",
        local_path=None,
        error=None,
        wait_reason=None,
        next_retry_at=0,
    )
    unpin = getattr(self.db, "set_retained_pinned", None)
    if callable(unpin):
        unpin(task_id, False)
    await _emit_task_notice(
        self,
        task_id,
        "completed",
        f"✅ Bot 传输已完成，{self.destination_label} 已接收\n"
        f"任务：#{task_id}\n"
        f"文件：{task['file_name']}\n"
        f"{self.destination_label} 路径：{final_remote}\n"
        "WebDAV 远端大小已经复验，本地临时文件已经清理。",
    )


@task_actor
async def _upload_one(self: Any, task_id: int) -> None:
    try:
        task = self.db.get(task_id)
        if not task or task.get("cancel_requested") or task.get("state") in {"completed", "confirmed", "cancelled"}:
            return
        if task.get("state") == "retained_cleanup_pending":
            await _release_retained_copy(self, task)
        else:
            await _execute_upload(self, task_id, task)
    finally:
        release = getattr(self.db, "release_quota_slot", None)
        if release:
            release(task_id)


async def _check_upload_scope(self: Any, task_id: int, task: dict[str, Any]) -> bool:
    try:
        check_scope(task, self.settings)
        return True
    except ValueError:
        # In particular, never re-check a cleanup_pending file in a different
        # base directory and then delete the only retained local copy.
        failed = (
            "verification_failed_retained"
            if can_transition(task["state"], "verification_failed_retained")
            else "download_failed"
        )
        self.db.transition(
            task_id,
            failed,
            failure_kind="remote_conflict",
            error="任务接收后 WebDAV 基础目录变化；保留文件并停止自动恢复，请核对配置",
            wait_reason="需要人工核对原任务目标目录",
            verification_method=None,
            verified_at=None,
        )
        return False


async def _resolve_cleanup_pending(
    self: Any, task_id: int, task: dict[str, Any], local_path: Path | None
) -> tuple[bool, dict[str, Any]]:
    recorded_remote = str(task.get("remote_path") or "")
    try:
        if (
            recorded_remote
            and await self.rclone.exists(recorded_remote)
            and await self.rclone.remote_size(recorded_remote) != int(task["file_size"])
        ):
            self.db.transition(
                task_id,
                "verification_failed_retained",
                error=safe_failure(RemoteReviewRequired("changed after verification")),
                failure_kind="remote_conflict",
                verification_method=None,
                verified_at=None,
                wait_reason=None,
            )
            return True, task
        if (
            recorded_remote
            and await self.rclone.exists(recorded_remote)
            and await self.rclone.remote_size(recorded_remote) == int(task["file_size"])
        ):
            await self._complete_cloud_receive(task_id, task, local_path, recorded_remote)
            return True, task
    except Exception as exc:  # noqa: BLE001 - retry external I/O
        self.db.update(
            task_id,
            error="检查已接收的远端文件失败：" + safe_failure(exc),
            verification_method=None,
            verified_at=None,
            wait_reason=f"等待 {self.destination_label} 恢复后继续本地清理",
            next_retry_at=time.time() + 60,
        )
        return True, task
    if local_path is None or not local_path.is_file():
        if task.get("transfer_mode") == "stream":
            self.db.transition(
                task_id,
                "queued",
                local_path=None,
                downloaded_bytes=0,
                uploaded_bytes=0,
                verification_method=None,
                verified_at=None,
                wait_reason="流式任务的远端文件无法确认，已自动重新排队",
                next_retry_at=0,
            )
            return True, task
        self.db.transition(
            task_id,
            "verification_failed_retained",
            error="远端正式文件和 VPS 本地副本都无法确认，已停止自动操作",
            failure_kind="remote_conflict",
            verification_method=None,
            verified_at=None,
            wait_reason=None,
        )
        return True, task
    self.db.transition(
        task_id,
        "waiting_upload",
        remote_path=None,
        remote_final_path=None,
        error="远端正式文件不存在，保留本地副本并重新上传",
        verification_method=None,
        verified_at=None,
        wait_reason=None,
        next_retry_at=0,
    )
    return False, self.db.get(task_id) or task


async def _validate_local_upload_file(
    self: Any, task_id: int, task: dict[str, Any], local_path: Path | None
) -> bool:
    if local_path is None or not local_path.is_file():
        self.db.transition(
            task_id,
            "queued",
            local_path=None,
            downloaded_bytes=0,
            download_retries=0,
            upload_retries=0,
            retained_upload_attempts=None,
            error="数据库记录的本地完整文件不存在",
            wait_reason="本地文件不存在，已自动重新排队下载",
            next_retry_at=0,
        )
        return False
    actual_local_size = local_path.stat().st_size
    if actual_local_size != int(task["file_size"]):
        error = f"本地文件大小错误：{actual_local_size} != {task['file_size']}"
        try:
            local_path.unlink()
        except OSError as exc:
            self.db.transition(
                task_id,
                "verification_failed_retained",
                error=f"{error}；且无法清理：{exc}"[:1000],
            )
            return False
        self.db.transition(
            task_id,
            "queued",
            local_path=None,
            downloaded_bytes=0,
            download_retries=0,
            upload_retries=0,
            retained_upload_attempts=None,
            error=error,
            wait_reason="本地文件不完整，已自动重新排队下载",
            next_retry_at=0,
        )
        await self._notify(f"⚠️ 本地文件校验失败，已自动重新下载\n任务：#{task_id}")
        return False
    return True


def _local_identity(path: Path) -> tuple[int, int, int, int]:
    info = path.stat()
    return (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns)


async def _run_upload_attempt(
    self: Any,
    task_id: int,
    task: dict[str, Any],
    local_path: Path,
    safe_name: str,
    remote_temp: str,
    *,
    deferred: bool,
    deferred_attempts: Any,
    start_delayed_copy: Any,
    local_identity: tuple[int, int, int, int] | None = None,
) -> None:
    if local_identity is not None and _local_identity(local_path) != local_identity:
        raise RemoteReviewRequired("本地副本发生变化")
    complete, staging = await self._resume_remote(task_id, task, local_path, safe_name)
    if complete:
        return
    if deferred and task.get("remote_final_path"):
        raise RemoteReviewRequired("先前的正式改名结果无法核实")
    if deferred and deferred_attempts >= len(RETAINED_UPLOAD_DELAYS):
        _defer_retained_upload(
            self,
            task_id,
            task.get("error") or "延期重传已耗尽",
            task.get("failure_kind"),
            failed_copy=True,
        )
        return
    if local_identity is not None and _local_identity(local_path) != local_identity:
        raise RemoteReviewRequired("本地副本发生变化")
    remote_write = await self._begin_remote_write(
        task_id, task, safe_name, "uploading", staging or remote_temp,
        next_retry_at=0, failure_kind=None, error=None, wait_reason=None,
    )
    self._record_progress(task_id, "upload", 0, reset=True)

    # Per-attempt cache only: persist the first observation, every
    # byte change (including restart/reset), and keep speed samples live.
    last_persisted = None

    def progress(count: int, speed: float | None) -> None:
        nonlocal last_persisted
        uploaded = min(count, int(task["file_size"]))
        if uploaded != last_persisted:
            self.db.update(task_id, uploaded_bytes=uploaded)
            last_persisted = uploaded
        self._record_progress(task_id, "upload", count, speed)

    if deferred:
        await self.rclone.upload(local_path, remote_write, progress=progress, on_start=start_delayed_copy)
    else:
        await self.rclone.upload(local_path, remote_write, progress=progress)
    self.db.transition(task_id, "verifying")
    remote_size = await self.rclone.remote_size(remote_write)
    if 0 <= remote_size < int(task["file_size"]):
        raise OSError("远端临时写入未完成")
    if remote_size != int(task["file_size"]):
        raise RemoteReviewRequired(f"远端大小错误：{remote_size} != {task['file_size']}")
    await self._finalize_stream_remote(task_id, task, remote_write, safe_name, local_path)


def _handle_upload_cancelled(self: Any, task_id: int, *, deferred: bool) -> None:
    current = self.db.get(task_id)
    if (
        current
        and current["state"] not in {"cancelled", "cleanup_pending", "completed", "confirmed", *FAILED_STATES}
        and not needs_review(current)
    ):
        self.db.transition(task_id, "upload_failed_retained" if deferred else "waiting_upload")


async def _execute_upload(self: Any, task_id: int, task: dict[str, Any]) -> None:
    if task.get("state") == "waiting_upload" and float(task.get("next_retry_at") or 0) > time.time():
        return
    if not await _check_upload_scope(self, task_id, task):
        return
    local_path = Path(task["local_path"]) if task.get("local_path") else None
    deferred_attempts = task.get("retained_upload_attempts")
    deferred = deferred_attempts is not None and task.get("state") == "upload_failed_retained"
    if deferred and local_path is not None and local_path.exists() and not self._local_complete(task):
        self.db.transition(
            task_id, "upload_failed_retained", next_retry_at=0, wait_reason="无法核验本地暂存文件；已保留现有文件"
        )
        await self._notify(f"⚠️ 任务 #{task_id} 的本地暂存无法核验，保留文件供检查。")
        return
    if task.get("state") == "cleanup_pending":
        handled, task = await _resolve_cleanup_pending(self, task_id, task, local_path)
        if handled:
            return
    if local_path is None or not await _validate_local_upload_file(self, task_id, task, local_path):
        return
    local_identity = _local_identity(local_path)
    matches_fn = getattr(self.db, "deferred_upload_matches", None)
    if (
        task.get("state") == "waiting_upload"
        and float(task.get("next_retry_at") or 0) > 0
        and task.get("failure_kind") in {"server", "network"}
        and callable(matches_fn)
        and not matches_fn(task_id, local_identity)
    ):
        await self._hold_transfer_failure(task_id, RemoteReviewRequired("网关等待期间本地文件已变化"))
        return
    safe_name = safe_file_name(task["file_name"], f"task-{task_id}.bin")
    remote_temp = self.db.staging_name(task_id, safe_name)
    started = [False]

    def start_delayed_copy() -> None:
        self.db.start_retained_upload(task_id, int(deferred_attempts))
        started[0] = True

    try:
        attempts = range(1) if deferred else range(int(task["upload_retries"]), self.settings.max_retries)
        for attempt in attempts:
            if not (
                float(task.get("next_retry_at") or 0) > 0
                and task.get("state") == "waiting_upload"
                and attempt == int(task["upload_retries"])
            ):
                self.db.update(task_id, upload_retries=attempt, error=None, wait_reason=None)
            try:
                await _run_upload_attempt(
                    self,
                    task_id,
                    task,
                    local_path,
                    safe_name,
                    remote_temp,
                    deferred=deferred,
                    deferred_attempts=deferred_attempts,
                    start_delayed_copy=start_delayed_copy,
                    local_identity=local_identity,
                )
                return
            except asyncio.CancelledError:
                raise
            except MoveUncertainError as exc:
                self.db.transition(
                    task_id, "upload_failed_retained", error=safe_failure(exc), failure_kind="remote_conflict",
                    verification_method=None, verified_at=None,
                    wait_reason="WebDAV 改名结果未确认；保留本地和远端文件", next_retry_at=0,
                )
                await _emit_task_notice(
                    self,
                    task_id,
                    "failed",
                    f"❌ WebDAV 改名结果未确认，任务 #{task_id} 已停止自动重试。"
                    "本地文件已保留，请先核对远端临时文件与目标文件。",
                )
                return
            except Exception as exc:  # noqa: BLE001 - retry external I/O
                if deferred and _defer_retained_upload(
                    self, task_id, safe_failure(exc), failure_kind(exc), failed_copy=started[0],
                ):
                    return
                if await self._hold_transfer_failure(task_id, exc):
                    return
                self.recent_upload_errors.append(time.time())
                current = self.db.get(task_id) or task
                kind = failure_kind(exc)
                if (
                    not deferred
                    and current.get("state") == "waiting_upload"
                    and not any(current.get(k) for k in ("remote_path", "remote_temp_path", "remote_final_path"))
                    and kind in {"network", "server"}
                    and isinstance(exc, (RuntimeError, OSError))
                    and not isinstance(exc, PermissionError)
                    and attempt + 1 < self.settings.max_retries
                ):
                    # Only the read-only preflight failed. No remote write has been reserved.
                    delay = min(900, 60 * 3 ** min(attempt, 3))
                    self.db.transition(
                        task_id,
                        "waiting_upload",
                        upload_retries=attempt + 1,
                        deferred_identity=local_identity,
                        next_retry_at=time.time() + delay,
                        failure_kind=kind,
                        error=safe_failure(exc),
                        wait_reason="上传前检查失败，等待网关恢复",
                    )
                    self.log.warning(
                        "任务 #%s 上传前检查失败，%s 秒后待网关就绪再试：%s",
                        task_id, delay, safe_failure(exc),
                    )
                    return
                self.log.warning("任务 #%s 上传第 %s 次失败：%s", task_id, attempt + 1, safe_failure(exc))
                self.db.update(task_id, upload_retries=attempt + 1, error=safe_failure(exc), failure_kind=kind)
                if not deferred and attempt + 1 < self.settings.max_retries:
                    await asyncio.sleep(min(120, 3 ** (attempt + 1)))
        current = self.db.get(task_id) or task
        error = str(current.get("error") or "上传重试次数已经用完；本地完整文件已保留")
        if _defer_retained_upload(self, task_id, error, current.get("failure_kind"), failed_copy=started[0]):
            return
        self.db.transition(task_id, "upload_failed_retained", error=error, next_retry_at=0)
        await _emit_task_notice(
            self,
            task_id,
            "failed",
            f"❌ 上传失败但本地文件已保留\n任务：#{task_id}\n"
            f"修复 {self.destination_label} 后使用 /retry 重试。",
        )
    except asyncio.CancelledError:
        _handle_upload_cancelled(self, task_id, deferred=deferred)
        raise
    except Exception as exc:
        self.log.exception("任务 #%s 上传发生未处理异常", task_id)
        self.db.transition(task_id, "upload_failed_retained", error=safe_failure(exc), next_retry_at=0)
