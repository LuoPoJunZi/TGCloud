"""Bounded read-only report endpoint. No raw logs, messages, names or env values."""
from __future__ import annotations

import json
import os
import platform
import shutil
import sqlite3
import time
from collections.abc import Mapping
from contextlib import closing
from pathlib import Path
from typing import Any

from tgcloud.monitoring import readiness
from tgcloud.persistence.paths import database_path
from tgcloud.version import VERSION

KINDS = {"authentication", "permission", "rate_limited", "server", "remote_conflict", "local_missing", "network", "source_access", "other"}


def collect(data_dir: Path, *, environment: Mapping[str, str] | None = None, started_at: float = 0) -> dict[str, Any]:
    environment = os.environ if environment is None else environment
    snapshot = readiness.read(data_dir, now=time.time(), started_at=started_at)
    report = {"schema": 1, "version": VERSION, "edition": environment.get("TGCLOUD_STORAGE_BACKEND", "unknown"),
              "python": platform.python_version(), "architecture": platform.machine(),
              "checks": snapshot["checks"], "listener": snapshot["listener"],
              "observations": snapshot["observations"], "failures": {},
              "admission": snapshot.get("admission"), "waiting": None,
              "transfers": snapshot.get("transfers"),
              "disk_free_bytes": None, "budget_bytes": None, "configuration": "incomplete",
              "logs": "未读取原始日志；仅统计任务中白名单错误分类（最近7天）"}
    if report["edition"] != "clouddrive2":
        report["edition"] = "unknown"
    required = ("TELEGRAM_API_ID", "TELEGRAM_API_HASH_B64", "BOT_TOKEN_B64", "ALLOWED_USER_ID")
    report["configuration"] = "present" if all(environment.get(key) for key in required) and all(
        environment.get(primary) or environment.get(legacy) for primary, legacy in (
            ("WEBDAV_URL_B64", "CD2_WEBDAV_URL_B64"), ("WEBDAV_USERNAME_B64", "CD2_WEBDAV_USERNAME_B64"),
            ("WEBDAV_PASSWORD_B64", "CD2_WEBDAV_PASSWORD_B64"))) else "incomplete"
    try:
        report["disk_free_bytes"] = min(shutil.disk_usage(environment.get(key, default)).free for key, default in (
            ("DATA_DIR", str(data_dir)), ("DOWNLOAD_DIR", "/downloads"), ("LOG_DIR", "/logs")))
        amount = float(environment.get("LOCAL_TEMP_BUDGET_GB", "20"))
        if 0 < amount < 2**30:
            report["budget_bytes"] = int(amount * 1024**3)
    except (OSError, ValueError, OverflowError):
        pass
    try:
        path = database_path(data_dir, require_existing=True)
    except (ValueError, OSError):
        report["failures"] = {"unchecked": 0}
        return report
    try:
        with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=2)) as connection:
            connection.execute("PRAGMA query_only=ON")
            # Bound SQLite work as well as output size on large installations.
            deadline = time.monotonic() + 2
            connection.set_progress_handler(lambda: int(time.monotonic() > deadline), 1000)
            rows = connection.execute(
                "SELECT failure_kind,COUNT(*) FROM tasks WHERE state IN "
                "('download_failed','upload_failed_retained','verification_failed_retained','upload_failed_released') "
                "AND updated_at>=? GROUP BY failure_kind", (time.time() - 7 * 86400,)).fetchall()
            for kind, count in rows:
                kind = kind if kind in KINDS else "other"
                report["failures"][kind] = report["failures"].get(kind, 0) + count
            admission = snapshot.get("admission") or {}
            chunk_wait = int(admission.get("chunk_wait_seconds") or 0)
            chunk_known_active = chunk_wait if "chunk_wait_seconds" in admission else 1
            rows = connection.execute(
                "SELECT CASE WHEN next_retry_at>? THEN 'retry' "
                "WHEN wait_reason='等待个人并发额度' THEN 'member' "
                "WHEN wait_reason LIKE '等待监听账号冷却%' THEN 'listener_cooldown' "
                "WHEN wait_reason LIKE '监听下载限速%' AND ? > 0 THEN 'listener_chunk' "
                "WHEN wait_reason LIKE '监听分块等待%' AND ? > 0 THEN 'listener_chunk' "
                "WHEN wait_reason LIKE '监听下载限速%' THEN 'listener_limit' "
                "WHEN wait_reason LIKE '等待监听账号%' THEN 'listener_account' "
                "WHEN wait_reason LIKE '已登记，等待进入监听调度%' THEN 'listener_buffer' "
                "WHEN wait_reason='流式任务等待共享上传窗口' THEN 'stream_slot' "
                "WHEN wait_reason='等待本地临时空间额度' THEN 'budget' "
                "WHEN wait_reason LIKE '等待真实磁盘空间%' THEN 'disk' "
                "WHEN (wait_reason IS NULL OR wait_reason='' OR (wait_reason LIKE '监听分块等待%' AND ? = 0)) AND ? IS NOT NULL THEN ? "
                "ELSE 'other' END AS kind,COUNT(*) "
                "FROM tasks WHERE state='queued' AND cancel_requested=0 GROUP BY kind",
                (
                    time.time(),
                    chunk_wait,
                    chunk_known_active,
                    chunk_known_active,
                    snapshot.get("queue_wait"),
                    snapshot.get("queue_wait"),
                ),
            ).fetchall()
            report["waiting"] = {kind: count for kind, count in rows}
    except sqlite3.Error:
        report["failures"] = {"unchecked": 0}
    return report


def main() -> int:
    try:
        import psutil
        print(json.dumps(collect(Path(os.environ.get("DATA_DIR", "/data")), started_at=psutil.Process(1).create_time())))
    except Exception:  # noqa: BLE001 - do not echo raw paths or tracebacks
        print('{"schema":0}')
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
