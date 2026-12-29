"""Optional transfer previews and administrator listening UI; no attachment capture."""

from __future__ import annotations

import asyncio
import json
import sqlite3
import time
from collections.abc import Sequence
from pathlib import Path
from typing import Any

from tgcloud.domain import rules
from tgcloud.domain.actors import current_user
from tgcloud.domain.planning import PlanningError, fields, name_plan, profile
from tgcloud.domain.source_directories import description
from tgcloud.listening import service as listening_service
from tgcloud.persistence.plans import source_display_name
from tgcloud.persistence.quotas import QuotaExceeded
from tgcloud.telegram import editor, listening_onboarding, listening_tools, notices
from tgcloud.telegram.formatting import profile_summary, rule_summary

from .planning_views import (
    ask,
    expired_inputs,
    interactions,
    listening,
    output,
    pending,
    plan_card,
    settings,
    source_card,
    store,
    token_button,
)

__all__ = [
    "ask",
    "callback",
    "command",
    "interactions",
    "listening",
    "manual",
    "output",
    "pending",
    "plan_card",
    "settings",
    "source_card",
    "store",
    "submit",
    "text",
    "token_button",
]


async def submit(owner: Any, actor: int, plan_id: int, revision: int) -> tuple[dict[str, Any] | None, bool]:
    repo = store(owner)
    p = repo.get(actor, plan_id)
    if p["payload"]["target_base"] != owner.settings.cd2_target:
        raise ValueError("Bot 上传根目录已变化；请重新建立计划，不自动切换目录")
    if p["source"] is not None and p["status"] == "pending":
        owner.listener.require_admin(actor)
        data = p["payload"]
        reader = listening_service.CheckedSource(
            owner.listener,
            {
                "sender_id": actor,
                "chat_id": p["chat"],
                "read_identity": p["identity"],
                "source_id": p["source"],
                "message_id": p["message"],
                "media_key": data["media_key"],
            },
        )
        await reader.get_messages(p["chat"], ids=p["message"])
    return repo.submit(actor, plan_id, revision)


async def command(owner: Any, event: Any, text: str) -> bool:
    command = text.split()[0].split("@")[0].lower()
    if command not in {"/listen", "/pending", "/transfer", "/cancelinput"}:
        return False
    actor = current_user(owner.settings.allowed_user_id)
    try:
        store(owner).authorize(actor, admin=command == "/listen")
        if command == "/listen":
            await listening(owner, event)
        elif command == "/pending":
            await pending(owner, event)
        elif command == "/transfer":
            await settings(owner, event)
        else:
            interactions(owner).pop(actor, None)
            expired_inputs(owner).pop(actor, None)
            await output(event, "已取消文本设置；转存任务保持不变。")
    except (ValueError, PermissionError):
        await output(event, "无权操作，或设置暂不可用；请刷新菜单。")
    return True


_ADMIN_ACTIONS = frozenset({
    "listen",
    "add",
    "add-setup",
    "batch-add-enable",
    "account",
    "account-disable-offer",
    "source",
    "source-enable",
    "source-remark-prompt",
    "source-remark-clear",
    "test",
    "task-detail",
    "rules",
    "profile",
    "source-directory",
    "source-directory-retry",
    "source-confirm",
    "delete-offer",
    "delete",
    "history",
    "restore-rule",
    "restore-offer",
    "save-feedback",
})

_EDITOR_KINDS = {
    "rules": "rules",
    "profile": "profile",
    "source-directory": "directory",
    "source-confirm": "mode",
    "preferences": "personal",
    "aliases": "aliases",
}

_BUSY_PLAN_ACTIONS = frozenset({
    "source-enable",
    "test",
    "batch-approve",
    "add-setup",
    "batch-add-enable",
})


def _unpack_pending_context(args: Sequence[Any], offset: int) -> tuple[tuple[int, ...], tuple[Any, ...] | None]:
    stack = tuple(args[offset]) if len(args) > offset and args[offset] else (0,)
    back = tuple(args[offset + 1]) if len(args) > offset + 1 and args[offset + 1] else None
    return stack, back


async def _callback_source(owner: Any, event: Any, actor: int, repo: Any, action: str, args: Sequence[Any]) -> bool:
    if await listening_onboarding.handle_source_callback(owner, event, actor, repo, action, args):
        return True
    if action == "test":
        sid = int(args[0])
        page = int(args[1]) if len(args) > 1 else 1
        await listening_tools.run_source_test(owner, event, actor, repo, sid, page)
    elif action == "task-detail":
        task_id, back_act = int(args[0]), args[1]
        task = owner.db.get(task_id)
        if not task or task.get("sender_id") != actor:
            await output(
                event,
                "没有找到该任务记录。",
                [[token_button(owner, actor, "返回列表", back_act)]],
            )
            return True
        text = owner._format_task(task, verbose=True)
        buttons = [
            [token_button(owner, actor, "返回失败列表", back_act)],
            *owner._task_buttons(task, back_label="最近任务", back_data=b"queue:1", page=1),
        ]
        await output(event, text, buttons)
    else:
        return False
    return True


async def _callback_plan(owner: Any, event: Any, actor: int, repo: Any, action: str, args: Sequence[Any]) -> bool:
    if action == "pending":
        after = int(args[0]) if args else 0
        stack, back = _unpack_pending_context(args, 1)
        if stack == (0,) and after > 0:
            stack = (after,)
        await pending(owner, event, after, cursor_stack=stack, back_action=back)
    elif action == "view":
        pid = int(args[0])
        stack, back = _unpack_pending_context(args, 1)
        await plan_card(owner, event, repo.get(actor, pid), cursor_stack=stack, back_action=back)
    elif action == "choose-directory":
        pid, rev, alias = int(args[0]), int(args[1]), str(args[2])
        stack, back = _unpack_pending_context(args, 3)
        await plan_card(
            owner,
            event,
            repo.edit(actor, pid, rev, directory_alias=alias),
            cursor_stack=stack,
            back_action=back,
        )
    elif action in {"approve", "ignore", "rename", "directory", "batch"}:
        pid, rev = int(args[0]), int(args[1])
        stack, back = _unpack_pending_context(args, 2)
        plan = repo.get(actor, pid)
        if plan["status"] != "pending" or plan["revision"] != rev:
            raise ValueError("计划已变化或已处理")
        if action == "approve":
            task, _ = await submit(owner, actor, pid, rev)
            await output(
                event,
                f"已持久化到现有队列：任务 #{task['id']}\n最终重名后缀以任务详情为准。",
                [[token_button(owner, actor, "返回待确认列表", ("pending", stack[-1], stack, back))]],
            )
        elif action == "ignore":
            await plan_card(
                owner,
                event,
                repo.edit(actor, pid, rev, ignore=True),
                cursor_stack=stack,
                back_action=back,
            )
        elif action == "rename":
            await ask(
                owner,
                event,
                ("rename", pid, rev, stack, back),
                "输入本次名称；保留原媒体扩展名，不会自动保存为规则。",
            )
        elif action == "directory":
            rows = [
                [
                    token_button(
                        owner, actor, alias, ("choose-directory", pid, rev, alias, stack, back)
                    )
                ]
                for alias in repo.directories(actor)
            ]
            await output(
                event,
                "选择已授权目录（替换分类子目录，不重复追加）：",
                rows + [[token_button(owner, actor, "返回计划详情", ("view", plan["id"], stack, back))]],
            )
        else:
            await output(
                event,
                "本批次最多 20 项；逐项重新核验权限、版本和额度，部分失败会保留待确认。",
                [
                    [token_button(owner, actor, "确认本批次", ("batch-approve", pid, rev, stack, back))],
                    [token_button(owner, actor, "批次选择目录", ("batch-directory", pid, rev, stack, back))],
                    [token_button(owner, actor, "批次修改共同主题", ("batch-name", pid, rev, stack, back))],
                    [token_button(owner, actor, "返回计划详情", ("view", plan["id"], stack, back))],
                ],
            )
    else:
        return False
    return True


async def _callback_batch(owner: Any, event: Any, actor: int, repo: Any, action: str, args: Sequence[Any]) -> bool:
    if action in {"batch-approve", "batch-directory", "batch-name"}:
        pid, rev = int(args[0]), int(args[1])
        stack, back = _unpack_pending_context(args, 2)
        p = repo.get(actor, pid)
        if not p["batch"] or p["revision"] != rev or p["status"] != "pending":
            raise ValueError("批次已变化或不可用")
        with owner.db._lock:
            ids = [
                (r["id"], r["revision"])
                for r in owner.db._conn.execute(
                    "SELECT id,revision FROM transfer_plans WHERE owner=? AND batch=? AND status='pending' AND expires>? ORDER BY id LIMIT 21",
                    (actor, p["batch"], time.time()),
                )
            ]
        if len(ids) > 20:
            raise ValueError("批次超过 20 项，请逐项处理")
        if action == "batch-approve":
            good = 0
            created_ids: list[int] = []
            for item_id, item_rev in ids:
                try:
                    task, created = await submit(owner, actor, item_id, item_rev)
                    good += 1
                    if created and task:
                        created_ids.append(int(task["id"]))
                except (ValueError, RuntimeError, PermissionError, OSError, asyncio.TimeoutError):
                    pass
            hook = getattr(owner, "_register_batch_task", None)
            if len(created_ids) >= 2 and callable(hook):
                label = f"批次转存（#{p['id']}）"
                if p.get("source") is not None:
                    label = source_display_name(repo.source(actor, p["source"]))
                batch_key = f"pending:{actor}:{p['batch']}"
                for tid in created_ids:
                    hook(actor=actor, key=batch_key, source_name=label, task_id=tid, skipped=0)
            await output(
                event,
                f"本批次已入队 {good}/{len(ids)} 项；其余保留待确认，请核对额度、有效期和权限。",
                [[token_button(owner, actor, "返回待确认列表", ("pending", stack[-1], stack, back))]],
            )
        elif action == "batch-directory":
            await output(
                event,
                "选择本批次已授权目录：",
                [[token_button(owner, actor, alias, ("batch-set-directory", ids, alias, stack, back))] for alias in repo.directories(actor)]
                + [[token_button(owner, actor, "返回计划详情", ("view", p["id"], stack, back))]],
            )
        else:
            await ask(owner, event, (action, ids, stack, back), "发送新的共同主题（各成员集数、章节和扩展名保留）。")
        return True
    if action == "batch-set-directory":
        ids, alias = args[0], args[1]
        stack, back = _unpack_pending_context(args, 2)
        if not ids or len(ids) > 20:
            raise PlanningError("批次数量无效。")
        with repo.transaction(actor):
            repo.directory(actor, alias)
            for item_id, item_rev in ids:
                repo.edit(actor, item_id, item_rev, directory_alias=alias)
        await pending(owner, event, stack[-1], cursor_stack=stack, back_action=back)
        return True
    return False


async def _callback_history(owner: Any, event: Any, actor: int, repo: Any, action: str, args: Sequence[Any]) -> bool:
    if action == "history":
        sid = int(args[0])
        page = int(args[1]) if len(args) > 1 else 1
        source = repo.source(actor, sid)
        history = repo.source_history(actor, sid)
        await output(
            event,
            "选择恢复某次完整来源配置；仅作用于新计划。",
            [
                [
                    token_button(
                        owner,
                        actor,
                        f"恢复版本 {r['revision']}",
                        ("restore-offer", source["id"], source["revision"], r["id"], page),
                    )
                ]
                for r in history
            ] + [[token_button(owner, actor, "返回来源", ("source", source["id"], page))]],
        )
    elif action == "restore-offer":
        sid, rev, hid = int(args[0]), int(args[1]), int(args[2])
        page = int(args[3]) if len(args) > 3 else 1
        source = repo.source(actor, sid)
        if source["revision"] != rev:
            raise PlanningError("来源配置已变化，请刷新历史列表。")
        old = next((r for r in repo.source_history(actor, sid) if r["id"] == hid), None)
        if old is None:
            raise PlanningError("历史版本已失效。")
        binding = {key: source["config"].get(key, default) for key, default in
                   (("source_folder", ""), ("source_base", None))}
        candidate = repo.source_config(actor, json.loads(old["config"]) | binding)

        def describe(c: dict[str, Any]) -> str:
            return rule_summary(c["rules"]) + "\n" + profile_summary(c["profile"]) + "\n目录：" + description(c) + "\n模式：" + ("确认后转存" if c["confirmation"] else "自动转存")

        await output(
            event,
            "恢复范围：筛选、命名、目录和转存模式；仅作用于新计划。\n\n当前配置：\n" + describe(source["config"]) + "\n\n拟恢复版本 " + str(old["revision"]) + "：\n" + describe(candidate),
            [[token_button(owner, actor, "确认恢复此版本", ("restore-rule", sid, rev, hid, page))],
             [token_button(owner, actor, "取消返回来源", ("source", source["id"], page))]],
        )
    elif action == "restore-rule":
        sid, rev, hid = int(args[0]), int(args[1]), int(args[2])
        page = int(args[3]) if len(args) > 3 else 1
        history = repo.source_history(actor, sid)
        old = next((r for r in history if r["id"] == hid), None)
        if not old:
            raise ValueError("历史版本已失效")
        current = repo.source(actor, sid)
        binding = {key: current["config"].get(key, default) for key, default in
                   (("source_folder", ""), ("source_base", None))}
        repo.change_source(
            actor, sid, rev, config=json.loads(old["config"]) | binding,
            target_base=owner.settings.cd2_target,
        )
        restored = repo.source(actor, sid)
        if restored["config"].get("directory_mode") == "source_type":
            await owner.listener.prepare_directory(actor, restored)
        await source_card(owner, event, sid, notice="已恢复所选历史规则配置。", page=page)
    else:
        return False
    return True


async def _callback_feedback(owner: Any, event: Any, actor: int, repo: Any, action: str, args: Sequence[Any]) -> bool:
    if action == "save-feedback":
        repo.apply_feedback(actor, *args)
        await output(
            event,
            "已明确保存为此来源的前缀规则；其他来源和已提交任务保持不变，可在命名规则历史中撤销。",
            [[token_button(owner, actor, "返回转存设置", ("settings",))]],
        )
    elif action == "feedback":
        items = repo.feedback(actor)
        buttons = []
        if actor == owner.settings.allowed_user_id:
            for r in items:
                before, after = (
                    Path(r["before_name"]).stem,
                    Path(r["after_name"]).stem,
                )
                if (
                    r["source"] is not None
                    and r["operation"] == "仅本次"
                    and after
                    and before.endswith(after)
                    and 1 <= len(before) - len(after) <= 80
                ):
                    source = repo.source(actor, r["source"])
                    if source["deleted"]:
                        continue
                    buttons.append(
                        [
                            token_button(
                                owner,
                                actor,
                                "确认保存前缀规则 #" + str(r["id"]),
                                ("save-feedback", r["id"], source["revision"]),
                            )
                        ]
                    )
        await output(
            event,
            "最近人工修正（只影响本次，没有自动学习规则）\n"
            + ("\n".join(f"#{r['id']} {r['before_name']} → {r['after_name']}" for r in items) or "暂无修正记录。")
            + "\n需要保存为来源规则时，打开“命名方案”逐项设置清理前缀／后缀；历史中可预览并恢复。",
            buttons + [[token_button(owner, actor, "返回转存设置", ("settings",))]],
        )
    else:
        return False
    return True


async def callback(owner: Any, event: Any) -> bool:
    raw = bytes(event.data)
    if raw == b"menu:listen":
        await event.answer()
        try:
            await listening(owner, event)
        except PermissionError:
            await output(event, "此功能仅限管理员。")
        return True
    if raw == b"menu:transfer":
        await event.answer()
        await settings(owner, event)
        return True
    if not raw.startswith(b"planui:"):
        return False
    actor = current_user(owner.settings.allowed_user_id)
    token = raw[7:].decode("ascii", errors="replace")
    record = getattr(owner, "_plan_buttons", {}).get(token)
    if not record or record[0] < time.monotonic() or record[1] != actor:
        await event.answer("按钮已过期或无权使用，请刷新菜单。", alert=True)
        return True
    # Consume only for the authorized actor. Concurrent clicks cannot perform two writes.
    owner._plan_buttons.pop(token, None)
    action, *args = record[2]
    is_busy = action in _BUSY_PLAN_ACTIONS or (
        action == "listen-tool" and args and args[0] in {"retry-commit", "history-preview", "template-apply"}
    )
    await event.answer("处理中…" if is_busy else "")
    repo = store(owner)
    try:
        repo.authorize(actor)
        if action in _ADMIN_ACTIONS:
            owner.listener.require_admin(actor)
        if action == "notice":
            await notices.settings(owner, event, actor, *args)
        elif action == "listen-tool":
            await listening_tools.callback(owner, event, args)
        elif action == "editor":
            await editor.callback(owner, event, args)
        elif action == "settings":
            await settings(owner, event)
        elif action == "replay-input":
            await listening_onboarding.replay_input(owner, event, actor, repo, args[0])
        elif action == "cancelinput":
            interactions(owner).pop(actor, None)
            expired_inputs(owner).pop(actor, None)
            target = args[0]
            if target[0] == "source":
                await source_card(owner, event, target[1], notice="已取消填写。", page=int(target[2]) if len(target) > 2 else 1)
            elif target[0] == "listen":
                await listening(owner, event, page=int(target[1]) if len(target) > 1 else 1, notice="已取消填写。")
            elif target[0] == "settings":
                await settings(owner, event, notice="已取消填写。")
            else:
                await output(event, "已取消填写，配置和任务未改变。", [[token_button(owner, actor, "返回", target)]])
        elif action in _EDITOR_KINDS:
            kind = _EDITOR_KINDS[action]
            if len(args) >= 2:
                back_page = int(args[2]) if len(args) > 2 else 1
                await editor.start(owner, event, kind, args[0], args[1], back_page=back_page)
            else:
                await editor.start(owner, event, kind, *args)
        elif action == "confirmation":
            await editor.start(owner, event, "personal", page="mode")
        else:
            for handler in (_callback_source, _callback_plan, _callback_batch, _callback_history, _callback_feedback):
                if await handler(owner, event, actor, repo, action, args):
                    break
    except (ValueError, PermissionError, RuntimeError) as exc:
        message = (
            str(exc)
            if isinstance(exc, (PlanningError, listening_service.ListenerReadError, QuotaExceeded))
            else "设置、权限或记录版本不可确认；请刷新对应页面核对后重试。"
        )
        await output(event, message[:300])
    except Exception:  # noqa: BLE001 - private boundary must not expose credentials
        await output(
            event,
            "操作未完成；请检查监听账号、来源权限及限流状态后重试。未输出账号凭据。",
        )
    return True


async def _handle_text_action(owner: Any, event: Any, actor: int, repo: Any, action: str, args: Sequence[Any], value: str) -> None:
    if action == "tools-name":
        await listening_tools.name_input(owner, event, args, value)
        return
    if action == "add":
        page = int(args[0]) if args else 1
        await listening_onboarding.handle_add_input(
            owner, event, actor, value, page, open_source_card=source_card
        )
        return
    if action == "source-remark":
        sid, rev = int(args[0]), int(args[1])
        page = int(args[2]) if len(args) > 2 else 1
        listening_onboarding.save_source_remark(owner, actor, sid, rev, value)
        interactions(owner).pop(actor, None)
        await source_card(owner, event, sid, notice="✅ 来源备注已更新。", page=page)
        return
    if action in {"rules", "profile", "source-directory"}:
        s = repo.source(actor, args[0])
        config = s["config"].copy()
        key = {"rules": "rules", "profile": "profile", "source-directory": "directory"}[action]
        config[key] = (
            ("" if value == "默认" else value)
            if action == "source-directory"
            else json.loads(value)
        )
        repo.change_source(actor, *args, config=config)
        await source_card(owner, event, args[0])
    elif action == "rename":
        pid, rev = int(args[0]), int(args[1])
        stack, back = _unpack_pending_context(args, 2)
        await plan_card(owner, event, repo.edit(actor, pid, rev, name=value), cursor_stack=stack, back_action=back)
    elif action in {"batch-name", "batch-directory"}:
        ids = args[0]
        stack, back = _unpack_pending_context(args, 1)
        with repo.transaction(actor):
            for pid, rev in ids:
                p = repo.get(actor, pid)
                data = fields(p["payload"]["original_file_name"] + " " + p["payload"]["file_name"])
                name = (
                    value + " " + " ".join(s for s in (data["episode"], data["chapter"]) if s)
                    if action == "batch-name"
                    else None
                )
                repo.edit(
                    actor,
                    pid,
                    rev,
                    name=name,
                    directory_alias=value if action == "batch-directory" else None,
                )
        await pending(owner, event, stack[-1], cursor_stack=stack, back_action=back)
    elif action == "preferences":
        repo.preferences(actor, {"profile": json.loads(value)})
        await settings(owner, event, notice="✅ 设置已保存。")
    elif action == "aliases":
        repo.set_directory(actor, **json.loads(value))
        await output(event, "目录别名已保存；只作用于新选择，不更改已入队任务。")
    interactions(owner).pop(actor, None)


async def text(owner: Any, event: Any, value: str) -> bool:
    actor = current_user(owner.settings.allowed_user_id)
    pending_action = interactions(owner).get(actor)
    if not pending_action:
        expired = expired_inputs(owner).pop(actor, None)
        if expired:
            expired_act = expired[1]
            back_act = ("settings",) if expired_act[0] == "editor-input" else ("listen", 1) if expired_act[0] == "add" else ("source", expired_act[1], 1) if expired_act[0] in {"source-remark", "tools-name"} else ("pending", 0)
            buttons: list[list[Any]] = []
            if expired_act[0] != "editor-input":
                buttons.append([token_button(owner, actor, "重新填写", ("replay-input", expired_act))])
            buttons.append([token_button(owner, actor, "返回", back_act)])
            await output(
                event,
                "⏱ 输入已过期（超过 5 分钟），未保存任何修改；请重新进入或点击重新填写。",
                buttons,
            )
            return True
        return False
    action, *args = pending_action[1]
    if action == "editor-input":
        return await editor.text(owner, event, args, value)
    repo = store(owner)
    try:
        repo.authorize(
            actor,
            admin=action in {"add", "source-remark", "tools-name", "rules", "profile", "source-directory", "aliases"},
        )
        if len(value) > 8192:
            raise ValueError("文本过长")
        await _handle_text_action(owner, event, actor, repo, action, args, value)
    except PlanningError as exc:
        if action == "source-remark":
            back_act = ("source", int(args[0]), int(args[2]) if len(args) > 2 else 1)
            buttons = [[token_button(owner, actor, "取消填写", ("cancelinput", back_act))]]
        else:
            buttons = [[token_button(
                owner,
                actor,
                "返回监听管理" if action == "add" else "返回转存设置",
                ("listen", 1) if action == "add" else ("settings",),
            )]]
        await output(event, "设置未保存：" + str(exc), buttons)
    except (ValueError, PermissionError, TypeError):
        await output(
            event,
            "设置未保存：请检查格式、字段、目录授权或记录版本；可重新输入或 /cancelinput。",
        )
    except Exception as exc:  # noqa: BLE001 - private boundary must not expose credentials
        reason = ("来源记录未能保存；请检查数据库所在磁盘空间和写入权限后重试"
                  if isinstance(exc, sqlite3.Error) else listening_service.source_error(exc))
        await output(
            event,
            "设置未完成：" + reason + "。可重新输入，或点击取消。",
            [[token_button(owner, actor, "取消填写", ("cancelinput", ("listen", 1)))]]
            if action == "add"
            else None,
        )
    return True


async def manual(
    owner: Any,
    event: Any,
    message: Any,
    file_name: str,
    *,
    created_at: float | None = None,
    classification_options: dict[str, Any] | None = None,
) -> bool:
    repo = store(owner)
    actor = current_user(owner.settings.allowed_user_id)
    prefs = repo.preferences(actor)
    if not prefs["confirmation"] and prefs["profile"] == profile():
        return False
    item = rules.facts(message)
    # A private Bot delivery has a verified actor; no personal-client fallback is allowed.
    naming = name_plan(
        item["original"],
        item["caption"],
        file_name,
        kind=item["kind"],
        extension=item["extension"],
        entities=getattr(message, "entities", ()),
        options=prefs["profile"],
    )
    if prefs["profile"]["mode"] == "compatible" and not any(
        prefs["profile"][key] for key in ("prefixes", "suffixes", "label")
    ):
        naming["file_name"] = file_name
    plan, _ = repo.create(
        actor,
        item,
        naming,
        batch=f"bot:{event.chat_id}:{item['group'] or message.id}",
        target_base=owner.settings.cd2_target,
        created_at=created_at,
        classification_options=classification_options,
    )
    if prefs["confirmation"]:
        await plan_card(owner, event, plan)
    else:
        task, _ = repo.submit(actor, plan["id"], plan["revision"])
        await output(
            event,
            f"✅ 已接收并持久化\n任务：#{task['id']}\n文件：{task['file_name']}\n状态：在排队",
        )
    return True
