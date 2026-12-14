"""Shared external Docker Nginx detection and explicit authorization plan."""
from __future__ import annotations

import json
from typing import Any

from tgcloud.deployment.host import SafeLog
from tgcloud.deployment.proxy.docker_nginx import DockerNginx
from tgcloud.deployment.proxy.external_entry import ExternalEntry
from tgcloud.deployment.proxy.state import (
    ProxyEnvironment,
    dns_diagnostic,
    has_routes,
    validate_public_ipv4,
)
from tgcloud.deployment.ui.presentation import numbered_menu


def confirm_nat_public_ipv4(ui: Any, domain: str, environment: ProxyEnvironment, log: SafeLog) -> str:
    """Ask the operator for an independent console value; never prefill DNS."""
    log("域名 " + domain + " 未匹配本机网卡，可能使用公网 NAT。")
    log(dns_diagnostic(environment, "127.0.0.1"))
    address = ui.ask(
        "云控制台分配给本机的公网 IPv4（留空取消）",
        validate=lambda value: validate_public_ipv4(value) if value else "",
    )
    if not address:
        return ""
    if address not in environment.dns_a:
        raise ValueError("云控制台公网 IPv4 与域名 A 记录不一致，请核对 DNS；未放行 HTTPS。")
    if not ui.confirm("确认该公网 IPv4 直接映射到本机，且已配置 80/443 入站规则？"):
        return ""
    log("本次已人工确认 NAT 公网 IPv4；公网入站仍须通过证书签发及后续外部验收。")
    return address


def select_entry(manager: Any, ui: Any, domain: str, options: dict[str, Any] | None = None, *,
                 environment: ProxyEnvironment | None = None, host_only: bool = False) -> None:
    """Read-only plan; final installation confirmation is still mandatory."""
    options = options or {}
    state = manager.read_state()
    if state.get("version") == 3:
        if options.get("proxy_mode") == "managed":
            raise ValueError("已有外部入口不会在升级时切回独立模式；需独立迁移操作。")
        if options.get("nginx_container") and options["nginx_container"] != state["entry"]["identity"]["name"]:
            raise ValueError("已有外部入口不会静默切换容器；请先导出并核对迁移方案。")
        return
    if has_routes(state):
        if options.get("proxy_mode") == "external_docker":
            raise ValueError("已有独立代理不会自动切换；先使用 proxy migration-plan 核对全部域名及维护窗口。")
        return
    if environment is None:
        environment = manager.probe(domain)
    if options.get("proxy_mode") == "managed":
        if not environment.ports_safe:
            raise ValueError("公网端口已占用，不能强行启用独立 Nginx。")
        return
    if environment.ports_safe and options.get("proxy_mode") != "external_docker":
        return
    candidates = DockerNginx(manager.session).candidates()
    manager.log("\n── HTTPS 入口检测 ──")
    for item in candidates:
        manager.log(item["name"] + "：" + item["kind"] + ("；" + item["reason"] if item["reason"] else ""))
    target = options.get("nginx_container", "")
    if options.get("proxy_mode") == "external_docker":
        if not target or not options.get("authorize_proxy"):
            raise ValueError("显式复用必须同时指定 --nginx-container 和 --authorize-proxy。")
    else:
        if ui is None:
            raise ValueError("非交互环境不能静默接管已有 Nginx；请显式指定入口模式、容器和授权。")
        valid = [item for item in candidates
                 if item["kind"] == "external_docker" and (not host_only or item["network"] == "host")]
        if not valid:
            if host_only:
                manager.log("Compose 首装可复用持有 80 和 443、能访问网关回环端口的 host 网络 Docker Nginx。")
                manager._validate_environment(environment)
            raise ValueError("没有可安全复用的 Docker Nginx；请用 tgcloud proxy export 查看人工接入说明。")
        manager.log("推荐复用已有 Docker Nginx；端口被占用时独立代理不可用。")
        manager.log(numbered_menu(((1, "复用已有代理"), (2, "启用独立代理"),
                                   (3, "查看检测详情"), (0, "返回上级"))))
        while True:
            choice = ui.ask("请选择", default="1")
            if choice == "3":
                for item in candidates:
                    manager.log(json.dumps(item, ensure_ascii=False))
                continue
            if choice == "0":
                raise ValueError("用户取消代理接入，未修改外部配置。")
            if choice == "2":
                raise ValueError("80/443 已被占用；独立模式不可用，不会停止原服务。")
            if choice != "1":
                continue
            break
        manager.log(numbered_menu((number, item["name"]) for number, item in enumerate(valid, 1)))
        chosen = ui.ask("选择目标容器", default="1" if len(valid) == 1 else "")
        if not chosen.isdigit() or not 1 <= int(chosen) <= len(valid):
            raise ValueError("未选择有效容器；不随机选择。")
        target = valid[int(chosen) - 1]["name"]
    entry = DockerNginx(manager.session).plan(target)
    if host_only and entry["network"]["mode"] != "host":
        raise ValueError("Compose 首装仅复用 host 网络 Docker Nginx，以保持网关的回环绑定。")
    if manager.values.get("install_dir", manager.product.install_dir) != manager.product.install_dir:
        raise ValueError("外部复用目前仅自动管理标准实例目录；自定义目录请导出计划人工接入，不在基础安装后才猜测网络归属。")
    adapter = ExternalEntry(manager, entry)
    adapter.preflight(domain)
    entry["certificates"][domain] = adapter.certificate_record(domain)
    manager.log("入口模式：复用外部 Docker Nginx；不停止、不重建原容器，不增加第二层 Nginx。")
    manager.log("目标容器：" + target + "；网络：" + entry["network"]["mode"] + " " + entry["network"]["name"])
    manager.log("专属域名：" + domain + "；站点目录：" + entry["mount"]["conf_dir"])
    if host_only:
        manager.log("仅为此域名添加站点和所需证书资源，检查配置后平滑重载 Nginx。")
    else:
        manager.log("将新增专属站点、私有证书／ACME／认证资源及单一宿主续期任务；只平滑重载原 Nginx。")
    manager.log("证书方式：" + ("复用外部证书，续期仍由原工具负责" if entry["certificates"][domain]["owner"] == "external" else "TGCloud Certbot Webroot 签发与续期"))
    if ui is not None and not ui.confirm("授权按上述范围修改外部 Nginx 专属站点并平滑重载？原网站配置不修改"):
        raise ValueError("未授权接入，未写入任何外部资源。")
    manager.external_plan = entry
