from __future__ import annotations

import hashlib
import json
import shlex
import tempfile
from contextlib import contextmanager
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any, Protocol

from tgcloud.deployment import (
    architecture,
    configuration,
    host_cli,
    instances,
    local_source,
    preflight,
    releases,
    runtime,
    runtime_installer,
)
from tgcloud.deployment.host import LocalSession, SafeLog, edition_lock
from tgcloud.deployment.lifecycle import upgrade
from tgcloud.deployment.ops import diagnostics, readiness
from tgcloud.deployment.proxy import external_entry, selection
from tgcloud.deployment.proxy.manager import (
    DomainProxyManager,
    validate_domain,
    validate_email,
)
from tgcloud.deployment.proxy.selection import confirm_nat_public_ipv4
from tgcloud.deployment.proxy.state import (
    MISSING_PUBLIC_DNS,
    dns_diagnostic,
    nat_public_ipv4_candidate,
    public_endpoint_error,
)
from tgcloud.deployment.ui import terminal
from tgcloud.deployment.ui.presentation import InstallerLog, OperationReport


class PublicIPCancelled(ValueError):
    """The operator declined the public address before installation."""


class _InstallPlan(Protocol):
    instance: instances.Instance
    action: str
    config: dict[str, str]
    feedback: OperationReport | None


@dataclass
class Plan:
    instance: instances.Instance
    action: str
    manager: DomainProxyManager
    config: dict[str, str] = field(default_factory=dict, repr=False)
    domain: str = ""
    email: str = ""
    configure_https: bool = False
    feedback: OperationReport | None = field(default=None, repr=False)


def native_summary(feedback: OperationReport, directory: Path) -> bool:
    if feedback.acceptance_tool is None:
        return False
    request = {
        "action": feedback.action, "mode": feedback.mode, "target": feedback.target,
        "completed": feedback.completed, "failed": bool(feedback.failure_stage),
        "interrupted": feedback.interrupted, "checks": feedback.checks,
    }
    try:
        raw = host_cli.checked_output("install-acceptance", "summary", str(directory), input_text=json.dumps(request),
                                      executable=feedback.acceptance_tool)
        if raw is None:
            return False
        result = json.loads(raw)
        if result["schema"] != 1 or result["outcome"] not in ("completed", "failed", "interrupted", "incomplete"):
            return False
        checks, observed = result["checks"], result["readiness"]
        if (not isinstance(checks, dict) or any(value not in ("ok", "failed", "unknown", "not_run", "na") for value in checks.values())
                or observed is not None and (not isinstance(observed, dict) or observed.keys() != readiness.LABELS.keys()
                                             or any(value not in readiness.STATES for value in observed.values()))):
            return False
        summary = result["outcome"], checks, result["actual_version"], observed, result["log_rotation"]
    except (KeyError, TypeError, ValueError, OSError, RuntimeError, TimeoutError):
        return False  # Safe to retry read-only observations using the existing Python observer.
    feedback.summary_outcome, feedback.checks, feedback.actual_version, feedback.readiness, feedback.log_rotation = summary
    return True


@contextmanager
def execution_feedback(plan: Any, release: Any, session: Any, log: Any, *, mode: str, source: Path | None = None) -> Any:
    instance = plan.instance
    target = release.version if plan.action in {"install", "upgrade"} else instance.version
    feedback = OperationReport(instance.product.key, "TGCloud", instance.version, target, plan.action, mode)
    feedback.checks.update(base="not_run", config="unknown" if instance.present else "na",
                           backup="unknown" if plan.action == "upgrade" else "na", webdav="not_run")
    plan.feedback = feedback
    previous = log.operation if isinstance(log, InstallerLog) else None
    if isinstance(log, InstallerLog):
        log.operation = feedback
    try:
        if source is not None:
            feedback.acceptance_tool = host_cli.deployment_tool("install-acceptance", source)
        yield feedback
        feedback.completed = True
    except (KeyboardInterrupt, EOFError):
        feedback.interrupted = True
        feedback.failure_stage = feedback.stage
        raise
    except Exception:
        feedback.failure_stage = feedback.stage
        key = {"基础安装与升级": "base", "管理入口检查": "entry", "WebDAV 写入验收": "webdav"}.get(feedback.stage)
        if key:
            feedback.checks[key] = "failed"
        raise
    finally:
        try:
            if not feedback.interrupted and not native_summary(feedback, instance.directory) and feedback.checks.get("entry") == "ok":
                feedback.readiness = readiness.inspect(replace(instance, version=target), session)
                feedback.log_rotation = diagnostics.inspect_container_logs(instance, session)
        except (KeyboardInterrupt, EOFError):
            feedback.interrupted = True
            feedback.failure_stage = "业务就绪观察读取"
            raise
        finally:
            if isinstance(log, InstallerLog):
                log.operation = previous
                feedback.cli = log.cli
            try:
                feedback.render(log)
            except OSError:
                pass  # A closed terminal must not replace an installation's result.


def make_plan(
    instance: instances.Instance, release: releases.Release, source: Path, old_source: Path | None,
    session: LocalSession, log: SafeLog, ui: terminal.Terminal | None, *, configure_https: bool = False,
    proxy_options: dict | None = None,
) -> Plan:
    action = upgrade.prepare_plan(instance, release, source, old_source, session)
    def _confirm_public(domain: str, environment: Any) -> str:
        address = confirm_nat_public_ipv4(ui, domain, environment, log)
        if not address:
            raise PublicIPCancelled("未确认公网 IP")
        return address

    manager = DomainProxyManager(
        session, instance.product, {"vps_host": "127.0.0.1", "install_dir": str(instance.directory)}, log,
        confirm_public_ipv4=_confirm_public if ui is not None else None,
    )
    manager.installer_source = source
    manager.prepare()
    state = manager.read_state()
    report = manager.status(state, interactive=ui is not None and (action == "upgrade" or configure_https))
    log("TGCloud HTTPS：" + report.message)
    plan = Plan(instance, action, manager, dict(instance.config), report.domain)
    needs_https = action == "install" or configure_https
    if report.state == "nat_unconfirmed" and (action == "upgrade" or configure_https):
        raise ValueError(report.message)
    if action == "upgrade" and report.state != "healthy" and not configure_https:
        raise ValueError("已有 HTTPS 未通过；先用 --configure-https 显式修复，不在升级中隐式变更域名")
    if configure_https and action == "newer":
        raise ValueError("当前实例新于 latest；请使用匹配版本的源码维护 HTTPS，不使用旧 EXE 降级")
    if needs_https and report.state != "healthy":
        plan.configure_https = True
        if ui is not None:
            # Reuse an existing route, never offer an implicit domain switch.
            domain_prompt = "管理页域名（A/AAAA 直指本机；Cloudflare 仅 DNS）"
            plan.domain = report.domain or ui.ask(domain_prompt, validate=validate_domain)
            observed = None
            if not instance.present and not report.domain:
                observed = manager.probe(plan.domain)
                while not (observed.dns_a or observed.dns_aaaa):
                    log(f"域名 {plan.domain} 未查到 A/AAAA 记录，请核对输入和 DNS。")
                    if not ui.confirm("重新填写管理页域名？"):
                        raise ValueError("首次安装 HTTPS 前置检查未通过：" + MISSING_PUBLIC_DNS + "\n"
                                         + dns_diagnostic(observed, "127.0.0.1"))
                    plan.domain = ui.ask(domain_prompt, validate=validate_domain)
                    observed = manager.probe(plan.domain)
            old_route = state["domains"].get(instance.product.key, {})
            plan.email = old_route.get("email", "") or ui.ask("Let's Encrypt 邮箱（可留空）", validate=validate_email)
            selection.select_entry(manager, ui, plan.domain, proxy_options, environment=observed)
            if any(item["domain"] == plan.domain for key, item in state["domains"].items() if key != instance.product.key):
                raise ValueError("该域名已由另一个实例使用")
            if instance.present:
                detection = manager.detect(plan.domain)
                if detection.state != "detected":
                    raise ValueError(detection.message)
            else:
                environment = manager.probe(plan.domain)
                if nat_public_ipv4_candidate(environment):
                    environment = manager.confirm_nat(plan.domain, environment)
                error = public_endpoint_error(environment, "127.0.0.1")
                if error:
                    raise ValueError("首次安装 HTTPS 前置检查未通过：" + error + "\n"
                                     + dns_diagnostic(environment, "127.0.0.1"))
    if action == "install" and ui is not None:
        log("\n── 磁盘与资源 ──")
        storage = preflight.choose_storage(instance, session, log, ui)
        log("\n── Telegram 与 WebDAV ──")
        plan.config = terminal.collect_config(ui, instance.product, storage=storage)
        log.register(plan.config)
    if action in {"install", "upgrade"} and (ui is not None or instance.present):
        observed = preflight.resource_check(instance, plan.config, session, log)
        if action == "install":
            preflight.apply_low_memory_defaults(plan.config, observed, log)
    if action == "upgrade":
        preflight.check_install_docker(session, "upgrade")
    return plan


def apply_base(plan: Plan | _InstallPlan, release: releases.Release, source: Path, session: LocalSession, log: SafeLog) -> None:
    instance = plan.instance
    if plan.action not in {"install", "upgrade"}:
        return
    preflight.check_install_docker(session, "base")
    with tempfile.TemporaryDirectory(prefix="tgcloud-cli-payload-") as private:
        root = Path(private).resolve()
        payload_dir = root / "payload"
        native_payload = local_source.build_install_payload(source, instance.product, payload_dir, release.digest)
        if isinstance(plan, Plan):
            # Only VPS plans can attach their payload to an existing HTTPS proxy.
            external_entry.apply_payload_network(plan.manager, payload_dir / "docker-compose.yml")
        marked = native_payload and local_source.native_source("mark", str(payload_dir), release.version, release.digest)
        if not marked:
            local_source.write_marker(payload_dir, local_source.marker_for(payload_dir, release))
        candidate = root / "config.env"
        preflight.write_candidate_config(candidate, plan.action, plan.config)
        helper = host_cli.deployment_tool("install-transaction", source)
        if helper is not None and not host_cli.supports_capability(
            host_cli.INSTALL_RESOURCE_CAPABILITY, executable=helper
        ):
            helper = None
        use_go = helper is not None
        if helper is not None:
            config_digest = hashlib.sha256(instance.raw_config).hexdigest() if instance.present else ""
            command = "exec " + shlex.join((str(helper), "install-transaction", str(instance.directory),
                                           str(payload_dir), str(candidate), plan.action, release.version,
                                           release.digest, config_digest))
        else:
            # Track the installer PID so it can still read the payload during recovery.
            command = ("INSTALL_DIR=" + shlex.quote(str(instance.directory)) + " exec bash "
                       + shlex.quote(str(payload_dir / "remote_install.sh")) + " "
                       + shlex.quote(str(payload_dir)) + " " + shlex.quote(str(candidate)))
        recovery = {"stream_recovery": True} if use_go else {}
        code, output = session.run(command, stream=log, timeout=2400, shutdown_grace=600, **recovery)
        if plan.feedback is not None:
            plan.feedback.observe_base(code, output)
        if code or "TGCLOUD_RESULT=SUCCESS" not in output.splitlines() or "TGCLOUD_BOT_HEALTH=healthy" not in output.splitlines():
            raise RuntimeError("基础安装/升级失败；请核对现有安装器的回退结果和备份，不假定已恢复")
    if use_go:
        if instance.present and configuration.regular_private(instance.directory / ".env") != instance.raw_config:
            if plan.feedback is not None:
                plan.feedback.checks["config"] = "failed"
            raise RuntimeError("升级后 .env 字节发生变化，停止后续操作；请核对备份")
        if instance.present and plan.feedback is not None:
            plan.feedback.checks["config"] = "ok"
        return
    architecture.check_container(session, instance.product.bot_container, require_running=True)
    architecture.check_container(session, instance.product.storage_container, require_running=True)
    if instance.present and configuration.regular_private(instance.directory / ".env") != instance.raw_config:
        if plan.feedback is not None:
            plan.feedback.checks["config"] = "failed"
        raise RuntimeError("升级后 .env 字节发生变化，停止后续操作；请核对备份")
    if instance.present and plan.feedback is not None:
        plan.feedback.checks["config"] = "ok"
    upgrade.record_release(instance.directory, release)


def verify_destination(plan: Plan | _InstallPlan, session: LocalSession, log: SafeLog, ui: terminal.Terminal) -> bool:
    if not ui.confirm("运行 WebDAV 写入验收？会创建并清理随机测试文件；请先完成云挂载/专用 WebDAV 用户配置"):
        log("TGCLOUD_CLI_WEBDAV=NOT_RUN；未把基础健康状态当作转存验收通过")
        return False
    feedback = plan.feedback
    directory = str(plan.instance.directory)
    if feedback is not None and feedback.acceptance_tool is not None:
        command = "exec " + shlex.join((str(feedback.acceptance_tool), "install-acceptance", "webdav",
                                        directory, feedback.target, "--yes"))
        code, output = session.run(command, stream=log, timeout=680, stream_recovery=True)
    else:
        directory = shlex.quote(directory)
        code, output = session.run("cd " + directory + " && INSTALL_DIR=" + directory + " bash ./manage.sh verify", stream=log, timeout=600)
    markers = output.splitlines()
    if code or "TGCLOUD_DESTINATION=OK" not in markers or any(line.startswith("TGCLOUD_DESTINATION=FAILED") for line in markers):
        raise RuntimeError("WebDAV 验收未通过；不自动重复验收或修改凭据，请查看脱敏日志")
    log("TGCLOUD_CLI_WEBDAV=OK；仍请在云存储官方客户端确认最终文件")
    return True


def sync_addons_for_plan(
    feedback: OperationReport, source: Path, release: releases.Release, log: SafeLog, instance_dir: Path,
) -> None:
    """Keep base upgrade and entry verification independent from optional add-on sync."""
    previous_stage = feedback.stage
    feedback.stage = "附加工具同步"
    try:
        if runtime.sync_installed_addons(source, release, log, instance_dir=instance_dir):
            feedback.addon_synced = release.version
    except (ValueError, RuntimeError, OSError) as exc:
        reason = str(exc) if isinstance(exc, (ValueError, RuntimeError)) else "文件系统或权限异常"
        feedback.addon_sync_error = reason
        log("[待核对] 外部 WebDAV 附加工具同步未完成：" + reason + "；基础服务已完成，继续检查管理入口，稍后可在 tgcloud 菜单 2.3 核对。")
    feedback.stage = previous_stage


def execute_plan(
    plan: Plan, release: releases.Release, source: Path, old_source: Path | None,
    session: LocalSession, log: SafeLog, ui: terminal.Terminal, *, verify: bool = False, install_manager: bool = False,
) -> None:
    instance = plan.instance
    with edition_lock(Path("/opt/tgcloud-cli-locks") / (instance.product.key + ".lock")), execution_feedback(
        plan, release, session, log, mode="https", source=source
    ) as feedback:
        upgrade.recheck_plan(instance, plan.action, release, source, old_source, session, log)
        plan.manager.recheck_install_entry(plan.domain, present=instance.present, configure=plan.configure_https)
        if plan.action in {"install", "upgrade"}:
            preflight.resource_check(instance, plan.config, session, log)
        if install_manager:
            log.cli = runtime_installer.install_release(source, release, log, sync_addons=False, instance_dir=instance.directory)
            feedback.acceptance_tool = host_cli.deployment_tool("install-acceptance", source)
        feedback.stage = "基础安装与升级"
        apply_base(plan, release, source, session, log)
        if plan.action in {"install", "upgrade"}:
            feedback.checks["base"] = "ok"
        if install_manager and isinstance(log.cli, dict) and log.cli.get("commands") == {"version": "ok", "listen": "ok"}:
            sync_addons_for_plan(feedback, source, release, log, instance.directory)
        feedback.stage = "管理入口检查"
        if plan.configure_https:
            plan.manager.configure(plan.domain, plan.email)
        report = plan.manager.status()
        log(report.message)
        if report.state != "healthy":
            raise RuntimeError("基础服务可能已安装，但 HTTPS 尚未通过；用 --configure-https 显式续做，不要重装/删除数据")
        feedback.checks["entry"] = "ok"
        feedback.stage = "安装后检查"
        log("TGCLOUD_CLI_BASE_HTTPS=OK；公网访问仍需外部网络检查")
        if plan.action == "install" or plan.configure_https:
            feedback.stage = "后台账号设置"
            log("请在 https://" + report.domain + " 配置自己的云存储，再建立专用 WebDAV 用户。")
            if plan.action == "install":
                terminal.show_setup_credentials(ui, instance.product, plan.config, log)
            else:
                terminal.show_credentials(ui, instance.product, plan.config, log)
        if verify or plan.action == "install":
            feedback.stage = "WebDAV 写入验收"
            verified = verify_destination(plan, session, log, ui)
            feedback.checks["webdav"] = "ok" if verified is True else "not_run"
