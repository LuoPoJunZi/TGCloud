"""Shared host management menu base; entrypoints wire add-on and Compose handlers."""
from __future__ import annotations

import json
import shlex
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from tgcloud.deployment import (
    architecture,
    host_cli,
    instances,
    runtime,
)
from tgcloud.deployment.host import edition_lock
from tgcloud.deployment.lifecycle import backup, uninstall
from tgcloud.deployment.ops import (
    diagnostics as ops_diagnostics,
)
from tgcloud.deployment.ops import (
    feature_settings as ops_feature_settings,
)
from tgcloud.deployment.ops import (
    listening as ops_listening,
)
from tgcloud.deployment.ops import (
    readiness as ops_readiness,
)
from tgcloud.deployment.ops import (
    users as ops_users,
)
from tgcloud.deployment.ops.readiness import container_state
from tgcloud.deployment.proxy import lan
from tgcloud.deployment.proxy.certificates import parse_certificate_enddate
from tgcloud.deployment.proxy.manager import (
    DomainProxyManager,
    validate_domain,
    validate_email,
)
from tgcloud.deployment.proxy.selection import select_entry
from tgcloud.deployment.ui import choose, terminal
from tgcloud.deployment.ui.presentation import (
    numbered_menu,
    page_heading,
    terminal_report,
)
from tgcloud.persistence import bundle
from tgcloud.version import VERSION

MENU_ITEMS = (
    (1, "服务运行管理"),
    (2, "访问入口管理"),
    (3, "业务功能设置"),
    (4, "健康检查诊断"),
    (5, "实例维护备份"),
    (0, "退出"),
)
SUBMENU_GROUPS = {
    "1": ("服务运行管理", (
        (1, "查看运行状态", "status"),
        (2, "查看运行日志", "logs"),
        (3, "服务启停管理", "control"),
    )),
    "2": ("访问入口管理", (
        (1, "HTTPS 代理与证书", "entry"),
        (2, "网关 WebDAV 凭据", "credentials"),
        (3, "外部 WebDAV 管理", "external_webdav"),
    )),
    "3": ("业务功能设置", (
        (1, "Bot 用户管理", "users"),
        (2, "监听转存管理", "listening"),
        (3, "文件分类设置", "classification"),
        (4, "异常通知设置", "notifications"),
    )),
    "4": ("健康检查诊断", (
        (1, "业务就绪检查", "readiness"),
        (2, "远端写入验收", "verify"),
        (3, "故障诊断报告", "diagnostics"),
    )),
    "5": ("实例维护备份", (
        (1, "实例安装升级", "upgrade"),
        (2, "数据备份管理", "backups"),
        (3, "卸载当前实例", "remove"),
    )),
}
MENU = numbered_menu(MENU_ITEMS) + "\n"
MENU_ACTIONS = tuple(str(number) for number, _ in MENU_ITEMS)


class ManagementBase:
    menu_items = MENU_ITEMS
    submenu_groups = SUBMENU_GROUPS

    def __init__(self, product: Any, session: Any, log: Any, ui: Any, install_dir: str | None = None, *, mode_hint: str | None = None, source_dir: Path | None = None, use_host_cli: bool = False) -> None:
        self.product, self.session, self.log, self.ui = product, session, log, ui
        self.install_dir = install_dir
        self.mode_hint = mode_hint
        self.source_dir = source_dir
        self.use_host_cli = use_host_cli
        self.additional_handlers = {}

    def submenu_entries(self, group: str) -> tuple[str, tuple[tuple[int, str, str], ...]]:
        return self.submenu_groups[group]

    def run_host_cli(self, instance: Any, *args: str, lock_fd: int | None = None) -> tuple[int, str] | None:
        if not self.use_host_cli or not instance.present or instance.directory != Path(self.product.install_dir):
            return None
        try:
            return host_cli.invoke(*args, lock_fd=lock_fd)
        except (OSError, TimeoutError):
            if lock_fd is not None:
                raise
            return None

    def external_webdav(self, instance: Any) -> None:
        raise NotImplementedError

    def upgrade(self, instance: Any) -> None:
        raise NotImplementedError

    def listening(self, instance: Any) -> None:
        ops_listening.manage(self, self.recheck(instance))

    def discover(self) -> Any:
        architecture.check_environment()
        code, _ = self.session.run("command -v docker >/dev/null 2>&1", timeout=10)
        if code == 0:
            uninstall.validate_environment(self.session)
        if self.mode_hint:
            return instances.discover_for_install(self.product, self.session, self.log, install_dir=self.install_dir)
        inventory = instances.docker_inventory(self.session)
        return instances.discover(self.product, inventory, self.session, self.log, install_dir=self.install_dir)

    def recheck(self, previous: Any) -> Any:
        current = self.discover()
        if (current.present != previous.present or current.raw_config != previous.raw_config
                or current.directory != previous.directory or current.version != previous.version
                or current.gateway_image != previous.gateway_image
                or current.source_digest != previous.source_digest):
            raise ValueError("确认之后实例发生变化，请重新选择操作")
        return current

    def mode(self, instance: Any) -> dict[str, Any] | None:
        saved = lan.load_state(self.product)
        if saved:
            if instance.directory != Path(saved["install_dir"]):
                raise ValueError("内网模式记录与实例目录不一致")
            lan.reject_https_route(self.product)
        return saved

    def proxy(self) -> DomainProxyManager:
        manager = DomainProxyManager(
            self.session, self.product, {"vps_host": "127.0.0.1"}, self.log,
            confirm_public_ipv4=lambda domain, environment: terminal.confirm_nat_public_ipv4(self.ui, domain, environment, self.log),
        )
        manager.prepare()
        return manager

    def checked_run(self, command: str, *, timeout: int = 60) -> str:
        code, output = self.session.run(command, stream=self.log, timeout=timeout)
        if code:
            raise RuntimeError("操作未成功，请检查上方脱敏结果；不会自动重复执行")
        return output

    def heading(self, title: str, instance: Any) -> None:
        self.log(page_heading(title, self.product, instance.version))

    def return_to_main(self) -> None:
        self.log("\n" + numbered_menu(((0, "返回上级"),)))
        choose(self.ui, "选择操作", ("0",), "0")

    def read_page(self, instance: Any, operation: Any, refresh: str) -> None:
        """Refresh stays on the same page and re-discovers the selected instance."""
        while True:
            try:
                operation(instance)
            except (ValueError, RuntimeError, TimeoutError, OSError) as exc:
                self.log("检查未完成：" + str(exc) + "；不标记为通过。")
            self.log("\n" + numbered_menu(((1, refresh), (0, "返回上级"))))
            if choose(self.ui, "选择操作", ("0", "1"), "0") == "0":
                return
            instance = self.discover()
            if not instance.present:
                self.log("当前实例已不可用，返回上级；不会自动安装或重建。")
                return

    def container_states(self) -> dict[str, tuple[str, str]]:
        result = {}
        for key, name in (("bot", self.product.bot_container), ("gateway", self.product.storage_container)):
            try:
                code, output = self.session.run("docker inspect --format " + shlex.quote(
                    '{{.State.Status}} {{if .State.Health}}{{.State.Health.Status}}{{else}}none{{end}}')
                    + " " + shlex.quote(name), timeout=15)
                fields = output.strip().split()
                result[key] = container_state(*fields) if not code and len(fields) == 2 else ("未核实", "未核实")
            except (OSError, RuntimeError, TimeoutError):
                result[key] = ("未核实", "未核实")
        return result

    def show_containers(self, instance: Any = None) -> None:
        states = None
        if instance is not None:
            result = self.run_host_cli(instance, "status", "--json")
            if result is not None and result[0] == 0:
                try:
                    report = json.loads(result[1])
                    if report["version"] == instance.version:
                        states = {key: container_state(report[key]["state"], report[key]["health"] or "none")
                                  for key in ("bot", "gateway")}
                except (ValueError, TypeError, KeyError):
                    pass
        if states is None:
            states = self.container_states()
        self.log("Bot 状态：" + states["bot"][0] + "\nBot 健康：" + states["bot"][1]
                 + "\n网关状态：" + states["gateway"][0])

    def show_proxy_report(self, report: Any) -> None:
        values = {"healthy": "本机通过", "nat_unconfirmed": "本机通过，公网 NAT 映射待核对",
                  "not_configured": "未配置", "running_error": "未通过", "certificate_error": "证书检查未通过"}
        self.log("访问模式：HTTPS\n管理地址：" + ("https://" + report.domain if isinstance(report.domain, str) and report.domain else "未配置")
                 + "\n入口检查：" + values.get(report.state, "未核实"))
        markers = dict(report.markers) if isinstance(report.markers, (tuple, list)) else {}
        if markers.get("PROXY_CERT_END"):
            try:
                expiry, days = parse_certificate_enddate(markers["PROXY_CERT_END"])
                self.log("证书到期：" + expiry + (f"（剩余 {days} 天）" if days >= 0 else "（已到期）"))
            except (ValueError, TypeError):
                self.log("证书到期：未核实")
        attempt = markers.get("PROXY_RENEW_ATTEMPT", "")
        try:
            checked = datetime.fromtimestamp(int(attempt), timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC") if str(attempt).isdigit() else "尚无记录"
        except (ValueError, OverflowError, OSError):
            checked = "记录无法识别"
        renewal = {"OK": "通过", "FAILED": "未通过"}.get(markers.get("PROXY_RENEW_RESULT"), "未核实")
        self.log("续期检查：" + checked + "（" + renewal + "）")
        if isinstance(report.statuses, (tuple, list)):
            failed = [title for title, value in report.statuses if value != "通过"]
            if failed:
                self.log("\n未通过项目：\n" + "\n".join(failed))
        if isinstance(report.warnings, (tuple, list)):
            for warning in report.warnings:
                self.log("提醒：" + warning)
        self.log("本机检查不代表外网可达；续期检查不代表实际续签。")

    def status(self, instance: Any, *, title: str = "查看运行状态") -> None:
        self.heading(title, instance)
        self.log("正在检查容器与管理入口，请稍候……")
        self.show_containers(instance)
        saved = self.mode(instance)
        if saved:
            inventory = instances.docker_inventory(self.session)
            entry = lan.inspect_lan(self.product, self.session, inventory)
            if not entry or not entry.get("running"):
                raise RuntimeError("内网管理入口未运行")
            lan.check_entry(self.product, saved["bind_ip"])
            self.log(f"访问模式：内网 HTTP\n管理地址：http://{saved['bind_ip']}:{self.product.management_port}\n入口检查：本机通过")
            self.log("证书：不适用；局域网访问仍需另一设备验证。")
        else:
            self.show_proxy_report(self.proxy().status(inspect_only=True))

    def logs(self, instance: Any) -> None:
        self.heading("查看运行日志", instance)
        result = self.run_host_cli(instance, "logs")
        if result is not None and result[0] == 0:
            self.log(result[1].rstrip())
            return
        self.log("最近 30 分钟，每个服务最多 100 行；以下为脱敏日志快照，不持续刷新。")
        for label, name in (("Bot", self.product.bot_container), (self.product.display_name, self.product.storage_container)):
            self.log("\n── " + label + " 日志 ──\n")
            try:
                code, output = self.session.run("docker logs --since 30m --tail 100 " + shlex.quote(name), timeout=30)
                if code:
                    self.log(label + " 日志读取失败；其他服务日志继续显示。")
                else:
                    self.log(output.rstrip() if output.strip() else "最近 30 分钟暂无日志。")
            except (OSError, RuntimeError, TimeoutError):
                self.log(label + " 日志读取失败；其他服务日志继续显示。")

    def readiness(self, instance: Any) -> None:
        self.heading("业务就绪检查", instance)
        self.log("正在读取最近观察，不追加 Telegram／WebDAV 请求……")
        result = self.run_host_cli(instance, "check", "--json")
        if result is not None and result[0] in {0, 1}:
            report = ops_readiness.parse_report(result[1], instance)
            if report is not None:
                ops_readiness.show_report(report, self.log)
                return
        ops_readiness.check(instance, self.session, self.log)

    def control(self, instance: Any) -> bool:
        self.heading("服务启停管理", instance)
        self.show_containers(instance)
        self.log("\n存储网关停止或重启会中断存储访问。\n" + numbered_menu((
            (1, "启动 Bot"), (2, "停止 Bot"), (3, "重启 Bot"),
            (4, "启动网关"), (5, "停止网关"), (6, "重启网关"), (0, "返回上级"),
        )))
        action = choose(self.ui, "选择操作", ("0", "1", "2", "3", "4", "5", "6"), "0")
        if action == "0":
            return False
        number = int(action) - 1
        name = self.product.bot_container if number < 3 else self.product.storage_container
        verb, label = (("start", "启动"), ("stop", "停止"), ("restart", "重启"))[number % 3]
        if not self.ui.confirm(f"确认{label} {name}？进行中的任务或外部访问可能中断"):
            return False
        with edition_lock(Path("/opt/tgcloud-cli-locks") / (self.product.key + ".lock")) as lock_fd:
            current = self.recheck(instance)
            target = "bot" if number < 3 else "gateway"
            result = self.run_host_cli(current, verb, target, "--yes", lock_fd=lock_fd)
            if result is None or (result[0] == 2 and "用法：tgcloud-host" in result[1]):
                self.checked_run("docker " + verb + " " + shlex.quote(name), timeout=90)
            elif result[0] != 0:
                if result[1].strip():
                    self.log(result[1].strip())
                raise RuntimeError("Go 容器操作未完成，请检查实际运行状态")
        self.log("容器操作已完成；健康状态请另选“查看运行状态”。")
        return True

    def verify(self, instance: Any) -> bool:
        self.heading("WebDAV 验收", instance)
        self.log("验收将创建并清理随机测试文件；不删除已有文件，大小复验不等于云盘官方最终入库。")
        if not instance.running:
            raise ValueError("Bot 未运行，请先启动后验收")
        if not self.ui.confirm("运行 WebDAV 写入验收？仅创建并清理随机测试文件，请先配置云挂载与专用账号"):
            return False
        self.log("\n── 验收进度 ──\n")
        with edition_lock(Path("/opt/tgcloud-cli-locks") / (self.product.key + ".lock")):
            self.recheck(instance)
            output = self.checked_run("docker exec " + shlex.quote(self.product.bot_container) + " python -m app.verify_destination", timeout=600)
            if "TGCLOUD_DESTINATION=OK" not in output.splitlines():
                raise RuntimeError("验收缺少完整成功标记；不自动重试或修改凭据")
        self.log("\n── 验收结果 ──\nWebDAV 写入与远端大小复验通过；云盘官方端最终完成仍需自行确认。")
        return True

    def entry(self, instance: Any) -> bool:
        if self.mode(instance):
            self.status(instance, title="HTTPS 代理与证书")
            self.log("当前是内网 HTTP 模式，不申请证书或隐式切换为公网模式。")
            return True
        self.heading("HTTPS 代理与证书", instance)
        self.log("只管理入口，不升级或重启 Bot／网关。\n\n" + numbered_menu((
            (1, "检查入口状态"), (2, "配置修复入口"), (3, "证书续期演练"), (0, "返回上级"))))
        action = choose(self.ui, "选择操作", ("0", "1", "2", "3"), "1")
        if action == "0":
            return False
        if action == "1":
            self.log("正在检查 HTTPS，请稍候……")
            self.show_proxy_report(self.proxy().status(inspect_only=True))
        elif action == "2":
            manager = self.proxy()
            state = manager.read_state()
            route = state["domains"].get(self.product.key, {})
            domain = route.get("domain") or self.ui.ask("管理页域名（A/AAAA 直指本机；Cloudflare 仅 DNS）", validate=validate_domain)
            email = route.get("email", "") or self.ui.ask("Let's Encrypt 邮箱（可留空）", validate=validate_email)
            select_entry(manager, self.ui, domain)
            detection = manager.detect(domain)
            if detection.state != "detected":
                raise ValueError(detection.message)
            self.log(detection.message)
            if not self.ui.confirm("仅配置/修复 " + domain + " 的 HTTPS？可能短暂中断共享管理入口，不升级或重启 Bot/网关"):
                return False
            with edition_lock(Path("/opt/tgcloud-cli-locks") / (self.product.key + ".lock")):
                self.recheck(instance)
                if manager.read_state() != state:
                    raise ValueError("预览后代理状态发生变化，请重新检测")
                report = manager.configure(domain, email)
                self.log(report.message)
                if report.state != "healthy":
                    raise RuntimeError("HTTPS 修复尚未通过，请核对状态")
        elif action == "3":
            self.log("续期演练使用 ACME 测试流程，不代表正式证书已经续签。")
            if not self.ui.confirm("确认执行证书续期演练？需要外网和 ACME，不会替换正式证书"):
                return False
            with edition_lock(Path("/opt/tgcloud-cli-locks") / (self.product.key + ".lock")):
                self.recheck(instance)
                self.log(self.proxy().maintenance("renew_dry_run"))
        return True

    def backups(self, instance: Any) -> bool:
        self.heading("数据备份管理", instance)
        self.log("实例备份\n" + numbered_menu(((1, "查看历史备份"), (2, "创建实例快照"), (3, "校验实例快照")))
                 + "\n\n共享代理\n" + numbered_menu(((4, "创建代理备份"), (5, "查看代理备份"),
                    (6, "校验代理备份"), (7, "清理代理备份"), (0, "返回上级")))
                 + "\n不提供覆盖运行数据的一键恢复；实例快照不包含下载文件和共享 HTTPS。")
        selected = choose(self.ui, "选择操作", ("0", "1", "2", "3", "4", "5", "6", "7"), "0")
        if selected == "0":
            return False
        # Only presentation numbering changes; retain the established execution
        # branches, locks, identity checks and destructive-operation confirmations.
        action = {"1": "1", "2": "6", "3": "7", "4": "2", "5": "3", "6": "4", "7": "5"}[selected]
        if action == "1":
            result = self.run_host_cli(instance, "backups", "list", "--json")
            if result is not None and result[0] == 0:
                try:
                    items = json.loads(result[1]).get("items", [])
                    for item in items:
                        self.log(f"{item['name']}（{item['size_bytes']} 字节，尚未校验内容）")
                    if not items:
                        self.log("没有受管实例历史备份。")
                    return True
                except (ValueError, TypeError, KeyError):
                    pass
            root = Path(self.product.backup_dir)
            pattern = uninstall.backup_targets((self.product.key,), {}, False)[root]
            identity = uninstall.backup_identity(root, pattern)
            for item in identity[-1] if identity else ():
                self.log(item[0] + f"（{item[3]} 字节，尚未校验内容）")
            if not identity or not identity[-1]:
                self.log("没有受管实例历史备份。")
            return True
        if action in {"6", "7"}:
            parent = Path(self.ui.ask("私密备份目录", default="/opt/tgcloud-snapshots/" + self.product.key))
            backup.output_directory(parent, instance)
            if action == "6":
                self.log("备份配置、业务数据库、Session 和网关配置；不备份云端、downloads、日志、共享代理或附加功能状态。请另存这些资料；导出目录在默认卸载清理范围之外。")
                if not self.ui.confirm("确认短暂停止所选 Bot 与网关创建快照？会暂时中断该网关的管理和外部 WebDAV 读取；不停止其他实例"):
                    return False
                with edition_lock(Path("/opt/tgcloud-cli-locks") / (self.product.key + ".lock")):
                    current = self.recheck(instance)
                    archive = backup.create(current, self.session, parent)
                self.log("实例快照已核验：" + str(archive) + "；原服务已恢复运行状态，仍需检查业务就绪。含敏感信息，请私密离机保存。")
            else:
                archive = Path(self.ui.ask("实例快照归档绝对路径"))
                runtime.safe_path(archive, private=True)
                runtime.safe_path(parent, private=True)
                if not self.ui.confirm("确认在上述私密目录隔离解包并检查？不覆盖运行数据，不启动第二个 Bot"):
                    return False
                result = bundle.preflight(archive, parent, self.product.key, instance.version)
                self.log(f"实例快照结构／数据库预检通过：{result['files']} 文件；不代表运行恢复或全部网关授权已验收。")
            return True
        with edition_lock(Path("/opt/tgcloud-cli-locks") / (self.product.key + ".lock")):
            self.recheck(instance)
            manager = self.proxy()
            if manager.external_entry() and action in {"3", "5"}:
                self.log("外部模式备份位于 /opt/tgcloud-proxy/external-backups，仅含元数据与专属站点；不运行独立代理的整目录清理。可选创建或隔离核验，旧备份需人工保管。")
                return True
            if action == "3":
                go_items = None
                if not manager.external_entry():
                    go_res = self.run_host_cli(instance, "backups", "proxy-list", "--json")
                    if go_res is not None and go_res[0] == 0:
                        try:
                            go_items = json.loads(go_res[1])["items"]
                        except (ValueError, TypeError, KeyError):
                            go_items = None
                items = go_items if go_items is not None else manager.manage_backups("list")["items"]
                for item in items:
                    integrity = {"OK": "通过", "FAILED": "未通过"}.get(item["integrity"], "未核实")
                    self.log(f"{item['name']}（{item['size_bytes']} 字节，完整性：{integrity}）")
            elif action in {"2", "4"}:
                if self.ui.confirm("确认在 VPS 私密目录备份/校验？含证书私钥，不要公开上传；不会覆盖运行数据"):
                    self.log(manager.maintenance("backup" if action == "2" else "drill"))
            else:
                plan = manager.manage_backups("prune-preview", keep=5)["plan"]
                for item in plan["remove"]:
                    self.log("将删除：" + item["name"])
                if plan["remove"] and self.ui.confirm("确认仅删除上述代理备份？保留最近 5 份有效备份；删除不可撤销"):
                    manager.manage_backups("prune", keep=5, plan=plan["plan_id"])
                    self.log("已按复核后的计划清理旧代理备份。")
                elif not plan["remove"]:
                    self.log("没有需要清理的代理备份。")
        return True

    def remove(self, instance: Any) -> bool:
        self.heading("卸载当前实例", instance)
        if instance.directory != Path(self.product.install_dir):
            raise ValueError("现有卸载器只支持标准目录；自定义目录不自动卸载，避免清理错误实例")
        self.log("── 卸载计划 ──\n仅卸载 TGCloud"
                 + "\n将清理：当前实例的容器、配置、数据库、下载及受管备份（以最终预检计划为准）。"
                 + "\n保留：其他部署的容器和数据、云端文件及系统 Docker／Nginx 等软件。")
        self.log("其他部署或入口仍在使用时保留 tgcloud；最后一套完整清理后，核验归属并移除快捷命令及其代码。")
        if not self.ui.confirm("继续查看 TGCloud 的完整卸载计划？"):
            return False
        if uninstall.main(["--edition", self.product.key], friendly=True):
            raise RuntimeError("卸载未完成，请核对结果")
        inventory = instances.docker_inventory(self.session)
        return not ({self.product.bot_container, self.product.storage_container} & inventory) and not instance.directory.exists()

    def dispatch_action(self, action_key: str, instance: Any) -> int | None:
        try:
            if action_key == "upgrade":
                self.upgrade(instance)
                if getattr(self, "exit_after_upgrade", False):
                    return 0
                self.return_to_main()
                return None
            if not instance.present:
                raise ValueError("尚无完整实例，请先安装；不会执行维护操作")
            handlers = {"control": self.control, "entry": self.entry, "verify": self.verify,
                        "backups": self.backups, **self.additional_handlers}
            completed = False
            if action_key in {"status", "logs", "readiness"}:
                operation, refresh = {"status": (self.status, "重新检查"), "logs": (self.logs, "重新读取"),
                                      "readiness": (self.readiness, "重新检查")}[action_key]
                self.read_page(instance, operation, refresh)
            elif action_key == "credentials":
                self.heading("网关 WebDAV 凭据", instance)
                terminal.show_credentials(self.ui, self.product, instance.config, self.log)
                completed = True
            elif action_key == "remove":
                if self.remove(instance):
                    return 0  # The final uninstall may have removed this offline runtime.
            elif action_key == "users":
                ops_users.manage(self, instance)
            elif action_key == "external_webdav":
                self.external_webdav(instance)
            elif action_key == "listening":
                self.listening(instance)
            elif action_key in {"classification", "notifications"}:
                operation = (
                    ops_feature_settings.manage_classification
                    if action_key == "classification"
                    else ops_feature_settings.manage_notifications
                )
                operation(self, instance)
            elif action_key == "diagnostics":
                self.heading("故障诊断报告", instance)
                self.log("正在生成只读诊断报告，请稍候……")
                report = ops_diagnostics.collect(instance, self.session)
                self.log(terminal_report(report))
                if self.ui.confirm("保存已脱敏报告到本机私密目录？不会自动上传"):
                    parent = Path(self.ui.ask("报告目录（绝对路径）", default="/opt/tgcloud-reports"))
                    self.log("报告已保存：" + str(ops_diagnostics.save(report, parent)))
                completed = True
            else:
                completed = handlers[action_key](instance) is not False
            if completed:
                self.return_to_main()
            return None
        except (ValueError, RuntimeError, TimeoutError, OSError) as exc:
            self.log("操作未完成：" + str(exc))
            if action_key == "remove":
                return 1  # Do not offer a fresh install after a partial uninstall.
            self.return_to_main()
            return None

    def run_group(self, group: str, instance: Any) -> int | None:
        title, entries = self.submenu_entries(group)
        items = tuple((number, label) for number, label, _ in entries)
        actions = {str(number): key for number, _, key in entries}
        while True:
            self.log(page_heading(title, self.product) + "\n")
            self.log(numbered_menu((*items, (0, "返回上级"))) + "\n")
            selected = choose(self.ui, "选择操作", ("0", *actions), "0")
            if selected == "0":
                return None
            exit_code = self.dispatch_action(actions[selected], instance)
            if exit_code is not None:
                return exit_code

    def run(self) -> int:
        while True:
            instance = self.discover()
            initialized_only = (getattr(instance, "deployment_mode", None) == "compose"
                                and getattr(instance, "container_ids", (None, None))[0] is None)
            bot_state = ("未安装" if not instance.present else
                         "已初始化，待启动服务" if initialized_only else
                         "运行中" if instance.running else "未运行")
            self.log(f"\n── TGCloud 本地管理 ──\n\nTGCloud版本：v{VERSION}\nBot  系统状态：{bot_state}\n安装目录：{instance.directory}\n\n")
            if not instance.present:
                if self.ui.confirm("TGCloud 尚未安装，是否进入安装向导？"):
                    self.upgrade(instance)
                return 0
            self.log(numbered_menu(self.menu_items) + "\n\n")
            action = choose(self.ui, "选择操作", tuple(str(number) for number, _ in self.menu_items), "0")
            if action == "0":
                return 0
            exit_code = self.run_group(action, instance)
            if exit_code is not None:
                return exit_code
