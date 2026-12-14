"""Shared LAN installer offline test constants and helpers."""

from __future__ import annotations

from pathlib import Path

import tgcloud.deployment.instances as tgdep_instances
from tests.fixtures import ROOT
from tgcloud.deployment import local_source
from tgcloud.deployment.profiles import PRODUCTS
from tgcloud.deployment.proxy import lan

IP = "192.168.26.5"
RELEASE = local_source.LocalSource(ROOT, PRODUCTS["clouddrive2"].app_version, "a" * 64)


def interface(address=IP, *, name="eth0", flags=None, prefix=24):
    return {"ifname": name, "flags": flags if flags is not None else ["UP"],
            "addr_info": [{"family": "inet", "local": address, "prefixlen": prefix}]}


def instance(product, *, present=True, version=None):
    return tgdep_instances.Instance(product, Path(product.install_dir), present,
                        version or (product.app_version if present else ""), present,
                        "gateway@sha256:" + "b" * 64 if present else "",
                        {"BOT_TOKEN": "FAKE_OFFLINE_SECRET", "TGCLOUD_STORAGE_BACKEND": product.key} if present else {},
                        b"BOT_TOKEN=FAKE_OFFLINE_SECRET\n" if present else b"", "a" * 64 if present else "")


def inspected(product, *, running=True):
    directory = lan.LAN_ROOT / product.key
    return {"image": lan.NGINX_IMAGE, "running": running, "network": "host", "readonly": True,
            "privileged": False, "user": "101:101", "entrypoint": ["nginx"], "command": ["-g", "daemon off;"],
            "cap_add": None, "cap_drop": ["ALL"], "security": ["no-new-privileges:true"],
            "tmpfs": {"/tmp": "rw,noexec,nosuid,mode=1777,size=64m"},
            "labels": {"com.tgcloud.managed": "true", "com.tgcloud.role": "lan-management",
                       "com.tgcloud.edition": product.key, "com.docker.compose.project": lan.container_name(product),
                       "com.docker.compose.service": "lan", "com.docker.compose.project.working_dir": str(directory),
                       "com.docker.compose.project.config_files": str(directory / "compose.json")},
            "mounts": [{"Type": "bind", "Source": str(directory / "nginx.conf"),
                        "Destination": "/etc/nginx/nginx.conf", "RW": False}]}
