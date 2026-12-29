"""Listener source onboarding, batch adding, quick-enable, and display remarks."""
from __future__ import annotations

import asyncio
import time
from collections.abc import Awaitable, Callable, Sequence
from typing import Any

from tgcloud.domain import rules
from tgcloud.domain.planning import PlanningError
from tgcloud.listening import account
from tgcloud.listening import service as listening_service
from tgcloud.listening.source_reader import destination
from tgcloud.listening.transport import FLOOD_WAITS
from tgcloud.persistence.plans import source_display_name
from tgcloud.telegram import planning_views
from tgcloud.telegram.formatting import rule_summary
from tgcloud.telegram.views import truncate_display

BATCH_ADD_MAX = 10
BATCH_ADD_DELAY_SECONDS = 0.35


def _mode_label(source: dict[str, Any]) -> str:
    return "确认后转存" if source["config"]["confirmation"] else "自动转存"


def _directory_label(owner: Any, actor: int, source: dict[str, Any]) -> str:
    try:
        return destination(owner, actor, source)
    except ValueError:
        return "目录绑定待核对"


def _source_summary_card_text(
    owner: Any, actor: int, source: dict[str, Any], chat_type: str
) -> str:
    display = source_display_name(source)
    rules_line = rule_summary(source["config"]["rules"], compact=True)
    return (
        "✅ 已添加监听来源\n\n"
        f"来源：{display}\n"
        f"类型：{chat_type}\n"
        f"{rules_line}\n"
        f"转存模式：{_mode_label(source)}\n"
        f"保存目录：{_directory_label(owner, actor, source)}\n\n"
        "当前默认暂停接收，避免未确认规则前产生大量任务；请选择后续方式："
    )


async def show_added_source_card(
    owner: Any,
    event: Any,
    actor: int,
    source: dict[str, Any],
    chat_type: str,
    page: int = 1,
) -> None:
    sid, rev = int(source["id"]), int(source["revision"])
    b = lambda label, *action: planning_views.token_button(owner, actor, label, action)
    rows = [
        [b("启用自动转存", "add-setup", sid, rev, "auto", page)],
        [b("启用确认转存", "add-setup", sid, rev, "confirm", page)],
        [b("修改筛选规则", "edit", "rules", sid, rev, page)],
        [b("暂不启用", "source", sid, page)],
    ]
    await planning_views.output(
        event, _source_summary_card_text(owner, actor, source, chat_type), rows
    )


def _parse_batch_references(raw_text: str) -> list[str]:
    items = [line.strip() for line in raw_text.replace("\r", "\n").splitlines() if line.strip()]
    return list(dict.fromkeys(items))


async def _add_one_source(
    owner: Any, actor: int, reference: str
) -> tuple[dict[str, Any], bool, str]:
    default_config = {"rules": rules.defaults(), "confirmation": True}
    if "add" in vars(owner.listener):
        source = await owner.listener.add(actor, reference, default_config)
        return source, True, "频道/群组"
    return await owner.listener.add_source_detailed(actor, reference, default_config)


async def handle_add_input(
    owner: Any,
    event: Any,
    actor: int,
    raw_text: str,
    page: int = 1,
    *,
    open_source_card: Callable[..., Awaitable[None]],
) -> None:
    refs = _parse_batch_references(raw_text)
    if not refs:
        await planning_views.output(
            event,
            "请发送来源 @用户名、t.me 链接或聊天 ID（每行一个，最多 10 个）。",
            [[planning_views.token_button(owner, actor, "取消填写", ("cancelinput", ("listen", page)))]],
        )
        return
    if len(refs) > BATCH_ADD_MAX:
        await planning_views.output(
            event,
            f"一次最多添加 {BATCH_ADD_MAX} 个来源（当前填写了 {len(refs)} 个）；请精简数量后重新发送。",
            [[planning_views.token_button(owner, actor, "取消填写", ("cancelinput", ("listen", page)))]],
        )
        return
    if len(refs) == 1:
        try:
            source, created, chat_type = await _add_one_source(owner, actor, refs[0])
        except Exception as exc:  # noqa: BLE001 - safe user-facing feedback
            reason = str(exc) if isinstance(exc, PlanningError) else listening_service.source_error(exc)
            await planning_views.output(
                event,
                "操作未完成：" + reason,
                [[planning_views.token_button(owner, actor, "取消填写", ("cancelinput", ("listen", page)))]],
            )
            return
        planning_views.interactions(owner).pop(actor, None)
        if not created:
            await open_source_card(
                owner,
                event,
                source["id"],
                notice="⏭ 来源已存在，已保留原配置并为你打开详情。",
                page=page,
            )
            return
        await show_added_source_card(owner, event, actor, source, chat_type, page=page)
        return

    await _handle_batch_add(owner, event, actor, refs, page=page)


async def _handle_batch_add(
    owner: Any,
    event: Any,
    actor: int,
    refs: list[str],
    *,
    page: int = 1,
) -> None:
    planning_views.interactions(owner).pop(actor, None)
    results: list[tuple[str, str, str]] = []
    added_targets: list[tuple[int, int]] = []
    aborted_reason = ""
    ok_count = dup_count = fail_count = 0

    for index, ref in enumerate(refs):
        if index > 0:
            await asyncio.sleep(BATCH_ADD_DELAY_SECONDS)
        try:
            source, created, _kind = await _add_one_source(owner, actor, ref)
        except Exception as exc:  # noqa: BLE001 - isolate item failure cleanly
            reason = str(exc) if isinstance(exc, PlanningError) else listening_service.source_error(exc)
            results.append(("fail", truncate_display(ref, 24), reason))
            fail_count += 1
            if isinstance(exc, FLOOD_WAITS) or type(exc).__name__ in listening_service.AUTH_ERRORS or "限流" in reason or "授权失效" in reason:
                aborted_reason = reason
                remaining = len(refs) - index - 1
                if remaining > 0:
                    fail_count += remaining
                    results.append(("fail", f"其余 {remaining} 项未继续", "因 Telegram 限流或账号授权状态已提前中止"))
                break
            continue

        display = truncate_display(source_display_name(source), 24)
        if created:
            ok_count += 1
            added_targets.append((int(source["id"]), int(source["revision"])))
            results.append(("ok", display, ""))
        else:
            dup_count += 1
            results.append(("dup", display, "已存在"))

    lines = ["📡 添加来源结果", ""]
    for status_kind, name, note in results:
        if status_kind == "ok":
            lines.append(f"✅ {name}")
        elif status_kind == "dup":
            lines.append(f"⏭ {name} · {note}")
        else:
            lines.append(f"❌ {name} · {note}")
    lines.append("")
    lines.append(f"成功 {ok_count} · 重复 {dup_count} · 失败 {fail_count}")
    if aborted_reason:
        lines.append(f"提示：{aborted_reason}")

    b = lambda label, *action: planning_views.token_button(owner, actor, label, action)
    rows: list[list[Any]] = []
    if added_targets:
        rows.extend([
            [b("全部启用自动转存", "batch-add-enable", added_targets, "auto", page)],
            [b("全部启用确认转存", "batch-add-enable", added_targets, "confirm", page)],
            [b("暂不启用", "listen", page)],
        ])
    rows.append([b("返回监听管理", "listen", page)])
    await planning_views.output(event, "\n".join(lines), rows)


async def set_source_enabled(
    owner: Any, actor: int, sid: int, rev: int, enabled: bool, *, require_account: bool = False
) -> None:
    repo = planning_views.store(owner)
    s = repo.source(actor, sid)
    cursor = None
    if enabled:
        if require_account and not account.state(owner.db).get("enabled"):
            raise PlanningError("监听账号未启用")
        if not owner.listener.client:
            raise PlanningError("监听账号未连接")
        await listening_service.verified_chat(owner.listener.client, s["chat"])
        await owner.listener.prepare_directory(actor, s)
        latest = await owner.listener.client.get_messages(s["chat"], limit=1)
        cursor = latest[0].id if latest else 0
    repo.change_source(actor, sid, rev, enabled=enabled, cursor=cursor)


async def apply_quick_enable(
    owner: Any,
    actor: int,
    items: Sequence[tuple[int, int]],
    mode: str,
) -> tuple[bool, str, int]:
    """Set confirmation mode and attempt to enable source(s) safely."""
    confirm = mode == "confirm"
    mode_label = "确认后转存" if confirm else "自动转存"
    repo = planning_views.store(owner)
    updated_items: list[tuple[int, int]] = []
    for sid, rev in items:
        try:
            source = repo.source(actor, sid)
            if source["deleted"] or source["revision"] != rev:
                continue
            repo.change_source(
                actor,
                sid,
                rev,
                config=source["config"] | {"confirmation": confirm},
            )
            fresh = repo.source(actor, sid)
            updated_items.append((sid, int(fresh["revision"])))
        except PlanningError:
            continue
    if not updated_items:
        return False, "来源配置已变化，请打开来源详情重新操作。", 0

    enabled_count = 0
    notice = f"已设置为{mode_label}；"
    for index, (sid, rev) in enumerate(updated_items):
        if index > 0:
            await asyncio.sleep(BATCH_ADD_DELAY_SECONDS)
        try:
            await set_source_enabled(owner, actor, sid, rev, True, require_account=True)
            enabled_count += 1
        except Exception as exc:  # noqa: BLE001 - safe user-facing feedback
            reason = str(exc) if isinstance(exc, PlanningError) else listening_service.source_error(exc)
            if len(updated_items) == 1:
                return (
                    False,
                    f"已设为{mode_label}，但暂未启用监听（来源保持暂停）：{reason}",
                    enabled_count,
                )
            notice += f"已启用 {enabled_count}/{len(updated_items)} 个，其余保持暂停：{reason}"
            return enabled_count > 0, notice, enabled_count
    if len(updated_items) == 1:
        return True, f"✅ 已启用{mode_label}。", enabled_count
    return True, f"✅ 已全部启用{mode_label}（共 {enabled_count} 个来源）。", enabled_count


async def prompt_source_remark(
    owner: Any,
    event: Any,
    actor: int,
    source: dict[str, Any],
    page: int = 1,
) -> None:
    sid, rev = int(source["id"]), int(source["revision"])
    current_remark = str(source.get("config", {}).get("remark") or "").strip()
    planning_views.interactions(owner)[actor] = (
        time.monotonic() + 300,
        ("source-remark", sid, rev, page),
    )
    rows: list[list[Any]] = []
    if current_remark:
        rows.append([
            planning_views.token_button(
                owner, actor, "清除备注", ("source-remark-clear", sid, rev, page)
            )
        ])
    rows.append([
        planning_views.token_button(owner, actor, "取消填写", ("cancelinput", ("source", sid, page)))
    ])
    lines = [
        f"设置来源备注\n\n原名：{source['title']}",
        f"当前备注：{current_remark or '未设置'}",
        "",
        "请发送新的备注名称（1～40 个字）。备注仅用于管理界面展示，不改变保存目录和历史任务。",
        "5 分钟内回复文本。",
    ]
    await planning_views.output(event, "\n".join(lines), rows)


def save_source_remark(
    owner: Any, actor: int, source_id: int, revision: int, remark: str
) -> dict[str, Any]:
    repo = planning_views.store(owner)
    source = repo.source(actor, source_id)
    if source["deleted"] or source["revision"] != revision:
        raise PlanningError("来源已变化，请刷新后再试。")
    config = dict(source["config"])
    cleaned = remark.strip()
    if cleaned:
        config["remark"] = cleaned
    else:
        config.pop("remark", None)
    repo.change_source(actor, source_id, revision, config=config)
    return repo.source(actor, source_id)


async def handle_source_callback(
    owner: Any,
    event: Any,
    actor: int,
    repo: Any,
    action: str,
    args: Sequence[Any],
) -> bool:
    """Handle listening account/source navigation, onboarding, and remark callbacks."""
    if action == "listen":
        page = int(args[0]) if args else 1
        await planning_views.listening(owner, event, page=page)
    elif action == "account-disable-offer":
        page = int(args[0]) if args else 1
        await planning_views.output(
            event,
            "确认停用监听账号？停用后将暂停所有来源的新接收，已入队任务不受影响。",
            [
                [planning_views.token_button(owner, actor, "确认停用监听账号", ("account", False, page))],
                [planning_views.token_button(owner, actor, "取消返回", ("listen", page))],
            ],
        )
    elif action == "account":
        enabled_val = bool(args[0])
        page = int(args[1]) if len(args) > 1 else 1
        if enabled_val and not account.state(owner.db)["account"]:
            raise ValueError("请先在 VPS 终端登录个人账号")
        account.write_state(
            owner.db, enabled=enabled_val, status="等待连接" if enabled_val else "已停用"
        )
        await planning_views.listening(owner, event, page=page)
    elif action == "add":
        page = int(args[0]) if args else 1
        await planning_views.ask(
            owner,
            event,
            ("add", page),
            "发送已加入来源的 @用户名、链接或聊天 ID（每行一个，最多 10 个）。\n添加后默认暂停，并可在详情或结果页快速启用。",
        )
    elif action == "add-setup":
        sid, rev, mode = int(args[0]), int(args[1]), str(args[2])
        page = int(args[3]) if len(args) > 3 else 1
        _ok, note, _cnt = await apply_quick_enable(owner, actor, [(sid, rev)], mode)
        await planning_views.source_card(owner, event, sid, notice=note, page=page)
    elif action == "batch-add-enable":
        items, mode = args[0], str(args[1])
        page = int(args[2]) if len(args) > 2 else 1
        _ok, note, _cnt = await apply_quick_enable(owner, actor, items, mode)
        await planning_views.listening(owner, event, page=page, notice=note)
    elif action == "source":
        sid = int(args[0])
        page = int(args[1]) if len(args) > 1 else 1
        await planning_views.source_card(owner, event, sid, page=page)
    elif action == "source-remark-prompt":
        sid, rev = int(args[0]), int(args[1])
        page = int(args[2]) if len(args) > 2 else 1
        s = repo.source(actor, sid)
        if s["revision"] != rev or s["deleted"]:
            raise PlanningError("来源已变化，请刷新后再试。")
        await prompt_source_remark(owner, event, actor, s, page)
    elif action == "source-remark-clear":
        sid, rev = int(args[0]), int(args[1])
        page = int(args[2]) if len(args) > 2 else 1
        save_source_remark(owner, actor, sid, rev, "")
        await planning_views.source_card(owner, event, sid, notice="已清除来源备注。", page=page)
    elif action == "source-directory-retry":
        sid, rev = int(args[0]), int(args[1])
        page = int(args[2]) if len(args) > 2 else 1
        source = repo.source(actor, sid)
        if source["revision"] != rev:
            raise PlanningError("来源已变化，请刷新")
        await owner.listener.prepare_directory(actor, source)
        await planning_views.source_card(owner, event, sid, page=page)
    elif action == "source-enable":
        sid, rev, enabled_flag = int(args[0]), int(args[1]), bool(args[2])
        page = int(args[3]) if len(args) > 3 else 1
        await set_source_enabled(owner, actor, sid, rev, enabled_flag)
        await planning_views.source_card(owner, event, sid, page=page)
    elif action in {"delete", "source-confirm"}:
        sid, rev = int(args[0]), int(args[1])
        page = int(args[2]) if len(args) > 2 else 1
        s = repo.source(actor, sid)
        config = (
            s["config"] | {"confirmation": not s["config"]["confirmation"]}
            if action == "source-confirm"
            else None
        )
        repo.change_source(actor, sid, rev, config=config, delete=action == "delete")
        if action == "delete":
            await planning_views.listening(owner, event, page=page)
        else:
            await planning_views.source_card(owner, event, sid, page=page)
    elif action == "delete-offer":
        sid, rev = int(args[0]), int(args[1])
        page = int(args[2]) if len(args) > 2 else 1
        pending_fn = getattr(repo, "pending_downloads", None)
        queued_ids = pending_fn(actor, sid) if callable(pending_fn) else ()
        rows = [[planning_views.token_button(owner, actor, "仅删除来源，保留任务", ("delete", sid, rev, page))]]
        if queued_ids:
            rows.append([
                planning_views.token_button(
                    owner,
                    actor,
                    f"删除并取消 {len(queued_ids)} 项排队",
                    ("listen-tool", "cancel-backlog", sid, rev, queued_ids, True, page),
                )
            ])
        rows.append([planning_views.token_button(owner, actor, "取消返回来源", ("source", sid, page))])
        await planning_views.output(
            event,
            "确认删除此监听来源？停止接收并忽略待确认计划。\n"
            "仅可取消尚未开始的排队任务，保留进行中任务、本地和云端文件。",
            rows,
        )
    else:
        return False
    return True


async def replay_input(
    owner: Any, event: Any, actor: int, repo: Any, orig: tuple[Any, ...]
) -> None:
    """Re-open an expired text input prompt from a user click."""
    kind = orig[0]
    if kind == "add":
        page = int(orig[1]) if len(orig) > 1 else 1
        await planning_views.ask(
            owner,
            event,
            ("add", page),
            "发送已加入来源的 @用户名、链接或聊天 ID。\n支持一次发送多行批量添加（最多 10 个），添加后默认暂停。",
        )
    elif kind == "source-remark":
        sid = int(orig[1])
        page = int(orig[3]) if len(orig) > 3 else 1
        await prompt_source_remark(owner, event, actor, repo.source(actor, sid), page)
    elif kind == "tools-name":
        sid, rev = int(orig[1]), int(orig[2])
        page = int(orig[3]) if len(orig) > 3 else 1
        await planning_views.ask(
            owner,
            event,
            ("tools-name", sid, rev, page),
            "填写规则方案名称（1～32 字）；保存当前来源已生效的筛选条件。",
        )
    elif kind == "rename":
        plan = repo.get(actor, int(orig[1]))
        stack = tuple(orig[2]) if len(orig) > 2 and orig[2] else (0,)
        back = tuple(orig[3]) if len(orig) > 3 and orig[3] else None
        await planning_views.ask(
            owner,
            event,
            ("rename", plan["id"], plan["revision"], stack, back),
            "输入本次名称；保留原媒体扩展名，不会自动保存为规则。",
        )
    elif kind == "batch-name":
        ids = orig[1]
        stack = tuple(orig[2]) if len(orig) > 2 and orig[2] else (0,)
        back = tuple(orig[3]) if len(orig) > 3 and orig[3] else None
        await planning_views.ask(
            owner,
            event,
            ("batch-name", ids, stack, back),
            "发送新的共同主题（各成员集数、章节和扩展名保留）。",
        )
    else:
        await planning_views.settings(owner, event)
