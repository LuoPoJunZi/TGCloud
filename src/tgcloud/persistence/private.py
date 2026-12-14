"""Tighten owned SQLite files without replacing their contents or identity."""

from __future__ import annotations

import os
import stat
from pathlib import Path


def private_file(path: Path, *, create: bool = False) -> None:
    path = path.absolute()
    if path.resolve() != path:
        raise ValueError("私密文件路径经过链接；停止")
    info = None
    try:
        info = path.lstat()
    except FileNotFoundError:
        if not create:
            return
        flags = os.O_RDWR | os.O_CREAT | os.O_EXCL
    else:
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            raise ValueError("私密文件必须是独立常规文件")
        flags = os.O_RDWR
    descriptor = os.open(path, flags | getattr(os, "O_NOFOLLOW", 0), 0o600)
    try:
        current = os.fstat(descriptor)
        if (
            info is not None
            and (info.st_dev, info.st_ino) != (current.st_dev, current.st_ino)
            or not stat.S_ISREG(current.st_mode)
            or current.st_nlink != 1
            or os.name == "posix"
            and current.st_uid != os.geteuid()
        ):
            raise ValueError("私密文件归属不匹配；停止")
        if os.name == "posix":
            os.fchmod(descriptor, 0o600)
    finally:
        os.close(descriptor)


def private_sqlite(path: Path, *, create: bool = False) -> None:
    private_file(path)
    # SQLite derives new WAL/journal permissions from the main file. Tighten
    # existing sidecars before connecting; never unlink or checkpoint live data.
    for suffix in ("-wal", "-shm", "-journal"):
        private_file(path.with_name(path.name + suffix))
    if create:
        private_file(path, create=True)


def safe_private_path(path: Path, *, private: bool = False) -> None:
    """Validate that a managed persistence path resolves without symlinks and has safe ownership."""
    if not path.is_absolute() or path.resolve() != path or path.is_symlink():
        raise ValueError("本地管理路径经过链接或不是绝对路径")
    for parent in path.parents:
        if parent.is_symlink():
            raise ValueError("本地管理路径经过链接")
    if os.name != "posix":
        return
    uid = os.getuid()
    for item in (path, *path.parents):
        if not item.exists():
            continue
        info = item.stat()
        sticky = item != path and stat.S_ISDIR(info.st_mode) and info.st_uid == 0 and bool(info.st_mode & stat.S_ISVTX)
        if info.st_uid not in (0, uid) or (info.st_mode & 0o022 and not sticky):
            raise ValueError("本地管理路径的所有者/写入权限不安全")
    if private and path.exists():
        info = path.stat()
        if info.st_uid != uid or info.st_mode & 0o077:
            raise ValueError("本地管理目录必须为私有目录")
