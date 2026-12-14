"""Optional host-only HTTPS for an identified direct-Compose instance.

The shared proxy manager remains the certificate and Nginx implementation.
This adapter supplies the Compose ownership boundary and a fail-closed registry.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import shlex
import uuid
from collections.abc import Sequence
from pathlib import Path
from typing import Any

from tgcloud.compose import access, packaging, releases, runtime
from tgcloud.compose.fs import (
    owned_file,
    physical_directory,
)
from tgcloud.deployment import architecture
from tgcloud.deployment.fingerprints import deployed_fingerprint
from tgcloud.deployment.host import LocalSession, SafeLog
from tgcloud.deployment.lifecycle import uninstall
from tgcloud.deployment.ops import diagnostics as _diagnostics
from tgcloud.deployment.ownership import bind_map, require_labels
from tgcloud.deployment.profiles import PRODUCTS
from tgcloud.deployment.proxy.external_entry import CRON_CONTENT, ExternalEntry
from tgcloud.deployment.proxy.maintenance import parse_compose_registry
from tgcloud.deployment.proxy.manager import (
    PROXY_CERTBOT_CONTAINER,
    PROXY_NGINX_CONTAINER,
    PROXY_ROOT,
    DomainProxyManager,
    defer_interruptions,
)
from tgcloud.deployment.proxy.ownership import proxy_identity
from tgcloud.deployment.proxy.rendering import (
    CERTBOT_IMAGE,
    NGINX_IMAGE,
    render_compose,
    render_route_conf,
)
from tgcloud.deployment.proxy.selection import (
    confirm_nat_public_ipv4,
    select_entry,
)
from tgcloud.deployment.proxy.state import (
    DomainRoute,
    certificate_domains,
    empty_state,
    has_routes,
    normalize_state,
    validate_domain,
    validate_email,
)
from tgcloud.deployment.releases import source_version
from tgcloud.deployment.runtime import safe_path
from tgcloud.deployment.ui.presentation import InstallerLog
from tgcloud.deployment.ui.terminal import Terminal

OWNER = "tgcloud.compose.https"
REGISTRY = "compose-instances.json"
JOURNAL = "compose-transaction.json"
COMPOSE = "com.docker.compose."
IMAGE_IDENTITY_MARKER = "TGCLOUD_IMAGE_IDENTITY="
OVERRIDES = ("docker-compose.override.yml", "docker-compose.override.yaml", "compose.override.yml", "compose.override.yaml")
INSPECT = ('{"id":{{json .Id}},"name":{{json .Name}},"running":{{json .State.Running}},'
           '"status":{{json .State.Status}},"labels":{{json .Config.Labels}},"mounts":{{json .Mounts}},'
           '"network":{{json .HostConfig.NetworkMode}},"image":{{json .Config.Image}},'
           '"image_id":{{json .Image}},"ports":{{json .NetworkSettings.Ports}},'
           '"bindings":{{json .HostConfig.PortBindings}}}')


def atomic_private(path: Path, value: dict) -> None:
    """Never follow an existing link or overwrite an unverified owner file."""
    physical_directory(path.parent)
    if path.exists() or path.is_symlink():
        owned_file(path, private=True)
    staged = path.with_name("." + path.name + "-" + uuid.uuid4().hex)
    content = (json.dumps(value, ensure_ascii=True, sort_keys=True, indent=2) + "\n").encode()
    runtime.write_exclusive(staged, content)
    try:
        os.replace(staged, path)
        descriptor = os.open(path.parent, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
        try:
            os.fsync(descriptor)
        finally:
            os.close(descriptor)
        if owned_file(path, private=True) != content:
            raise runtime.ComposeError("归属元数据写入结果不确定；停止并人工核对共享代理")
    finally:
        staged.unlink(missing_ok=True)


def container_snapshot(session: Any) -> dict[str, Any]:
    code, output = session.run("docker ps -a --no-trunc --format '{{.ID}}'", timeout=20)
    ids = output.splitlines()
    if code or len(ids) != len(set(ids)) or any(not re.fullmatch(r"[a-f0-9]{64}", item) for item in ids):
        raise runtime.ComposeError("Docker 容器清单不可验证；停止")
    if not ids:
        return {}
    code, output = session.run("docker container inspect --format " + shlex.quote(INSPECT) + " " + " ".join(ids), timeout=30)
    try:
        items = [json.loads(line) for line in output.splitlines()]
        result = {}
        for item in items:
            name = item["name"].removeprefix("/")
            if item["id"] not in ids or name in result:
                raise ValueError
            result[name] = item
        if code or len(result) != len(ids) or {item["id"] for item in items} != set(ids):
            raise ValueError
        return result
    except (ValueError, KeyError, TypeError, AttributeError):
        raise runtime.ComposeError("Docker 身份读取失败；没有显示容器环境或原始输出") from None


def local_image_identity(session: Any, info: dict[str, Any], root: Path, *, item: dict[str, Any] | None = None) -> str:
    """Bind a local tag to immutable image ID, source labels and actual Python code."""
    reference = info["image"]
    command = "docker image inspect --format '{{json .}}' " + shlex.quote(reference)
    code, output = session.run(command, timeout=20)
    try:
        value = json.loads(output)
        image_id = value["Id"]
        labels = value["Config"]["Labels"]
        if (code or not isinstance(image_id, str) or not re.fullmatch(r"sha256:[a-f0-9]{64}", image_id)
                or labels.get(packaging.PROJECT_LABEL) != packaging.PROJECT_ID
                or labels.get(packaging.SOURCE_LABEL) != info["source_sha256"]
                or item is not None and (item.get("image") != reference or item.get("image_id") != image_id)):
            raise ValueError
    except (ValueError, TypeError, KeyError):
        raise runtime.ComposeError("本地镜像 ID 或源码标签与部署包不一致；停止") from None
    architecture.check_image(session, image_id)
    script = ("from app import __version__; from app.deployment_check import code_fingerprint; "
              f"import json; print({IMAGE_IDENTITY_MARKER!r} + "
              "json.dumps({'version':__version__,'fingerprint':code_fingerprint()}))")
    if item is not None and item.get("running"):
        execution = "docker exec " + shlex.quote(item["name"].removeprefix("/")) + " python -B -c " + shlex.quote(script)
    else:
        execution = ("docker run --rm --pull never --network none --read-only --cap-drop ALL "
                     "--security-opt no-new-privileges:true --pids-limit 64 --memory 256m "
                     "--user 10001:10001 --entrypoint python " + shlex.quote(image_id) + " -B -c " + shlex.quote(script))
    code, output = session.run(execution, timeout=30)
    if code:
        raise runtime.ComposeError(f"镜像指纹探测容器执行失败（退出码 {code}），已停止")
    # LocalSession captures Docker's stderr alongside the Python probe output.
    records = [line.removeprefix(IMAGE_IDENTITY_MARKER) for line in output.splitlines()
               if line.startswith(IMAGE_IDENTITY_MARKER)]
    if len(records) != 1:
        raise runtime.ComposeError("镜像指纹探测未返回唯一结果，已停止")
    try:
        actual = json.loads(records[0])
    except ValueError:
        raise runtime.ComposeError("镜像指纹探测结果格式无效，已停止") from None
    if actual != {"version": info["version"], "fingerprint": deployed_fingerprint(root / "build-context/app")}:
        raise runtime.ComposeError("本地镜像实际代码指纹与构建载荷不一致；停止")
    return image_id


def image_identity(session: Any, item: dict[str, Any], expected: str) -> None:
    if item.get("image") != expected:
        raise runtime.ComposeError("容器镜像与受管部署包不符；停止")
    code, output = session.run("docker image inspect --format '{{json .Id}}' " + shlex.quote(expected), timeout=20)
    try:
        image_id = json.loads(output)
        if code or not isinstance(image_id, str) or not re.fullmatch(r"sha256:[a-f0-9]{64}", image_id) or item.get("image_id") != image_id:
            raise ValueError
    except (ValueError, TypeError):
        raise runtime.ComposeError("容器实际镜像无法与固定镜像核对；停止") from None
    architecture.check_container(session, item["name"].removeprefix("/"))


class ComposeInstance:
    def __init__(self, root: Path, session: Any, log: Any, *, source: Path | None = None) -> None:
        self.root, self.session, self.log = root, session, log
        self.source = source or Path(__file__).resolve().parents[3]
        self.info: dict = {}
        self.config: dict = {}
        self.product = None

    def validate(self, *, loopback: bool = True, require_running: bool = True, allow_missing: bool = False) -> dict:
        physical_directory(self.root)
        if any((self.root / name).exists() or (self.root / name).is_symlink()
               for name in ("app", "remote_install.sh", "tgcloud-release.json")):
            raise runtime.ComposeError("目录含一键脚本部署文件；不接管或混用实例")
        self.info = runtime.metadata(self.root, expected_version=source_version(self.source))
        self.product = PRODUCTS[self.info["edition"]]
        for name in ("docker-compose.yml", "compose-bundle.json", runtime.MARKER):
            owned_file(self.root / name)
        owned_file(self.root / ".env", private=True)
        self.config = runtime.saved_config(self.root, self.product.key)
        self.log.register(self.config)
        if any(self.config.get(key) for key in architecture.FORBIDDEN_ENV):
            raise runtime.ComposeError("实例配置含 Docker/Compose 覆盖；不会接管")
        if any((self.root / name).exists() or (self.root / name).is_symlink() for name in OVERRIDES):
            raise runtime.ComposeError("发现额外 Compose override；请先人工核对，不自动接管")
        image = self.info.get("image", "")
        if not isinstance(image, str) or image != packaging.image_name(self.info["source_sha256"]):
            raise runtime.ComposeError("仅接受此本地源码摘要的 Bot 镜像")
        expected = packaging.render(self.root / "local-source", self.product.key, image, source_digest=self.info["source_sha256"])
        if (self.root / "docker-compose.yml").read_text(encoding="utf-8") != expected:
            raise runtime.ComposeError("基础 Compose 已修改或不属于当前部署包；停止")
        if loopback and self.config.get("TGCLOUD_BIND_IP", "127.0.0.1") != "127.0.0.1":
            raise runtime.ComposeError("HTTPS 要求现有网关绑定 127.0.0.1；请先自行调整并重建网关，此工具不修改 .env 或重启业务")
        architecture.check_docker(self.session)
        containers = container_snapshot(self.session)
        project = None
        for name, service in ((self.product.storage_container, self.product.key), (self.product.bot_container, self.product.bot_service)):
            item = containers.get(name)
            if item is None:
                if allow_missing:
                    continue
                raise runtime.ComposeError("请先创建此部署包的 Bot 与网关容器；停止")
            require_labels(item, {"com.tgcloud.install-mode": "compose", packaging.PROJECT_LABEL: packaging.PROJECT_ID, COMPOSE + "service": service,
                COMPOSE + "project.working_dir": str(self.root), COMPOSE + "project.config_files": str(self.root / "docker-compose.yml")})
            candidate = (item.get("labels") or {}).get(COMPOSE + "project", "")
            if not re.fullmatch(r"[a-z0-9][a-z0-9_-]{0,127}", candidate) or project is not None and project != candidate:
                raise runtime.ComposeError("Bot 与网关的 Compose 项目归属不一致")
            project = candidate
            if item.get("network") in {"host", "none", "container"} or str(item.get("network", "")).startswith("container:"):
                raise runtime.ComposeError("业务容器网络不属于当前基础 Compose")
            mounts = {"/" + child: str(self.root / child) for child in ("data", "downloads", "logs", "config")}
            reference = image
            if service == self.product.key:
                mounts = {"/Config": str(self.root / "clouddrive/config"), "/CloudNAS": str(self.root / "clouddrive/mounts")}
                source = self.root / "local-source/packaging/compose/docker-compose.clouddrive2.yml"
                reference = re.findall(r"(?m)^    image: ([^\s]+)$", source.read_text(encoding="utf-8"))[0]
                if require_running and item.get("running") is not True:
                    raise runtime.ComposeError("网关必须运行，且本机管理端口可用；停止")
                port = str(self.product.management_port)
                # Stopped Docker containers can have empty runtime Ports, but
                # their persistent HostConfig bindings still prove isolation.
                for key in (("ports", "bindings") if item.get("running") is True else ("bindings",)):
                    values = item.get(key)
                    expected_bind = [{"HostIp": "127.0.0.1" if loopback else self.config.get("TGCLOUD_BIND_IP", "127.0.0.1"), "HostPort": port}]
                    if not isinstance(values, dict) or values.get(port + "/tcp") != expected_bind or any(value for name, value in values.items() if name != port + "/tcp"):
                        raise runtime.ComposeError("网关管理端口不是唯一的回环发布；停止")
            if bind_map(item) != mounts:
                raise runtime.ComposeError("容器挂载源与此部署目录不一致；停止")
            for source in mounts.values():
                physical = Path(source)
                if physical.resolve() != physical or physical.is_symlink() or not physical.is_dir():
                    raise runtime.ComposeError("业务挂载目录经过链接或不存在；停止")
            if service == self.product.bot_service:
                local_image_identity(self.session, self.info, self.root, item=item)
            else:
                image_identity(self.session, item, reference)
        return containers


class ComposeExternalEntry(ExternalEntry):
    def check_backend(self, edition: str) -> None:
        # Compose validates the actual project's loopback binding, image and
        # mounts. ExternalEntry.check_route also verifies the HTTPS response.
        self.manager.instance.validate()

    def schedule_content(self) -> bytes:
        launcher = self.manager.instance.root / "https.sh"
        command = shlex.join(("/bin/bash", str(launcher), "renew-external")).replace("%", r"\%")
        return CRON_CONTENT.replace("/usr/local/bin/tgcloud proxy maintain --yes --authorize-proxy", command).encode()

    def prepare_schedule(self) -> None:
        # Cron runs the same deployment's verified host tools after upgrades.
        root = self.manager.instance.root
        safe_path(root / "https.sh")
        owned_file(root / "https.sh")
        tools = root / "https-tools"
        safe_path(tools / "manifest.json")
        for name in releases.verify_tools(root, require_manager=False)["files"]:
            safe_path(tools / name)


class ComposeProxyManager(DomainProxyManager):
    def __init__(self, instance: ComposeInstance, ui: Any) -> None:
        super().__init__(instance.session, instance.product, {"vps_host": "127.0.0.1"}, instance.log,
                         confirm_public_ipv4=lambda domain, environment: confirm_nat_public_ipv4(ui, domain, environment, instance.log))
        self.instance = instance
        self.registry: dict | None = None
        self.uncertain = False

    @property
    def proxy_root(self) -> Path:
        return Path(PROXY_ROOT)

    def read_state(self) -> dict[str, Any]:
        root = self.proxy_root
        if not root.exists():
            state = empty_state()
        else:
            physical_directory(root)
            for name in (".env", *OVERRIDES):
                if (root / name).exists() or (root / name).is_symlink():
                    raise runtime.ComposeError("共享代理含额外环境或 override 文件；停止，不修改未知配置")
            lock = root / "transaction.lock"
            if lock.exists() or lock.is_symlink():
                owned_file(lock, private=True)
            for name in ("state", "nginx", "nginx/conf.d", "nginx/conf.d.next", "nginx/conf.d.previous", "certbot",
                         "certbot/www", "certbot/letsencrypt", "certbot/lib", "certbot/log", "certbot/status", "external-auth"):
                path = root / name
                if path.exists() or path.is_symlink():
                    physical_directory(path)
            source = root / "state/domains.json"
            if source.exists() or source.is_symlink():
                physical_directory(source.parent)
                state = normalize_state(owned_file(source, private=True))
            elif {child.name for child in root.iterdir()} - {"transaction.lock"}:
                raise runtime.ComposeError("共享代理有文件但缺少 domains.json；停止，不覆盖未知路由")
            else:
                state = empty_state()
        if state["version"] == 3:
            registry = self.read_registry()
            instances = registry["instances"]
            current = instances.get(self.product.key)
            if (state.get("entry", {}).get("network", {}).get("mode") != "host"
                    or set(state["domains"]) != set(instances)
                    or (current and (current["root"] != str(self.instance.root)
                                     or current["domain"] != state["domains"][self.product.key]["domain"]))
                    or (not current and (has_routes(state) or not (root / "state" / REGISTRY).is_file()))
                    or os.path.lexists(root / "docker-compose.yml")):
                raise runtime.ComposeError("共享代理的外部入口未登记给当前 Compose 部署；不会接管")
        self._entry_state = state
        return state

    def external_entry(self, state: dict[str, Any] | None = None) -> ComposeExternalEntry | None:
        state = state if state is not None else self.read_state()
        entry = state.get("entry") if state["version"] == 3 else self.external_plan
        return ComposeExternalEntry(self, entry) if entry else None

    def read_registry(self) -> dict[str, Any]:
        root = self.proxy_root
        if (root / "state" / JOURNAL).exists() or (root / "state" / JOURNAL).is_symlink():
            raise runtime.ComposeError("上次共享状态／Compose 归属提交未确认；已停止，须人工核对 compose-transaction.json、domains.json 和 compose-instances.json")
        registry_path = root / "state" / REGISTRY
        registry = {"format": 1, "owner": OWNER, "project": packaging.PROJECT_ID, "instances": {}}
        if registry_path.exists() or registry_path.is_symlink():
            registry = parse_compose_registry(owned_file(registry_path, private=True), physical=True)
        return registry

    def validate_shared(self, state: dict[str, Any], containers: dict[str, Any]) -> dict[str, Any]:
        root = self.proxy_root
        registry = self.read_registry()
        for edition, item in registry["instances"].items():
            if item["domain"] != state["domains"].get(edition, {}).get("domain"):
                raise runtime.ComposeError("共享路由与 Compose 归属清单不一致；停止")
        current = registry["instances"].get(self.product.key)
        route = state.get("external_webdav", {}).get(self.product.key)
        if route and route["instance_dir"] != str(self.instance.root):
            raise runtime.ComposeError("外部 WebDAV 路由不属于当前 Compose 目录")
        if current and current["root"] != str(self.instance.root):
            raise runtime.ComposeError("该实例的共享路由属于另一 Compose 部署目录；不会接管")
        if self.product.key in state["domains"] and not current:
            raise runtime.ComposeError("该实例已有未登记给此 Compose 实例的路由；不会替换脚本或未知归属")
        compose = root / "docker-compose.yml"
        if compose.exists() or compose.is_symlink():
            expected = render_compose(certificate_domains(state), external_auth=state["version"] == 2)
            if owned_file(compose).decode("utf-8") != expected:
                raise runtime.ComposeError("共享代理 Compose 不符合已有路由状态；停止，不覆盖外部修改")
        conf_dir = root / "nginx/conf.d"
        if conf_dir.exists():
            expected_names = {"00-default.conf"} | {"20-" + edition + ".conf" for edition in state["domains"]}
            expected_names |= {"30-external-webdav-" + edition + ".conf" for edition in state.get("external_webdav", {})}
            if any(child.name not in expected_names or child.is_symlink() or not child.is_file() for child in conf_dir.iterdir()):
                raise runtime.ComposeError("共享 Nginx 包含未登记站点或链接；停止，不覆盖其他路由")
        for name, item in containers.items():
            labels = item.get("labels") or {}
            if (name in {PROXY_NGINX_CONTAINER, PROXY_CERTBOT_CONTAINER}
                    or labels.get(COMPOSE + "project") == "tgcloud-proxy"
                    or labels.get("com.tgcloud.role") in {"reverse-proxy", "certificate-manager"}):
                if not (root / "state/domains.json").is_file():
                    raise runtime.ComposeError("已有共享代理容器但缺少状态；不会接管")
                proxy_identity(name, item, state=state)
                image_identity(self.session, item, NGINX_IMAGE if name == PROXY_NGINX_CONTAINER else CERTBOT_IMAGE)
        self.registry = registry
        return registry

    def guard(self, *, require_running: bool = True, allow_missing: bool = False) -> dict[str, Any]:
        containers = self.instance.validate(require_running=require_running, allow_missing=allow_missing)
        state = self.read_state()
        registry = self.validate_shared(state, containers)
        if (allow_missing and any(name not in containers for name in
                (self.product.storage_container, self.product.bot_container))
                and self.product.key not in registry["instances"]):
            raise runtime.ComposeError("业务容器缺失且没有此部署目录的 HTTPS 登记；不会接管未知实例")
        return state

    def _check_compose_owner(self, state: dict[str, Any]) -> None:
        # The generic manager refuses Compose-owned routes. This adapter has
        # already revalidated the instance under its operation/shared locks;
        # re-read the strict registry against the exact state being committed.
        self.validate_shared(state, container_snapshot(self.session))

    def apply_shared_state_locked(self, target: dict[str, Any], **kwargs: Any) -> None:
        # Add-on transactions take the Edition/shared locks before reaching
        # here. Preserve the same physical-instance boundary as management TLS.
        self.guard(require_running=False)
        route = target.get("external_webdav", {}).get(self.product.key)
        if route and route["instance_dir"] != str(self.instance.root):
            raise runtime.ComposeError("外部 WebDAV 路由不属于当前 Compose 目录")
        return super().apply_shared_state_locked(target, **kwargs)

    def _configure_locked(self, domain: str, email: str) -> None:
        state = self.guard()
        if self.external_plan is not None:
            if state["version"] == 3 or has_routes(state) or os.path.lexists(self.proxy_root / "docker-compose.yml"):
                raise runtime.ComposeError("授权后共享代理状态发生变化；请重新检查入口")
            self._ensure_state_file(state)
        return super()._configure_locked(domain, email)

    def _remove_locked(self) -> None:
        self.guard(require_running=False, allow_missing=True)
        # Removal changes runtime and ownership together. Honor ordinary
        # INT/TERM only after the bounded shared operation has committed or
        # rolled back, including when the business containers are already down.
        with defer_interruptions():
            return super()._remove_locked()

    def configure(self, domain: str, email: str) -> Any:
        self.guard()  # Validate the path before the shared lock command opens it.
        return super().configure(domain, email)

    def remove(self) -> Any:
        self.guard(require_running=False, allow_missing=True)
        return super().remove()

    def _commit_state(self, state: dict[str, Any]) -> None:
        """Fence two independent atomic files; an interrupted pair needs review."""
        if self.registry is None:
            raise runtime.ComposeError("尚未验证共享归属；拒绝提交")
        root = self.proxy_root
        if not root.exists():
            root.mkdir(mode=0o700)
        state_dir = root / "state"
        if not state_dir.exists():
            state_dir.mkdir(mode=0o700)
        physical_directory(state_dir)
        registry = json.loads(json.dumps(self.registry))
        item = state["domains"].get(self.product.key)
        if item:
            registry["instances"][self.product.key] = {"root": str(self.instance.root), "domain": item["domain"]}
        else:
            registry["instances"].pop(self.product.key, None)
        journal = state_dir / JOURNAL
        if journal.exists() or journal.is_symlink():
            raise runtime.ComposeError("共享归属提交尚未确认；停止")
        self.uncertain = True
        try:
            with defer_interruptions():
                atomic_private(journal, {"format": 1, "owner": OWNER, "root": str(self.instance.root),
                                         "edition": self.product.key, "target": state, "registry": registry})
                super()._commit_state(state)
                if normalize_state(owned_file(state_dir / "domains.json", private=True)) != state:
                    raise runtime.ComposeError("共享路由状态提交无法读回复验；停止")
                atomic_private(state_dir / REGISTRY, registry)
                journal.unlink()
                self.registry = registry
                self.uncertain = False
        except (Exception, KeyboardInterrupt) as exc:
            raise runtime.ComposeError("共享状态／Compose 归属提交结果不确定；已保留事务标记，请人工核对三个状态文件后再操作；未删除业务数据") from exc

    def inspect_status(self) -> Any:
        # A read does not acquire the creating shared lock or initialize state.
        state = self.guard(require_running=False, allow_missing=True)
        if state["version"] == 3:
            return self.external_entry(state).status(state, inspect_only=True)
        return super().status(state)

    def _maintenance(self, action: str) -> str:
        # The common operation takes the shared lock. Recheck its state read
        # under that same lock without nesting either lock implementation.
        allow_stopped = action == "backup"
        self.guard(require_running=not allow_stopped, allow_missing=allow_stopped)
        original = self.read_state
        def guarded_read():
            containers = self.instance.validate(require_running=not allow_stopped, allow_missing=allow_stopped)
            state = original()
            self.validate_shared(state, containers)
            return state
        self.read_state = guarded_read
        try:
            return super().maintenance(action)
        finally:
            self.read_state = original

    def renewal_dry_run(self) -> str:
        return self._maintenance("renew_dry_run")

    def proxy_backup(self) -> str:
        return self._maintenance("backup")


def certificate_path(value: str) -> str:
    if not re.fullmatch(r"/[A-Za-z0-9._/-]+", value) or any(part in {".", ".."} for part in value.split("/")):
        raise runtime.ComposeError("证书路径须为绝对路径，且不能包含空格、父目录或配置字符")
    return value


def export_existing(instance: ComposeInstance, ui: Any, *, domain: str = "") -> Path | None:
    # Export has no managed-proxy effects and remains available when that proxy
    # uses schema 3, or when another project owns 80/443. Its upstream must still
    # be the fully identified, running, loopback-only Compose gateway.
    instance.validate()
    domain = validate_domain(domain or ui.ask("现有代理管理域名", validate=validate_domain))
    certificate = ui.ask("现有代理可读取的 fullchain.pem 绝对路径", validate=certificate_path)
    key = ui.ask("现有代理可读取的 privkey.pem 绝对路径", validate=certificate_path)
    content = render_route_conf(DomainRoute(instance.product.key, domain, instance.product.management_port))
    content = content.replace("/etc/letsencrypt/live/" + domain + "/fullchain.pem", certificate)
    content = content.replace("/etc/letsencrypt/live/" + domain + "/privkey.pem", key)
    content = ("# TGCloud host Nginx candidate: include inside http {}; define the\n"
               "# $connection_upgrade map from the accompanying instructions.\n" + content)
    instance.log("仅导出候选配置；不会签发证书、修改现有代理或声明 HTTPS 已启用。")
    if not ui.confirm("确认在此部署目录生成候选文件，稍后自行审阅并应用"):
        return None
    target = instance.root / ("nginx-" + instance.product.key + "-" + uuid.uuid4().hex[:12] + ".conf")
    runtime.write_exclusive(target, content.encode())
    instance.log("候选配置：" + str(target))
    instance.log("宿主 Nginx：在 http {} 中定义 map $http_upgrade $connection_upgrade { default upgrade; '' close; }，确认已有证书覆盖域名，审阅候选并执行 nginx -t 后自行 reload。证书续期仍由现有代理负责。")
    instance.log("容器代理：127.0.0.1 指向代理容器自身；仅 host 网络可直接使用此候选。bridge 网络需自行配置并验证可达的宿主地址／网络和证书挂载后调整 proxy_pass；不要开放网关公网端口或挂载 Docker Socket。")
    return target


def configure(instance: ComposeInstance, manager: ComposeProxyManager, ui: Any) -> None:
    current = access.read_access(instance.root, instance.product.key)
    plan = access.choose_access(ui, instance.product.key, current=current)
    if plan["mode"] == "local":
        instance.log("此次未配置 HTTPS；已有 HTTPS 路由保持原状，需要关闭时请选择“移除本实例路由”。")
        return
    if plan["mode"] == "external":
        if export_existing(instance, ui, domain=plan["domain"]) is not None:
            atomic_private(instance.root / access.ACCESS_FILE, plan)
        return
    if configure_managed(instance, manager, ui, plan) is not None:
        atomic_private(instance.root / access.ACCESS_FILE, plan)


def configure_managed(instance: ComposeInstance, manager: ComposeProxyManager, ui: Any, plan: dict[str, Any], *, first_setup: bool = False) -> Any:
    domain, email = validate_domain(plan["domain"]), validate_email(plan["email"])
    state = manager.guard()
    environment = manager.probe(domain)
    if first_setup and not environment.ports_safe and not has_routes(state) and state["version"] != 3:
        if os.path.lexists(manager.proxy_root / "docker-compose.yml"):
            raise runtime.ComposeError("已有 TGCloud 共享代理配置；不会自动切换到外部 Nginx")
        select_entry(manager, ui, domain, environment=environment, host_only=True)
        # Reprobe with the authorized adapter so owner and NAT diagnostics use
        # the verified Nginx rather than treating the listener as foreign.
        environment = manager.probe(domain)
    environment = manager.confirm_nat(domain, environment)
    manager._validate_environment(environment)
    if state["version"] == 3:
        if first_setup and state["domains"].get(instance.product.key, {}).get("domain") == domain:
            report = manager.status(state)
            if report.state == "healthy":
                instance.log(report.message)
                return report
        instance.log("将配置已登记的外部 Nginx 站点：" + domain + "。")
        if not ui.confirm("确认仅更新此域名的站点并平滑重载 Nginx"):
            return None
    elif manager.external_plan is None:
        instance.log("将配置共享 Nginx + Certbot：" + domain + "；仅变更此实例路由，保留其他域名和证书。")
        if not ui.confirm("确认公开此管理页域名并申请 Let's Encrypt 证书"):
            return None
    report = manager.configure(domain, email)
    instance.log(report.message)
    return report


def run_action(action: str, instance: ComposeInstance, manager: ComposeProxyManager, ui: Any) -> None:
    if action == "configure":
        configure(instance, manager, ui)
    elif action in {"status", "check"}:
        report = manager.inspect_status()
        instance.log(report.message)
        for label, result in report.statuses:
            instance.log(label + "：" + result)
        if report.state not in {"healthy", "not_configured", "nat_unconfirmed"}:
            raise runtime.ComposeError("HTTPS 运行检查未通过；请核对上述结果")
    elif action == "renew-external":
        instance.log(manager._maintenance("renew"))
    elif action == "renewal-dry-run":
        if ui.confirm("确认执行此实例的证书续期演练（不会替换正式证书）"):
            instance.log(manager.renewal_dry_run())
    elif action == "proxy-backup":
        if ui.confirm("确认创建共享代理私密备份（包含证书私钥，仅保存在宿主机）"):
            instance.log(manager.proxy_backup())
    elif action == "remove":
        if ui.confirm("确认仅移除此实例的管理域名路由；保留证书及全部业务数据"):
            instance.log(manager.remove().message)
    elif action == "export-existing":
        export_existing(instance, ui)


def inspect_compose_entry(instance: Any, session: Any) -> tuple[str, str]:
    """Read-only Compose entry check registered into diagnostics."""
    core = ComposeInstance(
        instance.directory, session, SafeLog(), source=instance.directory / "https-tools",
    )
    core.validate(loopback=False, require_running=False)
    plan = access.read_access(instance.directory, instance.product.key)
    if plan is None or plan["mode"] == "local":
        return "Compose 本地管理入口", "未执行网络验收（无需证书）"
    if plan["mode"] == "external":
        return "已有反向代理入口", "待外部代理独立验收"
    report = ComposeProxyManager(core, None).inspect_status()
    return "HTTPS 管理入口", {
        "healthy": "本机检查通过",
        "nat_unconfirmed": "本机检查通过，公网 NAT 映射待核对",
        "not_configured": "未配置",
    }.get(report.state, "未通过")


_diagnostics.register_entry_inspector("compose", inspect_compose_entry)


def main(argv: Sequence[str] | None = None, *, session: Any = None, ui: Any = None, log: Any = None) -> int:
    parser = argparse.ArgumentParser(description="TGCloud Compose 可选宿主 HTTPS 向导（待发布；不接管业务容器）")
    parser.add_argument("action", nargs="?", choices=("configure", "status", "check", "renewal-dry-run", "remove", "export-existing", "proxy-backup", "renew-external"))
    parser.add_argument("--root", type=Path, default=Path.cwd(), help="实际 Compose 部署目录的绝对路径")
    args = parser.parse_args(argv)
    log = log or InstallerLog(SafeLog())
    owned_ui = False
    try:
        if os.name != "posix" or os.geteuid() != 0:
            raise runtime.ComposeError("请在 Linux 宿主机以 root 运行 HTTPS 向导；不要在 setup 容器内运行")
        architecture.check_environment()
        physical_directory(args.root)
        session = session or LocalSession(log)
        if ui is None and args.action not in {"status", "check", "renew-external"}:
            ui = Terminal()
            ui.friendly = True
            owned_ui = True
        with runtime.operation_lock(args.root):
            instance = ComposeInstance(args.root, session, log)
            instance.validate(require_running=False, allow_missing=True)
            manager = ComposeProxyManager(instance, ui)
            manager.prepare()
            # Managed actions guard shared state themselves (and recheck under
            # its lock). Candidate-only export must not be blocked by a shared
            # proxy mode which this tool intentionally will not modify.
            if args.action:
                run_action(args.action, instance, manager, ui)
            else:
                while True:
                    log("\n── Compose HTTPS 管理 ──")
                    log("TGCloud · v" + instance.info["version"])
                    for line in ("1. 配置 HTTPS", "2. 查看运行状态", "3. 证书续期演练", "4. 移除当前入口",
                                 "5. 导出代理配置", "6. 备份共享代理", "0. 退出"):
                        log(line)
                    choice = ui.ask("选择操作", default="0", validate=lambda value: runtime.checked(r"[0-6]", value))
                    if choice == "0":
                        break
                    run_action({"1": "configure", "2": "status", "3": "renewal-dry-run", "4": "remove", "5": "export-existing", "6": "proxy-backup"}[choice], instance, manager, ui)
        return 0
    except (runtime.ComposeError, uninstall.UninstallError) as exc:
        log("操作未完成：" + str(exc))
        return 1
    except (Exception, KeyboardInterrupt):  # noqa: BLE001 - raw Docker output and config errors stay private
        log("HTTPS 操作未完成；请核对本机依赖、固定版本部署包、容器归属和共享代理状态。未输出凭据；未删除业务数据。")
        return 1
    finally:
        if owned_ui:
            ui.close()


if __name__ == "__main__":
    raise SystemExit(main())
