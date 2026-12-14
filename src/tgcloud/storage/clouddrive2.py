"""CloudDrive2 commit policy: staging, size verification, rename and recheck."""
from __future__ import annotations

from typing import Any


class CloudDrive2Commit:
    async def begin(
        self,
        service: Any,
        task_id: int,
        task: dict[str, Any],
        safe_name: str,
        state: str,
        remote_temp: str,
        **fields: Any,
    ) -> str:
        service.db.transition(task_id, state, remote_path=remote_temp,
                              remote_temp_path=remote_temp, **fields)
        return remote_temp
