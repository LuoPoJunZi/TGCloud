"""Shared canonical path, ownership, and atomic-write primitives for host management."""
from __future__ import annotations

import os
import stat
import tempfile
from collections.abc import Callable
from pathlib import Path

MAX_FILE = 2 * 1024**2


def regular_bytes(
    path: Path, *, limit: int = MAX_FILE, verified_parents: set[Path] | None = None
) -> bytes:
    path = path.absolute()
    if path.resolve() != path or path.is_symlink():
        raise ValueError("源码或清单路径经过链接")
    checked_parents: list[Path] = []
    for parent in path.parents:
        if verified_parents is not None and parent in verified_parents:
            break
        if parent.is_symlink():
            raise ValueError("源码或清单路径经过链接")
        checked_parents.append(parent)
    if verified_parents is not None:
        verified_parents.update(checked_parents)
    before = path.lstat()
    if not stat.S_ISREG(before.st_mode) or before.st_nlink != 1 or before.st_size > limit:
        raise ValueError("源码或清单不是有界的普通独立文件")
    descriptor = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_BINARY", 0))
    try:
        opened = os.fstat(descriptor)

        def identity(value):
            # Windows stat/fstat expose different legacy ctime semantics; birthtime
            # identifies creation there. Linux keeps ctime to detect metadata races.
            changed = getattr(value, "st_birthtime_ns", value.st_ctime_ns) if os.name == "nt" else value.st_ctime_ns
            return value.st_dev, value.st_ino, value.st_size, value.st_mtime_ns, changed

        if identity(opened) != identity(before):
            raise ValueError("读取期间文件发生变化")
        with os.fdopen(descriptor, "rb", closefd=False) as stream:
            body = stream.read(limit + 1)
        if (len(body) > limit or identity(os.fstat(descriptor)) != identity(opened)
                or identity(path.lstat()) != identity(opened) or path.resolve() != path):
            raise ValueError("读取期间文件发生变化")
        return body
    finally:
        os.close(descriptor)


def ensure_canonical_path(
    path: Path,
    *,
    link_error: str = "受管路径经过符号链接或不是规范绝对位置。",
    parent_error: str | None = None,
    require_regular_or_dir: bool = False,
    type_error: str = "受管文件类型不安全。",
    verified_parents: set[Path] | None = None,
) -> None:
    if not path.is_absolute() or path.resolve() != path or path.is_symlink():
        raise ValueError(link_error)
    checked_parents: list[Path] = []
    for parent in path.parents:
        if verified_parents is not None and parent in verified_parents:
            break
        if parent.is_symlink():
            raise ValueError(parent_error or link_error)
        checked_parents.append(parent)
    if verified_parents is not None:
        verified_parents.update(checked_parents)
    if require_regular_or_dir and path.exists() and not (path.is_file() or path.is_dir()):
        raise ValueError(type_error)


def ensure_safe_managed_path(
    path: Path,
    *,
    private: bool = False,
    allowed_uids: tuple[int, ...] = (0,),
    allow_sticky_root_ancestors: bool = True,
    sticky_paths: tuple[Path, ...] | None = None,
    link_error: str = "受管路径经过符号链接或不是规范绝对位置。",
    parent_link_error: str | None = None,
    owner_error: str = "受管路径的所有者/写入权限不安全",
    private_error: str | None = None,
    writable_error: str | None = None,
) -> None:
    ensure_canonical_path(path, link_error=link_error, parent_error=parent_link_error)
    if os.name != "posix":
        return
    for item in (path, *path.parents):
        if not item.exists():
            continue
        info = item.stat()
        sticky_ancestor = (
            allow_sticky_root_ancestors
            and item != path
            and stat.S_ISDIR(info.st_mode)
            and info.st_uid == 0
            and bool(info.st_mode & stat.S_ISVTX)
            and (sticky_paths is None or item in sticky_paths)
        )
        if info.st_uid not in allowed_uids:
            raise ValueError(owner_error)
        if info.st_mode & 0o022 and not sticky_ancestor:
            raise ValueError(writable_error or owner_error)
    if private and path.exists():
        info = path.stat()
        if info.st_uid not in allowed_uids or info.st_mode & 0o077:
            raise ValueError(private_error or owner_error)


def atomic_write_bytes(
    path: Path,
    data: bytes,
    *,
    mode: int = 0o600,
    gid: int | None = None,
    chown: Callable[[Path], None] | None = None,
    create_parent_mode: int = 0o700,
    prefix: str = ".tgcloud-",
    fsync_dir: bool = True,
) -> None:
    ensure_canonical_path(path, require_regular_or_dir=True)
    path.parent.mkdir(mode=create_parent_mode, parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=path.parent, prefix=prefix, delete=False) as handle:
        temporary = Path(handle.name)
        try:
            os.chmod(temporary, mode)
            if gid is not None:
                owner_fn = chown if chown is not None else getattr(os, "chown", None)
                if owner_fn is not None:
                    owner_fn(temporary, 0, gid)
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        except BaseException:
            temporary.unlink(missing_ok=True)
            raise
    try:
        os.replace(temporary, path)
        if fsync_dir and os.name == "posix":
            descriptor = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
            try:
                os.fsync(descriptor)
            finally:
                os.close(descriptor)
    finally:
        temporary.unlink(missing_ok=True)
