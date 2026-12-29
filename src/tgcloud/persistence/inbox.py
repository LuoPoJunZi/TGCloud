"""Listener inbox operations on the shared plans connection.

The caller holds the plans transaction for writes. No Telegram requests here.
"""
from __future__ import annotations

import json
import logging
import math
import sqlite3
import threading
import time
from typing import Any

EVENT_LIMIT = 20_000
TRIM_BATCH = 1_000
GAP_STATUS = "超出补拉窗口，可能存在缺口；请核对历史"
QUEUE_STATES = ("queued", "reserved", "downloading", "streaming")
QUEUE_PRESETS: dict[str, tuple[int, int]] = {
    "small": (50, 500),
    "normal": (100, 2000),
    "large": (150, 5000),
}
BUFFER_WAIT = "已登记，等待进入监听调度范围"


def trim_events(conn: Any, limit: int = EVENT_LIMIT, batch: int = TRIM_BATCH) -> int:
    """Reclaim old events without removing pending approvals."""
    if event_count(conn) < limit:
        return 0
    return _delete_old_events(conn, batch)


def event_count(conn: Any) -> int:
    return int(conn.execute("SELECT count(*) FROM listener_events").fetchone()[0])


def event_room(conn: Any) -> int:
    total = event_count(conn)
    if total >= EVENT_LIMIT:
        total -= _delete_old_events(conn, TRIM_BATCH)
    return max(0, EVENT_LIMIT - total)


def _delete_old_events(conn: Any, batch: int) -> int:
    return int(conn.execute(
        """DELETE FROM listener_events WHERE rowid IN (
            SELECT e.rowid FROM listener_events e
            LEFT JOIN transfer_plans p ON p.id = e.plan
            WHERE e.plan IS NULL OR p.id IS NULL OR p.status != 'pending'
            ORDER BY e.created ASC LIMIT ?
        )""",
        (batch,),
    ).rowcount)


class ListenerInbox:
    def __init__(self, connection: Any, *, lock: threading.RLock | None = None) -> None:
        self.conn = connection
        self._lock = lock or threading.RLock()

    def preset(self) -> str:
        row = self.conn.execute(
            "SELECT value FROM service_meta WHERE key='listener.queue.v1'"
        ).fetchone()
        return str(row[0]) if row and row[0] in QUEUE_PRESETS else "normal"

    def limits(self) -> tuple[int, int]:
        return QUEUE_PRESETS[self.preset()]

    def full(self, depth: int, source_id: int, *, history: bool = False) -> bool:
        """Keep the last tenth for live messages and other active sources."""
        hard = self.limits()[1]
        reserve_at = hard - hard // 10
        if depth < reserve_at:
            return False
        if history or depth >= hard:
            return True
        if not self.conn.execute(
            "SELECT 1 FROM listener_sources WHERE enabled=1 AND deleted=0 AND id!=? LIMIT 1",
            (source_id,),
        ).fetchone():
            return False
        return int(self.conn.execute(
            "SELECT count(*) FROM tasks WHERE source_id=? AND state IN ('queued','reserved','downloading','streaming')",
            (source_id,),
        ).fetchone()[0]) >= reserve_at

    def chunk_deadline(self) -> float:
        with self._lock:
            row = self.conn.execute(
                "SELECT value FROM service_meta WHERE key='listener.chunk_until'"
            ).fetchone()
        if not row:
            return 0.0
        try:
            value = float(row[0])
        except (TypeError, ValueError):
            return 0.0
        if not math.isfinite(value):
            return 0.0
        return min(value, time.time() + 60.0)

    def remember_chunk_deadline(self, until: float) -> None:
        try:
            value = float(until)
        except (TypeError, ValueError):
            return
        if not math.isfinite(value):
            return
        value = min(value, time.time() + 60.0)
        try:
            with self._lock:
                self.conn.execute(
                    "INSERT OR REPLACE INTO service_meta(key,value) VALUES('listener.chunk_until',?)",
                    (str(value),),
                )
        except sqlite3.Error:
            logging.getLogger("tgcloud").warning("写入监听分块等待时间失败，已跳过")

    def configure(self, preset: str) -> None:
        if preset not in QUEUE_PRESETS:
            raise ValueError("未知监听队列档位")
        self.conn.execute(
            "INSERT OR REPLACE INTO service_meta(key,value) VALUES('listener.queue.v1',?)",
            (preset,),
        )

    def cursor(self, source: dict[str, Any]) -> int | None:
        row = self.conn.execute(
            "SELECT cursor FROM listener_sources WHERE id=? AND revision=? AND account=? "
            "AND chat=? AND enabled=1 AND deleted=0",
            (source["id"], source["revision"], source["account"], source["chat"]),
        ).fetchone()
        return int(row[0]) if row else None

    def seen(self, source: dict[str, Any], message_id: int) -> bool:
        return self.conn.execute(
            "SELECT 1 FROM listener_events WHERE account=? AND chat=? AND message=?",
            (source["account"], source["chat"], message_id),
        ).fetchone() is not None

    def journal(
        self, source: dict[str, Any], message_id: int, result: str, attachment: bool
    ) -> None:
        self.conn.execute(
            "INSERT OR IGNORE INTO listener_events(account,chat,message,source,result,plan,created,is_attachment) "
            "VALUES(?,?,?,?,?,NULL,?,?)",
            (source["account"], source["chat"], message_id, source["id"], result, time.time(), int(attachment)),
        )

    def hold_plan(self, plan_id: int) -> None:
        self.conn.execute(
            "UPDATE listener_events SET result='等待额度或配置核对（待确认保留）' WHERE plan=?",
            (plan_id,),
        )

    def gap_record(self, sid: int) -> dict[str, Any]:
        row = self.conn.execute(
            "SELECT value FROM service_meta WHERE key=?",
            (f"listener.gap:{sid}",),
        ).fetchone()
        return json.loads(row[0]) if row else {}

    def mark_gap(self, source: dict[str, Any], boundary: int) -> None:
        changed = self.conn.execute(
            "UPDATE listener_sources SET cursor=MAX(cursor,?),gap=1,status=? WHERE id=? AND revision=?",
            (boundary, GAP_STATUS, source["id"], source["revision"]),
        ).rowcount
        if changed:
            sid = source["id"]
            previous = self.gap_record(sid) if source["gap"] else {}
            if previous.get("last") == source["polled_at"]:
                return
            record = {
                "last": source["polled_at"],
                "detected": time.time(),
                "count": previous.get("count", 0) + 1,
            }
            self.conn.execute(
                "INSERT OR REPLACE INTO service_meta(key,value) VALUES(?,?)",
                (f"listener.gap:{sid}", json.dumps(record)),
            )

    def advance(self, source: dict[str, Any], message_id: int, status: str) -> None:
        self.conn.execute(
            "UPDATE listener_sources SET cursor=?,status=? WHERE id=? AND revision=? AND cursor<?",
            (message_id, status, source["id"], source["revision"], message_id),
        )

    def finish(self, source: dict[str, Any]) -> None:
        if source.get("gap"):
            record = self.gap_record(source["id"])
            if record and "recovered" not in record:
                record["recovered"] = time.time()
                self.conn.execute(
                    "UPDATE service_meta SET value=? WHERE key=?",
                    (json.dumps(record), f"listener.gap:{source['id']}"),
                )
        self.conn.execute(
            "UPDATE listener_sources SET polled_at=?,next_retry=0,status=CASE WHEN gap=1 THEN ? ELSE '正常监听' END "
            "WHERE id=? AND revision=?",
            (time.time(), GAP_STATUS, source["id"], source["revision"]),
        )

    def fail(self, source: dict[str, Any], status: str, paused: bool) -> None:
        self.conn.execute(
            "UPDATE listener_sources SET status=?,enabled=CASE WHEN ? THEN 0 ELSE enabled END,next_retry=? "
            "WHERE id=? AND revision=? AND deleted=0",
            (status, int(paused), time.time() + 60, source["id"], source["revision"]),
        )
