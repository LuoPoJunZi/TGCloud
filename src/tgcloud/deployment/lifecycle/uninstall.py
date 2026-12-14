"""Independent, ownership-checked TGCloud removal; no package management."""

from __future__ import annotations

import argparse
import json
import re
import shlex
import shutil
import stat
from contextlib import ExitStack
from pathlib import Path
from typing import Any

from tgcloud.deployment import (
    architecture,
    configuration,  # noqa: F401
    preflight,
    runtime,
)
from tgcloud.deployment.host import LocalSession, SafeLog, edition_lock
from tgcloud.deployment.lifecycle import uninstall_plan
from tgcloud.deployment.lifecycle.uninstall_plan import (
    HEX_ID,
    LAN_ROOT,
    LOCK_ROOT,
    PROXY_CHILDREN,
    Plan,
    checked_path,
    core_identity,  # noqa: F401
    docker_snapshot,
    lan_name,
    mount_overlaps,
    mountpoints,
)
from tgcloud.deployment.ownership import (  # noqa: F401
    COMPOSE,
    MANAGED,
    ROLE,
    UninstallError,
    bind_map,
    require_labels,
)
from tgcloud.deployment.profiles import PRODUCTS
from tgcloud.deployment.proxy.maintenance import BACKUP_ROOT as PROXY_BACKUP_ROOT
from tgcloud.deployment.proxy.manager import (
    PROXY_CERTBOT_CONTAINER,  # noqa: F401
    PROXY_NGINX_CONTAINER,  # noqa: F401
    PROXY_ROOT,
    DomainProxyManager,
    defer_interruptions,
    empty_state,
    proxy_lock_command,
)
from tgcloud.deployment.proxy.ownership import (  # noqa: F401
    PROXY_NETWORK,
    PROXY_PROJECT,
    proxy_identity,
)
from tgcloud.deployment.ui import terminal
from tgcloud.deployment.ui.presentation import InstallerLog


def _hooks() -> uninstall_plan.UninstallHooks:
    return uninstall_plan.UninstallHooks(
        products=PRODUCTS,
        proxy_root=PROXY_ROOT,
        proxy_backup_root=PROXY_BACKUP_ROOT,
        lan_root=LAN_ROOT,
        checked_path=checked_path,
        read_state=read_state,
        read_compose_instances=read_compose_instances,
        check_compose_transaction=check_compose_transaction,
        docker_snapshot=docker_snapshot,
        mountpoints=mountpoints,
        other_edition_present=other_edition_present,
        backup_targets=backup_targets,
        backup_identity=backup_identity,
        purge_preflight=purge_preflight,
    )


def lan_identity(product: uninstall_plan.ProductProfile, item: dict[str, Any]) -> None:
    uninstall_plan.lan_identity(product, item, hooks=_hooks())


def read_state() -> dict[str, Any]:
    return uninstall_plan.read_state(hooks=_hooks())


def read_compose_instances() -> dict[str, Any]:
    """Read independent HTTPS owners, including stopped or missing gateways."""
    return uninstall_plan.read_compose_instances(hooks=_hooks())


def check_compose_transaction() -> None:
    uninstall_plan.check_compose_transaction(hooks=_hooks())


def other_edition_present(editions: tuple[str, ...], containers: dict[str, Any]) -> bool:
    """Retained data also needs its shared certificates, not just live containers."""
    return uninstall_plan.other_edition_present(editions, containers, hooks=_hooks())


def backup_targets(editions: tuple[str, ...], containers: dict[str, Any], remove_proxy: bool) -> dict[Path, re.Pattern[str]]:
    return uninstall_plan.backup_targets(editions, containers, remove_proxy, hooks=_hooks())


def backup_identity(root: Path, pattern: re.Pattern[str]) -> tuple[Any, ...] | None:
    """Inspect only generated file names and metadata, never backup secrets."""
    return uninstall_plan.backup_identity(root, pattern, hooks=_hooks())


def purge_preflight(
    editions: tuple[str, ...],
    containers: dict[str, Any],
    selected: dict[str, Any],
    remove_proxy: bool,
    backups: tuple[Path, ...] = (),
) -> None:
    uninstall_plan.purge_preflight(editions, containers, selected, remove_proxy, backups, hooks=_hooks())


def build_plan(
    editions: tuple[str, ...],
    session: LocalSession,
    *,
    purge_data: bool = False,
    purge_backups: bool = False,
) -> Plan:
    return uninstall_plan.build_plan(editions, session, purge_data=purge_data, purge_backups=purge_backups, hooks=_hooks())


def delete_tree(root: Path, allowed: set[Path]) -> None:
    if root not in allowed:
        raise UninstallError("删除目标不在本次已确认的精确目录白名单中")
    checked_path(root.parent)
    if root.is_symlink() or root.resolve() != root:
        raise UninstallError("删除目标经过链接；停止")
    if not root.exists():
        return
    if any(point == root or point.is_relative_to(root) for point in mountpoints()):
        raise UninstallError("删除前发现挂载点；停止，不触碰云盘文件")
    if not shutil.rmtree.avoids_symlink_attacks:
        raise UninstallError("本机缺少防符号链接竞争的目录删除能力；停止")
    if root.is_dir():
        # Do not follow child symlinks. Mount traversal was separately rejected.
        shutil.rmtree(root)
    elif stat.S_ISREG(root.lstat().st_mode):
        root.unlink()
    else:
        raise UninstallError("删除目标文件类型异常；停止")


def remove_container(session: LocalSession, name: str, item: dict[str, Any], log: SafeLog) -> None:
    identifier = item["id"]
    if not HEX_ID.fullmatch(identifier):
        raise UninstallError("容器 ID 无效")
    # Stop by immutable ID, never rm -f. Docker can use its configured signal
    # after this grace period; explicitly ask users to finish active transfers.
    code, _ = session.run("docker container stop --time 60 " + identifier, timeout=85)
    if code:
        raise UninstallError("容器停止失败；没有显示原始输出，停止后续删除")
    code, _ = session.run("docker container rm " + identifier, timeout=25)
    if code:
        raise UninstallError("容器移除失败；停止，请重新预检核对部分完成状态")
    log("已移除容器：" + name)


def _remove_proxy_routes(plan: Plan, session: LocalSession, log: SafeLog) -> None:
    # Reuse the existing transactional route removal. Abort before touching
    # Bot/gateway containers if a remaining route cannot pass its checks.
    if plan.state.get("version") != 3 and len(plan.state["domains"]) > 1 and not set(plan.state["domains"]) - set(plan.editions):
        # No surviving route needs a transient activation between removals.
        manager = DomainProxyManager(session, PRODUCTS[plan.editions[0]], {"ssh_user": "root"}, log)
        manager.prepare()
        with defer_interruptions():
            try:
                manager._install_config(empty_state())
                code, _ = manager._compose("stop nginx certbot", timeout=90)
                if code:
                    raise UninstallError("共享代理停止失败；未移除业务容器，开始恢复原路由")
                manager._commit_state(empty_state())
            except Exception:
                try:
                    manager._activate(plan.state)
                    restore_code, _ = manager._compose("up -d certbot", timeout=120)
                    if restore_code:
                        log("警告：共享代理恢复未完全通过，请核对原路由；业务容器尚未移除。")
                except Exception:  # noqa: BLE001 - preserve the original failure during best-effort rollback
                    log("警告：共享代理恢复失败，请核对原路由；业务容器尚未移除。")
                raise
        log("已移除全部所选 HTTPS 路由。")
        return
    for key in plan.editions:
        if key in plan.state["domains"]:
            manager = DomainProxyManager(session, PRODUCTS[key], {"ssh_user": "root"}, log)
            manager.prepare()
            try:
                with defer_interruptions():
                    report = manager._remove_locked()
            except Exception as exc:
                raise UninstallError("HTTPS 路由移除/剩余入口自检未通过；业务容器尚未移除，请核对共享代理及原路由恢复结果") from exc
            log(report.message)


def _remove_containers_and_networks(plan: Plan, session: LocalSession, log: SafeLog) -> dict[str, Any]:
    order = []
    for key in plan.editions:
        product = PRODUCTS[key]
        order.extend((lan_name(product), product.bot_container, product.storage_container))
    order.extend(sorted(set(plan.containers) - set(order)))
    for name in order:
        if name in plan.containers:
            remove_container(session, name, plan.containers[name], log)
    for name, item in plan.networks.items():
        # Recheck immutable identity/endpoints after removing containers.
        template = '{"id":{{json .Id}},"containers":{{json .Containers}},"labels":{{json .Labels}}}'
        code, output = session.run("docker network inspect --format " + shlex.quote(template) + " " + item["id"], timeout=15)
        if code:
            raise UninstallError("网络删除前复检失败；停止")
        current = json.loads(output)
        if current.get("id") != item["id"] or current.get("labels") != item.get("labels") or current.get("containers"):
            raise UninstallError("网络归属或连接已变化；不强制断开任何容器")
        code, _ = session.run("docker network rm " + item["id"], timeout=20)
        if code:
            raise UninstallError("网络移除失败；停止，请核对部分完成状态")
        log("已移除网络：" + name)
    containers, networks = docker_snapshot(session)
    if set(containers) & set(plan.containers) or set(networks) & set(plan.networks):
        raise UninstallError("卸载后资源复检未通过；不输出成功标记")
    return containers


def _purge_lan_and_data(plan: Plan, containers: dict[str, Any], log: SafeLog) -> None:
    for key in plan.editions:
        directory = LAN_ROOT / key
        if directory.exists():
            delete_tree(directory, {LAN_ROOT / value for value in plan.editions})
            log("已移除内网入口配置：" + str(directory))
    if not plan.purge_data:
        return
    targets = backup_targets(plan.editions, containers, plan.remove_proxy) if plan.purge_backups else {}
    if {root: backup_identity(root, pattern) for root, pattern in targets.items()} != plan.backups:
        raise UninstallError("备份范围或内容在卸载期间变化；停止数据删除，请重新预检")
    purge_preflight(plan.editions, containers, {}, plan.remove_proxy, tuple(targets))
    roots = {Path(PRODUCTS[key].install_dir) for key in plan.editions}
    for root in sorted(roots):
        delete_tree(root, roots)
        if root.exists():
            raise UninstallError("本地实例目录删除后复检失败；停止，不输出成功")
        log("已删除本地实例目录：" + str(root))
    other_present = other_edition_present(plan.editions, containers)
    if plan.remove_proxy and not other_present:
        roots = {Path(PROXY_ROOT) / name for name in PROXY_CHILDREN}
        for root in sorted(roots):
            delete_tree(root, roots)
            if root.exists():
                raise UninstallError("共享代理配置/证书删除后复检失败")
        log("已删除不再使用的共享代理配置/证书；事务锁文件保留。")
    for root, pattern in sorted(targets.items()):
        if backup_identity(root, pattern) != plan.backups[root]:
            raise UninstallError("备份在删除前变化；停止，不删除未经确认的新备份")
        if plan.backups[root] is not None:
            delete_tree(root, set(targets))
            if root.exists():
                raise UninstallError("备份目录删除后复检失败；停止，不输出成功")
            log("已删除历史备份目录：" + str(root))


def execute(plan: Plan, session: LocalSession, log: SafeLog) -> None:
    with ExitStack() as locks:
        # Same lock order for all invocations; preserve lock files to avoid
        # replacing a locked inode. Windows EXEs must not run concurrently.
        for key in sorted(plan.editions):
            locks.enter_context(edition_lock(LOCK_ROOT / (key + ".lock")))
        locks.enter_context(session.hold_lock(proxy_lock_command()))
        if build_plan(plan.editions, session, purge_data=plan.purge_data, purge_backups=plan.purge_backups) != plan:
            raise UninstallError("确认期间实例/网络/HTTPS 状态发生变化；停止，请重新预检")
        _remove_proxy_routes(plan, session, log)
        containers = _remove_containers_and_networks(plan, session, log)
        _purge_lan_and_data(plan, containers, log)
        state = read_state()
        if set(state["domains"]) & set(plan.editions):
            raise UninstallError("所选 HTTPS 路由仍存在；卸载复检未通过")


def validate_environment(session: LocalSession) -> None:
    preflight.validate_host()
    try:
        architecture.check_docker(session)
    except ValueError as exc:
        raise UninstallError(str(exc)) from None


def manager_in_use(session: LocalSession) -> bool:
    """Conservative post-removal dependency check, including stopped/partial instances."""
    check_compose_transaction()
    if read_compose_instances():
        return True
    containers, networks = docker_snapshot(session)
    for name, item in (*containers.items(), *networks.items()):
        labels = item.get("labels") or {}
        if (name.startswith("tgcloud-") or labels.get(MANAGED) == "true"
                or labels.get(COMPOSE + "project", "").startswith("tgcloud-")):
            return True
    if other_edition_present(("clouddrive2",), containers):
        return True
    roots = [*(Path(p.install_dir) for p in PRODUCTS.values()), *(Path(p.backup_dir) for p in PRODUCTS.values()),
             *(LAN_ROOT / key for key in PRODUCTS), PROXY_BACKUP_ROOT,
             *(Path("/opt/tgcloud-webdav") / key / "config.json" for key in PRODUCTS)]
    if any(path.exists() or path.is_symlink() for path in roots):
        return True
    state = read_state()
    if state["domains"] or state.get("external_webdav") or state.get("version") == 3:
        return True
    for item in containers.values():
        if mount_overlaps(item, runtime.ROOT) or mount_overlaps(item, runtime.COMMAND):
            return True
    return any(point == runtime.ROOT or point.is_relative_to(runtime.ROOT) or point == runtime.COMMAND for point in mountpoints())


def cleanup_manager(session: LocalSession, log: SafeLog) -> str:
    if not any(path.exists() or path.is_symlink() for path in (runtime.ROOT, runtime.COMMAND)):
        return "absent"
    try:
        with runtime.lifecycle_lock(), ExitStack() as locks:
            for key in sorted(PRODUCTS):
                locks.enter_context(edition_lock(LOCK_ROOT / (key + ".lock")))
            locks.enter_context(session.hold_lock(proxy_lock_command()))
            if manager_in_use(session):
                log("仍有实例、入口、保留数据/备份或相关资源；保留 tgcloud 管理命令及其代码。")
                return "retained"
            if runtime.remove(root=runtime.ROOT, command=runtime.COMMAND):
                log("最后一个实例已完整卸载：tgcloud 快捷命令及受管管理代码已移除。")
                return "removed"
            return "absent"
    except (ValueError, RuntimeError, OSError, TimeoutError):
        log("警告：业务卸载已完成，但管理代码清理未确认；可能忙碌、归属不明或部分完成，不继续删除，请人工核对。")
        return "incomplete"


def preview(plan: Plan, log: SafeLog) -> None:
    log("TGCloud 卸载计划（确认前不停止容器、不修改路由）")
    log("实例：" + ", ".join(PRODUCTS[key].display_name for key in plan.editions))
    log("容器：" + (", ".join(sorted(plan.containers)) or "无"))
    log("网络：" + (", ".join(sorted(plan.networks)) or "无"))
    log("移除所选实例的 HTTPS 路由和独立 LAN 管理入口；其他项目资源保留。")
    log("共享 Nginx/Certbot：" + ("没有剩余 HTTPS 路由，移除受管容器" if plan.remove_proxy else "保留，其他部署仍在使用"))
    for key in plan.editions:
        log(("删除本地数据：" if plan.purge_data else "保留本地配置/数据：") + PRODUCTS[key].install_dir)
        log(("删除历史备份：" if plan.purge_backups else "历史备份保留：") + PRODUCTS[key].backup_dir)
    if PROXY_BACKUP_ROOT in plan.backups:
        log("删除不再使用的共享代理备份：" + str(PROXY_BACKUP_ROOT))
    else:
        log("共享代理历史备份保留；所选范围之外的数据不会清理。")
    log("镜像缓存、并发锁元数据和系统软件保留。")
    log("最后一套完整清理后，若无其他实例/入口/保留数据依赖，将核验并移除 tgcloud 命令及其代码；否则保留。")
    log("请先结束进行中的传输并自行备份；停止容器会中断任务。不要同时运行 EXE/其他安装器。")


def main(argv: list[str] | None = None, *, friendly: bool = False) -> int:
    parser = argparse.ArgumentParser(description="仅卸载受管 TGCloud；不卸载系统 Docker/Nginx")
    parser.add_argument("--edition", choices=tuple(PRODUCTS), default="clouddrive2", help="仅 CloudDrive2（默认）；不接管其他项目")
    parser.add_argument("--check", action="store_true", help="只读预览，无需确认，不执行卸载")
    cleanup = parser.add_mutually_exclusive_group()
    cleanup.add_argument("--purge-all", dest="cleanup", action="store_const", const="all",
                         help="默认模式：双重确认后删除所选实例数据和可识别历史备份")
    cleanup.add_argument("--purge-data", dest="cleanup", action="store_const", const="data",
                         help="双重确认后删除实例数据，保留历史备份（兼容原选项）")
    cleanup.add_argument("--keep-data", dest="cleanup", action="store_const", const="runtime",
                         help="只移除运行资源，保留实例数据、证书和历史备份")
    parser.set_defaults(cleanup="all")
    args = parser.parse_args(argv)
    raw_log = SafeLog()
    log = InstallerLog(raw_log) if friendly else raw_log
    ui = None
    try:
        session = LocalSession(raw_log)
        validate_environment(session)
        key = args.edition
        editions = (key,)
        plan = build_plan(editions, session, purge_data=args.cleanup != "runtime", purge_backups=args.cleanup == "all")
        preview(plan, log)
        if args.check:
            log("TGCLOUD_UNINSTALL_CHECK=OK；只是预检，不是已经卸载")
            return 0
        ui = ui or terminal.Terminal()
        if not ui.confirm("是否执行以上 TGCloud 资源卸载？"):
            log("TGCLOUD_UNINSTALL_RESULT=CANCELLED；未执行卸载")
            return 0
        if plan.purge_data:
            log("危险：删除 .env、Session、SQLite、下载、日志、云网关授权配置后不能自动恢复；"
                + ("历史备份也删除，不能使用原备份恢复。" if plan.purge_backups else "历史备份保留。"))
            token = ("DELETE ALL " if plan.purge_backups else "DELETE ") + key
            if ui.ask("请输入 " + token + " 确认删除上述本地数据", validate=lambda value: value) != token:
                log("TGCLOUD_UNINSTALL_RESULT=CANCELLED；删除确认不匹配，未执行卸载")
                return 0
        execute(plan, session, log)
        if plan.purge_backups and cleanup_manager(session, log) == "incomplete":
            log("TGCLOUD_UNINSTALL_RESULT=PARTIAL；实例资源清理已完成，管理命令/代码尚未确认完全清理；请核对后使用兼容卸载入口重试，不要重装。")
            return 1
        log("TGCLOUD_UNINSTALL_RESULT=OK；所选受管运行资源及路由已移除，系统应用未卸载。")
        if not plan.purge_data:
            log("--keep-data 保留本地实例数据/证书/备份；再次安装前请按卸载文档处理残留目录，不会静默覆盖。")
        elif plan.purge_backups:
            log("所选实例数据和已核对的备份已清理；共享资源按剩余部署保留，镜像缓存/锁元数据与系统应用未清理。")
        return 0
    except (KeyboardInterrupt, EOFError):
        log("TGCLOUD_UNINSTALL_RESULT=INTERRUPTED；可能部分完成，请用 --check 核对；不自动重装/删除数据。")
        return 130
    except Exception as exc:  # noqa: BLE001 - secret-safe terminal boundary
        log("TGCLOUD_UNINSTALL_RESULT=FAILED；停止后续操作，可能部分完成；请重新 --check 核对。")
        # Only our static messages are safe; parser/OS errors can contain data.
        log(str(exc) if isinstance(exc, UninstallError) else "错误类型：" + type(exc).__name__)
        return 1
    finally:
        if ui:
            ui.close()


def interrupted(_signum: int, _frame: Any) -> None:
    raise KeyboardInterrupt
