"""Backend capability boundary, independent of rclone process execution."""
from __future__ import annotations

from typing import Any, Protocol

from .clouddrive2 import CloudDrive2Commit


class CommitPolicy(Protocol):
    async def begin(
        self,
        service: Any,
        task_id: int,
        task: dict[str, Any],
        safe_name: str,
        state: str,
        remote_temp: str,
        **fields: Any,
    ) -> str: ...


def policy_for(settings: Any) -> CommitPolicy:
    if getattr(settings, "storage_backend", "clouddrive2") != "clouddrive2":
        raise ValueError("storage backend must be clouddrive2")
    return CloudDrive2Commit()
