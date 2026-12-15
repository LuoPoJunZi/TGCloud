"""Draft state, validation inputs, and summary helpers for the Telegram editor."""
from __future__ import annotations

import time
from dataclasses import dataclass, field
from typing import Any

from tgcloud.domain.actors import current_user
from tgcloud.domain.planning import PlanningError
from tgcloud.telegram import planning_views
from tgcloud.telegram.formatting import (
    FIELD_LABELS,  # noqa: F401 - re-exported for editor compatibility
    LABELS,  # noqa: F401 - re-exported for editor compatibility
    MODES,  # noqa: F401 - re-exported for editor compatibility
    NAMES,  # noqa: F401 - re-exported for editor compatibility
    SCOPES,  # noqa: F401 - re-exported for editor compatibility
    TYPES,  # noqa: F401 - re-exported for editor compatibility
    lines_input,  # noqa: F401 - re-exported for editor compatibility
    profile_summary,  # noqa: F401 - re-exported for editor compatibility
    rule_summary,  # noqa: F401 - re-exported for editor compatibility
    size_input,  # noqa: F401 - re-exported for editor compatibility
)


@dataclass
class Draft:
    id: str
    kind: str
    config: dict
    original: object
    source: int | None = None
    revision: int | None = None
    version: int = 0
    expires: float = 0
    page: str = ""
    group: int = 0
    back_page: int = 1
    sample: dict = field(
        default_factory=lambda: {
            "original": "示例视频.mp4",
            "caption": "城市漫游 第3集 1080P",
            "kind": "视频",
            "size": 1024**2,
        }
    )


def ui() -> Any:
    return planning_views


def drafts(owner: Any) -> dict[int, Draft]:
    if not hasattr(owner, "_configuration_drafts"):
        owner._configuration_drafts = {}
    now = time.monotonic()
    owner._configuration_drafts = {
        k: v for k, v in owner._configuration_drafts.items() if v.expires > now
    }
    return owner._configuration_drafts


def aliases(repo: Any) -> list[dict[str, Any]]:
    return [
        dict(row)
        for row in repo.c.execute(
            "SELECT alias,path,owners FROM transfer_directories ORDER BY alias"
        )
    ]


def require(owner: Any, identity: str, version: int) -> tuple[int, Any, Draft]:
    actor = current_user(owner.settings.allowed_user_id)
    d = drafts(owner).get(actor)
    if d is None or d.id != identity or d.version != version:
        raise PlanningError("编辑已过期或页面已变化，请重新打开设置。")
    repo = ui().store(owner)
    repo.authorize(actor, admin=d.source is not None or d.kind == "aliases")
    if d.source is not None and repo.source(actor, d.source)["revision"] != d.revision:
        raise PlanningError("来源配置已被修改，请取消草稿并重新打开。")
    if d.kind == "personal" and repo.preferences(actor) != d.original:
        raise PlanningError("个人配置已变化，请重新打开。")
    return actor, repo, d


def button(owner: Any, actor: int, d: Draft, label: str, operation: str, *args: Any) -> Any:
    return ui().token_button(
        owner, actor, label, ("editor", d.id, d.version, operation, *args)
    )


def group(d: Draft) -> dict[str, Any]:
    groups = d.config["rules"]["groups"]
    if not 0 <= d.group < len(groups):
        raise PlanningError("请先添加条件组，或明确选择接收全部附件。")
    return groups[d.group]


def target_list(d: Draft, key: str) -> list[str]:
    return (
        d.config["profile"][key]
        if key in {"prefixes", "suffixes"}
        else d.config["rules"][key]
        if key == "exclude"
        else group(d)[key]
    )
