"""Private, expiring configuration drafts for Telegram buttons and text fields.

Only an explicit Save calls the existing repository. No transfer or HTTP work
is performed by the local sample preview.
"""

from __future__ import annotations

import copy
import json
import secrets
import time
from pathlib import Path
from typing import Any

from tgcloud.domain import rules
from tgcloud.domain.actors import current_user
from tgcloud.domain.classification import safe_directory
from tgcloud.domain.planning import FIELDS, PlanningError, name_plan, profile
from tgcloud.domain.source_directories import media_directory
from tgcloud.listening.service import ListenerReadError
from tgcloud.persistence.plans import source_display_name
from tgcloud.telegram.listening_tools import (
    cache_test_results,
    test_summary_text,
)

from .editor_state import (
    FIELD_LABELS,
    LABELS,
    MODES,
    NAMES,
    SCOPES,
    TYPES,
    Draft,
    aliases,
    button,
    drafts,
    group,
    lines_input,
    profile_summary,
    require,
    rule_summary,
    size_input,
    target_list,
    ui,
)
from .editor_views import prompt, show

__all__ = [
    "FIELD_LABELS",
    "LABELS",
    "MODES",
    "NAMES",
    "SCOPES",
    "TYPES",
    "Draft",
    "aliases",
    "button",
    "callback",
    "drafts",
    "group",
    "lines_input",
    "profile_summary",
    "prompt",
    "require",
    "rule_summary",
    "save",
    "show",
    "size_input",
    "start",
    "target_list",
    "text",
    "ui",
]


async def start(
    owner: Any,
    event: Any,
    kind: str,
    source: int | None = None,
    revision: int | None = None,
    *,
    page: str | None = None,
    back_page: int = 1,
    notice: str = "",
) -> None:
    actor = current_user(owner.settings.allowed_user_id)
    repo = ui().store(owner)
    repo.authorize(actor, admin=kind != "personal")
    if source is not None:
        s = repo.source(actor, source)
        if s["revision"] != revision:
            raise PlanningError("来源已变化，请刷新后重试。")
        original = s["config"]
    elif kind == "personal":
        original = repo.preferences(actor)
    else:
        original = aliases(repo)
    config = copy.deepcopy(
        original if kind != "aliases" else {"alias": "", "path": "", "owners": []}
    )
    d = Draft(
        secrets.token_hex(8),
        kind,
        config,
        copy.deepcopy(original),
        source,
        revision,
        back_page=back_page,
        expires=time.monotonic() + 300,
    )
    if actor not in drafts(owner) and len(drafts(owner)) >= 128:
        raise PlanningError("正在编辑的用户过多，请稍后再试。")
    drafts(owner)[actor] = d
    ui().interactions(owner).pop(actor, None)
    await show(
        owner,
        event,
        d,
        page
        or (
            "naming"
            if kind in {"profile", "personal"}
            else "directory"
            if kind == "directory"
            else "mode"
            if kind == "mode"
            else "aliases"
            if kind == "aliases"
            else "rules"
        ),
        notice=notice,
    )


async def save(owner: Any, event: Any, d: Draft) -> None:
    actor, repo, d = require(owner, d.id, d.version)
    if d.source is not None:
        config = repo.source_config(actor, d.config)
        if config.get("directory_mode") == "source_type" and config.get("source_folder"):
            try:
                media_directory(config, base=owner.settings.cd2_target)
            except ValueError:
                raise PlanningError("Bot 保存根目录已变化，请先核对并恢复配置；草稿尚未保存。") from None
        old = repo.source(actor, d.source)
        changed_layout = config.get("directory_mode", "legacy") != old["config"].get("directory_mode", "legacy")
        repo.change_source(actor, d.source, d.revision, config=config,
                           enabled=False if changed_layout else None,
                           target_base=owner.settings.cd2_target)
        if changed_layout and config.get("directory_mode") == "source_type":
            try:
                await owner.listener.prepare_directory(actor, repo.source(actor, d.source))
            except ListenerReadError:
                drafts(owner).pop(actor, None)
                ui().interactions(owner).pop(actor, None)
                await ui().source_card(owner, event, d.source, page=d.back_page)
                return
    elif d.kind == "personal":
        with repo.transaction(actor):
            if repo.preferences(actor) != d.original:
                raise PlanningError("配置已变化，请重新打开。")
            repo.preferences(
                actor,
                {
                    "profile": profile(d.config["profile"]),
                    "confirmation": d.config["confirmation"],
                },
            )
    else:
        with repo.transaction(actor, admin=True):
            if aliases(repo) != d.original:
                raise PlanningError("目录列表已变化，请重新打开。")
            if not d.config["alias"] or not d.config["path"]:
                raise PlanningError("请先填写目录别名和相对路径。")
            repo.set_directory(actor, **d.config)
    drafts(owner).pop(actor, None)
    ui().interactions(owner).pop(actor, None)
    if d.source is not None:
        note = "✅ 设置已保存（目录模式已切换，来源已暂停；核对后点击启用）。" if changed_layout else "✅ 设置已保存，仅作用于新计划。"
        await ui().source_card(owner, event, d.source, notice=note, page=d.back_page)
        return
    if d.kind == "personal":
        await ui().settings(owner, event, notice="✅ 设置已保存，仅作用于新计划。")
        return
    await start(owner, event, "aliases", back_page=d.back_page, notice="✅ 目录别名已保存。")


async def _cancel_draft(owner: Any, event: Any, actor: int, d: Draft) -> None:
    ui().store(owner).authorize(actor, admin=d.source is not None or d.kind == "aliases")
    drafts(owner).pop(actor, None)
    ui().interactions(owner).pop(actor, None)
    if d.source is not None:
        await ui().source_card(owner, event, d.source, page=d.back_page)
    else:
        await ui().settings(owner, event)


def _apply_rule_operation(d: Draft, operation: str, values: list[Any]) -> str:
    page = d.page
    if operation in {"type", "sample-type"}:
        value = values[0]
        if value and value not in TYPES:
            raise PlanningError("媒体类型无效。")
        if operation == "sample-type":
            d.sample["kind"] = value
            return "sample"
        types = group(d)["types"]
        if not value:
            types.clear()
        elif value in types:
            types.remove(value)
        else:
            types.append(value)
        return page
    if operation in {"clear", "remove"}:
        target = target_list(d, values[0])
        if operation == "clear":
            target.clear()
        elif type(values[1]) is int and 0 <= values[1] < len(target):
            target.pop(values[1])
        else:
            raise PlanningError("列表项已变化。")
        return "list:" + values[0]
    if operation == "choice":
        key, value = values
        allowed = {
            "scope": SCOPES,
            "exclude_scope": {"same", *SCOPES},
            "mode": MODES,
            "keyword_mode": {"any", "all"},
            "name_mode": NAMES,
            "confirmation": {True, False},
        }
        if key not in allowed or value not in allowed[key]:
            raise PlanningError("选项无效。")
        if key in {"keyword_mode", "name_mode"}:
            group(d)[key] = value
        elif key == "mode":
            d.config["profile"][key] = value
            return "naming"
        elif key == "confirmation":
            d.config[key] = value
        elif key == "exclude_scope" and value == "same":
            d.config["rules"].pop(key, None)
        else:
            d.config["rules"][key] = value
        return page
    if operation in {"group", "drop-group"}:
        index = values[0]
        if type(index) is not int or not 0 <= index < len(d.config["rules"]["groups"]):
            raise PlanningError("条件组已变化。")
        if operation == "drop-group":
            d.config["rules"]["groups"].pop(index)
            d.group = 0
            return page
        d.group = index
        return "rules"
    if operation == "add-group":
        if len(d.config["rules"]["groups"]) >= 8:
            raise PlanningError("最多 8 个条件组。")
        d.config["rules"]["groups"].append(
            {
                "types": [],
                "extensions": [],
                "names": [],
                "name_mode": "contains",
                "keywords": [],
                "keyword_mode": "any",
            }
        )
        d.config["rules"]["all_attachments"] = False
        d.group = len(d.config["rules"]["groups"]) - 1
        return "rules"
    d.config["rules"].update(groups=[], all_attachments=True)
    return "rules"


def _apply_profile_or_dir_operation(actor: int, repo: Any, d: Draft, operation: str, values: list[Any]) -> str:
    page = d.page
    if operation == "template":
        key = values[0]
        if key not in FIELDS:
            raise PlanningError("模板字段无效。")
        token = "{" + key + "}"
        current = d.config["profile"]["template"]
        d.config["profile"]["template"] = (
            current.replace(token, "").strip()
            if token in current
            else (current + " " + token).strip()
        )
        return page
    if operation == "reset-profile":
        d.config["profile"] = profile()
        return "naming"
    if operation == "source-layout":
        if d.source is None:
            raise PlanningError("来源目录仅适用于监听来源")
        d.config["directory_mode"] = "source_type"
        d.config["directory"] = ""
        return "directory"
    if operation == "directory":
        target, alias = values
        path = repo.directory(actor, alias) or ""
        if target == "profile-directory":
            d.config["profile"]["directory"] = path
            return "naming"
        if target == "directory":
            d.config["directory"] = alias
            d.config["directory_mode"] = "legacy"
            return page
        raise PlanningError("目录选项无效。")
    if operation == "alias":
        value = next((r for r in aliases(repo) if r["alias"] == values[0]), None)
        if values[0] and value is None:
            raise PlanningError("目录别名已变化。")
        d.config = (
            {"alias": value["alias"], "path": value["path"], "owners": json.loads(value["owners"])}
            if value
            else {"alias": "", "path": "", "owners": []}
        )
        return "alias-edit"
    user = values[0]
    if not any(r["id"] == user and r["enabled"] for r in repo.db.family_users(repo.admin)["users"]):
        raise PlanningError("成员授权已变化。")
    target = d.config["owners"]
    target.remove(user) if user in target else target.append(user)
    return page


async def _run_editor_preview(owner: Any, event: Any, d: Draft, identity: str, version: int, operation: str) -> None:
    if operation == "preview":
        sample = d.sample
        result = name_plan(
            sample["original"],
            sample["caption"],
            "样例.mp4",
            kind=sample["kind"],
            extension=Path(sample["original"]).suffix,
            options=d.config["profile"],
        )
        text = "命名预览：" + result["file_name"] + "\n依据：" + result["basis"]
        if "rules" in d.config:
            matched, reason = rules.explain(
                d.config["rules"],
                sample | {"attachment": True, "protected": False, "extension": Path(sample["original"]).suffix},
                source_allowed=True,
            )
            text = ("匹配：" if matched else "跳过：") + reason + "\n" + text
        await show(owner, event, d, "sample", text)
        return
    actor = current_user(owner.settings.allowed_user_id)
    results = await owner.listener.test(actor, d.source, config=copy.deepcopy(d.config))
    require(owner, identity, version)
    source = ui().store(owner).source(actor, d.source)
    title = source_display_name(source)
    cache_test_results(owner, actor, title, results)
    text = test_summary_text(
        title,
        results,
        header="🧪 草稿最近消息测试",
        footer="仅使用草稿规则做只读测试，未修改原设置也未创建任务。",
    )
    await show(owner, event, d, "sample", text)


async def _reply_callback_error(owner: Any, event: Any, actor: int, d: Draft | None, exc: Exception) -> None:
    text = str(exc) if isinstance(exc, PlanningError) else "填写内容或配置已变化，请重新打开核对。"
    rows = (
        [[button(owner, actor, d, "返回编辑", "page", d.page)]]
        if d and drafts(owner).get(actor) is d
        else [
            [
                ui().token_button(
                    owner,
                    actor,
                    "返回监听管理" if actor == owner.settings.allowed_user_id else "返回转存设置",
                    ("listen",) if actor == owner.settings.allowed_user_id else ("settings",),
                )
            ]
        ]
    )
    await ui().output(event, "设置未保存：" + text, rows)


async def callback(owner: Any, event: Any, args: tuple[Any, ...]) -> None:
    identity, version, operation, *values = args
    actor = current_user(owner.settings.allowed_user_id)
    d = None
    try:
        d = drafts(owner).get(actor)
        if operation == "cancel" and d is not None and d.id == identity and d.version == version:
            await _cancel_draft(owner, event, actor, d)
            return
        actor, repo, d = require(owner, identity, version)
        if operation == "save":
            await save(owner, event, d)
            return
        if operation == "input":
            await prompt(owner, event, d, *values)
            return
        if operation in {"preview", "recent"}:
            await _run_editor_preview(owner, event, d, identity, version, operation)
            return
        if operation == "page":
            page = values[0]
        elif operation == "copy-rules":
            page = f"copy-rules:{int(values[0])}"
        elif operation == "copy-rules-apply":
            target_source = repo.source(actor, int(values[0]))
            if target_source["deleted"] or target_source["id"] == d.source:
                raise PlanningError("所选来源不可用，请刷新。")
            d.config["rules"] = copy.deepcopy(target_source["config"]["rules"])
            d.group = 0
            await show(
                owner,
                event,
                d,
                "rules",
                f"已复制「{source_display_name(target_source)}」的筛选规则（保存后生效；目录与模式未改变）。",
            )
            return
        elif operation == "list":
            page = "list:" + values[0]
        elif operation in {"type", "sample-type", "clear", "remove", "choice", "group", "drop-group", "add-group", "all"}:
            page = _apply_rule_operation(d, operation, values)
        elif operation in {"template", "reset-profile", "source-layout", "directory", "alias", "alias-user"}:
            page = _apply_profile_or_dir_operation(actor, repo, d, operation, values)
        else:
            raise PlanningError("编辑操作无效，请刷新。")
        await show(owner, event, d, page)
    except (ValueError, TypeError, KeyError, IndexError, PermissionError) as exc:
        await _reply_callback_error(owner, event, actor, d, exc)


async def text(owner: Any, event: Any, args: tuple[Any, ...], value: str) -> None:
    identity, version, key, operation = args
    actor = current_user(owner.settings.allowed_user_id)
    try:
        actor, repo, d = require(owner, identity, version)
        if not isinstance(value, str) or len(value) > 8192:
            raise PlanningError("输入过长，最多 8192 字。")
        if key in LABELS:
            values = lines_input(value, key)
            target = target_list(d, key)
            candidate = (
                list(dict.fromkeys([*target, *values]))
                if operation == "add"
                else values
            )
            limit = 12 if key in {"prefixes", "suffixes"} else 20
            if len(candidate) > limit:
                raise PlanningError(f"最多 {limit} 项，请先删除多余项。")
            target[:] = candidate
            page = "list:" + key
        elif key in {"min_bytes", "max_bytes"}:
            result = size_input(value)
            r = d.config["rules"]
            minimum = result if key == "min_bytes" else r["min_bytes"]
            maximum = result if key == "max_bytes" else r["max_bytes"]
            if maximum and minimum > maximum:
                raise PlanningError("最小大小不能超过最大大小。")
            r[key] = result
            page = "sizes"
        elif key in {"label", "template"}:
            candidate = d.config["profile"] | {
                key: "" if value.strip() == "清空" else value.strip()
            }
            d.config["profile"] = profile(candidate)
            page = "naming"
        elif key.startswith("sample-"):
            if key == "sample-size":
                result = size_input(value)
                if result <= 0:
                    raise PlanningError("样例大小需大于 0。")
                d.sample["size"] = result
            elif key == "sample-name":
                if (
                    not value.strip()
                    or len(value) > 250
                    or any(ord(c) < 32 or c in "/\\" for c in value)
                ):
                    raise PlanningError("请输入不含路径或控制字符的样例文件名。")
                d.sample["original"] = value.strip()
            elif key == "sample-caption":
                d.sample["caption"] = "" if value.strip() == "清空" else value
            else:
                raise PlanningError("样例字段无效。")
            page = "sample"
        elif key in {"alias-name", "alias-path"}:
            if key == "alias-name":
                v = value.strip()
                if not 1 <= len(v) <= 32 or any(ord(c) < 32 or c in "/:%" for c in v):
                    raise PlanningError("别名应为 1 至 32 字，不能包含路径或控制字符。")
                if v != d.config["alias"] and any(
                    r["alias"] == v for r in aliases(repo)
                ):
                    raise PlanningError("已有同名别名，请从列表中选择修改。")
                if (
                    d.config["alias"]
                    and any(r["alias"] == d.config["alias"] for r in d.original)
                    and v != d.config["alias"]
                ):
                    raise PlanningError(
                        "已有别名被来源引用，请保持名称，仅修改路径或授权。"
                    )
                d.config["alias"] = v
            else:
                d.config["path"] = safe_directory(value.strip())
            page = "alias-edit"
        else:
            raise PlanningError("输入已失效，请重新选择字段。")
        await show(owner, event, d, page)
    except (ValueError, KeyError, TypeError, PermissionError) as exc:
        text = (
            str(exc)
            if isinstance(exc, PlanningError)
            else "输入格式或配置不可确认，请重新填写。"
        )
        d = drafts(owner).get(actor)
        rows = (
            [[button(owner, actor, d, "取消填写", "page", d.page)]]
            if d and d.id == identity
            else [
                [
                    ui().token_button(
                        owner,
                        actor,
                        "返回监听管理"
                        if actor == owner.settings.allowed_user_id
                        else "返回转存设置",
                        ("listen",)
                        if actor == owner.settings.allowed_user_id
                        else ("settings",),
                    )
                ]
            ]
        )
        await ui().output(event, "尚未保存：" + text, rows)
    return True
