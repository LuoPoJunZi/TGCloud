"""Install an immutable, host-only offline manager without copying instance data."""
from __future__ import annotations

import hashlib
import json
import logging
import os
import platform
import re
import runpy
import shlex
import stat
import subprocess  # nosec B404
import sys
from collections.abc import Callable
from pathlib import Path
from typing import Any

ROOT = Path("/opt/tgcloud-cli")
COMMAND = Path("/usr/local/bin/tgcloud")
LOCK_ROOT = Path("/opt/tgcloud-cli-locks")
HEADER = "#!/bin/sh\n# CloudDrive2 standalone manager managed v1\n"

HOST_CLI = "tgcloud-host"
HOST_CLI_LIMIT = 8 * 1024 * 1024
_ADDON_SYNC_CALLBACK = None


def register_addon_sync(callback: Callable[..., bool] | None) -> None:
    """Register the add-on runtime synchronization callback from the CLI composition root."""
    global _ADDON_SYNC_CALLBACK
    _ADDON_SYNC_CALLBACK = callback


def packaged_host_cli(source: Path) -> tuple[str, bytes] | None:
    """Read only the optional executable for this standalone install's architecture."""
    machine = {"x86_64": ("amd64", 62), "aarch64": ("arm64", 183)}.get(platform.machine())
    if sys.platform != "linux" or machine is None:
        return None
    arch, elf_machine = machine
    name = f"hostcli/bin/linux-{arch}/{HOST_CLI}"
    candidate = source / name
    if not candidate.exists() and not candidate.is_symlink():
        return None
    from tgcloud.deployment.path_guard import regular_bytes
    try:
        body = regular_bytes(candidate, limit=HOST_CLI_LIMIT)
    except (ValueError, OSError):
        logging.getLogger("tgcloud.deployment.runtime").warning(
            "随包 Go 宿主工具校验未通过（超限、链接或不可读），已回退 Python 实现：%s", name
        )
        return None
    if body[:6] != b"\x7fELF\x02\x01" or body[18:20] != elf_machine.to_bytes(2, "little"):
        logging.getLogger("tgcloud.deployment.runtime").warning(
            "随包 Go 宿主工具 ELF 头或架构不匹配，已回退 Python 实现：%s", name
        )
        return None
    return name, body


def lifecycle_lock() -> Any:
    """Serialize confirmed manager installation with last-instance cleanup."""
    from tgcloud.deployment.host import edition_lock
    return edition_lock(LOCK_ROOT / "manager-lifecycle.lock")


def publication_lock_path(root: Path) -> Path:
    # Locks live outside the removable runtime: never unlink a locked inode.
    return LOCK_ROOT / "manager-code.lock" if root == ROOT else root.parent / (root.name + "-code.lock")


def publication_lock(root: Path) -> Any:
    from tgcloud.deployment.host import edition_lock
    return edition_lock(publication_lock_path(root))


def safe_path(
    path: Path, *, private: bool = False, verified_parents: set[Path] | None = None
) -> None:
    # runtime.py is executed directly via `python3 -I -S -B` before src/ is added
    # to sys.path; keep path verification stdlib-only so bootstrap verify() works.
    if not path.is_absolute() or path.resolve() != path or path.is_symlink():
        raise ValueError("本地管理路径经过链接或不是绝对路径")
    checked_parents: list[Path] = []
    for parent in path.parents:
        if verified_parents is not None and parent in verified_parents:
            break
        if parent.is_symlink():
            raise ValueError("本地管理路径经过链接")
        checked_parents.append(parent)
    if os.name != "posix":
        if verified_parents is not None:
            verified_parents.update(checked_parents)
        return
    uid = os.getuid()
    for item in (path, *path.parents):
        if item != path and verified_parents is not None and item in verified_parents:
            break
        if not item.exists():
            continue
        info = item.stat()
        sticky = item != path and stat.S_ISDIR(info.st_mode) and info.st_uid == 0 and bool(info.st_mode & stat.S_ISVTX)
        if info.st_uid not in (0, uid) or (info.st_mode & 0o022 and not sticky):
            raise ValueError("本地管理路径的所有者/写入权限不安全")
    if verified_parents is not None:
        verified_parents.update(checked_parents)
    if private and path.exists():
        info = path.stat()
        if info.st_uid != uid or info.st_mode & 0o077:
            raise ValueError("本地管理目录必须为私有目录")


def file_names(source: Path) -> tuple[str, ...]:
    names = ["scripts/run_source.py", "src/tgcloud/__init__.py", "src/tgcloud/version.py", "src/tgcloud/config.py"]
    # Old installed manager bundles remain verifiable under their original
    # layout. New commands explicitly require these stdlib-only shared helpers.
    if ((source / "src/tgcloud/deployment/lifecycle/backup.py").is_file()
            or (source / "src/tgcloud/deployment/backup.py").is_file()
            or (source / "src/tgcloud/cli/naming.py").is_file()):
        names.extend("src/tgcloud/" + name for name in (
            "persistence/__init__.py", "persistence/backup.py", "persistence/bundle.py",
            "domain/__init__.py", "domain/naming.py"))
    # Explicit optional helper preserves verification of historical bundles.
    if (source / "src/tgcloud/persistence/paths.py").is_file():
        names.append("src/tgcloud/persistence/paths.py")
    if (source / "src/tgcloud/domain/readiness_schema.py").is_file():
        names.append("src/tgcloud/domain/readiness_schema.py")
    for directory in ("cli", "deployment", "addons"):
        names.extend(p.relative_to(source).as_posix() for p in (source / "src/tgcloud" / directory).rglob("*.py"))
    if (source / "packaging/external-webdav.json").is_file():
        names.append("packaging/external-webdav.json")
    # Preserve verification of historical installed manager bundles containing Compose.
    if (source / "src/tgcloud/compose/management.py").is_file():
        names.extend(p.relative_to(source).as_posix() for p in (source / "src/tgcloud/compose").rglob("*.py"))
        names.extend(("packaging/compose/docker-compose.clouddrive2.yml", "packaging/compose-https.sh"))
    selected = tuple(sorted(set(names)))
    if "src/tgcloud/cli/management.py" not in selected:
        raise ValueError("此代码来源尚不支持 tgcloud 管理菜单")
    return selected


def files(source: Path) -> dict[str, bytes]:
    result = {}
    for name in file_names(source):
        path = source / name
        if path.is_symlink() or path.resolve() != path.absolute() or not path.is_file() or path.stat().st_size > 2 * 1024 * 1024:
            raise ValueError("本地维护源码缺失、过大或经过链接")
        result[name] = path.read_bytes()
    return result


def verify(bundle: Path) -> dict:
    verified_parents: set[Path] = set()
    safe_path(bundle, private=True, verified_parents=verified_parents)
    marker = bundle / "installation.json"
    safe_path(marker, verified_parents=verified_parents)
    if not marker.is_file() or marker.stat().st_size > 128 * 1024:
        raise ValueError("本地管理运行清单缺失/过大")
    data = json.loads(marker.read_text(encoding="utf-8"))
    if not isinstance(data, dict) or data.get("schema") != 1 or data.get("owner") != "tgcloud.cli" or not isinstance(data.get("files"), dict):
        raise ValueError("本地管理运行清单不受支持")
    origin = data.get("origin", {})
    if (not isinstance(origin, dict) or set(origin) != {"kind", "project", "source_sha256"}
            or origin.get("kind") != "local-source" or origin.get("project") != "tgcloud"
            or not isinstance(origin.get("source_sha256"), str)
            or not re.fullmatch(r"[a-f0-9]{64}", origin["source_sha256"])):
        raise ValueError("本地管理来源不属于此独立项目；不接管旧工具")
    actual = files(bundle)
    hashes = {name: hashlib.sha256(body).hexdigest() for name, body in actual.items()}
    if hashes != data["files"]:
        raise ValueError("本地管理源码与安装清单不一致；停止，不执行未知代码")
    expected = {*actual, "installation.json"}
    if "host_cli_sha256" in data:
        if not isinstance(data["host_cli_sha256"], str) or not re.fullmatch(r"[a-f0-9]{64}", data["host_cli_sha256"]):
            raise ValueError("本地 Go 管理工具清单无效")
        expected.add(HOST_CLI)
    for path in bundle.rglob("*"):
        if path == bundle / HOST_CLI and HOST_CLI in expected:
            # The optional executable is verified separately so its loss or
            # corruption cannot disable the Python management entry.
            continue
        safe_path(path, verified_parents=verified_parents)
        if path.is_file() and path.relative_to(bundle).as_posix() not in expected:
            raise ValueError("本地管理目录含未知文件")
        if not path.is_file() and not path.is_dir():
            raise ValueError("本地管理目录含特殊文件")
    return data


def verified_host_cli(bundle: Path, expected: str) -> Path | None:
    executable = bundle / HOST_CLI
    try:
        safe_path(executable, private=True)
        if not executable.is_file() or executable.stat().st_size > HOST_CLI_LIMIT or not os.access(executable, os.X_OK):
            return None
        if hashlib.sha256(executable.read_bytes()).hexdigest() == expected:
            return executable
    except (ValueError, OSError):
        pass
    return None


def installed_host_cli() -> Path | None:
    try:
        bundle = launcher_bundle(ROOT, COMMAND)
        expected = verify(bundle).get("host_cli_sha256")
        return verified_host_cli(bundle, expected) if expected is not None else None
    except (ValueError, OSError):
        return None


def launcher(bundle: Path) -> str:
    return HEADER + "exec python3 -B " + shlex.quote(str(bundle / "src/tgcloud/deployment/runtime.py")) + ' "$@"\n'


def launcher_bundle(root: Path, command: Path) -> Path:
    safe_path(command)
    if not command.is_file() or command.stat().st_size > 4096:
        raise ValueError("tgcloud 命令已被其他程序占用")
    text = command.read_text(encoding="utf-8")
    match = re.fullmatch(re.escape(HEADER) + r'exec python3 -B (.+) "\$@"\n', text)
    args = shlex.split(match[1]) if match else []
    if len(args) != 1:
        raise ValueError("tgcloud 命令不属于本项目；不会覆盖")
    entry = Path(args[0])
    if len(entry.parents) < 4:
        raise ValueError("tgcloud 命令的运行路径不符合受管布局")
    bundle = entry.parents[3]
    if (bundle.parent != root / "runtime" or not re.fullmatch(r"[a-f0-9]{64}", bundle.name)
            or entry != bundle / "src/tgcloud/deployment/runtime.py" or text != launcher(bundle)):
        raise ValueError("tgcloud 命令的运行路径不符合受管布局")
    return bundle


def check_destination(*, root: Path = ROOT, command: Path = COMMAND) -> dict | None:
    """Read-only collision check, called before confirming installation."""
    safe_path(root, private=True)
    safe_path(command)
    if root.exists():
        if not root.is_dir() or any(p.name not in {"runtime", "install.lock"} for p in root.iterdir()):
            raise ValueError("本地管理目录含不明资源；不会覆盖")
        if not (root / "runtime").is_dir():
            raise ValueError("本地管理目录不是完整的受管目录")
    if command.exists():
        return verify(launcher_bundle(root, command))
    return None


def probe_bundle(bundle: Path, marker: dict, target: str) -> dict:
    from tgcloud.deployment.releases import source_version

    result = {"version": "", "matches": False, "state": "failed", "commands": {}}
    entry = bundle / "src/tgcloud/deployment/runtime.py"
    try:
        version = source_version(bundle)
        if version != marker.get("version"):
            return result
        result.update(version=version, matches=version == target)
        for name, args in (("version", ["--version"]), ("listen", ["listen", "--help"])):
            # Verified private code with fixed, read-only arguments.
            probe = subprocess.run(  # nosec B603
                [sys.executable, "-I", "-S", "-B", "-X", "utf8", str(entry), *args],
                capture_output=True, text=True, encoding="utf-8", timeout=20, check=False,
            )
            valid = probe.returncode == 0 and (
                probe.stdout.strip() == "TGCloud CLI v" + version if name == "version"
                else "--edition" in probe.stdout and all(x in probe.stdout for x in ("login", "status", "disable"))
            )
            result["commands"][name] = "ok" if valid else "failed"
        if result["matches"] and all(x == "ok" for x in result["commands"].values()):
            result["state"] = "ok"
    except (ValueError, OSError, RuntimeError, subprocess.TimeoutExpired):
        result["state"] = "failed"
    return result


def installed_status(target: str, *, root: Path | None = None, command: Path | None = None) -> dict:
    """Read only: verify active launcher, static version and offline help capabilities."""
    root, command = root or ROOT, command or COMMAND
    result = {"version": "", "matches": False, "state": "missing", "commands": {}}
    try:
        marker = check_destination(root=root, command=command)
        if marker is not None:
            return probe_bundle(launcher_bundle(root, command), marker, target)
    except (ValueError, OSError, RuntimeError):
        result["state"] = "failed"
    return result


def sync_installed_addons(source: Path, release: Any, log: Callable[[str], None], *, instance_dir: Path | None = None) -> bool:
    """Sync already-installed optional host add-ons after main/base verification."""
    if _ADDON_SYNC_CALLBACK is None:
        return False
    return _ADDON_SYNC_CALLBACK(
        source, release.version, log, instance_dir=instance_dir, allow_newer_installed=True,
    )


def remove(*, root: Path = ROOT, command: Path = COMMAND) -> bool:
    """Remove only completely verified host code; caller holds lifecycle/dependency locks."""
    if not any(path.exists() or path.is_symlink() for path in (root, command)):
        return False
    with publication_lock(root):
        check_destination(root=root, command=command)
        if not root.is_dir():
            raise ValueError("命令缺少受管代码目录，不猜测归属删除")
        for bundle in (root / "runtime").iterdir():
            if not bundle.is_dir() or not re.fullmatch(r"[0-9a-f]{64}", bundle.name):
                raise ValueError("本地管理目录有未知资源，停止清理")
            verify(bundle)
        old_lock = root / "install.lock"
        if old_lock.exists() or old_lock.is_symlink():
            safe_path(old_lock, private=True)
            if not old_lock.is_file() or old_lock.stat().st_size:
                raise ValueError("旧管理锁文件身份不明，停止清理")
        paths = list(root.rglob("*"))
        for path in paths:
            safe_path(path)
            if not path.is_file() and not path.is_dir():
                raise ValueError("本地管理目录含特殊文件，停止清理")
        # All targets are enumerated, canonical, private and hash-verified.
        # Do not recursively delete an inferred path or any parent of this root.
        if command.exists():
            command.unlink()
        for path in paths:
            if path.is_file():
                path.unlink()
        for path in sorted((p for p in paths if p.is_dir()), key=lambda p: len(p.parts), reverse=True):
            path.rmdir()
        root.rmdir()
        return True


def run() -> int:
    """Validate the private bundle before importing the command dispatcher."""
    try:
        source = Path(__file__).resolve().parents[3]
        verify(source)
    except (ValueError, OSError):
        print("本地管理源码完整性/归属检查失败；未启动菜单，请核对后重新安装可信向导。", file=sys.stderr)
        return 1
    runpy.run_path(str(source / "scripts/run_source.py"), run_name="__main__")
    return 0


if __name__ == "__main__":
    raise SystemExit(run())
