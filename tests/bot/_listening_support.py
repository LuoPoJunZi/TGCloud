"""Shared listener test fixture mixin (not a TestCase subclass)."""

from __future__ import annotations

import asyncio
import tempfile
from pathlib import Path
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, patch

from tests.fixtures.transfer import make_service, make_settings
from tgcloud.listening import account
from tgcloud.listening.service import (
    Listener,
)
from tgcloud.persistence.sqlite import TaskDB


class ListenerTestSupport:
    async def asyncSetUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.settings = make_settings(Path(self.temp.name))
        self.admin = self.settings.allowed_user_id
        self.db = TaskDB(self.settings.data_dir / "tgcloud.db")
        self.addCleanup(self.db.close)
        self.owner = make_service(self.settings, self.db)
        self.owner._notify = AsyncMock()
        self.owner._stop = asyncio.Event()
        self.listener = Listener(self.owner)
        self.owner.listener = self.listener
        self.listener.client = NS(get_messages=AsyncMock(), download_media=AsyncMock())
        self.repo = self.listener.plans
        account.write_state(self.db, account=42, enabled=True, status="synthetic")
        s = self.repo.save_source(
            self.admin,
            account=42,
            chat=-1001,
            title="合成来源",
            cursor=0,
            config={"rules": {"groups": [{"types": ["视频"]}]}},
        )
        self.repo.change_source(self.admin, s["id"], s["revision"], enabled=True)
        self.source = self.repo.source(self.admin, s["id"])
        self.verify = patch(
            "tgcloud.listening.service.verified_chat",
            new=AsyncMock(return_value=NS(title="合成来源")),
        )
        self.checked = self.verify.start()
        self.addCleanup(self.verify.stop)

    def another_source(self, chat=-1002):
        source = self.repo.save_source(self.admin, account=42, chat=chat, title="另一个合成来源", cursor=0,
                                      config=self.source["config"])
        self.repo.change_source(self.admin, source["id"], source["revision"], enabled=True)
        return self.repo.source(self.admin, source["id"])
