"""Lifecycle for an explicitly authorized, existing single-hop Docker Nginx.

No operation stops, starts, recreates or changes the Compose of the external
container. Unsupported environments fail closed and can export a site plan.
"""
from __future__ import annotations

import copy
import json
import os
import re
import ssl
import time
import uuid
from collections.abc import Callable, Iterable
from contextlib import nullcontext
from dataclasses import replace
from pathlib import Path
from typing import Any

from tgcloud.deployment import configuration, runtime, runtime_installer
from tgcloud.deployment.profiles import PRODUCTS

from .certificates import PROXY_ROOT
from .docker_nginx import DockerNginx
from .external_certificates import _ExternalCertificateBackupMixin
from .external_config import (
    OWNER,
    checksum,
    compose_network,
    conflicting_names,
    directives,
    render_route,
    validate_entry,
)
from .external_transaction import SiteTransaction, atomic, canonical, encode, read
from .scripts import defer_interruptions, proxy_lock_command
from .state import (
    DomainRoute,
    ProxyReport,
    certificate_domains,
    dns_matches_environment,
    nat_public_ipv4_candidate,
    normalize_state,
    routes_from_state,
    state_with_route,
    state_without_route,
    validate_domain,
    validate_email,
)

CRON = Path("/etc/cron.d/tgcloud-external-proxy")
CRON_CONTENT = ("# " + OWNER + "\nSHELL=/bin/sh\nPATH=/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin\n"
                "17 */12 * * * root /usr/local/bin/tgcloud proxy maintain --yes --authorize-proxy >/dev/null 2>&1\n")


class ExternalEntry(_ExternalCertificateBackupMixin):
    reload_probe_retry_delay = 2

    def __init__(self, manager: Any, entry: dict[str, Any] | None = None) -> None:
        self.manager = manager
        self.session, self.product, self.log = manager.session, manager.product, manager.log
        self.docker = DockerNginx(self.session)
        proxy_root = getattr(manager, "proxy_root", None)
        if not isinstance(proxy_root, (str, os.PathLike)):
            root_fn = getattr(manager, "_proxy_root", None)
            candidate = root_fn() if callable(root_fn) else None
            proxy_root = candidate if isinstance(candidate, (str, os.PathLike)) else PROXY_ROOT
        self.root = Path(proxy_root)
        self.entry = validate_entry(entry or manager.read_state()["entry"])
        self.directory = Path(self.entry["mount"]["host_dir"])
        self.assets = self.directory / "tgcloud-assets"
        self.journal = self.root / "state/external-transaction.json"
        self.active_files: set[str] = set()

    def context(self) -> dict[str, Any]:
        """Validate complete logical identity; permit verified Compose recreation."""
        item, fresh = self.docker.revalidate(self.entry, extra_owned=self.active_files)
        self.entry["identity"]["container_id"] = fresh["identity"]["container_id"]
        return item

    def preflight(self, domain: str = "") -> None:
        item = self.context()
        if self.journal.exists():
            raise ValueError("检测到未完成外部代理事务；先运行 proxy recover，不继续写入。")
        files = self.docker.config(item)
        owned = {self.entry["mount"]["conf_dir"] + "/" + name for name in set(self.entry["files"]) | self.active_files}
        if domain and conflicting_names(files, domain, owned):
            raise ValueError("目标域名与现有精确／通配符／正则站点冲突；不修改已有站点。")
        for name, expected in self.entry["files"].items():
            content = read(self.directory / name)
            if content is None or checksum(content) != expected:
                raise ValueError("受管 Nginx 配置发生外部漂移；先核对，不自动覆盖。")

    def environment(self, domain: str, environment: Any) -> Any:
        item = self.context()
        self.docker.check_ports(item)
        if environment.dns_aaaa and self.entry["network"]["mode"] == "bridge":
            for port in (80, 443):
                if not any(binding.get("HostIp") == "::" and binding.get("HostPort") == str(port)
                           for binding in (item.get("ports") or {}).get(str(port) + "/tcp") or []):
                    raise ValueError("域名有 AAAA，但外部 Nginx 未发布 IPv6 80/443；先修复，不绕过验证。")
        return replace(environment, port_80="OWN", port_443="OWN", external_nginx=self.entry["identity"]["name"])

    def setup_assets(self) -> None:
        canonical(self.assets)
        marker = self.assets / "owner.json"
        expected = {"owner": OWNER, "mount_source": self.entry["mount"]["source"], "container_dir": self.entry["mount"]["conf_dir"]}
        if marker.exists():
            if json.loads(read(marker)) != expected:
                raise ValueError("同名外部入口资产目录归属不符。")
        elif self.assets.exists() and any(self.assets.iterdir()):
            raise ValueError("外部入口资产目录有未知内容；不接管。")
        else:
            self.assets.mkdir(mode=0o750, exist_ok=True)
            atomic(marker, json.dumps(expected, sort_keys=True).encode())
        if os.name == "posix":
            os.chown(self.assets, 0, self.entry["mount"]["worker_gid"])
        self.assets.chmod(0o750)
        for child in ("webroot", "auth", "letsencrypt", "work", "logs"):
            path = self.assets / child
            canonical(path)
            path.mkdir(mode=0o750 if child in {"webroot", "auth"} else 0o700, exist_ok=True)
            if child in {"webroot", "auth"} and os.name == "posix":
                os.chown(path, 0, self.entry["mount"]["worker_gid"])
            path.chmod(0o750 if child in {"webroot", "auth"} else 0o700)

    def canaries(self, item: dict[str, Any]) -> dict[str, str]:
        """Bounded status probes; no credentials or bodies are retained."""
        owned = {self.entry["mount"]["conf_dir"] + "/" + name for name in set(self.entry["files"]) | self.active_files}
        names = set()
        for path, text in self.docker.config(item).items():
            if path in owned:
                continue
            for _, words in directives(text):
                if words[0] == "server_name":
                    for word in words[1:]:
                        try:
                            names.add(validate_domain(word))
                        except ValueError:
                            continue
        result = {}
        for domain in sorted(names)[:8]:
            result[domain] = self.docker.command(["curl", "--noproxy", "*", "--resolve",
                domain + ":80:" + self.entry["network"]["listen_address"], "--max-time", "8", "-sS",
                "-o", "/dev/null", "-w", "%{http_code}", "http://" + domain + "/"]).strip()
        return result

    def files(self, state: dict, *, bootstrap: str = "") -> dict[str, bytes]:
        result = {}
        for route in routes_from_state(state):
            if route.domain != bootstrap:
                result["tgcloud-" + route.edition + ".conf"] = render_route(route, self.entry).encode()
        for edition, route in state.get("external_webdav", {}).items():
            if route["domain"] != bootstrap:
                result["tgcloud-webdav-" + edition + ".conf"] = render_route(route, self.entry).encode()
        if bootstrap:
            dav = next((key for key, route in state.get("external_webdav", {}).items() if route["domain"] == bootstrap), "")
            basename = "tgcloud-webdav-" + dav if dav else "tgcloud-" + self.product.key
            result[basename + ".conf"] = render_route(
                DomainRoute(self.product.key, bootstrap, self.product.management_port), self.entry, bootstrap=True).encode()
        return result

    def copy_auth(self, state: dict[str, Any]) -> None:
        for edition in state.get("external_webdav", {}):
            self.sync_auth(edition)

    def sync_auth(self, edition: str) -> None:
        if edition not in PRODUCTS:
            raise ValueError("未知认证资源归属。")
        self.context()
        source = self.root / "external-auth" / (edition + ".htpasswd")
        content = read(source)
        if content is None or len(content) > 16384:
            raise ValueError("外部 WebDAV 认证文件缺失或过大。")
        # Directory mount observes atomic replacement immediately, even if a
        # later route reload fails. No old-password fallback on revocation.
        atomic(self.assets / "auth" / source.name, content, mode=0o640, gid=self.entry["mount"]["worker_gid"])

    def revoke_auth(self, edition: str) -> None:
        if edition not in PRODUCTS:
            raise ValueError("未知认证资源归属。")
        marker = json.loads(read(self.assets / "owner.json") or b"{}")
        if marker != {"owner": OWNER, "mount_source": self.entry["mount"]["source"], "container_dir": self.entry["mount"]["conf_dir"]}:
            raise ValueError("认证目录归属不能确认；请立即通过原入口管理员停用该外部站点。")
        # First revoke the known persistent copy, even if a later identity /
        # network check fails. Never silently keep the previous credential.
        atomic(self.assets / "auth" / (edition + ".htpasswd"), b"disabled:!\n", mode=0o640,
               gid=self.entry["mount"]["worker_gid"])
        self.context()
        self.verify_auth(edition)

    def verify_auth(self, edition: str) -> None:
        source = self.root / "external-auth" / (edition + ".htpasswd")
        target = self.assets / "auth" / source.name
        if read(source) != read(target):
            raise ValueError("外部入口未读取到本次认证文件。")
        output = self.docker.exec(self.context(), "sha256sum", self.entry["mount"]["conf_dir"] + "/tgcloud-assets/auth/" + source.name)
        if not output.split() or output.split()[0] != checksum(read(source)):
            raise ValueError("Nginx 容器读取的认证哈希不匹配。")

    def check_backend(self, edition: str) -> None:
        product = PRODUCTS[edition]
        gateway = self.docker.inspect(product.storage_container)
        labels = gateway.get("labels") or {}
        if (labels.get("com.docker.compose.service") != edition or
                not labels.get("com.docker.compose.project") or
                labels.get("com.docker.compose.project.working_dir") != product.install_dir):
            raise ValueError("真实存储网关的 Compose 归属不匹配。")
        if self.entry["network"]["mode"] == "bridge":
            network = self.entry["network"]["name"]
            links = gateway.get("networks") or {}
            if network not in links or links[network].get("NetworkID") != self.entry["network"]["id"]:
                raise ValueError("存储网关缺少持久化入口网络，不能只用临时 network connect 修复。")
            source = Path(product.install_dir) / "docker-compose.yml"
            canonical(source)
            if "    name: " + network + "\n" not in source.read_text():
                raise ValueError("网络连接未写入受管 Compose；拒绝宣称可持久化。")
            info = json.loads(self.docker.command(["docker", "network", "inspect", network]))[0]
            for cid in info.get("Containers", {}):
                other = self.docker.inspect(cid)
                link = (other.get("networks") or {}).get(network, {})
                if product.storage_container in (link.get("Aliases") or []) and cid != gateway["id"]:
                    raise ValueError("网关 DNS 别名与网络中另一容器冲突。")
            target = "http://" + product.storage_container + ":" + str(product.management_port) + "/"
            item = self.context()
            has_curl = self.docker.command(["docker", "exec", item["id"], "curl", "--version"], optional=True)
            arguments = ("curl", "--noproxy", "*", "-fsS", "--max-time", "8", target) if has_curl else ("wget", "-q", "-T", "8", "-O", "-", target)
            output = self.docker.exec(item, *arguments)
        else:
            output = self.docker.command(["curl", "--noproxy", "*", "-fsS", "--max-time", "8",
                                          "http://127.0.0.1:" + str(product.management_port) + "/"])
        if not re.search("CloudDrive|clouddrive", output[:262144]):
            raise ValueError("后端可连接但没有识别到目标网关页面；不以 HTTP 200 冒充验收。")
        bindings = gateway.get("ports") or {}
        for values in bindings.values():
            if any(value.get("HostIp") not in {"127.0.0.1", "::1"} for value in values or []):
                raise ValueError("网关管理端口存在非回环发布，拒绝开放新入口。")

    def served_fingerprint(self, domain: str) -> str:
        # No shell interpolation from remote output; domain is strictly checked.
        domain = validate_domain(domain)
        address = self.entry["network"]["listen_address"]
        connect = ("[" + address + "]" if ":" in address else address) + ":443"
        output = self.docker.command(["openssl", "s_client", "-connect", connect, "-servername", domain,
                                     "-verify_hostname", domain, "-verify_return_error", "-showcerts"], timeout=20)
        match = re.search(r"-----BEGIN CERTIFICATE-----.*?-----END CERTIFICATE-----", output, re.DOTALL)
        if not match:
            raise ValueError("没有读取到实际加载的 HTTPS 服务证书。")
        return checksum(ssl.PEM_cert_to_DER_cert(match[0]))

    def disk_fingerprint(self, cert: dict[str, Any]) -> str:
        output = self.docker.command(["openssl", "x509", "-in", str(self.cert_path(cert["chain"])), "-outform", "PEM"])
        return checksum(ssl.PEM_cert_to_DER_cert(output))

    def check_route(self, domain: str, *, dav: bool = False, enabled: bool = True) -> None:
        resolve = domain + ":443:" + self.entry["network"]["listen_address"]
        base = ["curl", "--noproxy", "*", "--resolve", resolve, "--max-time", "12", "-sS"]
        if dav:
            for path, expected in (("/", "404"), ("/dav/", "401" if enabled else "403")):
                code = self.docker.command([*base, "-o", "/dev/null", "-w", "%{http_code}", "https://" + domain + path])
                if code.strip() != expected:
                    raise ValueError("外部只读入口的路径／未授权访问检查失败。")
        else:
            output = self.docker.command([*base, "-f", "https://" + domain + "/"])
            if not re.search("CloudDrive|clouddrive", output[:262144]):
                raise ValueError("HTTPS 页面未识别为目标存储网关。")
            for path in ("/dav", "/dav/"):
                code = self.docker.command([*base, "-o", "/dev/null", "-w", "%{http_code}", "https://" + domain + path])
                if code.strip() != "403":
                    raise ValueError("管理域名公开 WebDAV 阻断未通过。")
        header = self.docker.command(["curl", "--noproxy", "*", "--resolve", domain + ":80:" + self.entry["network"]["listen_address"],
                                      "--max-time", "10", "-sS", "-D", "-", "-o", "/dev/null", "http://" + domain + "/"])
        if not re.search(r"(?im)^Location: https://" + re.escape(domain) + r"/\s*$", header):
            raise ValueError("HTTP 到 HTTPS 的域名跳转未通过。")
        cert = self.entry["certificates"][domain]
        if not self.certificate_valid(domain, cert):
            raise ValueError("证书域名、有效期、信任链或私钥匹配检查失败。")
        if self.served_fingerprint(domain) != self.disk_fingerprint(cert):
            raise ValueError("证书文件已更新，但当前 TLS 服务尚未加载该证书。")

    def _probe_after_reload(self, probe: Callable[..., Any], *args: Any, **kwargs: Any) -> None:
        try:
            probe(*args, **kwargs)
        except ValueError:
            if not self.reload_probe_retry_delay:
                raise
            # The reload signal can return before new workers serve the site.
            time.sleep(self.reload_probe_retry_delay)
            probe(*args, **kwargs)

    def verify(self, state: dict[str, Any], *, verify_remaining: bool = True, reloaded_domains: Iterable[str] = ()) -> None:
        self.docker.syntax(self.context())
        if not verify_remaining:
            # Revocation must not depend on a different backend being healthy.
            # Syntax + actual authentication hash are still checked by caller.
            return
        editions = set(state["domains"]) | set(state.get("external_webdav", {}))
        for edition in editions:
            self.check_backend(edition)
        def check_route(domain, **kwargs):
            if domain in reloaded_domains:
                self._probe_after_reload(self.check_route, domain, **kwargs)
            else:
                self.check_route(domain, **kwargs)

        for route in routes_from_state(state):
            check_route(route.domain)
        for route in state.get("external_webdav", {}).values():
            check_route(route["domain"], dav=True, enabled=route["enabled"])
        for domain in certificate_domains(state):
            cert = self.entry["certificates"][domain]
            cert["loaded"] = self.disk_fingerprint(cert)
            cert["pending_load"] = False

    def schedule_content(self) -> bytes:
        return CRON_CONTENT.encode()

    def prepare_schedule(self) -> None:
        with runtime.lifecycle_lock():
            runtime_installer.install()

    def schedule_healthy(self) -> bool:
        return (read(CRON) == self.schedule_content() and any(
            self.docker.command(["systemctl", "is-active", service], optional=True).strip() == "active"
            for service in ("cron", "crond")))

    def install_schedule(self, state: dict[str, Any]) -> None:
        self._schedule_before = read(CRON)
        active = any(self.entry["certificates"][name]["owner"] == "tgcloud" for name in certificate_domains(state))
        content = self.schedule_content()
        if self._schedule_before not in {None, content}:
            raise ValueError("同名续期调度文件归属或内容不符，拒绝覆盖。")
        if active:
            self.prepare_schedule()
            if not any(self.docker.command(["systemctl", "is-active", service], optional=True).strip() == "active"
                       for service in ("cron", "crond")):
                raise ValueError("未确认活动 cron/crond 服务，未建立自动续期闭环；请先启用系统调度再重试。")
            atomic(CRON, content, mode=0o644)
        elif CRON.exists():
            CRON.unlink()

    def rollback_schedule(self) -> None:
        if not hasattr(self, "_schedule_before"):
            return
        current = read(CRON)
        if current == self._schedule_before:
            return
        if current not in {None, self.schedule_content()}:
            raise ValueError("续期任务被并发修改，不覆盖。")
        if self._schedule_before is None:
            CRON.unlink(missing_ok=True)
        else:
            atomic(CRON, self._schedule_before, mode=0o644)

    def transaction(
        self,
        target: dict[str, Any],
        *,
        domain: str = "",
        email: str = "",
        verify: Callable[..., Any] | None = None,
        verify_remaining: bool = True,
    ) -> None:
        """Called with the existing entry lock; state is committed only last."""
        baseline = self.manager.read_state()
        self.preflight(domain)
        item = self.context()
        canaries = self.canaries(item)
        self.setup_assets()
        self.backup(baseline)
        target = copy.deepcopy(target)
        target.update(version=3, external_webdav=target.get("external_webdav", {}))
        target["entry"] = self.entry
        active_domains = certificate_domains(target)
        self.entry["certificates"] = {name: cert for name, cert in self.entry["certificates"].items() if name in active_domains}
        for name in active_domains:
            if name not in self.entry["certificates"]:
                self.entry["certificates"][name] = self.certificate_record(name)
        self.copy_auth(target)
        # Private, file-scoped recovery material is durable before publication.
        previous_files = dict(self.entry["files"])
        desired = self.files(target, bootstrap=domain) if domain and not self.certificate_valid(domain, self.entry["certificates"][domain]) else self.files(target)
        transaction = SiteTransaction(self.directory, self.journal, previous_files, desired)
        self.active_files = set(previous_files) | set(desired)
        # Store the immutable candidate identity outside user Nginx directories.
        # A unique commit token distinguishes a no-op candidate from an old
        # committed state having exactly the same file hashes after a crash.
        self.entry["revision"] = uuid.uuid4().hex
        atomic(self.root / "state/external-context.json", json.dumps(self.entry, sort_keys=True).encode())
        committed = False
        try:
            transaction.publish()
            self.docker.reload(item)
            if domain:
                self._probe_after_reload(self.verify_webroot, domain)
                self.obtain(domain, email)
                final = self.files(target)
                # The same journal must cover the *final* candidate on crash.
                for name in set(final) | set(desired):
                    if name not in transaction.items:
                        raise ValueError("事务最终站点范围变化。")
                    current = read(self.directory / name)
                    if current != desired.get(name):
                        raise ValueError("签发期间站点被并发修改，停止覆盖。")
                    transaction.items[name]["intermediate"].append(transaction.items[name]["after"])
                    transaction.items[name]["after"] = encode(final.get(name))
                transaction.save()
                for name, content in final.items():
                    atomic(self.directory / name, content, mode=0o644)
                self.docker.reload(item)
                desired = final
            self.verify(target, verify_remaining=verify_remaining, reloaded_domains=(domain,))
            if self.canaries(item) != canaries:
                raise ValueError("原站点抽样 HTTP 状态发生变化；停止提交并回滚本站点。")
            if verify:
                verify()
            for name, content in desired.items():
                if read(self.directory / name) != content:
                    raise ValueError("验收期间受管站点发生漂移；不提交状态。")
            self.entry["files"] = {name: checksum(content) for name, content in desired.items()}
            validate_entry(self.entry)
            if self.manager.read_state() != baseline:
                raise ValueError("事务期间共享状态被另一写入端修改；不覆盖。")
            self.install_schedule(target)
            with defer_interruptions():
                self.manager._commit_state(normalize_state(json.dumps(target)))
                committed = True
                transaction.data["phase"] = "committed"
                transaction.save()
                transaction.finish()
            pending = self.root / "state" / ("external-pending-" + self.product.key + ".json")
            if pending.exists():
                pending.unlink()
        except BaseException:
            if not committed:
                try:
                    with defer_interruptions():
                        transaction.rollback()
                        self.docker.reload(item)
                        self.rollback_schedule()
                        transaction.finish()
                except (Exception, KeyboardInterrupt) as rollback_error:  # noqa: BLE001 - retain journal and original exception even if recovery fails
                    self.log("外部入口回滚未完成（" + type(rollback_error).__name__ + "），恢复日志已保留；不覆盖其他文件，不停止外部 Nginx。")
            raise

    def configure(self, domain: str, email: str, *, already_locked: bool = False) -> ProxyReport:
        domain, email = validate_domain(domain), validate_email(email)
        with nullcontext() if already_locked else self.session.hold_lock(proxy_lock_command()):
            previous = self.manager.read_state()
            target = state_with_route(previous, self.product, domain)
            self.manager._validate_environment(self.manager.probe(domain))
            self.transaction(target, domain=domain, email=email)
        return self.status(self.manager.read_state())

    def status(
        self, state: dict[str, Any], *, inspect_only: bool = False, interactive: bool = False
    ) -> ProxyReport:
        route = state["domains"].get(self.product.key)
        if not route:
            return ProxyReport("", "not_configured", "当前实例尚未配置域名访问。", ())
        domain = route["domain"]
        try:
            self.preflight()
            environment = self.manager.probe(domain)
        except (ValueError, OSError, RuntimeError) as exc:
            return ProxyReport(domain, "running_error", str(exc), (("外部 Docker Nginx 入口", "失败"),))
        host = self.manager.values["vps_host"]
        nat_candidate = (
            environment.core == environment.docker == "OK"
            and environment.ports_safe
            and not dns_matches_environment(environment, host)
            and not environment.confirmed_public_ipv4
            and nat_public_ipv4_candidate(environment)
        )
        if nat_candidate and interactive:
            # Prompt only on explicit interactive checks, never during a locked write or renewal.
            # Let the installer's cancellation propagate without reporting a broken site.
            environment = self.manager.confirm_nat(domain, environment)
            if not environment.confirmed_public_ipv4:
                return ProxyReport(domain, "nat_unconfirmed", "公网 IP 待确认，请在交互式升级或检查 HTTPS 时核对。", ())
        pending_nat = bool(inspect_only and nat_candidate)
        try:
            if not pending_nat:
                self.manager._validate_environment(environment)
            self.verify(state)
            if any(self.entry["certificates"][name]["owner"] == "tgcloud" for name in certificate_domains(state)) and not self.schedule_healthy():
                raise ValueError("证书续期调度缺失或 cron 服务未运行；请修复后重试。")
        except (ValueError, OSError, RuntimeError) as exc:
            return ProxyReport(domain, "running_error", str(exc), (("外部 Docker Nginx 入口", "失败"),))
        warnings = tuple("证书 " + name + " 由外部工具负责续期，自动续期机制未经 TGCloud 核验。"
                         for name in certificate_domains(state) if self.entry["certificates"][name]["owner"] == "external")
        for name in certificate_domains(state):
            record = self.entry["certificates"][name]
            if record["owner"] == "tgcloud" and (record["last_attempt"] > record["last_success"] or
                    (record["last_attempt"] and time.time() - record["last_attempt"] > 26 * 3600)):
                warnings += ("证书 " + name + " 最近续期失败或超过 26 小时没有检查；当前 TLS 通过不代表调度正常。",)
        message = "外部 Docker Nginx 单层入口的本机 TLS、后端、跳转、证书加载与访问限制检查通过。"
        if pending_nat:
            message += f"公网 NAT 映射待核对，请确认 {nat_candidate} 指向本机。"
        else:
            message += "公网仍需独立验收。"
        return ProxyReport(domain, "nat_unconfirmed" if pending_nat else "healthy", message,
                           (("外部容器／配置／网络身份", "通过"), ("HTTPS 与实际加载证书", "通过"),
                            ("管理域名 WebDAV 阻断", "通过")), warnings=warnings)

    def remove_locked(self) -> ProxyReport:
        previous = self.manager.read_state()
        target = state_without_route(previous, self.product.key)
        if target != previous:
            self.transaction(target)
        return ProxyReport("", "not_configured", "已移除当前管理路由；外部 Nginx 和证书保持不动。", ())


def selected_entry(manager: Any, state: dict[str, Any] | None = None) -> ExternalEntry | None:
    state = state if state is not None else manager.read_state()
    entry = state.get("entry") if state.get("version") == 3 else getattr(manager, "external_plan", None)
    return ExternalEntry(manager, entry) if entry else None


def apply_payload_network(manager: Any, path: Path) -> None:
    adapter = selected_entry(manager)
    if adapter and adapter.entry["network"]["mode"] == "bridge":
        # A failed base/HTTPS phase must remain recognizable on a later retry.
        # This is not a committed route and never authenticates unknown code.
        with manager.session.hold_lock(proxy_lock_command()):
            adapter.preflight()
            root = adapter.root / "state"
            record = {"schema": 1, "edition": manager.product.key,
                      "instance_dir": manager.product.install_dir, "entry": adapter.entry}
            pending = root / ("external-pending-" + manager.product.key + ".json")
            existing = read(pending)
            if existing and json.loads(existing) != record:
                raise ValueError("已有不同的待恢复网络计划；请先核对，不覆盖。")
            atomic(pending, (json.dumps(record, sort_keys=True) + "\n").encode())
        canonical(path)
        atomic(path, compose_network(path.read_text(), manager.product.key, adapter.entry["network"]["name"]).encode(), mode=0o644)


def retained_network(product: Any, directory: Path, state: dict[str, Any], root: Path) -> str:
    """Accept only an explicit private pending plan or schema-3 verified state."""
    entry = state.get("entry", {})
    if not entry:
        pending = root / "state" / ("external-pending-" + product.key + ".json")
        if not pending.exists():
            return ""
        record = json.loads(configuration.regular_private(pending))
        if (set(record) != {"schema", "edition", "instance_dir", "entry"} or record["schema"] != 1
                or record["edition"] != product.key or record["instance_dir"] != str(directory)):
            raise ValueError("待恢复网络计划归属不符。")
        entry = validate_entry(record["entry"])
    return entry["network"]["name"] if entry["network"]["mode"] == "bridge" else ""
