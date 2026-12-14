"""Shared async optimization test fixture mixin (not a TestCase subclass)."""
from __future__ import annotations

import asyncio
import tempfile
import time
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

from tests.fixtures.transfer import FakeRclone, make_service, make_settings
from tgcloud.monitoring.resources import AdaptiveWindow, ResourceSnapshot
from tgcloud.persistence.sqlite import TaskDB


class OptimizationTestSupport:
    async def asyncSetUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.settings = make_settings(Path(self.temp.name))
        self.db = TaskDB(self.settings.data_dir / "test.db")
        self.service = make_service(self.settings, self.db)
        self.service.client = SimpleNamespace(send_message=AsyncMock())
        self.service.rclone = FakeRclone()
        self.service._notify = AsyncMock()
        self.service._stop = asyncio.Event()
        self.service.destination_healthy = True
        self.service.destination_error = ""
        self.service.download_window = AdaptiveWindow(self.settings, "download")
        self.service.upload_window = AdaptiveWindow(self.settings, "upload")
        self.service.snapshot = ResourceSnapshot(10, 2 * 1024**3, 0, 60 * 1024**3, 0, time.time())

    async def asyncTearDown(self) -> None:
        tasks = list(self.service.download_tasks.values()) + list(self.service.upload_tasks.values())
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        self.db.close()
        self.temp.cleanup()

    def task(self, *, size: int = 4, local: bool = False, message_id: int = 1) -> dict:
        task, _ = self.db.create_task(chat_id=1, message_id=message_id, sender_id=self.settings.allowed_user_id,
                                      file_name="sample.bin", file_size=size)
        if local:
            path = self.settings.download_dir / f"{task['id']}-sample.bin"
            path.write_bytes(b"data")
            self.db.update(task["id"], state="waiting_upload", local_path=str(path))
        return self.db.get(task["id"])
