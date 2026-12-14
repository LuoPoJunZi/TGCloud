"""Shared VPS installer offline test constants and fakes (no TestCase subclass)."""

from __future__ import annotations

import io

import tgcloud.deployment.releases as tgdep_releases
from tests.fixtures import ROOT
from tgcloud.deployment import local_source
from tgcloud.deployment.profiles import PRODUCTS
from tgcloud.deployment.proxy.manager import (
    ProxyReport,
)

_major, _minor, _patch = tgdep_releases.version_tuple(PRODUCTS["clouddrive2"].app_version)
RELEASE = local_source.LocalSource(ROOT, f"{_major}.{_minor}.{_patch + 1}", "a" * 64)
API_RELEASE = tgdep_releases.Release(f"v{_major}.{_minor}.{_patch + 1}", "a" * 40)
VALUES = {
    "api_id": "123456", "user_id": "123456789", "api_hash": "a" * 32,
    "bot_token": "123456789:FAKE_LOCAL_TEST_VALUE_NOT_A_REAL_TOKEN",
    "webdav_user": "tgcloud", "webdav_password": "FAKE $() #@ secret", "target": "Telegram",
    "budget": "20", "reserve": "8", "timezone": "Asia/Shanghai", "admin_password": "FAKE_ADMIN_SECRET",
}


def report(state="healthy", domain="files.example.test"):
    return ProxyReport(domain, state, "local test report", ())


class NonSeekableTty(io.RawIOBase):
    """Exercise real Python buffering without needing a Windows /dev/tty."""

    def __init__(self, mode, source, output, *, terminal=True):
        self.mode = mode
        self.source = source
        self.output = output
        self.terminal = terminal

    def readable(self):
        return "r" in self.mode or "+" in self.mode

    def writable(self):
        return "w" in self.mode or "+" in self.mode

    def isatty(self):
        return self.terminal

    def fileno(self):
        return 42

    def readinto(self, target):
        return self.source.readinto(target)

    def write(self, data):
        return self.output.write(data)
