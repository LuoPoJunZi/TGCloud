"""SQLite task database core connection, schema initialization, and coordination."""
from __future__ import annotations

import sqlite3
import threading
import time
from pathlib import Path
from typing import Any

from tgcloud.domain.states import RETAINED_UPLOAD_DELAYS
from tgcloud.persistence import features, quotas, users
from tgcloud.persistence.migrations import SCHEMA_VERSION, migrate
from tgcloud.persistence.private import private_sqlite
from tgcloud.persistence.sqlite_queries import (
    MISSING_SOURCE_FAILURE,
    _TaskQueryMixin,
)
from tgcloud.persistence.sqlite_transitions import _TaskTransitionMixin

__all__ = ["MISSING_SOURCE_FAILURE", "SCHEMA_VERSION", "TaskDB"]


class TaskDB(_TaskQueryMixin, _TaskTransitionMixin):
    def __init__(self, path: Path) -> None:
        self.path = path
        self._lock = threading.RLock()
        private_sqlite(path, create=True)
        self._conn = sqlite3.connect(
            path, timeout=30, check_same_thread=False, isolation_level=None
        )
        self._conn.row_factory = sqlite3.Row
        try:
            self._initialize()
        except BaseException:
            # Failed migrations and normal interrupts must not leave a live
            # connection to a rejected database or an isolated rehearsal copy.
            self._conn.close()
            raise

    def _initialize(self) -> None:
        with self._lock:
            self._conn.execute("PRAGMA journal_mode=WAL")
            self._conn.execute("PRAGMA synchronous=FULL")
            self._conn.execute("PRAGMA foreign_keys=ON")
            self._conn.execute("PRAGMA busy_timeout=30000")
            if self._conn.execute("PRAGMA user_version").fetchone()[0] > SCHEMA_VERSION:
                raise RuntimeError("数据库版本高于当前程序；请恢复匹配的程序，不能降级打开")
            self._conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS tasks (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    chat_id INTEGER NOT NULL,
                    message_id INTEGER NOT NULL,
                    sender_id INTEGER NOT NULL,
                    media_key TEXT,
                    file_name TEXT NOT NULL,
                    file_size INTEGER NOT NULL CHECK(file_size >= 0),
                    transfer_mode TEXT NOT NULL DEFAULT 'local',
                    state TEXT NOT NULL,
                    local_path TEXT,
                    remote_path TEXT,
                    downloaded_bytes INTEGER NOT NULL DEFAULT 0,
                    uploaded_bytes INTEGER NOT NULL DEFAULT 0,
                    download_retries INTEGER NOT NULL DEFAULT 0,
                    upload_retries INTEGER NOT NULL DEFAULT 0,
                    error TEXT,
                    wait_reason TEXT,
                    created_at REAL NOT NULL,
                    updated_at REAL NOT NULL,
                    next_retry_at REAL NOT NULL DEFAULT 0,
                    UNIQUE(chat_id, message_id)
                );
                CREATE INDEX IF NOT EXISTS idx_tasks_state_created
                    ON tasks(state, created_at);
                CREATE INDEX IF NOT EXISTS idx_tasks_retry
                    ON tasks(state, next_retry_at);
                """
            )
            columns = {
                row["name"]
                for row in self._conn.execute("PRAGMA table_info(tasks)").fetchall()
            }
            if "media_key" not in columns:
                self._conn.execute("ALTER TABLE tasks ADD COLUMN media_key TEXT")
            if "transfer_mode" not in columns:
                self._conn.execute(
                    "ALTER TABLE tasks ADD COLUMN transfer_mode TEXT "
                    "NOT NULL DEFAULT 'local'"
                )
            self._conn.execute(
                """
                CREATE UNIQUE INDEX IF NOT EXISTS idx_tasks_sender_media
                ON tasks(sender_id, media_key)
                WHERE media_key IS NOT NULL
                """
            )
            migrate(self._conn, columns)

    def is_paused(self) -> bool:
        with self._lock:
            row = self._conn.execute(
                "SELECT value FROM service_meta WHERE key='paused'"
            ).fetchone()
            return bool(row and row[0] == "1")

    def family_users(self, admin_id: int) -> dict:
        with self._lock:
            return users.read(self._conn, admin_id)

    def feature_settings(self) -> dict:
        with self._lock:
            return features.read(self._conn)

    def quota_usage(self, user_id: int) -> dict:
        with self._lock:
            return quotas.usage(self._conn, user_id, time.time(), self.feature_settings()["timezone"])

    def admit_upload(self, task_id: int) -> bool:
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                task = self._conn.execute(
                    "SELECT sender_id, state, cancel_requested, next_retry_at, retained_upload_attempts "
                    "FROM tasks WHERE id=?", (task_id,),
                ).fetchone()
                automatic = (task and task["state"] == "upload_failed_retained"
                             and task["retained_upload_attempts"] is not None
                             and 0 < task["next_retry_at"] <= time.time())
                allowed = bool(task and not task["cancel_requested"] and
                               (automatic or task["state"] in {"downloaded", "waiting_upload", "cleanup_pending"}))
                allowed = allowed and (task["state"] == "cleanup_pending" or quotas.slot_available(self._conn, task["sender_id"], task_id))
                if allowed and task["state"] != "cleanup_pending":
                    self._conn.execute("INSERT OR IGNORE INTO quota_slots(task_id) VALUES(?)", (task_id,))
                self._conn.execute("COMMIT")
                return allowed
            except BaseException:
                self._conn.execute("ROLLBACK")
                raise

    def start_retained_upload(self, task_id: int, previous_attempts: int) -> None:
        # Called by the uploader when the copy process has started.
        attempts = previous_attempts + 1
        delay = RETAINED_UPLOAD_DELAYS[attempts] if attempts < len(RETAINED_UPLOAD_DELAYS) else 0
        with self._lock:
            now = time.time()
            cursor = self._conn.execute(
                "UPDATE tasks SET retained_upload_attempts=?, next_retry_at=?, updated_at=? "
                "WHERE id=? AND state='uploading' AND cancel_requested=0 AND retained_upload_attempts=?",
                (attempts, now + delay, now, task_id, previous_attempts),
            )
            if cursor.rowcount != 1:
                raise RuntimeError("延期上传任务已变化")

    def release_quota_slot(self, task_id: int) -> None:
        with self._lock:
            self._conn.execute("DELETE FROM quota_slots WHERE task_id=?", (task_id,))

    def change_family_user(self, admin_id: int, request: dict) -> dict:
        with self._lock:
            return users.change(self._conn, admin_id, request)

    def remote_claimed(self, path: str, task_id: int) -> bool:
        with self._lock:
            return self.protected_remote(path) or self._conn.execute(
                "SELECT 1 FROM tasks WHERE remote_final_path=? AND id!=? "
                "AND state!='cancelled' LIMIT 1", (path, task_id)
            ).fetchone() is not None

    def protected_remote(self, path: str) -> bool:
        with self._lock:
            return self._conn.execute("SELECT 1 FROM retained_objects WHERE path=?", (path,)).fetchone() is not None

    def staging_name(self, task_id: int, safe_name: str) -> str:
        with self._lock:
            recovery = self._conn.execute("SELECT MAX(id) FROM task_recoveries WHERE task_id=?", (task_id,)).fetchone()[0]
        attempt = f"r{recovery}-" if recovery else ""
        return f".uploading-{task_id}-{attempt}{safe_name}"

    def set_paused(self, paused: bool) -> None:
        with self._lock:
            self._conn.execute(
                "INSERT INTO service_meta(key,value) VALUES('paused',?) "
                "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                ("1" if paused else "0",),
            )

    def events(self, task_id: int, limit: int = 8) -> list[dict[str, Any]]:
        with self._lock:
            return [dict(row) for row in self._conn.execute(
                "SELECT old_state,new_state,happened_at FROM task_events "
                "WHERE task_id=? ORDER BY id DESC LIMIT ?", (task_id, limit)
            ).fetchall()]

    def close(self) -> None:
        with self._lock:
            self._conn.close()
