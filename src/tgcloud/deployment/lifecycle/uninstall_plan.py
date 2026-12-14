"""Read-only inspection and ownership-checked planning for TGCloud uninstallation."""

from __future__ import annotations

import json
import os
import re
import shlex
import stat
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from tgcloud.deployment import configuration, local_source
from tgcloud.deployment.host import LocalSession
from tgcloud.deployment.ownership import (
    COMPOSE,
    MANAGED,
    ROLE,
    UninstallError,
    bind_map,
    require_labels,
)
from tgcloud.deployment.profiles import (
    PRODUCTS,
    ProductProfile,
    require_product,
)
from tgcloud.deployment.proxy.maintenance import (
    ARCHIVE_NAME,
    COMPOSE_REGISTRY,
    COMPOSE_TRANSACTION,
    parse_compose_registry,
)
from tgcloud.deployment.proxy.maintenance import BACKUP_ROOT as PROXY_BACKUP_ROOT
from tgcloud.deployment.proxy.manager import (
    PROXY_CERTBOT_CONTAINER,
    PROXY_NGINX_CONTAINER,
    PROXY_ROOT,
    empty_state,
    normalize_state,
)
from tgcloud.deployment.proxy.ownership import (
    PROXY_NETWORK,
    PROXY_PROJECT,
    proxy_identity,
)

LAN_ROOT = Path("/opt/tgcloud-lan")
LOCK_ROOT = Path("/opt/tgcloud-cli-locks")
HEX_ID = re.compile(r"[0-9a-f]{64}")
PROXY_CHILDREN = frozenset({"state", "nginx", "certbot", "docker-compose.yml", "external-auth"})


@dataclass(eq=True)
class Plan:
    editions: tuple[str, ...]
    containers: dict[str, Any]
    networks: dict[str, Any]
    state: dict[str, Any]
    remove_proxy: bool
    purge_data: bool
    purge_backups: bool = False
    backups: dict[Path, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class UninstallHooks:
    """Late-bound dependencies so tests patching ``uninstall`` facade attributes remain effective."""

    products: dict[str, ProductProfile]
    proxy_root: Path | str
    proxy_backup_root: Path
    lan_root: Path
    checked_path: Callable[[Path], None]
    read_state: Callable[[], dict[str, Any]]
    read_compose_instances: Callable[[], dict[str, Any]]
    check_compose_transaction: Callable[[], None]
    docker_snapshot: Callable[[LocalSession], tuple[dict[str, Any], dict[str, Any]]]
    mountpoints: Callable[[], tuple[Path, ...]]
    other_edition_present: Callable[[tuple[str, ...], dict[str, Any]], bool]
    backup_targets: Callable[[tuple[str, ...], dict[str, Any], bool], dict[Path, re.Pattern[str]]]
    backup_identity: Callable[[Path, re.Pattern[str]], tuple[Any, ...] | None]
    purge_preflight: Callable[..., None]


def default_hooks() -> UninstallHooks:
    return UninstallHooks(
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


def checked_path(path: Path) -> None:
    """Reject linked parents, non-directories and broad/noncanonical targets."""
    if not path.is_absolute() or path.resolve() != path or path.is_symlink():
        raise UninstallError("目标路径缺失绝对位置或经过链接；停止")
    for parent in (*reversed(path.parents), path):
        if parent.exists() and (parent.is_symlink() or not parent.is_dir()):
            raise UninstallError("目录路径经过链接或不是目录；停止")


def read_state(*, hooks: UninstallHooks | None = None) -> dict[str, Any]:
    active = default_hooks() if hooks is None else hooks
    root = Path(active.proxy_root)
    active.checked_path(root)
    source = root / "state/domains.json"
    if source.exists() or source.is_symlink():
        active.checked_path(source.parent)
        return normalize_state(configuration.regular_private(source))
    if root.exists() and {item.name for item in root.iterdir()} - {"transaction.lock"}:
        raise UninstallError("共享代理有文件但缺少状态；停止，不能猜测或覆盖未知路由")
    return empty_state()


def read_compose_instances(*, hooks: UninstallHooks | None = None) -> dict[str, Any]:
    """Read independent HTTPS owners, including stopped or missing gateways."""
    active = default_hooks() if hooks is None else hooks
    path = Path(active.proxy_root) / COMPOSE_REGISTRY
    if not path.exists() and not path.is_symlink():
        return {}
    try:
        active.checked_path(path.parent)
        if path.lstat().st_nlink != 1:
            raise ValueError("linked Compose HTTPS registry")
        value = parse_compose_registry(configuration.regular_private(path), physical=True)
    except (ValueError, OSError):
        raise UninstallError("Compose HTTPS 归属记录无效或不安全；停止，不删除共享入口或证书") from None
    return value["instances"]


def check_compose_transaction(*, hooks: UninstallHooks | None = None) -> None:
    active = default_hooks() if hooks is None else hooks
    journal = Path(active.proxy_root) / COMPOSE_TRANSACTION
    if journal.exists() or journal.is_symlink():
        raise UninstallError("Compose HTTPS 事务尚未完成；请先用部署包 HTTPS 工具核对，不删除入口、证书或恢复材料")


def docker_snapshot(session: LocalSession) -> tuple[dict[str, Any], dict[str, Any]]:
    """Read only identity/mount metadata, never Config.Env or container logs."""
    code, output = session.run("docker ps -a --no-trunc --format '{{.ID}}'", timeout=20)
    ids = output.splitlines()
    if code or any(not HEX_ID.fullmatch(value) for value in ids):
        raise UninstallError("Docker 容器清单不可读；停止，不把错误当作空清单")
    containers: dict[str, Any] = {}
    template = ('{"id":{{json .Id}},"name":{{json .Name}},"running":{{json .State.Running}},'
                '"labels":{{json .Config.Labels}},"mounts":{{json .Mounts}},'
                '"network":{{json .HostConfig.NetworkMode}}}')
    if ids:
        code, output = session.run("docker container inspect --format " + shlex.quote(template)
                                   + " " + " ".join(ids), timeout=30)
        if code:
            raise UninstallError("容器检查失败；没有显示原始 Docker 输出")
        for line in output.splitlines():
            item = json.loads(line)
            if item.get("id") not in ids or not isinstance(item.get("name"), str):
                raise UninstallError("容器身份格式异常")
            name = item["name"].removeprefix("/")
            if name in containers:
                raise UninstallError("容器身份重复")
            containers[name] = item
        if len(containers) != len(ids):
            raise UninstallError("容器清单在读取期间变化；请重新预检")
    code, output = session.run("docker network ls --no-trunc --format '{{.ID}}'", timeout=20)
    ids = output.splitlines()
    if code or any(not HEX_ID.fullmatch(value) for value in ids):
        raise UninstallError("Docker 网络清单不可读")
    networks: dict[str, Any] = {}
    template = ('{"id":{{json .Id}},"name":{{json .Name}},"labels":{{json .Labels}},'
                '"containers":{{json .Containers}},"driver":{{json .Driver}}}')
    if ids:
        code, output = session.run("docker network inspect --format " + shlex.quote(template)
                                   + " " + " ".join(ids), timeout=30)
        if code:
            raise UninstallError("网络检查失败；没有显示原始 Docker 输出")
        for line in output.splitlines():
            item = json.loads(line)
            if item.get("id") not in ids or not isinstance(item.get("name"), str):
                raise UninstallError("网络身份格式异常")
            networks[item["name"]] = item
        if len(networks) != len(ids):
            raise UninstallError("网络清单在读取期间变化；请重新预检")
    return containers, networks


def mount_overlaps(item: dict[str, Any], root: Path) -> bool:
    """Parent bind mounts also expose the subtree about to be removed."""
    for mount in item.get("mounts", []):
        if mount.get("Type") == "tmpfs":
            continue
        source = mount.get("Source")
        if not isinstance(source, str) or not source:
            raise UninstallError("挂载源无法核对；停止，不删除数据")
        path = Path(source)
        if path.is_relative_to(root) or root.is_relative_to(path):
            return True
    return False


def core_identity(
    product: ProductProfile, name: str, item: dict[str, Any], *, hooks: UninstallHooks | None = None,
) -> str:
    if (item.get("labels") or {}).get("com.tgcloud.install-mode") == "compose":
        raise UninstallError("独立 Compose 实例请按 Compose 指南移除；此卸载器不接管")
    active = default_hooks() if hooks is None else hooks
    require_product(product)
    directory = Path(product.install_dir)
    active.checked_path(directory)
    service = product.bot_service if name == product.bot_container else product.key
    require_labels(item, {COMPOSE + "service": service,
                          COMPOSE + "project.working_dir": str(directory),
                          COMPOSE + "project.config_files": str(directory / "docker-compose.yml")})
    project = (item.get("labels") or {}).get(COMPOSE + "project", "")
    if not re.fullmatch(r"[a-z0-9][a-z0-9_-]{0,127}", project):
        raise UninstallError("容器缺少有效 Compose 项目身份")
    expected = {"/" + child: str(directory / child) for child in ("data", "downloads", "logs", "config")}
    if name == product.storage_container:
        expected = {"/Config": str(directory / "clouddrive/config"),
                    "/CloudNAS": str(directory / "clouddrive/mounts")}
    if bind_map(item) != expected:
        raise UninstallError("容器挂载不属于标准安装目录；停止，不接管自定义部署")
    return project


def lan_name(product: ProductProfile) -> str:
    require_product(product)
    return "tgcloud-lan-cd2"


def lan_identity(product: ProductProfile, item: dict[str, Any], *, hooks: UninstallHooks | None = None) -> None:
    active = default_hooks() if hooks is None else hooks
    directory = Path(active.lan_root) / product.key
    active.checked_path(directory)
    require_labels(item, {MANAGED: "true", ROLE: "lan-management", "com.tgcloud.edition": product.key,
                          COMPOSE + "project": lan_name(product), COMPOSE + "service": "lan",
                          COMPOSE + "project.working_dir": str(directory),
                          COMPOSE + "project.config_files": str(directory / "compose.json")})
    if item.get("network") != "host" or bind_map(item) != {
        "/etc/nginx/nginx.conf": str(directory / "nginx.conf"),
    }:
        raise UninstallError("内网入口身份或挂载不符")


def other_edition_present(
    editions: tuple[str, ...], containers: dict[str, Any], *, hooks: UninstallHooks | None = None,
) -> bool:
    """Retained data also needs its shared certificates, not just live containers."""
    active = default_hooks() if hooks is None else hooks
    return bool(active.read_compose_instances()) or any(
        active.products[key].bot_container in containers or active.products[key].storage_container in containers
        or Path(active.products[key].install_dir).exists() or (Path(active.lan_root) / key).exists()
        for key in active.products if key not in editions)


def backup_targets(
    editions: tuple[str, ...], containers: dict[str, Any], remove_proxy: bool, *, hooks: UninstallHooks | None = None,
) -> dict[Path, re.Pattern[str]]:
    active = default_hooks() if hooks is None else hooks
    targets: dict[Path, re.Pattern[str]] = {}
    for key in editions:
        kinds = r"config-[A-Za-z0-9]{8}\.tar\.gz|database-[A-Za-z0-9]{8}\.db|env-[A-Za-z0-9]{8}\.env"
        targets[Path(active.products[key].backup_dir)] = re.compile(kinds)
    if remove_proxy and not active.other_edition_present(editions, containers):
        targets[active.proxy_backup_root] = ARCHIVE_NAME
    return targets


def backup_identity(
    root: Path, pattern: re.Pattern[str], *, hooks: UninstallHooks | None = None,
) -> tuple[Any, ...] | None:
    """Inspect only generated file names and metadata, never backup secrets."""
    active = default_hooks() if hooks is None else hooks
    active.checked_path(root)
    if not root.exists():
        return None
    info = root.stat()
    if os.name == "posix" and (info.st_uid != os.getuid() or info.st_mode & 0o077):
        raise UninstallError("备份目录所有者/权限不符合受管私密目录；停止")
    entries = []
    for child in sorted(root.iterdir()):
        metadata = child.lstat()
        if (not pattern.fullmatch(child.name) or not stat.S_ISREG(metadata.st_mode)
                or child.is_symlink() or child.resolve() != child
                or (os.name == "posix" and (metadata.st_uid != os.getuid() or metadata.st_mode & 0o077))):
            raise UninstallError("备份目录含未知文件、链接或不安全归属；停止，不按目录名猜测删除")
        entries.append((child.name, metadata.st_dev, metadata.st_ino, metadata.st_size,
                        metadata.st_mtime_ns, metadata.st_ctime_ns))
    return (info.st_dev, info.st_ino, info.st_mode, info.st_uid, tuple(entries))


def _check_lan_directory_state(key: str, product: ProductProfile, *, hooks: UninstallHooks) -> None:
    lan_dir = Path(hooks.lan_root) / key
    hooks.checked_path(lan_dir)
    if not lan_dir.exists():
        return
    entries = {path.name for path in lan_dir.iterdir()}
    if entries != {"state.json", "compose.json", "nginx.conf"}:
        raise UninstallError("内网入口目录有未知文件或不完整；停止，不递归清理")
    record = json.loads(configuration.regular_private(lan_dir / "state.json"))
    if (
        not isinstance(record, dict)
        or record.get("mode") != "lan"
        or record.get("schema") != 1
        or record.get("edition") != key
        or record.get("install_dir") != product.install_dir
        or record.get("project") != "tgcloud"
    ):
        raise UninstallError("内网入口模式记录不符")


def _collect_edition_targets(
    editions: tuple[str, ...],
    containers: dict[str, Any],
    networks: dict[str, Any],
    state: dict[str, Any],
    *,
    hooks: UninstallHooks,
) -> tuple[dict[str, Any], dict[str, Any]]:
    selected: dict[str, Any] = {}
    selected_networks: dict[str, Any] = {}
    for key in editions:
        product = hooks.products[key]
        root = Path(product.install_dir)
        hooks.checked_path(root)
        related = {product.bot_container, product.storage_container, lan_name(product)} & containers.keys()
        if root.exists() or root.is_symlink() or related or product.docker_network in networks or key in state["domains"]:
            try:
                local_source.verify_installed(root, mode="shell")
            except (ValueError, OSError):
                raise UninstallError("实例缺少 TGCloud 有效来源标记；停止处理未知资源。") from None
        projects: set[str] = set()
        core = {product.bot_container, product.storage_container}
        for name in core:
            if name in containers:
                projects.add(core_identity(product, name, containers[name], hooks=hooks))
                selected[name] = containers[name]
        if len(projects) > 1:
            raise UninstallError("Bot 与网关不属于同一个 Compose 项目")
        for name, item in containers.items():
            labels = item.get("labels") or {}
            if name not in core and (
                labels.get(COMPOSE + "project") in projects
                or labels.get(COMPOSE + "project.working_dir") == product.install_dir
            ):
                raise UninstallError("安装目录关联了其他容器；停止，不使用 remove-orphans")
        name = lan_name(product)
        if name in containers:
            lan_identity(product, containers[name], hooks=hooks)
            selected[name] = containers[name]
        _check_lan_directory_state(key, product, hooks=hooks)
        if product.docker_network in networks:
            network = networks[product.docker_network]
            labels = network.get("labels") or {}
            project = labels.get(COMPOSE + "project")
            if (
                network.get("driver") != "bridge"
                or labels.get(COMPOSE + "network") != product.docker_network
                or not project
                or (projects and project not in projects)
            ):
                raise UninstallError("同名网络缺少预期 Compose 归属；停止")
            if not projects and project != Path(product.install_dir).name:
                raise UninstallError("残留网络缺少可验证的标准项目身份")
            if set(network.get("containers") or {}) - {item["id"] for item in selected.values()}:
                raise UninstallError("项目网络有外部容器连接；停止，不强制断开")
            selected_networks[product.docker_network] = network
    return selected, selected_networks


def _collect_proxy_targets(
    containers: dict[str, Any],
    networks: dict[str, Any],
    state: dict[str, Any],
    selected: dict[str, Any],
    remove_proxy: bool,
    *,
    hooks: UninstallHooks,
) -> dict[str, Any]:
    proxy_networks: dict[str, Any] = {}
    for name, item in containers.items():
        labels = item.get("labels") or {}
        if name in {PROXY_NGINX_CONTAINER, PROXY_CERTBOT_CONTAINER} or labels.get(COMPOSE + "project") == PROXY_PROJECT:
            proxy_identity(name, item, state=state)
            if remove_proxy:
                selected[name] = item
        if labels.get(ROLE) == "maintenance-dry-run":
            raise UninstallError("检测到代理证书维护辅助容器；先完成/核对维护，不在卸载时接管")
    if remove_proxy and PROXY_NETWORK in networks:
        network = networks[PROXY_NETWORK]
        require_labels(network, {COMPOSE + "project": PROXY_PROJECT, COMPOSE + "network": "default"})
        if network.get("driver") != "bridge" or set(network.get("containers") or {}) - {item["id"] for item in selected.values()}:
            raise UninstallError("共享代理网络有外部连接或类型不符；不强制删除")
        proxy_networks[PROXY_NETWORK] = network
    if (
        not Path(hooks.proxy_root, "state/domains.json").exists()
        and any(name in containers for name in (PROXY_NGINX_CONTAINER, PROXY_CERTBOT_CONTAINER))
    ):
        raise UninstallError("共享代理容器存在但状态缺失；停止")
    return proxy_networks


def _verify_lan_mount_safety(
    editions: tuple[str, ...], containers: dict[str, Any], selected: dict[str, Any], *, hooks: UninstallHooks,
) -> None:
    for key in editions:
        directory = Path(hooks.lan_root) / key
        if directory.exists():
            if any(point == directory or point.is_relative_to(directory) for point in hooks.mountpoints()):
                raise UninstallError("内网入口目录下存在挂载点；不递归清理")
            if any(name not in selected and mount_overlaps(item, directory) for name, item in containers.items()):
                raise UninstallError("其他容器正在使用内网入口文件；停止")


def _collect_purge_targets(
    editions: tuple[str, ...],
    containers: dict[str, Any],
    selected: dict[str, Any],
    remove_proxy: bool,
    purge_backups: bool,
    *,
    hooks: UninstallHooks,
) -> dict[Path, Any]:
    for key in editions:
        root = Path(hooks.products[key].install_dir)
        if root.exists() and not any(
            name in selected for name in (hooks.products[key].bot_container, hooks.products[key].storage_container)
        ):
            source = root / "docker-compose.yml"
            if source.is_symlink() or source.resolve() != source or not source.is_file() or source.stat().st_size > 128 * 1024:
                raise UninstallError("残留目录缺少可核对的标准 Compose；不删除")
            text = source.read_text(encoding="utf-8")
            if not all(
                re.search(r"(?m)^    container_name: " + re.escape(name) + r"\s*$", text)
                for name in (hooks.products[key].bot_container, hooks.products[key].storage_container)
            ):
                raise UninstallError("残留目录不是所选实例的标准 payload；不删除")
    targets = hooks.backup_targets(editions, containers, remove_proxy) if purge_backups else {}
    backups = {root: hooks.backup_identity(root, pattern) for root, pattern in targets.items()}
    hooks.purge_preflight(editions, containers, selected, remove_proxy, tuple(targets))
    return backups


def mountpoints() -> tuple[Path, ...]:
    def unescape(text: str) -> str:
        return re.sub(r"\\([0-7]{3})", lambda match: chr(int(match[1], 8)), text)

    result = []
    for line in Path("/proc/self/mountinfo").read_text(encoding="utf-8").splitlines():
        parts = line.split()
        if len(parts) < 7 or "-" not in parts:
            raise UninstallError("无法完整核对挂载点；不删除数据")
        result.append(Path(unescape(parts[4])))
    if not result:
        raise UninstallError("挂载点清单为空；不删除数据")
    return tuple(result)


def purge_preflight(
    editions: tuple[str, ...],
    containers: dict[str, Any],
    selected: dict[str, Any],
    remove_proxy: bool,
    backups: tuple[Path, ...] = (),
    *,
    hooks: UninstallHooks | None = None,
) -> None:
    active = default_hooks() if hooks is None else hooks
    active.check_compose_transaction()
    compose_instances = active.read_compose_instances()
    if set(editions) & set(compose_instances) or remove_proxy and compose_instances:
        raise UninstallError("独立 Compose HTTPS 仍依赖共享入口；停止，不删除其入口、状态或证书")
    roots = [Path(active.products[key].install_dir) for key in editions]
    # Never delete shared certificates while another Edition is still present,
    # even if that Edition has no committed HTTPS route yet.
    if remove_proxy and not active.other_edition_present(editions, containers):
        roots.append(Path(active.proxy_root))
    roots.extend(backups)
    points = active.mountpoints()
    for root in roots:
        active.checked_path(root)
        if any(point == root or point.is_relative_to(root) for point in points):
            raise UninstallError("数据目录下仍有挂载点（可能是云盘/FUSE）；不递归删除、不强制卸载，请处理后重新预检")
        for name, item in containers.items():
            if name not in selected and mount_overlaps(item, root):
                raise UninstallError("其他容器正在使用待删除的数据；停止")
    proxy_root = Path(active.proxy_root)
    if (proxy_root in roots and proxy_root.exists()
            and {path.name for path in proxy_root.iterdir()} - (PROXY_CHILDREN | {"transaction.lock"})):
        raise UninstallError("共享代理目录有未知文件；不递归删除")


def build_plan(
    editions: tuple[str, ...],
    session: LocalSession,
    *,
    purge_data: bool = False,
    purge_backups: bool = False,
    hooks: UninstallHooks | None = None,
) -> Plan:
    if editions != ("clouddrive2",):
        raise UninstallError("仅支持卸载 TGCloud 的 CloudDrive2 实例。")
    active = default_hooks() if hooks is None else hooks
    purge_data = purge_data or purge_backups
    active.check_compose_transaction()
    compose_instances = active.read_compose_instances()
    if set(editions) & set(compose_instances):
        raise UninstallError("所选实例已由独立 Compose HTTPS 登记；请使用部署包 HTTPS 工具移除路由，再按 Compose 指南维护；此卸载器不接管")
    containers, networks = active.docker_snapshot(session)
    state = active.read_state()
    journal = Path(active.proxy_root) / "state/external-transaction.json"
    if journal.exists() or journal.is_symlink():
        raise UninstallError("外部入口事务尚未恢复；先用 tgcloud proxy recover 核对，不删除配置或恢复材料。")
    if any(
        key in state.get("external_webdav", {}) or (Path("/opt/tgcloud-webdav") / key / "config.json").exists()
        for key in editions
    ):
        raise UninstallError("所选网关仍被外部 WebDAV 依赖；请先在 tgcloud → 2. 访问入口管理 → 3. 外部 WebDAV 管理 → 7. 卸载外部服务 中处理，不静默中断外部入口。")
    selected, selected_networks = _collect_edition_targets(editions, containers, networks, state, hooks=active)
    remaining = set(state["domains"]) - set(editions)
    # External ingress and retained certificate metadata are never purge targets.
    # Last-route removal still deletes our sites and renewal schedule via adapter.
    remove_proxy = (
        not remaining
        and not state.get("external_webdav")
        and state.get("version") != 3
        and not compose_instances
        and not active.other_edition_present(editions, containers)
    )
    selected_networks.update(_collect_proxy_targets(containers, networks, state, selected, remove_proxy, hooks=active))
    _verify_lan_mount_safety(editions, containers, selected, hooks=active)
    # Purge is allowed only for verified live roots, or recognizable retained
    # standard payloads. Never infer ownership from the name of a directory.
    backups = (
        _collect_purge_targets(editions, containers, selected, remove_proxy, purge_backups, hooks=active)
        if purge_data
        else {}
    )
    return Plan(editions, selected, selected_networks, state, remove_proxy, purge_data, purge_backups, backups)
