"""Confirmed Compose upgrade and removal, fenced by physical ownership checks."""
from __future__ import annotations

import json
import os
import re
import secrets
import shlex
import stat
import tempfile
import time
from copy import copy
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from tgcloud.addons.external_webdav import config as webdav_config
from tgcloud.compose import access, https, releases, runtime
from tgcloud.compose.fs import (
    owned_file,
    scheduler_state,
)
from tgcloud.compose.https import atomic_private, configure_managed
from tgcloud.deployment.host import edition_lock
from tgcloud.deployment.lifecycle import backup
from tgcloud.deployment.releases import version_tuple
from tgcloud.deployment.ui import choose
from tgcloud.deployment.ui.presentation import numbered_menu

JOURNAL = ".compose-upgrade.json"
OWNER = "tgcloud.compose.upgrade"


def public_files(root: Path) -> dict[str, bytes]:
    """Validate the exact public set without traversing private runtime data."""
    runtime.metadata(root, expected_version=None)
    return releases.public_files(root)


def write_public(root: Path, values: dict[str, bytes]) -> None:
    for name, body in values.items():
        target = root / name
        if target.resolve() != target or target.is_symlink():
            raise ValueError("部署资源路径发生变化")
        target.parent.mkdir(parents=True, mode=0o755, exist_ok=True)
        if target.exists():
            owned_file(target)
        staged = target.with_name("." + target.name + "-" + secrets.token_hex(16))
        runtime.write_exclusive(staged, body)
        try:
            staged.chmod(0o755 if name in {"https.sh", "manage.sh"} else 0o644)
            os.replace(staged, target)
        finally:
            staged.unlink(missing_ok=True)


def switch_public(root: Path, previous: dict[str, bytes], candidate: dict[str, bytes]) -> None:
    write_public(root, candidate)
    for name in previous.keys() - candidate.keys():
        target = root / name
        if owned_file(target) != previous[name]:
            raise ValueError("旧工具发生变化，拒绝清理")
        target.unlink()
    parents = {parent for name in previous.keys() - candidate.keys()
               for parent in (root / name).parents if any(parent.is_relative_to(root / tree) for tree in releases.PUBLIC_DIRS)}
    for parent in sorted(parents, key=lambda path: len(path.parts), reverse=True):
        if parent.exists() and not any(parent.iterdir()):
            parent.rmdir()


def wait_for_bot(manager: Any, version: str) -> dict[str, Any]:
    deadline = time.monotonic() + 90
    while time.monotonic() < deadline:
        code, output = manager.session.run("docker exec " + manager.product.bot_container
                                          + " python -B -m tgcloud.monitoring.readiness", timeout=15)
        try:
            value = json.loads(output)
            if (code == 0 and value.get("version") == version and value.get("schema") == 1
                    and value.get("checks", {}).get("heartbeat") == "ok"
                    and value["checks"].get("telegram") == "ok"):
                return value
        except (ValueError, KeyError, TypeError):
            pass
        time.sleep(2)
    raise RuntimeError("新 Bot 基础检查尚未通过；不标记升级成功")


def first_start_https(manager: Any, instance: Any, plan: dict[str, Any]) -> bool:
    with runtime.operation_lock(manager.root):
        manager.recheck(instance)
        if access.read_access(manager.root, manager.product.key) != plan:
            raise ValueError("管理入口方案已变化，请重新进入首次部署")
        proxy = manager.proxy()
        report = proxy.inspect_status()
        if report.state == "healthy" and report.domain == plan["domain"]:
            manager.log("已核验现有 HTTPS 入口。")
            return True
        report = configure_managed(manager.core, proxy, manager.ui, plan, first_setup=True)
        return report is not None and report.state == "healthy" and report.domain == plan["domain"]


def start_initial(manager: Any, instance: Any, *, plan: dict[str, Any] | None = None) -> None:
    prompt = "启动当前 Compose 网关？不重新初始化配置"
    if plan is not None:
        if not instance.bot_pending_start:
            raise ValueError("Bot 已完成首次启动，请返回主菜单查看状态")
        manager.log("首次部署将启动网关并配置 https://" + plan["domain"] + "。\n"
                    "完成云存储挂载和 WebDAV 配置后，再确认启动 Bot。")
        prompt = "启动当前 Compose 网关并继续配置 HTTPS？"
    else:
        manager.log("将先启动当前网关。请在管理页挂载存储并创建专用 WebDAV 账号，再启动 Bot。")
    if not manager.ui.confirm(prompt):
        return
    lock_path = Path("/opt/tgcloud-cli-locks") / (manager.product.key + ".lock")
    with edition_lock(lock_path):
        manager.recheck(instance)
        manager.checked_run(manager.compose_command("up", "-d", manager.product.key), timeout=180)
        if plan is not None and instance.container_ids[0] is None:
            manager.checked_run(manager.compose_command(
                "create", "--no-build", "--pull", "never", "--no-recreate", manager.product.bot_service,
            ), timeout=180)
    manager.log("网关已启动。管理端口：" + str(manager.product.management_port))
    prepared = None
    if plan is not None:
        prepared = manager.discover()
        if not prepared.bot_pending_start:
            raise ValueError("Bot 状态已变化，请返回主菜单查看状态")
        retry = "Bot 仍待启动。可从「5. 实例维护备份 → 1. 实例安装升级」继续首次部署。"
        try:
            ready = first_start_https(manager, prepared, plan)
        except (ValueError, RuntimeError, OSError):
            manager.log("HTTPS 配置未完成。" + retry)
            raise
        if not ready:
            manager.log("HTTPS 配置未完成。" + retry)
            return
        manager.log("请打开 https://" + plan["domain"] + "，挂载云存储并配置专用 WebDAV 账号。")
    if manager.ui.confirm("已在后台完成挂载和专用账号配置，现在启动 Bot？"):
        current = prepared if prepared is not None else manager.discover()
        with edition_lock(lock_path):
            checked = manager.recheck(current)
            if plan is not None and not checked.bot_pending_start:
                raise ValueError("Bot 状态已变化，请返回主菜单查看状态")
            manager.checked_run(manager.compose_command("up", "-d", "--no-build", "--pull", "never", manager.product.bot_service), timeout=180)
        manager.log("Bot 已启动；请查看业务就绪、WebDAV 验收并实际转存一个小文件。")


def _create_stopped_bot(manager: Any) -> None:
    manager.checked_run(manager.compose_command(
        "up", "--no-start", "--no-deps", "--no-build", "--pull", "never", "--force-recreate", manager.product.bot_service,
    ), timeout=180)


def recreate_stopped_bot(manager: Any, instance: Any, expected_id: str) -> None:
    if (owned_file(manager.root / ".env", private=True) != instance.raw_config
            or backup.container(manager.session, manager.product.bot_container) != {"id": expected_id, "running": False}):
        raise ValueError("Bot 身份、运行状态或配置已变化；停止重建")
    _create_stopped_bot(manager)


def _observed_storage_rollback_id(manager: Any, instance: Any, expected_storage_id: str | None, storage_restarted: bool) -> str | None:
    """Track storage container ID changes when candidate Compose already ran."""
    if not storage_restarted or expected_storage_id != instance.container_ids[1]:
        return expected_storage_id
    observed = backup.container(manager.session, manager.product.storage_container)
    observed_id = observed["id"] if observed else None
    if observed_id == expected_storage_id:
        return expected_storage_id
    if observed is not None:
        containers = manager.core.validate(loopback=False, require_running=False, allow_missing=True)
        if containers.get(manager.product.storage_container, {}).get("id") != observed_id:
            raise ValueError("新版网关身份无法核实；停止自动恢复")
    return observed_id


def _stopped_bot_rollback_target(manager: Any, instance: Any, expected_storage_id: str | None, candidate_id: str | None, states: dict[str, Any]) -> Any:
    """Verify whether a stopped Bot upgrade left a safe candidate or empty slot."""
    observed = backup.container(manager.session, manager.product.bot_container)
    if observed is None:
        if owned_file(manager.root / ".env", private=True) != instance.raw_config:
            raise ValueError("Bot 身份、运行状态或配置已变化；停止重建")
        containers = manager.core.validate(loopback=False, require_running=False, allow_missing=True)
        if (manager.product.bot_container in containers
                or containers.get(manager.product.storage_container, {}).get("id") != expected_storage_id):
            raise ValueError("新版 Bot 或网关身份无法核实；停止自动恢复")
        return None, True
    if observed != states[manager.product.bot_container]:
        containers = manager.core.validate(loopback=False, require_running=False, allow_missing=expected_storage_id is None)
        bot = containers[manager.product.bot_container]
        if (bot["running"] or bot["status"] != "created" or bot["image_id"] != candidate_id
                or bot["id"] != observed["id"]
                or containers.get(manager.product.storage_container, {}).get("id") != expected_storage_id):
            raise ValueError("新版 Bot 或网关身份无法核实；停止自动恢复")
        return bot["id"], False
    return None, False


@dataclass
class _UpgradeProgress:
    active_storage_id: str | None
    started_new_bot: bool = False
    recreating_stopped: bool = False
    promoted: bool = False
    storage_restarted: bool = False


def _check_upgrade_journal(marker: Path) -> None:
    if marker.exists() or marker.is_symlink():
        record = json.loads(owned_file(marker, private=True))
        if record.get("owner") != OWNER or record.get("phase") not in {"completed", "rolled-back"}:
            raise ValueError("上次升级尚未核实；保留快照与升级记录，先人工核对")


def _activate_upgrade_release(
    manager: Any,
    current: Any,
    states: dict[str, Any],
    previous: dict[str, Any],
    target: dict[str, Any],
    candidate_id: str,
    info: dict[str, Any],
    parent: Path,
    marker: Path,
    receipt: dict[str, Any],
    progress: _UpgradeProgress,
) -> None:
    if states[manager.product.bot_container]["running"]:
        manager.checked_run("docker stop -t 45 " + shlex.quote(states[manager.product.bot_container]["id"]), timeout=90)
    archive = backup.create(current, manager.session, parent)
    receipt.update(phase="backed-up", backup=str(archive))
    atomic_private(marker, receipt)
    manager.recheck(current)
    if states[manager.product.storage_container]["running"]:
        manager.checked_run("docker stop -t 45 " + shlex.quote(states[manager.product.storage_container]["id"]), timeout=90)
    progress.promoted = True
    switch_public(manager.root, previous, target)
    receipt["phase"] = "activated-files"
    atomic_private(marker, receipt)
    if states[manager.product.storage_container]["running"]:
        progress.storage_restarted = True
        manager.checked_run(manager.compose_command("up", "-d", manager.product.key), timeout=180)
        restarted_storage = backup.container(manager.session, manager.product.storage_container)
        progress.active_storage_id = restarted_storage["id"] if restarted_storage else None
    if states[manager.product.bot_container]["running"]:
        # Once new code can migrate/write SQLite, never restore an
        # old DB automatically or start old code against new schema.
        progress.started_new_bot = True
        manager.checked_run(manager.compose_command("up", "-d", "--no-build", "--pull", "never", manager.product.bot_service), timeout=180)
        wait_for_bot(manager, info["version"])
    else:
        progress.recreating_stopped = True
        recreate_stopped_bot(manager, current, current.container_ids[0])
    containers = manager.core.validate(loopback=False, require_running=states[manager.product.storage_container]["running"])
    if progress.recreating_stopped:
        bot = containers[manager.product.bot_container]
        if bot["running"] or bot["status"] != "created" or bot["image_id"] != candidate_id:
            raise ValueError("新版 Bot 镜像或未启动状态未通过核验")
    receipt["phase"] = "completed"
    atomic_private(marker, receipt)


def _rollback_pre_start_upgrade(
    manager: Any,
    instance: Any,
    states: dict[str, Any],
    previous: dict[str, Any],
    target: dict[str, Any],
    candidate_id: str,
    marker: Path,
    receipt: dict[str, Any],
    progress: _UpgradeProgress,
) -> None:
    try:
        expected_storage_id = _observed_storage_rollback_id(
            manager, instance, progress.active_storage_id, progress.storage_restarted,
        )
        replacement, missing_bot = (
            _stopped_bot_rollback_target(manager, instance, expected_storage_id, candidate_id, states)
            if progress.recreating_stopped else (None, False)
        )
        if progress.promoted:
            switch_public(manager.root, target, previous)
        # Do not restart through changed credentials, labels,
        # mounts or containers, even on the rollback path.
        expected = instance
        if replacement or missing_bot:
            if replacement:
                recreate_stopped_bot(manager, instance, replacement)
            else:
                if (owned_file(manager.root / ".env", private=True) != instance.raw_config
                        or backup.container(manager.session, manager.product.bot_container) is not None):
                    raise ValueError("Bot 身份、运行状态或配置已变化；停止重建")
                _create_stopped_bot(manager)
            restored_bot = backup.container(manager.session, manager.product.bot_container)
            if not restored_bot or restored_bot["running"]:
                raise ValueError("原 Bot 未保持停止状态")
            expected = copy(instance)
            expected.container_ids = (restored_bot["id"], expected_storage_id)
        elif expected_storage_id != instance.container_ids[1]:
            expected = copy(instance)
            expected.container_ids = (instance.container_ids[0], expected_storage_id)
        manager.recheck(expected)
        for service, name in ((manager.product.key, manager.product.storage_container),
                              (manager.product.bot_service, manager.product.bot_container)):
            if states[name]["running"]:
                manager.checked_run(manager.compose_command("up", "-d", service), timeout=180)
        restored = manager.core.validate(loopback=False, require_running=False)
        if any(restored.get(name, {}).get("running") != state["running"] for name, state in states.items()):
            raise ValueError("原服务运行状态尚未恢复")
        receipt["phase"] = "rolled-back"
        atomic_private(marker, receipt)
        manager.log("新 Bot 启动前失败，原部署文件与服务已恢复；数据库未被替换。")
    except (Exception, KeyboardInterrupt):  # noqa: BLE001 - report uncertain rollback without replay
        manager.log("原服务恢复尚未确认；保留升级记录和快照，不自动重复操作。")


def _handle_post_start_upgrade_failure(manager: Any, marker: Path, receipt: dict[str, Any]) -> None:
    receipt["phase"] = "needs-review"
    atomic_private(marker, receipt)
    try:
        manager.core.validate(loopback=False, require_running=False)
        manager.checked_run(manager.compose_command("stop", manager.product.bot_service), timeout=90)
    except (Exception, KeyboardInterrupt):  # noqa: BLE001 - leave the journal for manual inspection
        manager.log("新 Bot 停止状态未确认，请立即核对容器状态。")
    manager.log("新 Bot 已启动过，保留新数据库和快照；不自动覆盖数据或启动旧程序，请按回退文档处理。")


def upgrade(manager: Any, instance: Any) -> None:
    if instance.container_ids[0] is None or getattr(instance, "bot_pending_start", False):
        return start_initial(manager, instance)
    marker = manager.root / JOURNAL
    _check_upgrade_journal(marker)
    manager.log("只更新当前 Compose 实例；先备份，保留 .env、Session、数据库、下载和网关数据。")
    source_path = Path(manager.ui.ask("本地完整源码或 Compose 包绝对目录（不会联网下载）"))
    with tempfile.TemporaryDirectory(prefix="tgcloud-compose-local-") as directory:
        candidate = releases.candidate(source_path, Path(directory).resolve() / "candidate")
        info = runtime.metadata(candidate, expected_version=None)
        if version_tuple(info["version"]) < version_tuple(instance.version):
            raise ValueError("拒绝自动降级；数据库回退必须匹配备份与旧程序")
        if info["version"] == instance.version and info["source_sha256"] == manager.core.info["source_sha256"]:
            manager.log("当前已是所选本地源码摘要；未重建容器或改写配置。")
            return
        manager.log("本地升级计划：" + instance.version + " → " + info["version"] + " / " + info["source_sha256"][:12] + "；先构建候选，保留网关身份与私有数据。")
        if not manager.ui.confirm("确认备份后升级？请先暂停新任务并等待活动传输结束"):
            return
        parent = Path("/opt/tgcloud-snapshots/compose-" + manager.product.key)
        with edition_lock(Path("/opt/tgcloud-cli-locks") / (manager.product.key + ".lock")), runtime.operation_lock(manager.root):
            current = manager.recheck(instance)
            paused, active = scheduler_state(manager.root)
            if active or current.running and not paused:
                raise ValueError("请先通过服务启停管理暂停新任务并等待活动任务结束；旧版可在 Bot 发送 /pause")
            previous, target = public_files(manager.root), public_files(candidate)
            # Candidate image must exist and pass source-label / code checks before
            # stopping the old Bot. A failed build leaves the running instance alone.
            manager.checked_run(manager.compose_command("build", "--pull", manager.product.bot_service, "setup", root=candidate), timeout=1800)
            candidate_id = https.local_image_identity(manager.session, info, candidate)
            manager.recheck(instance)
            states = {name: backup.container(manager.session, name) for name in
                      (manager.product.bot_container, manager.product.storage_container)}
            if tuple(states[name]["id"] for name in (manager.product.bot_container, manager.product.storage_container)) != current.container_ids:
                raise ValueError("升级前容器已被替换；停止")
            progress = _UpgradeProgress(active_storage_id=instance.container_ids[1])
            receipt = {"format": 1, "owner": OWNER, "edition": manager.product.key, "root": str(manager.root),
                       "project": info["project"], "from": current.version, "target": info["version"],
                       "source_sha256": info["source_sha256"], "phase": "prepared"}
            atomic_private(marker, receipt)
            try:
                _activate_upgrade_release(
                    manager, current, states, previous, target, candidate_id, info, parent, marker, receipt, progress,
                )
            except BaseException:
                if not progress.started_new_bot:
                    _rollback_pre_start_upgrade(
                        manager, instance, states, previous, target, candidate_id, marker, receipt, progress,
                    )
                else:
                    _handle_post_start_upgrade_failure(manager, marker, receipt)
                raise
    manager.log("Compose 本地升级完成；Bot、构建载荷与离线管理资源来自同一已核验源码摘要。调度暂停状态保留。")
    manager.log("仍需检查 WebDAV 写入、实际转存和公网访问；退出后重新运行 bash manage.sh 使用新管理工具。")


def removable_tree(root: Path) -> list[tuple[Path, int, int, bool]]:
    """Bounded local-only cleanup plan; never traverse cloud/FUSE mounts."""
    mountpoints = backup.mountpoints()
    result, pending = [], [root]
    device = root.lstat().st_dev
    while pending:
        path = pending.pop()
        info = path.lstat()
        if (len(result) >= 30000 or path.is_symlink() or path.resolve() != path
                or len(path.relative_to(root).parts) > 64 or info.st_dev != device or path in mountpoints
                or not (stat.S_ISDIR(info.st_mode) or stat.S_ISREG(info.st_mode))):
            raise ValueError("清理范围含链接、挂载、特殊对象或超过数量上限；保留文件")
        result.append((path, info.st_dev, info.st_ino, stat.S_ISDIR(info.st_mode)))
        if stat.S_ISDIR(info.st_mode):
            with os.scandir(path) as entries:
                for item in entries:
                    if len(pending) + len(result) >= 30000:
                        raise ValueError("清理对象数量超过安全上限；保留文件")
                    pending.append(Path(item.path))
    return sorted(result, key=lambda item: len(item[0].parts), reverse=True)


def remove_tree(plan: list[tuple[Path, int, int, bool]]) -> None:
    for path, device, inode, directory in plan:
        info = path.lstat()
        if (info.st_dev, info.st_ino) != (device, inode) or path.is_symlink():
            raise ValueError("清理对象已变化；停止")
        path.rmdir() if directory else path.unlink()


def cleanup_plan(manager: Any) -> tuple[list[list[tuple[Path, int, int, bool]]], list[tuple[Path, int, int, bool]]]:
    """Check every deletion scope before removing even the first file."""
    mounts = manager.root / "clouddrive/mounts"
    if mounts.is_symlink() or mounts.exists() and (mounts in backup.mountpoints() or any(mounts.iterdir())):
        raise ValueError("CloudDrive2 挂载点尚未清空或卸载，保留全部本地数据；不扫描云端")
    trees = []
    for child in ("data", "downloads", "logs", "config", "clouddrive"):
        path = manager.root / child
        if path.exists() or path.is_symlink():
            trees.append(removable_tree(path))
    files = []
    candidates = [manager.root / name for name in (".env", runtime.MARKER, "compose-access.json")]
    candidates.extend(path for path in manager.root.glob(".env-before-resources-*")
                      if re.fullmatch(r"\.env-before-resources-[a-f0-9]{16}", path.name))
    for path in candidates:
        if path.exists() or path.is_symlink():
            owned_file(path, private=True)
            info = path.lstat()
            files.append((path, info.st_dev, info.st_ino, False))
    return trees, files


def uninstall(manager: Any, instance: Any) -> bool:
    manager.heading("卸载当前实例", instance)
    record = webdav_config.read_record(webdav_config.ROOT / manager.product.key / "config.json")
    state = manager.proxy().read_state()
    if record or manager.product.key in state.get("external_webdav", {}):
        raise ValueError("外部 WebDAV 仍依赖当前网关；请先在外部 WebDAV 菜单单独卸载")
    manager.log(numbered_menu(((1, "移除服务，保留全部数据"), (2, "移除服务，删除实例数据"), (0, "返回上级"))))
    action = choose(manager.ui, "卸载方式", ("0", "1", "2"), "0")
    if action == "0":
        return False
    manager.log("仅当前 " + manager.product.display_name + "；保留其他实例、云端文件、独立导出备份及系统 Docker/Nginx。")
    if action == "2" and manager.ui.ask("删除当前实例数据不可恢复，请输入实例名称确认") != manager.product.key:
        raise ValueError("确认不匹配；未删除任何内容")
    if not manager.ui.confirm("确认执行上述卸载计划？不会执行全项目 compose down"):
        return False
    with edition_lock(Path("/opt/tgcloud-cli-locks") / (manager.product.key + ".lock")), runtime.operation_lock(manager.root):
        manager.recheck(instance)
        paused, active = scheduler_state(manager.root)
        if active or instance.running and not paused:
            raise ValueError("先暂停新任务并等待活动任务结束；停止卸载")
        if action == "2":
            cleanup_plan(manager)  # Read-only preflight before stopping services.
        proxy = manager.proxy()
        latest = proxy.read_state()
        if latest != state:
            raise ValueError("确认后代理状态变化；停止卸载")
        if manager.product.key in state["domains"]:
            proxy.remove()
        manager.checked_run(manager.compose_command("rm", "--stop", "--force", manager.product.bot_service, manager.product.key), timeout=180)
        name = manager.product.docker_network
        code, output = manager.session.run("docker network inspect --format '{{json .}}' " + shlex.quote(name), timeout=20)
        if not code:
            network = json.loads(output)
            labels = network.get("Labels") or {}
            if (labels.get("com.docker.compose.project") == manager.project
                    and labels.get("com.docker.compose.network") == name and network.get("Containers") == {}):
                manager.checked_run("docker network rm " + shlex.quote(name), timeout=30)
            else:
                manager.log("网络仍有其他连接或归属未确认，已保留。")
        if action == "2":
            trees, files = cleanup_plan(manager)  # Recheck all scopes after services stop.
            for tree in trees:
                remove_tree(tree)
            remove_tree(files)
            manager.log("当前实例配置、Session、数据库、下载和网关数据已清理；保留公开部署包、操作记录与锁文件，不删除独立导出备份。")
        else:
            manager.log("服务已移除；.env、数据库、Session、下载、网关数据和部署工具全部保留。")
    return True
