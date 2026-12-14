"""Host menu for independently owned Compose instances, sharing core operations."""
from __future__ import annotations

import argparse
import os
import shlex
import subprocess  # nosec B404
from collections.abc import Sequence
from pathlib import Path
from types import MappingProxyType
from typing import Any

from tgcloud.compose import (
    access,
    https,
    lifecycle,
    maintenance,
    releases,
    runtime,
    webdav,
)
from tgcloud.compose.https import (
    ComposeInstance,
    ComposeProxyManager,
    owned_file,
    physical_directory,
    run_action,
)
from tgcloud.deployment import architecture, instances, preflight
from tgcloud.deployment.host import LocalSession, SafeLog, edition_lock
from tgcloud.deployment.lifecycle.management import (
    MENU_ITEMS,
    SUBMENU_GROUPS,
    ManagementBase,
)
from tgcloud.deployment.ops import feature_settings, listening, readiness
from tgcloud.deployment.profiles import PRODUCTS
from tgcloud.deployment.releases import source_version
from tgcloud.deployment.ui import choose, terminal
from tgcloud.deployment.ui.presentation import InstallerLog, numbered_menu

COMPOSE_SUBMENU_GROUPS = MappingProxyType({
    **SUBMENU_GROUPS,
    "5": ("实例维护备份", (
        (1, "实例安装升级", "upgrade"),
        (2, "数据备份管理", "backups"),
        (3, "资源安全配置", "resources"),
        (4, "卸载当前实例", "remove"),
    )),
})


class ComposeManagement(ManagementBase):
    menu_items = MENU_ITEMS
    submenu_groups = COMPOSE_SUBMENU_GROUPS

    def __init__(self, root: Path, session: Any, log: Any, ui: Any, *, source: Path | None = None) -> None:
        self.root = root
        self.source = source or root / "https-tools"
        info = runtime.metadata(root, expected_version=source_version(self.source))
        super().__init__(PRODUCTS[info["edition"]], session, log, ui, str(root))
        self.core = ComposeInstance(root, session, log, source=self.source)
        self.additional_handlers = {"resources": self.resources}
        self.exit_after_upgrade = True

    def discover(self) -> instances.Instance:
        containers = self.core.validate(loopback=False, require_running=False, allow_missing=True)
        bot = containers.get(self.product.bot_container, {})
        gateway = containers.get(self.product.storage_container, {})
        item = instances.Instance(self.product, self.root, True, self.core.info["version"],
                                  bool(bot.get("running")), gateway.get("image", ""), dict(self.core.config),
                                  owned_file(self.root / ".env", private=True))
        item.deployment_mode = "compose"
        data = self.root / "data"
        item.bot_pending_start = (
            not item.running and (not bot or bot.get("status") == "created")
            and not os.path.lexists(self.root / lifecycle.JOURNAL)
            and data.is_dir() and not data.is_symlink() and not any(data.iterdir())
        )
        item.container_ids = tuple(containers.get(name, {}).get("id") for name in
                                   (self.product.bot_container, self.product.storage_container))
        self.project = next(((container.get("labels") or {}).get("com.docker.compose.project")
                             for container in (bot, gateway) if container), "tgcloud-compose-" + self.product.key)
        return item

    def recheck(self, previous: instances.Instance) -> instances.Instance:
        current = super().recheck(previous)
        if current.container_ids != previous.container_ids:
            raise ValueError("确认后容器身份发生变化；停止，不操作替代实例")
        return current

    def compose_command(self, *arguments: str, root: Path | None = None) -> str:
        directory = root or self.root
        return "docker compose --project-directory " + shlex.quote(str(directory)) + " -f " + shlex.quote(
            str(directory / "docker-compose.yml")) + " --project-name " + shlex.quote(self.project) + " " + shlex.join(arguments)

    def proxy(self) -> ComposeProxyManager:
        return ComposeProxyManager(self.core, self.ui)

    def status(self, instance: instances.Instance, *, title: str = "查看运行状态") -> None:
        self.heading(title, instance)
        self.log("部署方式：独立 Docker Compose")
        self.show_containers()
        plan = access.read_access(self.root, self.product.key)
        if plan is None or plan["mode"] == "local":
            address = instance.config.get("TGCLOUD_BIND_IP", "127.0.0.1")
            self.log(f"管理地址：http://{address}:{self.product.management_port}\n仅供本机或可信内网；跨网络请配置 HTTPS。")
        elif plan["mode"] == "external":
            self.log("管理入口由已有反向代理负责；请在 HTTPS 菜单导出配置并独立验收。")
        else:
            self.show_proxy_report(self.proxy().inspect_status())

    def entry(self, instance: instances.Instance) -> bool:
        self.heading("HTTPS 代理与证书", instance)
        actions = {"1": "configure", "2": "status", "3": "renewal-dry-run", "4": "remove",
                   "5": "export-existing", "6": "proxy-backup"}
        self.log(numbered_menu(((1, "配置管理域名"), (2, "检查入口状态"), (3, "证书续期演练"),
                                 (4, "移除管理域名"), (5, "导出代理配置"), (6, "备份共享代理"), (0, "返回上级"))))
        selected = choose(self.ui, "选择操作", ("0", *actions), "0")
        if selected != "0":
            self.recheck(instance)
            run_action(actions[selected], self.core, self.proxy(), self.ui)
        return selected != "0"

    def listen_action(self, instance: instances.Instance, action: str) -> int:
        with edition_lock(Path("/opt/tgcloud-cli-locks") / (self.product.key + ".lock")):
            current = self.recheck(instance)
            if not current.running:
                raise ValueError("请先启动当前 Compose Bot")
            return listening.account_command(self.product, action)

    def external_webdav(self, instance: instances.Instance) -> None:
        webdav.open_menu(self, self.recheck(instance))

    def control(self, instance: instances.Instance) -> bool:
        self.heading("服务启停管理", instance)
        self.log(numbered_menu(((1, "启动 Bot"), (2, "停止 Bot"), (3, "重启 Bot"),
            (4, "启动网关"), (5, "停止网关"), (6, "重启网关"),
            (7, "暂停调度"), (8, "恢复调度"), (0, "返回上级"))))
        action = choose(self.ui, "选择操作", tuple(str(n) for n in range(9)), "0")
        if action == "0":
            return False
        if not self.ui.confirm("确认此操作仅作用于当前实例？服务启停可能中断传输或外部读取"):
            return False
        with edition_lock(Path("/opt/tgcloud-cli-locks") / (self.product.key + ".lock")):
            current = self.recheck(instance)
            if action in {"7", "8"}:
                if not current.running:
                    raise ValueError("请先启动 Bot；不直接修改离线数据库")
                result = feature_settings.request(self, current, "queue-pause" if action == "7" else "queue-resume")
                value = result.get("queue", {})
                if type(value.get("paused")) is not bool or type(value.get("active")) is not int:
                    raise ValueError("调度控制协议无法核实；旧版可在 Bot 使用 /pause 或 /resume")
                self.log("已暂停新任务，活动任务将继续完成。" if value["paused"] else "已恢复调度；仍须满足资源与目的端检查。")
            else:
                index = int(action) - 1
                service = self.product.bot_service if index < 3 else self.product.key
                verb = ("start", "stop", "restart")[index % 3]
                self.checked_run(self.compose_command(verb, service), timeout=90)
        return True

    def backups(self, instance: instances.Instance) -> bool:
        return maintenance.backups(self, instance)

    def resources(self, instance: instances.Instance) -> bool:
        return maintenance.resources(self, instance)

    def first_https_plan(self, instance: instances.Instance) -> dict[str, Any] | None:
        if not instance.bot_pending_start:
            return None
        plan = access.read_access(self.root, self.product.key)
        return plan if plan and plan["mode"] == "managed" else None

    def upgrade(self, instance: instances.Instance) -> bool | None:
        plan = self.first_https_plan(instance)
        self.exit_after_upgrade = plan is None
        if plan is not None:
            return lifecycle.start_initial(self, self.discover(), plan=plan)
        return lifecycle.upgrade(self, instance)

    def remove(self, instance: instances.Instance) -> bool:
        return lifecycle.uninstall(self, instance)


def initialize(root: Path, session: Any, log: Any, ui: Any) -> bool | None:
    """Use the same isolated setup service; never mount the Docker daemon."""
    physical_directory(root)
    if (root / ".env").exists():
        return
    releases.verify_tools(root)
    info = runtime.metadata(root)
    if not ui.confirm("尚未初始化，先构建本地镜像并进入逐项填写向导？仅生成本目录配置"):
        raise ValueError("未初始化；没有启动业务容器")
    architecture.check_docker(session)
    command = "docker compose --project-directory " + shlex.quote(str(root)) + " -f " + shlex.quote(str(root / "docker-compose.yml"))
    code, _ = session.run(command + " build --pull tgcloud-clouddrive2-bot setup", timeout=1800)
    if code:
        raise ValueError("本地候选构建失败；未初始化或启动 Bot")
    https.local_image_identity(session, info, root)
    arguments = ["docker", "compose", "--project-directory", str(root), "-f", str(root / "docker-compose.yml"), "run", "--rm", "--no-deps", "--pull", "never", "setup"]
    # The terminal is inherited for credentials; never capture its contents.
    if not os.isatty(0) or not os.isatty(1):
        with open("/dev/tty", "r+b", buffering=0) as tty:
            if not os.isatty(tty.fileno()):
                raise ValueError("初始化需要自己的 SSH 交互终端")
            result = subprocess.run(arguments, stdin=tty, stdout=tty, stderr=tty, check=False)  # nosec B603
    else:
        result = subprocess.run(arguments, check=False)  # nosec B603
    if result.returncode:
        raise ValueError("Compose 初始化未完成；保留现有文件，请核对")
    log("初始化完成；请先在网关后台挂载存储并配置专用 WebDAV 账号。")
    return True


def main(argv: Sequence[str] | None = None, *, session: Any = None, ui: Any = None, log: Any = None) -> int:
    parser = argparse.ArgumentParser(description="TGCloud Compose 本地管理；不接管脚本实例或未知容器")
    parser.add_argument("action", nargs="?", default="manage", choices=("manage", "status", "check", "upgrade", "uninstall"))
    parser.add_argument("--root", type=Path, default=Path.cwd())
    args = parser.parse_args(argv)
    log = log or InstallerLog(SafeLog())
    own_ui = ui is None
    try:
        preflight.validate_host()
        architecture.check_environment()
        session = session or LocalSession(log)
        if ui is None:
            ui = terminal.Terminal()
            ui.friendly = True
        root = args.root.absolute()
        if root.resolve() != root:
            raise ValueError("Compose 目录经过链接；停止")
        # A newer helper may verify and upgrade an older installed bundle.
        if args.action == "upgrade":
            runtime.metadata(root, expected_version=None)
        else:
            runtime.metadata(root)
        releases.verify_tools(root)
        initialized = initialize(root, session, log, ui)
        manager = ComposeManagement(root, session, log, ui)
        if args.action == "manage":
            if initialized:
                instance = manager.discover()
                if manager.first_https_plan(instance) is not None:
                    manager.dispatch_action("upgrade", instance)
            return manager.run()
        instance = manager.discover()
        if args.action == "check":
            return 0 if readiness.check(instance, session, log) else 1
        else:
            getattr(manager, {"status": "status", "upgrade": "upgrade", "uninstall": "remove"}[args.action])(instance)
        return 0
    except runtime.ComposeError as exc:
        log("Compose 操作未完成：" + str(exc))
        return 1
    except (ValueError, RuntimeError, OSError, KeyError, TypeError):
        log("Compose 操作未完成；请核对版本、目录归属、容器身份及上方脱敏结果。未自动接管其他实例。")
        return 1
    except (KeyboardInterrupt, EOFError):
        log("操作中断；保留数据和维护记录，请重新查看状态。")
        return 130
    finally:
        if own_ui and ui is not None:
            ui.close()


if __name__ == "__main__":
    raise SystemExit(main())
