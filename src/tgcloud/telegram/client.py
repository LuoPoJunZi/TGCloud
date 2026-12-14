"""Telegram connection construction; no client is created at import time."""
from __future__ import annotations

from telethon import TelegramClient

from tgcloud.config import Settings
from tgcloud.persistence.private import private_sqlite


def create_client(settings: Settings) -> TelegramClient:
    private_sqlite(settings.data_dir / "bot.session", create=True)
    return TelegramClient(str(settings.data_dir / "bot"), settings.api_id, settings.api_hash,
                          request_retries=5, connection_retries=10, retry_delay=3,
                          auto_reconnect=True)
