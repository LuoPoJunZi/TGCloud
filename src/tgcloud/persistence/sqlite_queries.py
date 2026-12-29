"""Read-only and batch-retirement SQLite task queries for TaskDB."""
from __future__ import annotations

import sqlite3
import time
from collections.abc import Iterable
from datetime import date, timedelta
from typing import Any

from tgcloud.domain.states import FAILED_STATES, LOCAL_STATES, STATE_LABELS

MISSING_SOURCE_FAILURE = """state='download_failed' AND failure_kind='source_missing'
    AND cancel_requested=0 AND COALESCE(local_path, '')='' AND COALESCE(remote_path, '')=''
    AND COALESCE(remote_temp_path, '')='' AND COALESCE(remote_final_path, '')=''"""


class _TaskQueryMixin:
    """Query, metric, and search operations mixed into TaskDB."""

    @staticmethod
    def _dict(row: sqlite3.Row | None) -> dict[str, Any] | None:
        return dict(row) if row is not None else None

    def get(self, task_id: int) -> dict[str, Any] | None:
        with self._lock:
            return self._dict(
                self._conn.execute(
                    "SELECT * FROM tasks WHERE id = ?", (task_id,)
                ).fetchone()
            )

    def has_message(self, chat_id: int, message_id: int) -> bool:
        """Check an exact received message, not a different forward of its media."""
        with self._lock:
            return self._conn.execute(
                "SELECT 1 FROM tasks WHERE chat_id=? AND message_id=? LIMIT 1",
                (chat_id, message_id),
            ).fetchone() is not None

    def list_states(
        self,
        states: Iterable[str],
        *,
        limit: int = 200,
        ready_only: bool = False,
        after_id: int = 0,
        sender_id: int | None = None,
        listener_only: bool | None = None,
    ) -> list[dict[str, Any]]:
        state_values = tuple(states)
        if not state_values:
            return []
        placeholders = ",".join("?" for _ in state_values)
        # placeholders are generated only from the tuple length; values stay bound.
        query = f"SELECT * FROM tasks WHERE state IN ({placeholders})"  # nosec B608
        params: list[Any] = list(state_values)
        if listener_only is not None:
            query += " AND read_identity!='bot'" if listener_only else " AND read_identity='bot'"
        if sender_id is not None:
            query += " AND sender_id = ?"
            params.append(sender_id)
        if after_id > 0:
            query += " AND id > ?"
            params.append(after_id)
        if ready_only:
            query += " AND next_retry_at <= ? AND cancel_requested=0"
            params.append(time.time())
            if "upload_failed_retained" in state_values:
                query += (" AND (state!='upload_failed_retained' OR "
                          "(retained_upload_attempts IS NOT NULL AND next_retry_at>0))")
        query += " ORDER BY id ASC LIMIT ?"
        params.append(limit)
        with self._lock:
            return [
                dict(row)
                for row in self._conn.execute(query, params).fetchall()
            ]

    def missing_source_failures(self, sender_id: int, *, limit: int) -> list[tuple[int, float]]:
        with self._lock:
            return [tuple(row) for row in self._conn.execute(
                # MISSING_SOURCE_FAILURE is a fixed SQL predicate.
                f"SELECT id,updated_at FROM tasks WHERE sender_id=? AND {MISSING_SOURCE_FAILURE} "  # nosec B608
                "ORDER BY id LIMIT ?", (sender_id, limit),
            )]

    def retire_missing_sources(self, sender_id: int, snapshot: list[tuple[int, float]]) -> int:
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                changed = self._conn.executemany(
                    "UPDATE tasks SET state='cancelled', updated_at=?, wait_reason=NULL, next_retry_at=0 "
                    f"WHERE sender_id=? AND id=? AND updated_at=? AND {MISSING_SOURCE_FAILURE}",  # nosec B608
                    ((time.time(), sender_id, task_id, revision) for task_id, revision in snapshot),
                ).rowcount
                self._conn.execute("COMMIT")
                return changed
            except BaseException:
                self._conn.execute("ROLLBACK")
                raise

    def list_recent(self, limit: int = 20, offset: int = 0, *, sender_id: int | None = None) -> list[dict[str, Any]]:
        if limit <= 0 or offset < 0:
            raise ValueError("limit 必须大于 0，offset 不能小于 0")
        with self._lock:
            return [
                dict(row)
                for row in self._conn.execute(
                    "SELECT * FROM tasks WHERE (? IS NULL OR sender_id=?) ORDER BY id DESC LIMIT ? OFFSET ?",
                    (sender_id, sender_id, limit, offset),
                ).fetchall()
            ]

    def counts(self, *, sender_id: int | None = None, states: Iterable[str] | None = None) -> dict[str, int]:
        query = "SELECT state, COUNT(*) AS count FROM tasks"
        conditions = []
        params: list[Any] = []
        if sender_id is not None:
            conditions.append("sender_id=?")
            params.append(sender_id)
        if states is not None:
            values = tuple(states)
            if not values:
                return {}
            conditions.append("state IN (" + ",".join("?" for _ in values) + ")")
            params.extend(values)
        if conditions:
            query += " WHERE " + " AND ".join(conditions)
        query += " GROUP BY state"
        with self._lock:
            return {row["state"]: row["count"]
                    for row in self._conn.execute(query, params).fetchall()}

    def count_states(
        self,
        states: Iterable[str],
        *,
        listener_only: bool | None = None,
    ) -> int:
        """Count only relevant states using the existing state index, without caching."""
        values = tuple(states)
        if not values:
            return 0
        placeholders = ",".join("?" for _ in values)
        # placeholders are generated only from the tuple length; values stay bound.
        query = f"SELECT COUNT(*) FROM tasks WHERE state IN ({placeholders})"  # nosec B608
        if listener_only is True:
            query += " AND read_identity!='bot'"
        elif listener_only is False:
            query += " AND read_identity='bot'"
        with self._lock:
            return int(self._conn.execute(query, values).fetchone()[0])

    def next_listener_head(self, previous: int) -> dict[str, Any] | None:
        """Read just the oldest ready task of the next source, even beyond the first page."""
        with self._lock:
            row = self._conn.execute(
                """SELECT * FROM tasks WHERE id=(
                    SELECT MIN(id) FROM tasks WHERE state='queued' AND read_identity!='bot'
                    AND cancel_requested=0 AND next_retry_at<=? AND source_id IS NOT NULL
                    GROUP BY source_id ORDER BY source_id<=?, source_id LIMIT 1)""",
                (time.time(), previous),
            ).fetchone()
            return dict(row) if row else None

    def weekly_failed_count(self, *, now: float | None = None, sender_id: int | None = None) -> int:
        """Current failed tasks that failed this local calendar week, counted once.

        This is a display filter, never a task deletion or state reset. Legacy
        rows without failure events use their last recorded state timestamp.
        """
        now = time.time() if now is None else now
        local = time.localtime(now)
        today = date(local.tm_year, local.tm_mon, local.tm_mday)
        monday = today - timedelta(days=today.weekday())
        # mktime with isdst=-1 resolves the offset at Monday, not today's offset.
        start = time.mktime((monday.year, monday.month, monday.day, 0, 0, 0, 0, 0, -1))
        placeholders = ",".join("?" for _ in FAILED_STATES)
        states = sorted(FAILED_STATES)
        # Only placeholder count is interpolated; timestamps/states are bound.
        query = f"""SELECT COUNT(*) FROM tasks t WHERE t.state IN ({placeholders})
            AND (EXISTS (SELECT 1 FROM task_events e WHERE e.task_id=t.id
                         AND e.new_state IN ({placeholders}) AND e.happened_at>=? AND e.happened_at<=?)
                 OR (t.updated_at>=? AND t.updated_at<=? AND NOT EXISTS
                     (SELECT 1 FROM task_events e WHERE e.task_id=t.id AND e.new_state IN ({placeholders}))))"""  # nosec B608
        with self._lock:
            return self._conn.execute(query + " AND (? IS NULL OR t.sender_id=?)", (*states, *states, start, now,
                                              start, now, *states, sender_id, sender_id)).fetchone()[0]

    def used_local_bytes(self) -> int:
        placeholders = ",".join("?" for _ in LOCAL_STATES)
        local_sum_query = (
            "SELECT COALESCE(SUM(file_size), 0) AS total "  # nosec B608
            f"FROM tasks WHERE state IN ({placeholders}) "
            "AND transfer_mode != 'stream'"
        )
        with self._lock:
            row = self._conn.execute(
                local_sum_query,
                LOCAL_STATES,
            ).fetchone()
            return int(row["total"])

    def search(self, *, sender_id: int, query: str = "", state: str = "", after_id: int = 0,
               limit: int = 6) -> list[dict[str, Any]]:
        if state and state not in STATE_LABELS and state != "failed":
            raise ValueError("未知任务状态")
        literal = query.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
        states = sorted(FAILED_STATES) if state == "failed" else [state]
        placeholders = ",".join("?" for _ in states)
        # Only the fixed count of parameter placeholders is interpolated.
        sql = ("SELECT * FROM tasks WHERE sender_id=? "  # nosec B608
               f"AND (?='' OR state IN ({placeholders})) "
               "AND (?='' OR file_name LIKE ? ESCAPE '\\') AND (?=0 OR id<?) "
               "ORDER BY id DESC LIMIT ?")
        with self._lock:
            return [dict(row) for row in self._conn.execute(
                sql,
                (sender_id, state, *states, query, f"%{literal}%", after_id, after_id,
                 max(1, min(limit, 50))),
            ).fetchall()]
