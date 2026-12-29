"""Certificate, ACME issuance, backup, and renewal helpers for external Docker Nginx entries."""
from __future__ import annotations

import copy
import hashlib
import io
import json
import os
import re
import tarfile
import tempfile
import time
import uuid
from pathlib import Path, PurePosixPath
from typing import Any

from tgcloud.deployment import architecture

from .external_config import (
    OWNER,
    absolute_path,
    checksum,
    directives,
)
from .external_transaction import atomic, canonical, read
from .rendering import CERTBOT_IMAGE
from .scripts import proxy_lock_command
from .state import (
    certificate_domains,
    normalize_state,
    validate_email,
)


class _ExternalCertificateBackupMixin:
    """Certificate path verification, ACME webroot issuance, backups, and renewal."""

    def cert_path(self, container_path: str) -> Path:
        """Resolve certbot live symlinks only inside a verified persistent mount."""
        absolute_path(container_path)
        item = self.context()
        for mount in sorted(item.get("mounts", []), key=lambda value: -len(value["Destination"])):
            if mount.get("Type") not in {"bind", "volume"}:
                continue
            try:
                relative = PurePosixPath(container_path).relative_to(mount["Destination"])
            except ValueError:
                continue
            source = Path(mount["Source"])
            canonical(source)
            if mount["Type"] == "volume":
                volume = json.loads(self.docker.command(["docker", "volume", "inspect", mount["Name"]]))[0]
                if volume.get("Driver") != "local" or volume.get("Options") or volume.get("Mountpoint") != str(source):
                    raise ValueError("证书卷不是已核验的本地持久化卷。")
            original = source.joinpath(*relative.parts)
            path = original.resolve()
            if not path.is_relative_to(source.resolve()) or not path.is_file():
                raise ValueError("证书缺失或链接越过持久化挂载范围。")
            if path.stat().st_size > 2 * 1024 * 1024:
                raise ValueError("证书文件过大。")
            return path
        raise ValueError("证书不位于可验证的持久化挂载中。")

    def certificate_valid(self, domain: str, cert: dict) -> bool:
        try:
            chain, key = self.cert_path(cert["chain"]), self.cert_path(cert["key"])
            if os.name == "posix" and key.stat().st_mode & 0o077:
                return False
            for args in (
                ["openssl", "x509", "-in", str(chain), "-noout", "-checkend", "604800"],
                ["openssl", "verify", "-verify_hostname", domain, "-untrusted", str(chain), str(chain)],
            ):
                self.docker.command(args)
            public = self.docker.command(["openssl", "x509", "-in", str(chain), "-pubkey", "-noout"])
            private_public = self.docker.command(["openssl", "pkey", "-in", str(key), "-pubout"])
            return bool(public.strip()) and public.strip() == private_public.strip()
        except (ValueError, OSError):
            return False

    def certificate_record(self, domain: str, *, existing: dict | None = None) -> dict:
        if existing:
            return copy.deepcopy(existing)
        item = self.context()
        # Existing certificate reuse never means adopting someone else's renewal.
        for text in self.docker.config(item).values():
            chain = key = ""
            for _, words in directives(text):
                if words[0] == "ssl_certificate" and len(words) == 2:
                    chain = words[1]
                elif words[0] == "ssl_certificate_key" and len(words) == 2:
                    key = words[1]
                if chain and key:
                    try:
                        absolute_path(chain)
                        absolute_path(key)
                    except ValueError:
                        continue
                    record = self.new_certificate(domain, "external", chain, key)
                    if self.certificate_valid(domain, record):
                        return record
        prefix = self.entry["mount"]["conf_dir"] + "/tgcloud-assets/letsencrypt/live/" + domain
        return self.new_certificate(domain, "tgcloud", prefix + "/fullchain.pem", prefix + "/privkey.pem")

    @staticmethod
    def new_certificate(domain: str, owner: str, chain: str, key: str) -> dict[str, Any]:
        return {
            "owner": owner,
            "chain": chain,
            "key": key,
            "name": domain,
            "loaded": "",
            "pending_load": False,
            "last_attempt": 0,
            "last_success": 0,
            "last_change": 0,
        }

    def certbot(self, arguments: list[str], *, timeout: int = 360) -> None:
        architecture.ensure_image(self.session, CERTBOT_IMAGE)
        # The temporary filesystem is container memory, not a shared host path.
        command = [
            "docker", "run", "--rm", "--read-only", "--cap-drop", "ALL", "--security-opt", "no-new-privileges",
            "--tmpfs", "/tmp", "--entrypoint", "certbot",  # nosec B108
        ]
        for host, inside in (
            ("letsencrypt", "/etc/letsencrypt"),
            ("webroot", "/var/www/certbot"),
            ("work", "/var/lib/letsencrypt"),
            ("logs", "/var/log/letsencrypt"),
        ):
            command += ["--mount", "type=bind,src=" + str(self.assets / host) + ",dst=" + inside]
        command += [CERTBOT_IMAGE, *arguments]
        self.docker.command(command, timeout=timeout)

    def obtain(self, domain: str, email: str) -> None:
        cert = self.entry["certificates"][domain]
        if self.certificate_valid(domain, cert):
            if cert["owner"] == "external":
                self.log("复用已有有效证书；续期仍由原工具负责，TGCloud 未验证或接管其调度。")
            return
        if cert["owner"] != "tgcloud":
            raise ValueError("外部证书已失效；请通过原证书管理工具修复，不重复接管签发。")
        now = int(time.time())
        # Persist bounded retry information before ACME; no tight issuance loop.
        attempts = self.root / "state/external-acme-attempts.json"
        record = json.loads(read(attempts) or b"{}")
        previous = record.get(domain, 0)
        if type(previous) is not int or now - previous < 300:
            raise ValueError("该域名最近已尝试签发，请至少等待 5 分钟并先检查失败原因。")
        record[domain] = now
        atomic(attempts, json.dumps(record, sort_keys=True).encode())
        registration = ["--email", validate_email(email)] if email else ["--register-unsafely-without-email"]
        try:
            self.certbot([
                "certonly", "--webroot", "-w", "/var/www/certbot", "--non-interactive", "--agree-tos",
                "--cert-name", domain, "-d", domain, *registration,
            ])
        except ValueError as exc:
            raise ValueError(
                "Certbot Webroot 签发失败；检查 DNS、80 入站与私密证书日志，不反复申请或停止外部 Nginx。"
            ) from exc
        if not self.certificate_valid(domain, cert):
            raise ValueError("证书签发后域名、信任链或私钥匹配校验未通过。")

    def verify_webroot(self, domain: str) -> None:
        directory = self.assets / "webroot/.well-known/acme-challenge"
        for path in (directory.parent, directory):
            canonical(path)
            path.mkdir(mode=0o750, exist_ok=True)
            if os.name == "posix":
                os.chown(path, 0, self.entry["mount"]["worker_gid"])
            path.chmod(0o750)
        token = "tgcloud-" + uuid.uuid4().hex
        path = directory / token
        atomic(path, token.encode(), mode=0o640, gid=self.entry["mount"]["worker_gid"])
        try:
            # Old workers can briefly serve the default vhost after a graceful reload.
            for attempt in range(4):
                output = self.docker.command([
                    "curl", "--noproxy", "*", "--resolve",
                    domain + ":80:" + self.entry["network"]["listen_address"], "-fsS", "--max-time", "3",
                    "http://" + domain + "/.well-known/acme-challenge/" + token,
                ], optional=True)
                if output.strip() == token:
                    return
                if attempt < 3:
                    time.sleep(0.5)
            raise ValueError("HTTP-01 引导配置未实际加载，请核对站点映射与 Nginx 验证目录读取权限。")
        finally:
            path.unlink(missing_ok=True)

    def backup(self, state: dict[str, Any]) -> Path:
        """File-scoped private snapshot, never copy another project's config tree."""
        files = {"state.json": (json.dumps(state, sort_keys=True) + "\n").encode()}
        for name, digest in self.entry["files"].items():
            data = read(self.directory / name)
            if data is None or checksum(data) != digest:
                raise ValueError("备份前站点发生漂移。")
            files["sites/" + name] = data
        # Keys are deliberately not duplicated: retain original persistent
        # certificate storage; record external ownership and paths in state.
        manifest = {
            "schema": 1,
            "owner": OWNER,
            "scope": "metadata-and-owned-sites",
            "certificates_included": False,
            "files": {name: hashlib.sha256(data).hexdigest() for name, data in files.items()},
        }
        files["manifest.json"] = (json.dumps(manifest, sort_keys=True) + "\n").encode()
        output = io.BytesIO()
        with tarfile.open(fileobj=output, mode="w:gz") as archive:
            for name, data in sorted(files.items()):
                item = tarfile.TarInfo(name)
                item.size, item.mode = len(data), 0o600
                archive.addfile(item, io.BytesIO(data))
        path = self.root / "external-backups" / (str(time.time_ns()) + "-" + uuid.uuid4().hex + ".tar.gz")
        atomic(path, output.getvalue())
        return path

    def check_backup(self, *, archive: str = "", drill: bool = False) -> str:
        directory = self.root / "external-backups"
        canonical(directory)
        candidates = sorted(directory.glob("*.tar.gz")) if directory.exists() else []
        path = Path(archive) if archive else candidates[-1] if candidates else None
        if path is None or path.parent != directory or not re.fullmatch(r"[0-9]+-[0-9a-f]{32}\.tar\.gz", path.name):
            raise ValueError("没有选中归属可核验的外部入口备份。")
        raw = read(path)
        if raw is None:
            raise ValueError("备份文件不存在。")
        files = {}
        with tarfile.open(fileobj=io.BytesIO(raw), mode="r:gz") as package:
            for member in package:
                if (
                    not member.isfile()
                    or member.name in files
                    or member.size > 512 * 1024
                    or len(files) >= 6
                    or not re.fullmatch(
                        r"(?:state|manifest)\.json|sites/tgcloud-(?:clouddrive2|webdav-clouddrive2)\.conf",
                        member.name,
                    )
                ):
                    raise ValueError("备份包含不受支持的类型／范围。")
                handle = package.extractfile(member)
                if handle is None:
                    raise ValueError("备份内容缺失。")
                files[member.name] = handle.read(512 * 1024 + 1)
        manifest = json.loads(files.pop("manifest.json", b"{}"))
        if (
            manifest != {
                "schema": 1,
                "owner": OWNER,
                "scope": "metadata-and-owned-sites",
                "certificates_included": False,
                "files": {name: checksum(data) for name, data in files.items()},
            }
            or "state.json" not in files
        ):
            raise ValueError("备份清单与内容摘要不符。")
        normalize_state(files["state.json"])
        if drill:
            with tempfile.TemporaryDirectory(prefix="tgcloud-external-drill-") as temporary:
                root = Path(temporary).resolve()
                for name, data in files.items():
                    atomic(root / name, data)
                if any(read(root / name) != data for name, data in files.items()):
                    raise ValueError("隔离解包复验失败。")
        return str(path) + "；元数据／专属站点摘要" + ("及隔离解包" if drill else "") + "通过；不含私钥，不等于服务可恢复。"

    def maintain(self, *, dry_run: bool = False) -> tuple[list[str], list[str]]:
        with self.session.hold_lock(proxy_lock_command()):
            state = self.manager.read_state()
            self.preflight()
            item = self.context()
            failures = []
            for domain in certificate_domains(state):
                cert = self.entry["certificates"][domain]
                if cert["owner"] != "tgcloud":
                    continue
                cert["last_attempt"] = int(time.time())
                try:
                    before = self.disk_fingerprint(cert)
                    args = [
                        "renew", "--cert-name", domain, "--non-interactive",
                        "--no-random-sleep-on-renew", "--no-directory-hooks",
                    ]
                    if dry_run:
                        args += ["--dry-run"]
                    self.certbot(args, timeout=540)
                    after = self.disk_fingerprint(cert)
                    cert["last_success"] = int(time.time())
                    if after != before:
                        cert["last_change"] = int(time.time())
                    cert["pending_load"] = after != cert["loaded"]
                except (ValueError, OSError, RuntimeError):
                    failures.append(domain)
            # Persist a pending-load state before reload, including on failure.
            state["entry"] = self.entry
            self.manager._commit_state(state)
            pending = {name for name in certificate_domains(state) if self.entry["certificates"][name]["pending_load"]}
            if pending:
                self.docker.reload(item)
            self.verify(state, reloaded_domains=pending)
            self.manager._commit_state(state)
            if failures:
                raise ValueError("部分证书续期失败；有效证书未删除，请检查证书日志。")
        return "证书检查／续期与实际加载检查完成；检查成功不等于本次发生续签。"
