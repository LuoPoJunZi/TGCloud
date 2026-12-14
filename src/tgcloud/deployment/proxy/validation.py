"""Shared pure-stdlib proxy domain, edition, and external entry validation helpers."""
from __future__ import annotations

import copy
import hashlib
import ipaddress
import re
from pathlib import PurePosixPath
from typing import Any

SUPPORTED_EDITIONS = ("clouddrive2",)
EDITION_BACKEND_PORTS = {"clouddrive2": 19798}

_FQDN_RE = re.compile(
    r"(?=^.{1,253}$)(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+"
    r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?"
)
_EMAIL_RE = re.compile(r"[A-Za-z0-9.!#$%&'*+/=?^_`{|}~-]+@[A-Za-z0-9.-]+")

NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,127}")
HEX = re.compile(r"[0-9a-f]{64}")
OWNER = "tgcloud.external_docker.v1"
PREFIX = "tgcloud-"


def validate_domain(value: str) -> str:
    """Return a strict lowercase ASCII FQDN or raise a user-facing error."""
    domain = value.strip().lower().rstrip(".")
    if not domain:
        raise ValueError("请填写要用于管理页的域名。")
    if any(char.isspace() for char in value):
        raise ValueError("域名不能包含空格或换行。")
    if "://" in domain or any(char in domain for char in "/?#@:*\\'\";$`()[]{}|<>"):
        raise ValueError("只填写域名，不要包含协议、端口、路径、通配符或命令字符。")
    try:
        ipaddress.ip_address(domain.strip("[]"))
    except ValueError:
        pass
    else:
        raise ValueError("必须使用域名，不能填写 IPv4 或 IPv6 地址。")
    if not domain.isascii():
        raise ValueError("请输入域名的 ASCII/Punycode 形式（例如 xn-- 开头的域名）。")
    if not _FQDN_RE.fullmatch(domain):
        raise ValueError("域名格式不正确；请填写完整的 ASCII/Punycode FQDN。")
    return domain


def validate_email(value: str) -> str:
    email = value.strip()
    if not email:
        return ""
    if any(char.isspace() for char in email) or not email.isascii():
        raise ValueError("Let's Encrypt 邮箱格式不正确。")
    if len(email) > 254 or not _EMAIL_RE.fullmatch(email):
        raise ValueError("Let's Encrypt 邮箱格式不正确。")
    return email


def identifier(value: str) -> str:
    if not isinstance(value, str) or not NAME.fullmatch(value):
        raise ValueError("Docker 名称或网络名格式不安全。")
    return value


def absolute_path(value: str) -> str:
    if (
        not isinstance(value, str)
        or not value.startswith("/")
        or value == "/"
        or not re.fullmatch(r"/[A-Za-z0-9_./-]+", value)
        or any(part in {"", ".", ".."} for part in value.split("/")[1:])
    ):
        raise ValueError("外部入口路径必须为不含链接、空格或特殊字符的绝对路径。")
    return value


def checksum(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _validate_entry_identity(identity: Any) -> None:
    fields = {"name", "container_id", "image", "image_id", "project", "service", "working_dir", "config_files", "config_digest"}
    if not isinstance(identity, dict) or set(identity) != fields:
        raise ValueError("外部容器身份记录不完整。")
    identifier(identity["name"])
    if identity["name"] in {"tgcloud-proxy-nginx", "tgcloud-proxy-certbot"}:
        raise ValueError("TGCloud 自带代理不能冒充外部代理。")
    if not HEX.fullmatch(identity["container_id"]) or not HEX.fullmatch(identity["config_digest"]):
        raise ValueError("外部容器身份／配置摘要无效。")
    if not isinstance(identity["image_id"], str) or not re.fullmatch(r"sha256:[0-9a-f]{64}", identity["image_id"]):
        raise ValueError("外部镜像不可变身份无效。")
    if not isinstance(identity["image"], str) or not re.fullmatch(r"[A-Za-z0-9_./:@-]{1,512}", identity["image"]):
        raise ValueError("外部镜像引用无效。")
    if identity["project"]:
        identifier(identity["project"])
        identifier(identity["service"])
        absolute_path(identity["working_dir"])
    if not isinstance(identity["config_files"], list) or len(identity["config_files"]) > 8:
        raise ValueError("外部 Compose 清单不受支持。")
    for path in identity["config_files"]:
        absolute_path(path)


def _validate_entry_mount(mount: Any) -> None:
    if not isinstance(mount, dict) or set(mount) != {"source", "destination", "type", "name", "conf_dir", "host_dir", "worker_gid"}:
        raise ValueError("外部持久化挂载记录不完整。")
    for key in ("source", "destination", "conf_dir", "host_dir"):
        absolute_path(mount[key])
    if mount["type"] not in {"bind", "volume"} or type(mount["worker_gid"]) is not int or not 0 <= mount["worker_gid"] < 65536:
        raise ValueError("外部持久化挂载／worker 组不受支持。")
    if mount["type"] == "volume":
        identifier(mount["name"])
    relative = PurePosixPath(mount["conf_dir"]).relative_to(mount["destination"])
    if str(PurePosixPath(mount["source"]) / relative) != mount["host_dir"]:
        raise ValueError("容器目录与宿主目录映射不一致。")


def _validate_entry_network(network: Any) -> None:
    if not isinstance(network, dict) or set(network) != {"mode", "name", "id", "listen_address"}:
        raise ValueError("外部网络记录不完整。")
    if network["mode"] not in {"host", "bridge"}:
        raise ValueError("只支持 host 或自定义 bridge 网络。")
    if network["mode"] == "bridge":
        identifier(network["name"])
        if network["name"] == "bridge" or not HEX.fullmatch(network["id"]):
            raise ValueError("默认 bridge 或未知网络不支持持久化接入。")
    address = ipaddress.ip_address(network["listen_address"])
    if address.is_unspecified or address.is_multicast:
        raise ValueError("本机验收地址无效。")


def _validate_entry_files(files: Any) -> None:
    if not isinstance(files, dict) or len(files) > 20:
        raise ValueError("受管文件清单无效。")
    for name, digest in files.items():
        if not re.fullmatch(r"tgcloud-(?:clouddrive2|webdav-clouddrive2)\.conf", name) or not HEX.fullmatch(digest):
            raise ValueError("受管配置名称或摘要无效。")


def _validate_entry_certificates(certificates: Any) -> None:
    if not isinstance(certificates, dict) or len(certificates) > 4:
        raise ValueError("证书记录无效。")
    fields = {"owner", "chain", "key", "name", "loaded", "pending_load", "last_attempt", "last_success", "last_change"}
    for domain, cert in certificates.items():
        validate_domain(domain)
        if not isinstance(cert, dict) or set(cert) != fields or cert["owner"] not in {"tgcloud", "external"}:
            raise ValueError("证书归属记录无效。")
        absolute_path(cert["chain"])
        absolute_path(cert["key"])
        if cert["name"] != domain or type(cert["pending_load"]) is not bool:
            raise ValueError("证书名称或加载记录无效。")
        if cert["loaded"] and not HEX.fullmatch(cert["loaded"]):
            raise ValueError("服务证书摘要无效。")
        for key in ("last_attempt", "last_success", "last_change"):
            if type(cert[key]) is not int or cert[key] < 0:
                raise ValueError("证书检查时间无效。")


def validate_entry(value: dict[str, Any]) -> dict[str, Any]:
    required = {"mode", "owner", "identity", "mount", "network", "files", "certificates", "revision"}
    if not isinstance(value, dict) or set(value) != required or value.get("mode") != "external_docker" or value.get("owner") != OWNER:
        raise ValueError("外部 Docker Nginx 状态归属或字段不受支持。")
    result = copy.deepcopy(value)
    _validate_entry_identity(result["identity"])
    _validate_entry_mount(result["mount"])
    _validate_entry_network(result["network"])
    _validate_entry_files(result["files"])
    _validate_entry_certificates(result["certificates"])
    if not re.fullmatch(r"[0-9a-f]{32}", result["revision"]):
        raise ValueError("外部入口修订无效。")
    return result
