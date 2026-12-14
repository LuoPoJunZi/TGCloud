"""Shared physical directory, ownership, resource validation, and scheduler primitives for Compose."""
from __future__ import annotations

import math
import re
import sqlite3
import stat
from contextlib import closing
from pathlib import Path

from tgcloud.compose.releases import ComposeError
from tgcloud.deployment.lifecycle import backup
from tgcloud.persistence.paths import database_path


def physical_directory(path: Path) -> None:
    if not path.is_absolute() or path.resolve() != path or path.is_symlink() or not path.is_dir():
        raise ComposeError("需要实际存在且不经过链接的绝对部署目录")
    info = path.stat()
    if info.st_uid != 0 or info.st_mode & 0o022:
        raise ComposeError("部署目录必须归 root 所有，且不允许其他用户写入")


def owned_file(path: Path, *, private: bool = False) -> bytes:
    if path.is_symlink() or path.resolve() != path or not path.is_file():
        raise ComposeError("必要的归属文件缺失或经过链接；停止")
    info = path.stat()
    if (info.st_uid != 0 or info.st_nlink != 1 or info.st_size > 128 * 1024
            or (stat.S_IMODE(info.st_mode) != 0o600 if private else bool(info.st_mode & 0o022))):
        raise ComposeError("归属文件的所有者、权限或大小不安全；停止")
    return path.read_bytes()


def validate_resources(config: dict[str, str]) -> None:
    memory = config.get("TGCLOUD_BOT_MEMORY_LIMIT", "0")
    if not re.fullmatch(r"0|[1-9][0-9]{0,7}[mMgG]", memory):
        raise ValueError("内存限制使用 0 或正整数加 M/G；0 表示不限制")
    if memory != "0":
        amount = int(memory[:-1]) * (1024 if memory[-1].lower() == "g" else 1)
        if amount < int(config.get("MEMORY_HARD_MIN_MB", "512")) + 256:
            raise ValueError("容器内存上限至少高于下载保护门槛 256MiB；请勿降低保护来迁就过小限制")
    pids = config.get("TGCLOUD_BOT_PIDS_LIMIT", "256")
    if not re.fullmatch(r"[1-9][0-9]{1,4}", pids) or not 32 <= int(pids) <= 65536:
        raise ValueError("Bot 进程数限制须为 32～65536")
    cpu = float(config.get("TGCLOUD_BOT_CPUS", "0"))
    if not math.isfinite(cpu) or not 0 <= cpu <= 1024:
        raise ValueError("CPU 配额须为 0～1024 的有限数字；0 表示不限制")


def scheduler_state(root: Path) -> tuple[bool, int]:
    path = database_path(root / "data", require_existing=True)
    with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=3)) as connection:
        row = connection.execute("SELECT value FROM service_meta WHERE key='paused'").fetchone()
    return bool(row and row[0] == "1"), backup.active_tasks(root)
