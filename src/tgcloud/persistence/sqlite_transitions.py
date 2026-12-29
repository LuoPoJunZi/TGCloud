"""Transactional SQLite task state transitions and reservations for TaskDB."""
from __future__ import annotations

import json
import sqlite3
import time
from collections.abc import Iterable
from pathlib import Path
from typing import Any

from tgcloud.domain.classification import directory, safe_directory
from tgcloud.domain.errors import needs_review
from tgcloud.domain.states import (
    FAILED_STATES,
    GROWING_STATES,
    LOCAL_STATES,
    STATE_LABELS,
    can_transition,
)
from tgcloud.persistence import quotas, recovery
from tgcloud.persistence.inbox import QUEUE_STATES, ListenerInbox


class _TaskTransitionMixin:
    """Task lifecycle writes, reservations, and state transitions mixed into TaskDB."""

    def requeue(
        self, task_id: int, *, sender_id: int, expected_updated_at: float,
        local_complete: bool, fresh_path: bool = False, restart_cancelled: bool = False,
        message_id: int | None = None, clear_cancel: bool = False,
    ) -> bool:
        """CAS the user-confirmed revision; preserve identity, dedup and attempt history."""
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                row = self._conn.execute("SELECT * FROM tasks WHERE id=?", (task_id,)).fetchone()
                task = dict(row) if row else None
                eligible = task and task["state"] in FAILED_STATES
                if restart_cancelled:
                    eligible = task and task["state"] == "cancelled"
                if eligible and not local_complete and task["read_identity"] != "bot":
                    eligible = self.count_states(QUEUE_STATES) < ListenerInbox(self._conn, lock=self._lock).limits()[1]
                if (not eligible or task["sender_id"] != sender_id
                        or task["updated_at"] != expected_updated_at
                        or (task["cancel_requested"] and not clear_cancel)
                        or (needs_review(task) and not fresh_path)):
                    self._conn.execute("ROLLBACK")
                    return False
                previous = {key: task.get(key) for key in (
                    "state", "remote_path", "remote_temp_path", "remote_final_path",
                    "verification_method", "verified_at", "failure_kind",
                )}
                try:
                    quotas.admit(self._conn, sender_id, task["file_size"], time.time(), self.feature_settings()["timezone"], task_id=task_id)
                except quotas.QuotaExceeded:
                    self._conn.execute("ROLLBACK")
                    return False
                now = time.time()
                if fresh_path:
                    for key in ("remote_path", "remote_temp_path", "remote_final_path"):
                        if task.get(key):
                            self._conn.execute("INSERT OR IGNORE INTO retained_objects(path,task_id) VALUES(?,?)",
                                               (task[key], task_id))
                self._conn.execute(
                    "INSERT INTO task_recoveries(task_id,happened_at,operation,previous) VALUES(?,?,?,?)",
                    (task_id, now, "restart" if restart_cancelled else "rename" if fresh_path else "retry",
                     json.dumps(previous, ensure_ascii=False)),
                )
                self._conn.execute(
                    """UPDATE tasks SET state=?, local_path=CASE WHEN ? THEN local_path ELSE NULL END,
                    downloaded_bytes=CASE WHEN ? THEN file_size ELSE 0 END,
                    uploaded_bytes=0, download_retries=0, upload_retries=0, retained_upload_attempts=NULL,
                    remote_path=CASE WHEN ? THEN NULL ELSE remote_path END,
                    remote_temp_path=CASE WHEN ? THEN NULL ELSE remote_temp_path END,
                    remote_final_path=CASE WHEN ? THEN NULL ELSE remote_final_path END,
                    cancel_requested=CASE WHEN ? THEN 0 ELSE cancel_requested END,
                    failure_kind=NULL, verification_method=NULL, verified_at=NULL,
                    error=NULL, wait_reason='用户确认恢复；等待资源与目的端就绪',
                    next_retry_at=0, updated_at=?, message_id=COALESCE(?,message_id) WHERE id=?""",
                    ("waiting_upload" if local_complete else "queued", local_complete, local_complete,
                     fresh_path, fresh_path, fresh_path, bool(clear_cancel), now,
                     message_id if task.get("read_identity", "bot") == "bot" else None, task_id),
                )
                self._conn.execute("DELETE FROM service_meta WHERE key=?", (f"listener.defers:{task_id}",))
                self._conn.execute("DELETE FROM service_meta WHERE key=?", (f"upload.identity:{task_id}",))
                self._unpin_retained_in_tx(task_id)
                self._conn.execute("COMMIT")
                return True
            except BaseException:
                self._conn.execute("ROLLBACK")
                raise

    def listener_deferrals(self, task_id: int) -> int:
        with self._lock:
            row = self._conn.execute(
                "SELECT value FROM service_meta WHERE key=?",
                (f"listener.defers:{task_id}",),
            ).fetchone()
            return int(row[0]) if row else 0

    def deferred_upload_matches(
        self, task_id: int, identity: tuple[int, int, int, int] | list[int] | None
    ) -> bool:
        with self._lock:
            row = self._conn.execute(
                "SELECT value FROM service_meta WHERE key=?",
                (f"upload.identity:{task_id}",),
            ).fetchone()
            return bool(identity and row and row[0] == json.dumps(list(identity)))

    def defer_listener_download(self, task_id: int, *, sender_id: int, expected_updated_at: float,
                                retry_after_seconds: int, maximum_attempts: int) -> bool:
        """CAS a local pre-upload attempt into its existing durable cooldown queue."""
        if (type(retry_after_seconds) is not int or not 5 <= retry_after_seconds <= 60
                or type(maximum_attempts) is not int or not 1 <= maximum_attempts <= 3):
            return False
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                row = self._conn.execute("SELECT * FROM tasks WHERE id=?", (task_id,)).fetchone()
                if (not row or row["state"] not in {"reserved", "downloading"}
                        or row["transfer_mode"] != "local" or row["cancel_requested"]
                        or row["sender_id"] != sender_id or row["updated_at"] != expected_updated_at
                        or not str(row["read_identity"]).startswith("listener:")
                        or any(row[key] for key in ("remote_path", "remote_temp_path", "remote_final_path"))
                        or self.listener_deferrals(task_id) + 1 >= maximum_attempts):
                    self._conn.execute("ROLLBACK")
                    return False
                account_row = self._conn.execute("SELECT value FROM service_meta WHERE key='listener_account'").fetchone()
                try:
                    account = json.loads(account_row[0]) if account_row and len(account_row[0]) <= 4096 else {}
                except (ValueError, TypeError):
                    account = {}
                source = self._conn.execute(
                    "SELECT account,chat,deleted FROM listener_sources WHERE id=?", (row["source_id"],),
                ).fetchone()
                if (not isinstance(account, dict) or account.get("enabled") is not True
                        or type(account.get("account")) is not int
                        or row["read_identity"] != "listener:" + str(account["account"])
                        or not source or source["deleted"] or source["account"] != account["account"]
                        or source["chat"] != row["chat_id"]):
                    self._conn.execute("ROLLBACK")
                    return False
                now = time.time()
                deadline = now + retry_after_seconds
                self._conn.execute(
                    """UPDATE tasks SET state='queued',local_path=NULL,downloaded_bytes=0,
                    download_retries=download_retries+1,error=NULL,failure_kind='rate_limited',
                    wait_reason='Telegram 下载限流，等待冷却后有限恢复',next_retry_at=?,updated_at=?
                    WHERE id=?""", (deadline, now, task_id),
                )
                self._conn.execute(
                    "INSERT INTO service_meta(key,value) VALUES(?, '1') "
                    "ON CONFLICT(key) DO UPDATE SET value=CAST(value AS INTEGER)+1",
                    (f"listener.defers:{task_id}",),
                )
                if hasattr(self, "monitoring"):
                    self.monitoring.record_recovery(task_id, "监听限流", now, deadline)
                # Existing triggers record the state event and release active quota.
                self._conn.execute("COMMIT")
                return True
            except BaseException:
                self._conn.execute("ROLLBACK")
                raise

    def create_task(
        self,
        *,
        chat_id: int,
        message_id: int,
        sender_id: int,
        media_key: str | None = None,
        file_name: str,
        file_size: int,
        original_file_name: str | None = None,
        media_kind: str = "", mime_type: str = "", media_extension: str = "",
        target_base: str | None = None, created_at: float | None = None,
        classification_options: dict | None = None,
        directory_override: str | None = None, read_identity: str = "bot", source_id: int | None = None,
    ) -> tuple[dict[str, Any], bool]:
        now = time.time() if created_at is None else created_at
        with self._lock:
            nested = self._conn.in_transaction
            self._conn.execute("SAVEPOINT create_task" if nested else "BEGIN IMMEDIATE")
            try:
                # Resolve duplicates before any quota/path decision; repeated
                # forwards must return the original persisted task unchanged.
                row = self._conn.execute(
                    "SELECT * FROM tasks WHERE (chat_id=? AND message_id=?) "
                    "OR (sender_id=? AND media_key=? AND ? IS NOT NULL) LIMIT 1",
                    (chat_id, message_id, sender_id, media_key, media_key)).fetchone()
                if row:
                    self._conn.execute("RELEASE create_task" if nested else "COMMIT")
                    return dict(row), False
                quotas.admit(self._conn, sender_id, file_size, now, self.feature_settings()["timezone"])
                target_directory = directory(classification_options or self.feature_settings(), now, kind=media_kind,
                                             mime=mime_type, extension=media_extension)
                if directory_override is not None:
                    target_directory = safe_directory(directory_override)
                if read_identity != "bot" and (not read_identity.startswith("listener:") or source_id is None):
                    raise ValueError("读取身份无效")
                cursor = self._conn.execute(
                    """
                    INSERT INTO tasks (
                        chat_id, message_id, sender_id, media_key, file_name,
                        file_size, state, created_at, updated_at, original_file_name,
                        target_directory, target_base, read_identity, source_id
                    ) VALUES (?, ?, ?, ?, ?, ?, 'queued', ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        chat_id,
                        message_id,
                        sender_id,
                        media_key,
                        file_name,
                        file_size,
                        now,
                        now,
                        original_file_name,
                        target_directory, target_base, read_identity, source_id,
                    ),
                )
                row = self._conn.execute(
                    "SELECT * FROM tasks WHERE id = ?", (cursor.lastrowid,)
                ).fetchone()
                self._conn.execute("INSERT INTO quota_ledger(task_id,user_id,bytes) VALUES(?,?,?)",
                                   (cursor.lastrowid, sender_id, file_size))
                self._conn.execute("RELEASE create_task" if nested else "COMMIT")
                return dict(row), True
            except sqlite3.IntegrityError:
                self._conn.execute("ROLLBACK TO create_task" if nested else "ROLLBACK")
                if nested:
                    self._conn.execute("RELEASE create_task")
                row = self._conn.execute(
                    "SELECT * FROM tasks WHERE chat_id = ? AND message_id = ?",
                    (chat_id, message_id),
                ).fetchone()
                if row is None and media_key:
                    row = self._conn.execute(
                        """
                        SELECT * FROM tasks
                        WHERE sender_id = ? AND media_key = ?
                        """,
                        (sender_id, media_key),
                    ).fetchone()
                if row is None:
                    raise
                return dict(row), False
            except BaseException:
                self._conn.execute("ROLLBACK TO create_task" if nested else "ROLLBACK")
                if nested:
                    self._conn.execute("RELEASE create_task")
                raise

    def set_wait_reason(self, task_id: int, reason: str, *, states: Iterable[str]) -> bool:
        """Persist a changed wait reason only while the task is still eligible.

        The read avoids acquiring a writer lock on unchanged waits. The UPDATE
        repeats the state/cancellation guard for writers on other connections.
        reserve() calls this inside its existing BEGIN IMMEDIATE transaction.
        """
        with self._lock:
            task = self._conn.execute(
                "SELECT state,cancel_requested,wait_reason FROM tasks WHERE id=?", (task_id,)
            ).fetchone()
            if (task is None or task["state"] not in states or task["cancel_requested"]
                    or task["wait_reason"] == reason):
                return False
            return self._conn.execute(
                "UPDATE tasks SET wait_reason=?,updated_at=? WHERE id=? AND state=? "
                "AND cancel_requested=0 AND wait_reason IS NOT ?",
                (reason, time.time(), task_id, task["state"], reason),
            ).rowcount == 1

    def reserve(
        self,
        task_id: int,
        *,
        budget_bytes: int,
        current_free_bytes: int,
        minimum_free_bytes: int,
        stream_slot_available: bool = True,
    ) -> tuple[bool, str]:
        placeholders = ",".join("?" for _ in LOCAL_STATES)
        local_sum_query = (
            "SELECT COALESCE(SUM(file_size), 0) AS total, "  # nosec B608
            "COALESCE(SUM(CASE WHEN state IN ('upload_failed_retained','verification_failed_retained',"
            "'retained_cleanup_pending') "
            "THEN file_size ELSE 0 END), 0) AS retained "
            f"FROM tasks WHERE state IN ({placeholders}) "
            "AND transfer_mode != 'stream'"
        )
        growth_placeholders = ",".join("?" for _ in GROWING_STATES)
        growth_query = (
            "SELECT COALESCE(SUM(CASE "  # nosec B608
            "WHEN file_size > downloaded_bytes "
            "THEN file_size - downloaded_bytes ELSE 0 END), 0) AS total "
            f"FROM tasks WHERE state IN ({growth_placeholders}) "
            "AND transfer_mode != 'stream'"
        )
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                task = self._conn.execute(
                    "SELECT * FROM tasks WHERE id = ?", (task_id,)
                ).fetchone()
                if (task is None or task["state"] != "queued" or task["cancel_requested"]
                        or task["next_retry_at"] > time.time()):
                    self._conn.execute("ROLLBACK")
                    return False, "任务状态已经改变"
                if not quotas.slot_available(self._conn, task["sender_id"], task_id):
                    self.set_wait_reason(task_id, "等待个人并发额度", states=("queued",))
                    self._conn.execute("COMMIT")
                    return False, "等待个人并发额度"
                row = self._conn.execute(
                    local_sum_query,
                    LOCAL_STATES,
                ).fetchone()
                used = int(row["total"])
                growth_row = self._conn.execute(
                    growth_query,
                    GROWING_STATES,
                ).fetchone()
                pending_growth = int(growth_row["total"])
                size = int(task["file_size"])
                requested_stream = task["transfer_mode"] == "stream"
                retained = int(row["retained"])
                # Let normal local uploads drain before redirecting work to the shared upload window.
                retained_blocks = used - retained + size <= budget_bytes < used + size
                if requested_stream or size > budget_bytes or retained_blocks:
                    if not stream_slot_available:
                        reason = "流式任务等待共享上传窗口"
                        self.set_wait_reason(task_id, reason, states=("queued",))
                        self._conn.execute("COMMIT")
                        return False, reason
                    if current_free_bytes <= minimum_free_bytes:
                        reason = "等待真实磁盘空间恢复后使用流式模式"
                        self.set_wait_reason(task_id, reason, states=("queued",))
                        self._conn.execute("COMMIT")
                        return False, reason
                    self._conn.execute(
                        """
                        UPDATE tasks
                        SET state = 'reserved', transfer_mode = 'stream',
                            wait_reason = NULL, error = NULL, failure_kind=NULL, next_retry_at=0, updated_at = ?
                        WHERE id = ?
                        """,
                        (time.time(), task_id),
                    )
                    self._conn.execute("COMMIT")
                    if requested_stream:
                        return True, "已按用户选择使用流式模式"
                    if retained_blocks:
                        return True, "失败保留文件占用暂存额度，已切换流式模式"
                    return True, "单文件超过本地预算，已切换流式模式"
                if used + size > budget_bytes:
                    reason = "等待本地临时空间额度"
                    self.set_wait_reason(task_id, reason, states=("queued",))
                    self._conn.execute("COMMIT")
                    return False, reason
                if (
                    current_free_bytes - pending_growth - size
                    < minimum_free_bytes
                ):
                    shortfall = minimum_free_bytes + pending_growth + size - current_free_bytes
                    reason = (
                        "等待真实磁盘空间（至少还需释放 "
                        f"{shortfall / 1024**3:.2f}GB；可用 /stream #{task_id} 改为流式）"
                    )
                    self.set_wait_reason(task_id, reason, states=("queued",))
                    self._conn.execute("COMMIT")
                    return False, reason
                self._conn.execute(
                    """
                    UPDATE tasks
                    SET state = 'reserved', transfer_mode = 'local',
                        wait_reason = NULL, error = NULL, failure_kind=NULL, next_retry_at=0, updated_at = ?
                    WHERE id = ?
                    """,
                    (time.time(), task_id),
                )
                self._conn.execute("COMMIT")
                return True, ""
            except BaseException:
                self._conn.execute("ROLLBACK")
                raise

    def update(self, task_id: int, **fields: Any) -> None:
        if "state" in fields and fields["state"] not in STATE_LABELS:
            raise ValueError("未知任务状态")
        if "transfer_mode" in fields and fields["transfer_mode"] not in {"local", "stream"}:
            raise ValueError("未知传输模式")
        allowed = {
            "state",
            "failure_kind", "verification_method", "verified_at",
            "transfer_mode",
            "local_path",
            "remote_path",
            "remote_temp_path",
            "remote_final_path",
            "cancel_requested",
            "downloaded_bytes",
            "uploaded_bytes",
            "download_retries",
            "upload_retries",
            "retained_upload_attempts",
            "error",
            "wait_reason",
            "next_retry_at",
        }
        unknown = set(fields) - allowed
        if unknown:
            raise ValueError(f"不允许更新字段：{sorted(unknown)}")
        fields["updated_at"] = time.time()
        assignments = ", ".join(f"{key} = ?" for key in fields)
        values = list(fields.values()) + [task_id]
        with self._lock:
            self._conn.execute(
                # assignments contains names from the fixed allowed set above.
                f"UPDATE tasks SET {assignments} WHERE id = ?",  # nosec B608
                values,
            )

    def transition(
        self,
        task_id: int,
        new_state: str,
        *,
        deferred_identity: tuple[int, int, int, int] | None = None,
        **fields: Any,
    ) -> None:
        """Atomically validate and persist one legal state transition."""
        if new_state not in STATE_LABELS:
            raise ValueError("未知任务状态")
        if "state" in fields:
            raise ValueError("状态必须通过 new_state 参数指定")
        allowed = {
            "failure_kind", "verification_method", "verified_at",
            "transfer_mode", "local_path", "remote_path", "remote_temp_path",
            "remote_final_path", "cancel_requested", "downloaded_bytes",
            "uploaded_bytes", "download_retries", "upload_retries", "retained_upload_attempts", "error",
            "wait_reason", "next_retry_at",
        }
        unknown = set(fields) - allowed
        if unknown:
            raise ValueError(f"不允许更新字段：{sorted(unknown)}")
        if "transfer_mode" in fields and fields["transfer_mode"] not in {"local", "stream"}:
            raise ValueError("未知传输模式")
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                row = self._conn.execute(
                    "SELECT state FROM tasks WHERE id=?", (task_id,)
                ).fetchone()
                if row is None:
                    raise KeyError(f"任务 #{task_id} 不存在")
                old_state = str(row["state"])
                if not can_transition(old_state, new_state):
                    raise ValueError(f"非法任务状态迁移：{old_state} -> {new_state}")
                now = time.time()
                if deferred_identity is not None:
                    if new_state != "waiting_upload" or old_state != "waiting_upload":
                        raise ValueError("只有等待上传的任务能登记延迟复核")
                    self._conn.execute(
                        "INSERT OR REPLACE INTO service_meta(key,value) VALUES(?,?)",
                        (f"upload.identity:{task_id}", json.dumps(list(deferred_identity))),
                    )
                    if hasattr(self, "monitoring"):
                        kind_label = "网关服务" if fields.get("failure_kind") == "server" else "网关网络"
                        self.monitoring.record_recovery(
                            task_id, kind_label, now, float(fields.get("next_retry_at") or now)
                        )
                elif old_state == "waiting_upload" and new_state != old_state:
                    self._conn.execute(
                        "DELETE FROM service_meta WHERE key=?",
                        (f"upload.identity:{task_id}",),
                    )
                values_by_name = {"state": new_state, **fields, "updated_at": now}
                assignments = ", ".join(f"{key} = ?" for key in values_by_name)
                values = [*values_by_name.values(), task_id, old_state]
                cursor = self._conn.execute(
                    # assignments contains names from the fixed set above.
                    f"UPDATE tasks SET {assignments} WHERE id=? AND state=?",  # nosec B608
                    values,
                )
                if cursor.rowcount != 1:
                    raise RuntimeError("任务状态在迁移期间发生变化")
                if new_state in {"downloaded", "download_failed", "cancelled", "completed"}:
                    self._conn.execute(
                        "DELETE FROM service_meta WHERE key=?",
                        (f"listener.defers:{task_id}",),
                    )
                self._conn.execute("COMMIT")
            except BaseException:
                self._conn.execute("ROLLBACK")
                raise

    def request_stream(self, task_id: int) -> tuple[str, dict[str, Any] | None]:
        """Switch an idle/retryable download to explicit streaming mode."""
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                row = self._conn.execute(
                    "SELECT * FROM tasks WHERE id=?", (task_id,)
                ).fetchone()
                if row is None:
                    self._conn.execute("ROLLBACK")
                    return "missing", None
                task = dict(row)
                if task["cancel_requested"] or task["state"] not in {"queued", "download_failed"}:
                    self._conn.execute("ROLLBACK")
                    return "invalid", task
                if task.get("local_path"):
                    self._conn.execute("ROLLBACK")
                    return "retained", task
                if task["state"] == "download_failed" and not can_transition(
                    "download_failed", "queued"
                ):
                    raise ValueError("状态机不允许失败任务重新排队")
                now = time.time()
                self._conn.execute(
                    """UPDATE tasks SET state='queued', transfer_mode='stream',
                    downloaded_bytes=0, uploaded_bytes=0, download_retries=0,
                    upload_retries=0, error=NULL,
                    wait_reason='用户已选择流式模式；等待资源和目的端就绪',
                    next_retry_at=0, updated_at=? WHERE id=?""",
                    (now, task_id),
                )
                updated = self._conn.execute(
                    "SELECT * FROM tasks WHERE id=?", (task_id,)
                ).fetchone()
                self._conn.execute("COMMIT")
                return "updated", dict(updated)
            except BaseException:
                self._conn.execute("ROLLBACK")
                raise

    def release_local_copy(
        self, task_id: int, *, sender_id: int, expected_updated_at: float,
    ) -> bool:
        """CAS-release a retained local copy after failed uploads or verification."""
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                row = self._conn.execute("SELECT * FROM tasks WHERE id=?", (task_id,)).fetchone()
                task = dict(row) if row else None
                if (
                    not task
                    or task["sender_id"] != sender_id
                    or task["updated_at"] != expected_updated_at
                    or task["cancel_requested"]
                    or needs_review(task)
                    or task["state"] not in {"upload_failed_retained", "verification_failed_retained"}
                ):
                    self._conn.execute("ROLLBACK")
                    return False
                now = time.time()
                self._conn.execute(
                    """UPDATE tasks SET state='upload_failed_released', local_path=NULL,
                    downloaded_bytes=0, uploaded_bytes=0, retained_upload_attempts=NULL,
                    failure_kind=NULL, next_retry_at=0,
                    wait_reason='已放弃本地副本，可使用「重新转存」重新下载', updated_at=?
                    WHERE id=?""",
                    (now, task_id),
                )
                self._unpin_retained_in_tx(task_id)
                self._conn.execute("COMMIT")
                return True
            except BaseException:
                self._conn.execute("ROLLBACK")
                raise

    def retry_now_queued(
        self, task_id: int, *, sender_id: int, expected_updated_at: float,
    ) -> bool:
        """Clear non-rate-limit retry delay for a queued task owned by sender_id."""
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                row = self._conn.execute("SELECT * FROM tasks WHERE id=?", (task_id,)).fetchone()
                task = dict(row) if row else None
                now = time.time()
                if (
                    not task
                    or task["sender_id"] != sender_id
                    or task["updated_at"] != expected_updated_at
                    or task["cancel_requested"]
                    or task["state"] != "queued"
                    or task.get("failure_kind") == "rate_limited"
                    or float(task.get("next_retry_at") or 0) <= now
                ):
                    self._conn.execute("ROLLBACK")
                    return False
                self._conn.execute(
                    "UPDATE tasks SET next_retry_at=0, wait_reason='用户确认立即重试', updated_at=? WHERE id=?",
                    (now, task_id),
                )
                self._conn.execute("COMMIT")
                return True
            except BaseException:
                self._conn.execute("ROLLBACK")
                raise

    def confirm_115(
        self, task_id: int
    ) -> tuple[str, dict[str, Any] | None]:
        """Atomically record a user's official-client confirmation.

        Only a completed Bot transfer can be confirmed. This prevents an
        accidental /confirm from changing a task that is still transferring.
        """
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                row = self._conn.execute(
                    "SELECT * FROM tasks WHERE id = ?", (task_id,)
                ).fetchone()
                if row is None:
                    self._conn.execute("ROLLBACK")
                    return "missing", None
                if row["state"] == "confirmed":
                    self._conn.execute("ROLLBACK")
                    return "already", dict(row)
                if row["state"] != "completed":
                    self._conn.execute("ROLLBACK")
                    return "invalid", dict(row)
                self._conn.execute(
                    """
                    UPDATE tasks
                    SET state='confirmed', error=NULL, wait_reason=NULL,
                        next_retry_at=0, updated_at=?
                    WHERE id=? AND state='completed'
                    """,
                    (time.time(), task_id),
                )
                updated = self._conn.execute(
                    "SELECT * FROM tasks WHERE id = ?", (task_id,)
                ).fetchone()
                self._conn.execute("COMMIT")
                return "confirmed", dict(updated)
            except BaseException:
                self._conn.execute("ROLLBACK")
                raise

    def confirm_completed(self, limit: int = 100, *, sender_id: int | None = None) -> list[int]:
        """Atomically batch-confirm recent completed transfers."""
        safe_limit = max(1, min(int(limit), 100))
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                rows = self._conn.execute(
                    "SELECT id FROM tasks WHERE state='completed' AND (? IS NULL OR sender_id=?) ORDER BY id DESC LIMIT ?",
                    (sender_id, sender_id, safe_limit),
                ).fetchall()
                task_ids = [int(row["id"]) for row in rows]
                if task_ids:
                    placeholders = ",".join("?" for _ in task_ids)
                    self._conn.execute(
                        # placeholders are generated from the bounded ID list.
                        f"""UPDATE tasks SET state='confirmed', error=NULL,
                        wait_reason=NULL, next_retry_at=0, updated_at=?
                        WHERE state='completed' AND id IN ({placeholders})""",  # nosec B608
                        (time.time(), *task_ids),
                    )
                self._conn.execute("COMMIT")
                return task_ids
            except BaseException:
                self._conn.execute("ROLLBACK")
                raise

    def recover(self, download_dir: Path, *, task_id: int | None = None) -> dict[str, int]:
        with self._lock:
            return recovery.recover_tasks(self._conn, download_dir, task_id=task_id)
