"""Open the independent, verified WebDAV manager from the selected main instance.

The main manager can be a partial bootstrap bundle. Never configure a route
using that bundle and only discover missing add-on resources after activation.
"""
from __future__ import annotations

import os
import shutil  # noqa: F401 - re-exported for test patches on entry.shutil
import subprocess  # noqa: F401 # nosec B404 - re-exported for test patches on entry.subprocess
from collections.abc import Callable
from pathlib import Path
from typing import Any

from tgcloud.addons.external_webdav import (
    config,
    releases,
    runtime_bundle,
)
from tgcloud.addons.external_webdav import (
    service as webdav_service,
)
from tgcloud.addons.external_webdav.runtime_bundle import (  # noqa: F401 - re-exported for compatibility
    COMMAND,
    HEADER,
    _check_ownership,
    _publication_lock,
    _publication_lock_path,
    _run,
    _safe_path,
    _stop,
    _verify_bundle,
    install_runtime_bundle,
    installed,
)
from tgcloud.deployment import configuration
from tgcloud.deployment.host import LocalSession
from tgcloud.deployment.profiles import PRODUCTS


def sync_installed_runtime(
    source: Path,
    target_version: str,
    log: Callable[[str], None],
    *,
    instance_dir: Path | None = None,
    allow_newer_installed: bool = False,
    launcher: Path = COMMAND,
    root: Path = config.ROOT,
) -> bool:
    return runtime_bundle.sync_installed_runtime(
        source,
        target_version,
        log,
        instance_dir=instance_dir,
        allow_newer_installed=allow_newer_installed,
        launcher=launcher,
        root=root,
        _installed_fn=installed,
        _lock_fn=_publication_lock,
        _install_bundle_fn=install_runtime_bundle,
    )


def open_menu(instance: Any, ui: Any, log: Callable[[str], None]) -> None:
    """Use the independent lifecycle; returning never resumes obsolete code."""
    if instance.product.key not in PRODUCTS or instance.present is not True:
        raise ValueError("请先安装并核验当前实例，再打开外部 WebDAV 管理。")
    configuration.checked_directory(str(instance.directory))
    if os.name == "posix" and os.geteuid() != 0:
        raise ValueError("外部 WebDAV 管理需要 Linux root 权限。")
    record_path = config.ROOT / instance.product.key / "config.json"
    if record_path.exists() or record_path.is_symlink():
        record = config.read_record(record_path)
        if record is None or record["edition"] != instance.product.key or record["instance_dir"] != str(instance.directory):
            raise ValueError("外部 WebDAV 记录与当前实例目录不一致；请先核对附加功能配置，不自动切换实例。")
    if not instance.source_digest:
        raise ValueError("外部 WebDAV 维护源码与当前实例来源不同；请用同一完整本地源码更新主实例后重试。")
    previous = installed()
    if previous is not None and releases.source_identity(previous)["source_sha256"] == instance.source_digest:
        _run(previous, instance, log)
        return
    source = Path(__file__).resolve().parents[4]
    identity = releases.source_identity(source)
    if identity["source_sha256"] != instance.source_digest:
        raise ValueError("外部 WebDAV 维护源码与当前实例来源不同；请用同一完整本地源码更新主实例后重试。")
    releases.supported(source)
    log("首次打开／更新只复制同源本地维护代码，不联网、不会自动启用文件访问。")
    if not ui.confirm("是否安装同源离线外部 WebDAV 维护代码并进入菜单？"):
        return
    service = webdav_service.Service(instance.product, LocalSession(log), log, ui)
    with service.locked():
        if installed() != previous:
            raise ValueError("确认期间外部 WebDAV 管理代码已变化；停止，请刷新。")
        current = service.record()
        if current is not None and current["instance_dir"] != str(instance.directory):
            raise ValueError("外部 WebDAV 记录与当前实例目录不一致；停止，不迁移。")
        current_instance, _ = service.preflight(str(instance.directory), require_running=False)
        if current_instance.source_digest != identity["source_sha256"]:
            raise ValueError("确认期间实例来源已变化；未切换维护代码。")
        metadata = {"schema": 1, "owner": releases.OWNER, "project": releases.PROJECT_ID,
                    "version": releases.core.source_version(source), "origin": identity}
        service.install_runtime(source, metadata)
    source = installed()
    if source is None:
        raise ValueError("安装后的外部 WebDAV 离线命令不可验证；未确认成功。")
    _run(source, instance, log)
