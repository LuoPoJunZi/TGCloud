"""Shared, transactional HTTPS management for both TGCloud editions.

Rendering and parsing helpers are deterministic. Offline Linux CLI regressions
exercise safety decisions without contacting Docker, DNS, Nginx, Certbot or
Let's Encrypt; the host execution boundary is injected.
"""

from __future__ import annotations

from .certificates import (
    _CERTIFICATE_CHECK_SCRIPT,
    PROXY_ROOT,
    dry_run_cleanup_script,
    parse_certificate_enddate,
    renewal_dry_run_command,
    renewal_summary,
    renewal_warnings,
)
from .state import (
    _EMAIL_RE,
    _FQDN_RE,
    _MARKER_RE,
    EDITION_BACKEND_PORTS,
    STATE_VERSION,
    SUPPORTED_EDITIONS,
    DomainRoute,
    ProxyEnvironment,
    ProxyReport,
    _marker_addresses,
    dns_diagnostic,
    dns_matches_environment,
    empty_state,
    has_routes,
    nat_public_ipv4_candidate,
    normalize_state,
    parse_environment,
    parse_markers,
    public_endpoint_error,
    routes_from_state,
    state_with_route,
    state_without_route,
    validate_domain,
    validate_email,
    validate_public_ipv4,
)

__all__ = ['CERTBOT_IMAGE', 'EDITION_BACKEND_PORTS', 'NGINX_IMAGE', 'PROXY_CERTBOT_CONTAINER', 'PROXY_NGINX_CONTAINER', 'PROXY_ROOT', 'STATE_VERSION', 'SUPPORTED_EDITIONS', '_CERTIFICATE_CHECK_SCRIPT', '_EMAIL_RE', '_FQDN_RE', '_MARKER_RE', 'DomainProxyManager', 'DomainRoute', 'ProxyEnvironment', 'ProxyReport', '_marker_addresses', 'dns_diagnostic', 'dns_matches_environment', 'dry_run_cleanup_script', 'empty_state', 'install_config_command', 'normalize_state', 'parse_certificate_enddate', 'parse_environment', 'parse_markers', 'render_bootstrap_conf', 'render_certbot_loop', 'render_compose', 'render_config_set', 'render_default_conf', 'render_nginx_conf', 'render_route_conf', 'renewal_dry_run_command', 'renewal_summary', 'renewal_warnings', 'routes_from_state', 'state_with_route', 'state_without_route', 'validate_domain', 'validate_email']

import json
import shlex
import signal  # noqa: F401 - re-exported for compatibility with test patches
import uuid
from collections.abc import Callable
from contextlib import AbstractContextManager
from dataclasses import replace
from pathlib import Path
from typing import Any, Protocol

from tgcloud.deployment.profiles import PRODUCTS, ProductProfile, require_product

from .external_entry import selected_entry
from .maintenance import parse_compose_registry, validate_compose_routes
from .maintenance_ops import _ProxyMaintenanceMixin
from .ownership import (  # noqa: F401 - compat
    PROXY_NETWORK,
    PROXY_PROJECT,
)
from .rendering import (
    CERTBOT_IMAGE,
    NGINX_IMAGE,
    PROXY_CERTBOT_CONTAINER,
    PROXY_NGINX_CONTAINER,
    render_bootstrap_conf,
    render_certbot_loop,
    render_compose,
    render_config_set,
    render_default_conf,
    render_nginx_conf,
    render_route_conf,
)
from .runtime_ops import _ProxyRuntimeMixin
from .scripts import (
    _certbot_mount_check_command as _scripts_certbot_mount_check_command,
)
from .scripts import (
    command_failure_summary,
    defer_interruptions,
    environment_probe_command,
    raise_missing_host_tools,
    verification_statuses,
)
from .scripts import (
    install_config_command as _scripts_install_config_command,
)
from .scripts import (
    proxy_lock_command as _scripts_proxy_lock_command,
)
from .scripts import (
    status_command as _scripts_status_command,
)
from .webdav_probe import check_public_denials


def _certbot_mount_check_command(*, proxy_root: str | None = None) -> str:
    return _scripts_certbot_mount_check_command(
        proxy_root=PROXY_ROOT if proxy_root is None else proxy_root
    )


def status_command(product: ProductProfile, domain: str, *, proxy_root: str | None = None) -> str:
    return _scripts_status_command(
        product, domain, proxy_root=PROXY_ROOT if proxy_root is None else proxy_root
    )


def install_config_command(
    remote: str, *, external_auth: bool = False, proxy_root: str | None = None
) -> str:
    return _scripts_install_config_command(
        remote,
        external_auth=external_auth,
        proxy_root=PROXY_ROOT if proxy_root is None else proxy_root,
    )


def proxy_lock_command(*, proxy_root: str | None = None) -> str:
    return _scripts_proxy_lock_command(
        proxy_root=PROXY_ROOT if proxy_root is None else proxy_root
    )


class RemoteLike(Protocol):
    def run(
        self,
        command: str,
        *,
        sudo: bool = False,
        stream: Callable[[str], None] | None = None,
        timeout: float | None = None,
    ) -> tuple[int, str]: ...

    def sftp(self) -> Any: ...

    def hold_lock(
        self, command: str, *, sudo: bool = False, timeout: float = 15
    ) -> AbstractContextManager[None]: ...


class DomainProxyManager(_ProxyRuntimeMixin, _ProxyMaintenanceMixin):
    """Orchestrate a shared proxy through an already authenticated SSH session."""

    @staticmethod
    def _proxy_root() -> str:
        return PROXY_ROOT

    @staticmethod
    def _certbot_container() -> str:
        return PROXY_CERTBOT_CONTAINER

    @staticmethod
    def _nginx_container() -> str:
        return PROXY_NGINX_CONTAINER

    def __init__(
        self,
        session: RemoteLike,
        product: ProductProfile,
        values: dict[str, str],
        log: Callable[[str], None],
        *,
        confirm_public_ipv4: Callable[[str, ProxyEnvironment], str] | None = None,
    ) -> None:
        require_product(product)
        self.session = session
        self.product = product
        self.values = values
        self.log = log
        self.use_sudo = False
        self.confirm_public_ipv4 = confirm_public_ipv4
        self._nat_confirmation: tuple[str, str, tuple[str, ...], tuple[str, ...], frozenset[str]] | None = None
        self.external_plan: dict | None = None
        self._entry_state: dict | None = None
        self._expected_compose_sha256: str | None = None
        self.installer_source: Path | None = None

    def external_entry(self, state: dict[str, Any] | None = None) -> Any:
        return selected_entry(self, state)

    def prepare(self) -> None:
        code, output = self.session.run("id -u", timeout=10)
        uid = output.strip().splitlines()[-1] if output.strip() else ""
        if code != 0 or not uid.isdigit():
            raise RuntimeError("无法确认 VPS 用户权限。")
        self.use_sudo = uid != "0"
        if self.use_sudo and not self.values.get("sudo_password"):
            code, _ = self.session.run("sudo -n true", timeout=10)
            if code != 0:
                raise RuntimeError("配置 HTTPS 需要 root 或可用的 sudo 权限。")

    def _run(self, command: str, *, timeout: float = 60) -> tuple[int, str]:
        return self.session.run(command, sudo=self.use_sudo, timeout=timeout)

    def read_state(self) -> dict[str, Any]:
        command = f"""
if [[ -f {PROXY_ROOT}/state/domains.json ]]; then
  cat {PROXY_ROOT}/state/domains.json
elif docker container inspect {PROXY_NGINX_CONTAINER} >/dev/null 2>&1 \
  || [[ -f {PROXY_ROOT}/docker-compose.yml ]] \
  || find {PROXY_ROOT}/nginx/conf.d -maxdepth 1 -type f -name '*.conf' -print -quit 2>/dev/null | grep -q .; then
  printf 'TGCLOUD_PROXY_STATE_MISSING_WITH_RUNTIME=1\\n'
  exit 3
fi
"""
        code, output = self._run("bash -c " + shlex.quote(command), timeout=10)
        if code == 3 or "TGCLOUD_PROXY_STATE_MISSING_WITH_RUNTIME=1" in output:
            raise RuntimeError(
                "检测到共享代理运行文件但缺少 domains.json。为避免覆盖未知域名，已停止；请先人工核对 /opt/tgcloud-proxy。"
            )
        if code != 0:
            raise RuntimeError("无法读取共享代理状态；不会覆盖现有配置。")
        state = normalize_state(output)
        self._entry_state = state
        return state

    def recheck_install_entry(self, domain: str, *, present: bool, configure: bool) -> None:
        if not domain or self._entry_state is None or self.external_plan is not None:
            return
        expected = self._entry_state
        if self.read_state() != expected:
            raise ValueError("确认后共享 HTTPS 状态已变化；请重新预检")
        if not configure:
            if self.status(expected).state != "healthy":
                raise ValueError("确认后 HTTPS 入口检查未通过；请先单独修复")
            return
        environment = self.probe(domain)
        if present:
            self._validate_environment(environment)
        else:
            error = public_endpoint_error(environment, self.values["vps_host"])
            if error:
                raise ValueError(error + "\n" + dns_diagnostic(environment, self.values["vps_host"]))

    def probe(self, domain: str) -> ProxyEnvironment:
        observed = self._native_read("probe", domain)
        if observed is None:
            code, output = self._run(environment_probe_command(self.product, domain), timeout=30)
            raise_missing_host_tools(output)
            if code != 0:
                raise RuntimeError("无法完成域名、Docker 与端口环境检测。")
            environment = parse_environment(output)
        else:
            environment = ProxyEnvironment(
                observed["core"], observed["docker"], observed["port_80"], observed["port_443"],
                tuple(observed["dns_a"]), tuple(observed["dns_aaaa"]), tuple(observed["local_addresses"]),
            )
        # A plain port probe remains a pure probe. Entry callers read state
        # explicitly; write paths always re-read it under the shared lock.
        adapter = self.external_entry(self._entry_state or {"version": 1, "domains": {}})
        if adapter:
            environment = adapter.environment(domain, environment)
        if self._nat_confirmation is not None:
            saved_domain, address, dns_a, dns_aaaa, local = self._nat_confirmation
            if (domain == saved_domain and environment.dns_a == dns_a and environment.dns_aaaa == dns_aaaa
                    and local <= set(environment.local_addresses)
                    and nat_public_ipv4_candidate(environment) == address):
                return replace(environment, confirmed_public_ipv4=address)
            self._nat_confirmation = None
        return environment

    def confirm_nat(self, domain: str, environment: ProxyEnvironment) -> ProxyEnvironment:
        """Confirm only during interactive preflight, before the write lock."""
        if (dns_matches_environment(environment, self.values["vps_host"]) or not environment.ports_safe
                or self.confirm_public_ipv4 is None or not nat_public_ipv4_candidate(environment)):
            return environment
        supplied = self.confirm_public_ipv4(domain, environment)
        if not supplied:
            return environment
        address = validate_public_ipv4(supplied)
        if address != nat_public_ipv4_candidate(environment):
            raise ValueError("云控制台公网 IPv4 与域名 A 记录不一致；未放行 HTTPS。")
        self._nat_confirmation = (domain, address, environment.dns_a, environment.dns_aaaa,
                                  frozenset(environment.local_addresses))
        return replace(environment, confirmed_public_ipv4=address)

    def _validate_environment(self, environment: ProxyEnvironment) -> None:
        if environment.core != "OK":
            raise RuntimeError(f"请先完成 {self.product.display_name} 基础部署并确认管理页在 VPS 回环端口可访问。")
        if environment.docker != "OK":
            raise RuntimeError("VPS 上的 Docker Compose 不可用，请先完成基础环境部署。")
        error = public_endpoint_error(environment, self.values["vps_host"])
        if error:
            raise RuntimeError(error + "\n" + dns_diagnostic(environment, self.values["vps_host"]))

    def _commit_state(self, state: dict[str, Any]) -> None:
        state = normalize_state(json.dumps(state))
        content = json.dumps(state, ensure_ascii=True, indent=2, sort_keys=True) + "\n"
        remote = self._upload_files({"domains.json": content})
        staged = f"{PROXY_ROOT}/state/.domains-{uuid.uuid4().hex}.json"
        try:
            code, _ = self._run(
                f"install -d -m 700 {PROXY_ROOT} {PROXY_ROOT}/state && "
                f"install -m 600 {remote}/domains.json {staged} && "
                f"mv -f -- {staged} {PROXY_ROOT}/state/domains.json",
                timeout=15,
            )
            if code != 0:
                raise RuntimeError("共享代理状态文件提交失败；已开始回退。")
        finally:
            # Cleanup must not turn an already committed state into a rollback.
            # Otherwise domains.json and the restored runtime would disagree.
            for cleanup, command in (
                (self._run, f"rm -f -- {staged}"),
                (self.session.run, f"rm -rf -- {remote}"),
            ):
                try:
                    code, _ = cleanup(command, timeout=20)
                    if code != 0:
                        self.log("警告：HTTPS 临时文件清理未完成；请人工核对，状态提交结果保持不变。")
                except Exception:  # noqa: BLE001 - best-effort cleanup boundary
                    self.log("警告：HTTPS 临时文件清理未完成；请人工核对，状态提交结果保持不变。")

    def _ensure_state_file(self, state: dict[str, Any]) -> None:
        """Mark a newly created proxy as managed before the first mutation."""
        code, _ = self._run(f"test -f {PROXY_ROOT}/state/domains.json", timeout=10)
        if code == 0:
            return
        if code != 1:
            raise RuntimeError("无法确认共享代理状态文件是否存在。")
        self._commit_state(state)

    def status(self, state: dict[str, Any] | None = None, *, inspect_only: bool = False) -> ProxyReport:
        current = state or self.read_state()
        adapter = self.external_entry(current)
        if adapter:
            return adapter.status(current, inspect_only=inspect_only)
        item = current["domains"].get(self.product.key)
        if not item:
            return ProxyReport("", "not_configured", "当前实例尚未配置域名访问。", ())
        domain = item["domain"]
        native = self._native_status(domain, current)
        if native is not None:
            code, output, markers = native
        else:
            code, output = self._run(
                status_command(self.product, domain, proxy_root=self._proxy_root()),
                timeout=90,
            )
            markers = parse_markers(output)
        if code != 0 or markers.get("PROXY_STATUS") != "OK":
            self.log(
                "TGCLOUD_PROXY_STATUS_SCRIPT=FAILED: "
                f"exit={code}, completion_marker="
                f"{'present' if markers.get('PROXY_STATUS') == 'OK' else 'missing'}"
            )
            detail = command_failure_summary(output)
            if detail:
                self.log("域名状态检查脚本详情（已脱敏）：\n" + detail)
            return ProxyReport(
                domain,
                "running_error",
                "域名状态检查脚本未完整执行；没有把缺失结果误判为业务失败。",
                (("状态检查脚本", "失败"),),
                tuple(sorted(markers.items())),
            )
        statuses = verification_statuses(markers)
        if any(value != "通过" for _, value in statuses):
            state_name = "certificate_error" if markers.get("PROXY_CERT") == "FAILED" else "running_error"
            return ProxyReport(
                domain,
                state_name,
                "域名路由存在，但至少一项运行检查未通过。",
                statuses,
                tuple(sorted(markers.items())),
            )
        expiry = ""
        days_text = ""
        warnings = list(renewal_warnings(markers))
        if markers.get("PROXY_CERT_END"):
            expiry, days = parse_certificate_enddate(markers["PROXY_CERT_END"])
            days_text = f"，剩余约 {days} 天"
            if days <= 21:
                warnings.append("证书剩余不足 22 天，请检查自动续期是否成功。")
        return ProxyReport(
            domain,
            "healthy",
            f"VPS 本机 https://{domain} 自检通过；证书到期日 {expiry}{days_text}。"
            "公网连通性仍需从你的电脑或外部网络单独验收。"
            + "".join("\n提醒：" + text for text in warnings) + renewal_summary(markers),
            statuses,
            tuple(sorted(markers.items())),
            tuple(warnings),
        )

    def detect(self, domain: str) -> ProxyReport:
        environment = self.confirm_nat(domain, self.probe(domain))
        statuses = (
            (f"{self.product.display_name} 基础服务", "通过" if environment.core == "OK" else "失败"),
            ("Docker Compose", "通过" if environment.docker == "OK" else "失败"),
            ("80 端口", "通过" if environment.port_80 in {"FREE", "OWN"} else "失败"),
            ("443 端口", "通过" if environment.port_443 in {"FREE", "OWN"} else "失败"),
            ("DNS 指向当前 VPS", "通过" if dns_matches_environment(environment, self.values["vps_host"]) else "失败"),
        )
        state = "detected" if all(value == "通过" for _, value in statuses) else "detected_error"
        return ProxyReport(
            domain,
            state,
            "环境检测完成。" + dns_diagnostic(environment, self.values["vps_host"]),
            statuses,
        )

    def configure(self, domain: str, email: str) -> ProxyReport:
        domain = validate_domain(domain)
        email = validate_email(email)
        helper = self._native_tool()
        if helper is not None:
            expected = self._entry_state["domains"].get(self.product.key, {}).get("domain", "")
            confirmed = (self._nat_confirmation[1] if self._nat_confirmation and self._nat_confirmation[0] == domain else "")
            arguments = self._native_arguments("configure", domain)
            command = "exec " + shlex.join((str(helper), *arguments, email, confirmed, expected))
            code, output = self.session.run(command, stream=self.log, timeout=2300, shutdown_grace=440, stream_recovery=True)
            if code or "TGCLOUD_HTTPS=OK" not in output.splitlines():
                raise RuntimeError("共享 HTTPS 未通过；基础服务和数据保留，可用 --configure-https 单独修复。")
            return self.status()
        with self.session.hold_lock(proxy_lock_command(), sudo=self.use_sudo):
            return self._configure_locked(domain, email)

    def _check_compose_owner(self, state: dict[str, Any], *, all_routes: bool = False) -> None:
        """Run under the global lock before a generic writer changes a route."""
        # A bounded, read-only host probe. No downloaded code or instance .env is
        # executed. Refuse uncertain transactions and linked/private-file aliases.
        script = f"""import stat, sys
from pathlib import Path
root = Path({PROXY_ROOT!r})
path = root / 'state/compose-instances.json'
journal = root / 'state/compose-transaction.json'
if journal.exists() or journal.is_symlink():
    raise SystemExit(3)
if path.exists() or path.is_symlink():
    if path.resolve() != path or any(parent.is_symlink() or parent.exists() and not parent.is_dir() for parent in path.parents):
        raise SystemExit(4)
    info = path.lstat()
    if not stat.S_ISREG(info.st_mode) or info.st_uid != 0 or info.st_mode & 0o077 or info.st_nlink != 1 or info.st_size > 65536:
        raise SystemExit(5)
    sys.stdout.buffer.write(path.read_bytes())
"""
        code, output = self._run("python3 -c " + shlex.quote(script), timeout=10)
        if code:
            raise RuntimeError("Compose HTTPS 归属或事务状态无法安全核对；停止，不覆盖共享入口。")
        if not output.strip():
            return
        try:
            registry = parse_compose_registry(output)
            validate_compose_routes(registry, state)
        except (ValueError, TypeError):
            raise RuntimeError("Compose HTTPS 归属清单无法识别或与路由不一致；停止，不覆盖共享入口。") from None
        if all_routes and registry["instances"]:
            raise RuntimeError("共享代理仍承载 Compose HTTPS；请先用对应部署包移除这些路由，再安排入口迁移。")
        if self.product.key in registry["instances"]:
            raise RuntimeError("当前实例的 HTTPS 由独立 Compose 部署管理；请使用原部署包的 HTTPS 工具修改或移除。")

    def _configure_locked(self, domain: str, email: str) -> ProxyReport:
        self.log("TGCLOUD_STAGE=HTTPS_ENV")
        previous = self.read_state()
        self._check_compose_owner(previous)
        adapter = self.external_entry(previous)
        if adapter:
            return adapter.configure(domain, email, already_locked=True)
        target = state_with_route(previous, self.product, domain)
        environment = self.probe(domain)
        self._validate_environment(environment)
        self._ensure_state_file(previous)
        bootstrap_state = previous
        repairing_existing_certificate = False
        current_route = previous["domains"].get(self.product.key)
        if (
            current_route
            and current_route["domain"] == domain
            and not self._certificate_valid(domain)
        ):
            bootstrap_state = state_without_route(previous, self.product.key)
            repairing_existing_certificate = True
            self.log("现有域名的证书或续期配置不可用；将使用安全 ACME 引导模式修复。")
        self.log("环境检查通过；正在启用仅用于 ACME 的安全 HTTP 引导配置。")
        committed = False
        try:
            self.log("TGCLOUD_STAGE=ACME")
            self._activate(bootstrap_state, candidate=domain)
            self.log("TGCLOUD_STAGE=CERTIFICATE")
            self._obtain_certificate(domain, email)
            self._activate(target)
            code, _ = self._compose("up -d certbot", timeout=180)
            if code != 0:
                raise RuntimeError("证书续期容器启动失败。")
            self.log("TGCLOUD_STAGE=HTTPS_VERIFY")
            report = self.status(target)
            if report.state != "healthy":
                failed = [title for title, value in report.statuses if value != "通过"]
                for title, value in report.statuses:
                    self.log(f"TGCLOUD_PROXY_CHECK={title}:{value}")
                raise RuntimeError(
                    "域名访问最终自检未通过："
                    + "、".join(failed or ["状态输出不完整"])
                    + "。详细结果已写入运行日志；域名配置未提交。"
                )
            with defer_interruptions():
                self._commit_state(target)
                committed = True
            return report
        except (Exception, KeyboardInterrupt):
            if committed:
                # Cancellation after the atomic commit must not restore an old
                # runtime while domains.json already describes the new route.
                raise
            try:
                with defer_interruptions():
                    if has_routes(previous):
                        try:
                            self._activate(previous)
                        except Exception:
                            if not repairing_existing_certificate:
                                raise
                            self._activate(bootstrap_state, candidate=domain)
                        code, _ = self._compose("up -d certbot", timeout=120)
                    else:
                        self._install_config(previous)
                        code, _ = self._compose("stop nginx certbot", timeout=60)
                    if code:
                        raise RuntimeError("代理回退容器操作失败")
            except (Exception, KeyboardInterrupt) as rollback_error:  # noqa: BLE001 - rollback boundary
                self.log(f"警告：共享代理自动回退未完全成功：{type(rollback_error).__name__}")
            raise

    def _verify_remaining_routes(self, state: dict[str, Any]) -> None:
        for edition in state["domains"]:
            retained = DomainProxyManager(
                self.session, PRODUCTS[edition], self.values, self.log
            )
            retained.use_sudo = self.use_sudo
            report = retained.status(state)
            if report.state != "healthy":
                raise RuntimeError(
                    f"剩余 {PRODUCTS[edition].display_name} 的 HTTPS 自检未通过；已开始回退。"
                )
        if state.get("external_webdav"):
            for route in state["external_webdav"].values():
                check_public_denials(route)

    def apply_shared_state_locked(self, target: dict[str, Any], *, domain: str = "", email: str = "", verify: Callable[..., Any] | None = None,
                                  verify_remaining: bool = True) -> None:
        """Called under the existing proxy lock; preserve every other owner.

        External callers revoke authentication before changing credentials. A
        failed activation never restores an enabled external route.
        """
        adapter = self.external_entry()
        if adapter:
            adapter.transaction(target, domain=domain, email=email, verify=verify, verify_remaining=verify_remaining)
            return
        target = normalize_state(json.dumps(target))
        previous = self.read_state()
        fallback = normalize_state(json.dumps(previous))
        key = self.product.key
        if key in fallback.get("external_webdav", {}):
            fallback["external_webdav"][key]["enabled"] = False
        self._ensure_state_file(previous)
        committed = False
        try:
            if domain and not self._certificate_valid(domain):
                self._validate_environment(self.probe(domain))
                self._activate(previous, candidate=domain)
                self._obtain_certificate(domain, validate_email(email))
            self._activate(target)
            code, _ = self._compose("up -d certbot", timeout=180)
            if code:
                raise RuntimeError("共享续期配置未启动。")
            if verify_remaining:
                self._verify_remaining_routes(target)
            if verify:
                verify()
            with defer_interruptions():
                self._commit_state(target)
                committed = True
        except (Exception, KeyboardInterrupt):
            if not committed:
                with defer_interruptions():
                    try:
                        if has_routes(fallback):
                            self._activate(fallback)
                            self._compose("up -d certbot", timeout=180)
                        else:
                            self._install_config(fallback)
                            self._compose("stop nginx certbot", timeout=60)
                        self._commit_state(fallback)
                    except Exception:  # noqa: BLE001 - rollback failure must not mask original error
                        self.log("外部入口变更失败且代理回退未确认；认证已撤销，请核对共享代理。")
            raise

    def remove(self) -> ProxyReport:
        with self.session.hold_lock(proxy_lock_command(), sudo=self.use_sudo):
            return self._remove_locked()

    def _remove_locked(self) -> ProxyReport:
        previous = self.read_state()
        self._check_compose_owner(previous)
        adapter = self.external_entry(previous)
        if adapter:
            return adapter.remove_locked()
        target = state_without_route(previous, self.product.key)
        if target == previous:
            return ProxyReport("", "not_configured", "当前实例没有可移除的域名路由。", ())
        removed = previous["domains"][self.product.key]["domain"]
        try:
            if has_routes(target):
                self._activate(target)
                code, _ = self._compose("up -d certbot", timeout=180)
                if code != 0:
                    raise RuntimeError("剩余域名的证书续期容器更新失败；已开始回退。")
                self._verify_remaining_routes(target)
                self._commit_state(target)
            else:
                self._install_config(target)
                code, _ = self._compose("stop nginx certbot", timeout=60)
                if code != 0:
                    raise RuntimeError("最后一个域名已移除，但共享代理容器停止失败。")
                self._commit_state(target)
        except Exception:
            if has_routes(previous):
                self._activate(previous)
                self._compose("up -d certbot", timeout=120)
            raise
        return ProxyReport(
            "",
            "not_configured",
            f"已移除 {removed} 的 {self.product.display_name} 路由；证书文件默认保留。",
            (),
        )
