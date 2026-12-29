"""Root-owned offline manager endpoint; credentials are never part of this API."""
from __future__ import annotations

import json
import os
import sqlite3
import sys
import time
from contextlib import closing
from pathlib import Path
from typing import Any

from tgcloud.persistence import features, quotas, users
from tgcloud.persistence.migrations import SCHEMA_VERSION
from tgcloud.persistence.paths import database_path


def handle(connection: Any, admin: int, request: dict[str, Any]) -> dict[str, Any]:
    if type(request.get("admin_id")) is not int or request["admin_id"] != admin:
        raise ValueError("管理员身份不匹配")
    action = request.get("action")
    if action in {"queue-read", "queue-pause", "queue-resume"}:
        connection.execute("BEGIN IMMEDIATE")
        try:
            if action != "queue-read":
                now = time.time()
                connection.execute("INSERT INTO service_meta(key,value) VALUES('paused',?) "
                                   "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                                   ("1" if action == "queue-pause" else "0",))
                ctrl_row = connection.execute(
                    "SELECT value FROM service_meta WHERE key='schedule.controls'"
                ).fetchone()
                events: list[list[Any]] = []
                if ctrl_row:
                    try:
                        parsed = json.loads(ctrl_row[0])
                        if isinstance(parsed, list):
                            events = [
                                [name, stamp]
                                for name, stamp in parsed[-15:]
                                if name in ("手动暂停", "手动恢复", "网关保护暂停")
                                and type(stamp) is int
                                and 0 < stamp < 32503680000
                            ]
                    except (TypeError, ValueError):
                        events = []
                events.append(["手动暂停" if action == "queue-pause" else "手动恢复", int(now)])
                connection.execute(
                    "INSERT OR REPLACE INTO service_meta(key,value) VALUES('schedule.controls',?)",
                    (json.dumps(events),),
                )
            if action == "queue-resume":
                connection.execute(
                    "INSERT OR REPLACE INTO service_meta(key,value) VALUES('gateway.guard',?)",
                    (json.dumps({"resumed": time.time()}),),
                )
            row = connection.execute("SELECT value FROM service_meta WHERE key='paused'").fetchone()
            count = connection.execute("SELECT COUNT(*) FROM tasks WHERE state IN "
                                       "('reserved','downloading','streaming','uploading','verifying','finalizing','cleanup_pending')").fetchone()[0]
            connection.execute("COMMIT")
            return {"api": 1, "queue": {"paused": bool(row and row[0] == "1"), "active": count}}
        except BaseException:
            connection.execute("ROLLBACK")
            raise
    if action == "settings-read":
        return {"api": 1, "settings": features.read(connection)}
    if action == "settings-write":
        return {"api": 1, "settings": features.change(connection, request.get("revision"), request.get("updates"))}
    if action not in {"quota-read", "quota-write"}:
        raise ValueError("未知操作")
    user_id = users.user_id(request.get("user_id"))
    # Use the current existing grant, not a new parallel identity system.
    connection.execute("BEGIN IMMEDIATE")
    try:
        record = users.read(connection, admin)
        if user_id == admin or not any(member["id"] == user_id for member in record["users"]):
            raise ValueError("只能管理已登记的家庭成员配额；管理员不受本菜单限制")
        if action == "quota-write":
            if request.get("revision") != record["revision"]:
                raise ValueError("授权已变化，请刷新")
            before = quotas.limits(connection, user_id)
            if before != request.get("expected"):
                raise ValueError("配额已变化，请刷新")
            quotas.configure(connection, user_id, request.get("values"))
        value = quotas.usage(connection, user_id, time.time(), features.read(connection)["timezone"])
        connection.execute("COMMIT")
        return {"api": 1, "usage": value}
    except BaseException:
        connection.execute("ROLLBACK")
        raise


def main() -> int:
    try:
        admin = users.user_id(os.environ.get("ALLOWED_USER_ID", ""))
        path = database_path(Path(os.environ.get("DATA_DIR", "/data")), require_existing=True)
        if path.is_symlink() or not path.is_file() or path.resolve() != path.absolute():
            raise ValueError("数据库路径不安全")
        raw = sys.stdin.buffer.read(8193)
        if len(raw) > 8192:
            raise ValueError("请求过大")
        request = json.loads(raw)
        if not isinstance(request, dict):
            raise TypeError("请求格式无效")
        with closing(sqlite3.connect(path.as_uri() + "?mode=rw", uri=True, isolation_level=None, timeout=15)) as connection:
            connection.row_factory = sqlite3.Row
            if connection.execute("PRAGMA user_version").fetchone()[0] != SCHEMA_VERSION:
                raise ValueError("数据库版本不匹配；此端点不迁移数据库")
            result = handle(connection, admin, request)
        print(json.dumps(result, ensure_ascii=True))
        return 0
    except Exception:  # noqa: BLE001 - no private traceback or raw request output
        print("操作未完成；请刷新配置并核对 Bot 版本、权限和数据库。", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
