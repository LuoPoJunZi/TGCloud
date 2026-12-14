"""Shared external WebDAV test constants and payload factories."""
from __future__ import annotations

import base64
from pathlib import Path

from tgcloud.addons.external_webdav import (
    config,
)
from tgcloud.deployment.profiles import PRODUCTS

ROOT = Path(__file__).resolve().parents[3]
SECRET = "Kp9!synthetic-Qx8uLz-7mR"
XML = b'<D:multistatus xmlns:D="DAV:"><D:response><D:href>/dav/</D:href><D:propstat><D:status>HTTP/1.1 200 OK</D:status></D:propstat></D:response></D:multistatus>'


def route(edition="clouddrive2", *, enabled=True):
    return {"kind": "external_webdav", "owner": config.OWNER, "edition": edition,
            "instance_dir": PRODUCTS[edition].install_dir, "domain": edition + "-files.example.test",
            "enabled": enabled, "backend_port": PRODUCTS[edition].management_port,
            "auth_file": f"external-auth/{edition}.htpasswd"}


def shared():
    return {"version": 2, "project": "tgcloud", "domains": {"clouddrive2": {"domain": "admin.example.test", "backend_port": 19798}},
            "external_webdav": {"clouddrive2": route()}}


def env(relative="Telegram", user="bot-reader"):
    return {"WEBDAV_" + key + "_B64": base64.b64encode(value.encode()).decode()
            for key, value in {"URL": PRODUCTS["clouddrive2"].webdav_url, "USERNAME": user, "TARGET_PATH": relative}.items()}
