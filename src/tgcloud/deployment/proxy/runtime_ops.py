"""Runtime Docker, certificate, and Go host-cli operations for DomainProxyManager."""
from __future__ import annotations

import hashlib
import json
import shlex
import tempfile
import uuid
from pathlib import Path
from typing import Any

from tgcloud.deployment import architecture, host_cli

from .certificates import _CERTIFICATE_CHECK_SCRIPT
from .ownership import MissingCertbotStatusMount, proxy_identity
from .rendering import CERTBOT_IMAGE, NGINX_IMAGE, render_compose, render_config_set
from .scripts import command_failure_summary, install_config_command
from .state import certificate_domains, validate_domain


class _ProxyRuntimeMixin:
    """Host-CLI bridging, config upload, Nginx/Certbot lifecycle, and ACME issuance."""

    def _native_managed(self, state: dict[str, Any] | None = None) -> bool:
        current = self._entry_state if state is None else state
        return (self.installer_source is not None and not self.use_sudo and self.external_plan is None
                and current is not None and current["version"] == 1)

    def _native_arguments(self, operation: str, domain: str) -> tuple[str, ...]:
        return ("https-entry", operation, self.values.get("install_dir", self.product.install_dir),
                NGINX_IMAGE, CERTBOT_IMAGE, validate_domain(domain))

    def _native_read(self, operation: str, domain: str, state: dict[str, Any] | None = None) -> dict[str, Any] | None:
        if not self._native_managed(state):
            return None
        raw = host_cli.read_install_check(*self._native_arguments(operation, domain))
        return None if raw is None else json.loads(raw)

    def _native_status(self, domain: str, state: dict[str, Any] | None = None) -> tuple[int, str, dict[str, Any] | None] | None:
        if not self._native_managed(state):
            return None
        if not host_cli.supports("https-entry"):
            return None
        result = host_cli.invoke(*self._native_arguments("status", domain))
        if result is None:
            return None
        code, output = result
        if code != 0:
            return code, output, {}
        try:
            parsed = json.loads(output)
        except ValueError:
            return 1, output, {}
        return (0, "", parsed) if isinstance(parsed, dict) else (1, output, {})

    def _native_tool(self) -> Path | None:
        if self.installer_source is None or not self._native_managed():
            return None
        return host_cli.deployment_tool("https-entry", self.installer_source)

    def _upload_files(self, files: dict[str, str]) -> str:
        token = uuid.uuid4().hex
        remote = f"/tmp/tgcloud-proxy-{token}"  # nosec B108
        code, _ = self.session.run(f"mkdir -m 700 {remote}", timeout=15)
        if code != 0:
            raise RuntimeError("无法创建 HTTPS 配置临时目录。")
        sftp = self.session.sftp()
        try:
            for relative, content in files.items():
                parts = relative.split("/")
                directory = remote
                for part in parts[:-1]:
                    directory += "/" + part
                    try:
                        sftp.mkdir(directory, 448)
                    except OSError:
                        pass
                target = f"{remote}/{relative}"
                with tempfile.NamedTemporaryFile(
                    mode="w", encoding="utf-8", newline="\n", delete=False
                ) as handle:
                    handle.write(content)
                    local = Path(handle.name)
                try:
                    sftp.put(str(local), target)
                    sftp.chmod(target, 384)
                finally:
                    local.unlink(missing_ok=True)
        finally:
            sftp.close()
        return remote

    def _install_config(self, state: dict[str, Any], *, candidate: str = "") -> None:
        self._expected_compose_sha256 = None
        architecture.check_docker(self.session)
        for image in (NGINX_IMAGE, CERTBOT_IMAGE):
            architecture.ensure_image(self.session, image)
        files = render_config_set(state, candidate_domain=candidate)
        active_domains = certificate_domains(state)
        external_auth = state.get("version") == 2
        files["docker-compose.yml"] = render_compose(active_domains, external_auth=external_auth)
        remote = self._upload_files(files)
        try:
            code, _ = self._run(
                install_config_command(remote, external_auth=external_auth, proxy_root=self._proxy_root()),
                timeout=180,
            )
            if code != 0:
                raise RuntimeError("无法安装共享代理配置。")
            self._expected_compose_sha256 = hashlib.sha256(files["docker-compose.yml"].encode("utf-8")).hexdigest()
        finally:
            self.session.run(f"rm -rf -- {remote}", timeout=20)

    def _compose(self, arguments: str, *, timeout: float = 180) -> tuple[int, str]:
        proxy_root = self._proxy_root()
        result = self._run(
            f"docker compose -f {proxy_root}/docker-compose.yml {arguments}",
            timeout=timeout,
        )
        if result[0] == 0 and arguments.startswith("up "):
            if "certbot" in arguments:
                architecture.check_container(self.session, self._certbot_container(), require_running=True)
                self._ensure_certbot_mounts(timeout=timeout)
            if "nginx" in arguments:
                architecture.check_container(self.session, self._nginx_container(), require_running=True)
        return result

    def _inspect_certbot_mounts(self) -> None:
        container = self._certbot_container()
        template = ('{"labels":{{json .Config.Labels}},"network":{{json .HostConfig.NetworkMode}},'
                    '"mounts":{{json .Mounts}}}')
        code, output = self._run(
            "docker container inspect --format " + shlex.quote(template) + " " + container,
            timeout=20,
        )
        if code:
            raise RuntimeError("无法读回 Certbot 挂载；不确认共享代理部署成功。")
        try:
            item = json.loads(output)
            if not isinstance(item, dict):
                raise TypeError
            proxy_identity(container, item)
        except (TypeError, AttributeError, KeyError, json.JSONDecodeError):
            raise RuntimeError("Certbot 身份或挂载元数据不可验证；不自动重建。") from None

    def _ensure_certbot_mounts(self, *, timeout: float) -> None:
        proxy_root = self._proxy_root()
        container = self._certbot_container()
        try:
            self._inspect_certbot_mounts()
            return
        except MissingCertbotStatusMount:
            expected = self._expected_compose_sha256
            if not expected:
                raise
        # Only an exact, known incomplete layout can reach this branch. The
        # current generated Compose must still be the file installed by this
        # transaction; do not recreate against unknown or concurrently edited input.
        code, output = self._run("sha256sum " + shlex.quote(proxy_root + "/docker-compose.yml"), timeout=15)
        if code or not output.split() or output.split()[0] != expected:
            raise RuntimeError("共享 Compose 已变化或无法核对；不自动重建 Certbot。")
        self.log("Certbot 缺少续期状态挂载；正在按已校验的受管配置重建该容器。")
        code, _ = self._run(
            f"docker compose -f {proxy_root}/docker-compose.yml up -d --force-recreate certbot", timeout=timeout,
        )
        if code:
            raise RuntimeError("Certbot 受管重建失败；未确认共享代理部署成功。")
        architecture.check_container(self.session, container, require_running=True)
        self._inspect_certbot_mounts()  # A failed readback propagates; no retry loop.

    def _activate(self, state: dict[str, Any], *, candidate: str = "") -> None:
        self._install_config(state, candidate=candidate)
        code, _ = self._compose("config --quiet", timeout=30)
        if code != 0:
            raise RuntimeError("共享代理 Compose 配置校验失败。")
        code, _ = self._compose("up -d nginx", timeout=180)
        if code != 0:
            raise RuntimeError("Nginx 容器启动失败。")
        code, _ = self._compose("exec -T nginx nginx -t", timeout=30)
        if code != 0:
            raise RuntimeError("Nginx 配置自检失败。")
        code, _ = self._compose("exec -T nginx nginx -s reload", timeout=30)
        if code != 0:
            raise RuntimeError("Nginx 安全重载失败。")

    def _certificate_exists(self, domain: str) -> bool:
        proxy_root = self._proxy_root()
        code, _ = self._run(
            f"test -s {proxy_root}/certbot/letsencrypt/live/{shlex.quote(domain)}/fullchain.pem "
            f"-a -s {proxy_root}/certbot/letsencrypt/live/{shlex.quote(domain)}/privkey.pem",
            timeout=10,
        )
        return code == 0

    def _renewal_config_exists(self, domain: str) -> bool:
        proxy_root = self._proxy_root()
        code, _ = self._run(
            f"test -s {proxy_root}/certbot/letsencrypt/renewal/{shlex.quote(domain)}.conf",
            timeout=10,
        )
        return code == 0

    def _certificate_valid(self, domain: str) -> bool:
        if not self._certificate_exists(domain) or not self._renewal_config_exists(domain):
            return False
        proxy_root = self._proxy_root()
        certificate_path = f"/etc/letsencrypt/live/{domain}/fullchain.pem"
        code, _ = self._run(
            "docker run --rm --read-only --cap-drop ALL "
            "--security-opt no-new-privileges --tmpfs /tmp "
            f"-v {proxy_root}/certbot/letsencrypt:/etc/letsencrypt:ro "
            f"--entrypoint python {CERTBOT_IMAGE} -c "
            f"{shlex.quote(_CERTIFICATE_CHECK_SCRIPT)} "
            f"{shlex.quote(certificate_path)} {shlex.quote(domain)}",
            timeout=90,
        )
        return code == 0

    def _obtain_certificate(self, domain: str, email: str) -> None:
        certificate_exists = self._certificate_exists(domain)
        if self._certificate_valid(domain):
            self.log("检测到该域名已有且仍有效的证书，将直接复用。")
            return
        registration = (
            "--email " + shlex.quote(email)
            if email
            else "--register-unsafely-without-email"
        )
        command = (
            "run --rm --entrypoint certbot certbot certonly --webroot "
            "-w /var/www/certbot --non-interactive --agree-tos --no-eff-email "
            f"{registration} {'--force-renewal ' if certificate_exists else ''}"
            f"--cert-name {shlex.quote(domain)} -d {shlex.quote(domain)}"
        )
        code, output = self._compose(command, timeout=300)
        if code != 0:
            detail = command_failure_summary(output, secrets=(email,))
            if detail:
                self.log("Certbot 签发详情（已脱敏）：\n" + detail)
            raise RuntimeError(
                "Let's Encrypt 证书签发失败。请检查运行日志中的 Certbot 具体原因；"
                "旧域名配置未提交。"
            )
