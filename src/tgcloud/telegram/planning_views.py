"""Telegram view cards, token buttons, and paginated output helpers for planning."""
from __future__ import annotations

import secrets
import time
from collections.abc import Sequence
from typing import Any

from telethon import Button

from tgcloud.domain.actors import current_user
from tgcloud.domain.source_directories import description
from tgcloud.listening import account
from tgcloud.listening.management import destination
from tgcloud.persistence.plans import Plans, source_display_name
from tgcloud.telegram.formatting import MODES, rule_summary
from tgcloud.telegram.views import format_bytes, format_countdown, truncate_display

LISTEN_PAGE_SIZE = 8
EXPIRED_INPUT_TTL_SECONDS = 30 * 60


def store(owner: Any) -> Plans:
    return Plans(owner.db, owner.settings.allowed_user_id)


def expired_inputs(owner: Any) -> dict[int, tuple[float, Any]]:
    if not hasattr(owner, "_expired_plan_inputs"):
        owner._expired_plan_inputs = {}
    now = time.monotonic()
    owner._expired_plan_inputs = {
        k: v for k, v in owner._expired_plan_inputs.items() if v[0] > now
    }
    return owner._expired_plan_inputs


def interactions(owner: Any) -> dict[int, tuple[float, Any]]:
    if not hasattr(owner, "_plan_interactions"):
        owner._plan_interactions = {}
    now = time.monotonic()
    alive: dict[int, tuple[float, Any]] = {}
    expired_store = expired_inputs(owner)
    for key, value in owner._plan_interactions.items():
        if value[0] > now:
            alive[key] = value
        else:
            expired_store[key] = (now + EXPIRED_INPUT_TTL_SECONDS, value[1])
    owner._plan_interactions = alive
    return owner._plan_interactions


def token_button(owner: Any, actor: int, label: str, action: tuple[Any, ...]) -> Any:
    if not hasattr(owner, "_plan_buttons"):
        owner._plan_buttons = {}
    now = time.monotonic()
    owner._plan_buttons = {k: v for k, v in owner._plan_buttons.items() if v[0] > now}
    if len(owner._plan_buttons) >= 1024:
        owner._plan_buttons.clear()
    token = secrets.token_hex(8)
    owner._plan_buttons[token] = (now + 300, actor, action)
    return Button.inline(label, data=("planui:" + token).encode())


async def output(event: Any, text: str, buttons: Sequence[Any] | None = None) -> None:
    # Telethon supports reply on messages and edit on callbacks. Plain text, no markup injection.
    # Telegram limits text by UTF-16 units. Long names/feedback must not make
    # an already-persisted operation look like it failed to the user.
    chunks, part, units = [], [], 0
    for char in text:
        width = 2 if ord(char) > 0xFFFF else 1
        if units + width > 3500:
            chunks.append("".join(part))
            part, units = [], 0
        part.append(char)
        units += width
    chunks.append("".join(part))
    for index, chunk in enumerate(chunks):
        keyboard = buttons if index == len(chunks) - 1 else None
        if index == 0:
            send = event.edit if hasattr(event, "data") else event.reply
        else:
            send = event.respond
        await send(chunk, buttons=keyboard, parse_mode=None)


def _ask_back_action(action: tuple[Any, ...]) -> tuple[Any, ...]:
    kind = action[0]
    if kind == "tools-name":
        page = action[3] if len(action) >= 4 else 1
        return ("source", action[1], page)
    if kind == "add":
        page = action[1] if len(action) >= 2 else 1
        return ("listen", page)
    if kind == "source-remark":
        page = action[3] if len(action) >= 4 else 1
        return ("source", action[1], page)
    if kind == "rename":
        return ("view", action[1])
    return ("settings",)


async def ask(owner: Any, event: Any, action: tuple[Any, ...], prompt: str) -> None:
    actor = current_user(owner.settings.allowed_user_id)
    expired_inputs(owner).pop(actor, None)
    interactions(owner)[actor] = (time.monotonic() + 300, action)
    back = _ask_back_action(action)
    await output(
        event,
        prompt + "\n5 分钟内回复文本。发送附件仍正常转存。",
        [[token_button(owner, actor, "取消填写", ("cancelinput", back))]],
    )


async def plan_card(
    owner: Any,
    event: Any,
    plan: dict[str, Any],
    *,
    cursor_stack: tuple[int, ...] = (0,),
    back_action: tuple[Any, ...] | None = None,
) -> None:
    actor = current_user(owner.settings.allowed_user_id)
    value = plan["payload"]
    rows: list[list[Any]] = []
    if plan["status"] == "pending":
        key = (plan["id"], plan["revision"])
        rows = [
            [
                token_button(owner, actor, "确认转存", ("approve", *key, cursor_stack, back_action)),
                token_button(owner, actor, "修改名称", ("rename", *key, cursor_stack, back_action)),
            ],
            [
                token_button(owner, actor, "选择目录", ("directory", *key, cursor_stack, back_action)),
                token_button(owner, actor, "忽略本次", ("ignore", *key, cursor_stack, back_action)),
            ],
            [token_button(owner, actor, "批次操作", ("batch", *key, cursor_stack, back_action))],
        ]
    status = {
        "pending": "待确认",
        "submitted": "已入队",
        "ignored": "已忽略",
        "expired": "已过期",
    }.get(plan["status"], "状态待核对")
    directory = value["directory_override"]
    directory = (
        "现有分类与默认目录"
        if directory is None
        else directory or "Bot 保存目录（无附加子目录）"
    )
    text = (
        f"📦 转存计划 #{plan['id']}\n状态：{status}\n原名：{value['original_file_name'] or '无原名'}"
        f"\n候选：{value['file_name']}\n目录：{directory}"
        f"\n大小：{format_bytes(value['file_size'])}\n依据：{value['basis']}"
    )
    if plan["source"] is not None:
        source = store(owner).source(actor, plan["source"])
        text += f"\n监听来源：{source_display_name(source)}\n规则快照：版本 {value['source_revision']}；按接收时的规则匹配"
    rows.append([
        token_button(
            owner,
            actor,
            "返回待确认列表",
            ("pending", cursor_stack[-1], cursor_stack, back_action),
        )
    ])
    await output(event, text, rows)


async def pending(
    owner: Any,
    event: Any,
    after: int = 0,
    *,
    cursor_stack: tuple[int, ...] | None = None,
    back_action: tuple[Any, ...] | None = None,
) -> None:
    actor = current_user(owner.settings.allowed_user_id)
    stack = cursor_stack if cursor_stack else (after,)
    plans = store(owner).pending(actor, stack[-1])
    page_num = len(stack)
    buttons = [
        [
            token_button(
                owner,
                actor,
                f"#{p['id']} {truncate_display(str(p['payload']['file_name']), 25)}",
                ("view", p["id"], stack, back_action),
            )
        ]
        for p in plans
    ]
    nav: list[Any] = []
    if len(stack) > 1:
        nav.append(
            token_button(
                owner,
                actor,
                "上一页",
                ("pending", stack[-2], stack[:-1], back_action),
            )
        )
    if len(plans) == 10:
        next_after = int(plans[-1]["id"])
        nav.append(
            token_button(
                owner,
                actor,
                "下一页",
                ("pending", next_after, (*stack, next_after), back_action),
            )
        )
    if nav and plans:
        buttons.append(nav)
    default_back = ("listen", 1) if actor == owner.settings.allowed_user_id else ("settings",)
    target_back = back_action or default_back
    back_label = (
        "返回监听管理"
        if target_back[0] == "listen"
        else "返回来源"
        if target_back[0] == "source"
        else "返回转存设置"
    )
    buttons.append([token_button(owner, actor, back_label, target_back)])
    await output(
        event,
        f"待确认转存（第 {page_num} 页）\n\n"
        + (
            "选择计划；最多保留 7 天，确认前不下载、不预留额度。"
            if plans
            else "暂无待确认记录。"
        ),
        buttons,
    )


async def settings(owner: Any, event: Any, *, notice: str = "") -> None:
    actor = current_user(owner.settings.allowed_user_id)
    prefs = store(owner).preferences(actor)

    rows = [
        [
            token_button(
                owner,
                actor,
                "切换确认模式",
                ("confirmation", not prefs["confirmation"]),
            ),
            token_button(owner, actor, "命名设置", ("preferences",)),
        ],
        [
            token_button(owner, actor, "待确认列表", ("pending", 0, (0,), ("settings",))),
            token_button(owner, actor, "修正记录", ("feedback",)),
        ],
    ]
    navigation = []
    if actor == owner.settings.allowed_user_id:
        navigation.append(token_button(owner, actor, "目录别名管理", ("aliases",)))
    navigation.append(token_button(owner, actor, "通知设置", ("notice",)))
    rows.append(navigation)
    rows.append([Button.inline("返回系统状态", data=b"menu:home")])
    body = (
        "转存设置\n确认模式："
        + ("开启" if prefs["confirmation"] else "关闭（默认自动转存）")
        + "\n命名模式："
        + MODES[prefs["profile"]["mode"]]
        + "\n仅影响新计划；已入队任务保持原名称和目录。"
    )
    await output(event, (notice + "\n\n" if notice else "") + body, rows)


def _source_status_icon(source: dict[str, Any]) -> str:
    status = str(source.get("status") or "")
    bad_hints = ("拒绝", "失效", "未完成", "异常", "无效", "超时", "限流", "失败")
    if any(hint in status for hint in bad_hints):
        return "🔴"
    return "🟢" if source.get("enabled") else "🟡"


async def listening(
    owner: Any, event: Any, *, page: int = 1, notice: str = ""
) -> None:
    actor = current_user(owner.settings.allowed_user_id)
    owner.listener.require_admin(actor)
    value = account.state(owner.db)
    enabled = bool(value.get("enabled"))
    logged_in = value.get("account") is not None
    sources = store(owner).sources(actor)
    total = len(sources)
    active_count = sum(1 for item in sources if item["enabled"])
    paused_count = total - active_count

    pages = max(1, (total + LISTEN_PAGE_SIZE - 1) // LISTEN_PAGE_SIZE)
    current_page = max(1, min(page, pages))
    start = (current_page - 1) * LISTEN_PAGE_SIZE
    visible = sources[start:start + LISTEN_PAGE_SIZE]

    rows: list[list[Any]] = []
    if enabled:
        rows.append([
            token_button(owner, actor, "添加来源", ("add", current_page)),
            token_button(owner, actor, "待确认列表", ("pending", 0, (0,), ("listen", current_page))),
        ])
        rows.append([
            token_button(owner, actor, "停用监听", ("account-disable-offer", current_page)),
            token_button(owner, actor, "刷新状态", ("listen", current_page)),
        ])
    elif logged_in:
        rows.append([token_button(owner, actor, "启用监听", ("account", True, current_page))])
        rows.append([
            token_button(owner, actor, "添加来源", ("add", current_page)),
            token_button(owner, actor, "待确认列表", ("pending", 0, (0,), ("listen", current_page))),
        ])
    else:
        rows.append([
            token_button(owner, actor, "启用监听", ("account", True, current_page)),
            token_button(owner, actor, "刷新状态", ("listen", current_page)),
        ])
    if logged_in:
        rows.append([token_button(owner, actor, "监听队列", ("listen-tool", "queue", current_page))])

    for source in visible:
        icon = _source_status_icon(source)
        name = truncate_display(source_display_name(source), 26)
        rows.append([
            token_button(owner, actor, f"{icon} {name}", ("source", source["id"], current_page))
        ])

    if pages > 1:
        nav: list[Any] = []
        if current_page > 1:
            nav.append(token_button(owner, actor, "上一页", ("listen", current_page - 1)))
        if current_page < pages:
            nav.append(token_button(owner, actor, "下一页", ("listen", current_page + 1)))
        if nav:
            rows.append(nav)

    rows.append([Button.inline("返回系统状态", data=b"menu:home")])

    cooldown = float(value.get("cooldown_until") or 0) - time.time()
    if enabled:
        acct_line = f"账号：{value['status']}" + (
            f"（冷却剩余 {format_countdown(cooldown)}）" if cooldown > 0 else ""
        )
        source_line = f"来源：{total} 个 · 启用 {active_count} · 暂停 {paused_count}"
    elif logged_in:
        acct_line = "账号：已登录 · 未启用"
        source_line = f"来源：{total} 个"
    else:
        acct_line = f"账号：{value['status']}（尚未登录）"
        source_line = (
            f"来源：{total} 个\n"
            "首次登录：在 VPS 运行 tgcloud，选择“监听管理”→“登录监听账号”。"
        )

    lines = []
    if notice:
        lines.append(notice)
        lines.append("")
    lines.extend([
        "📡 监听管理",
        "",
        acct_line,
        source_line,
    ])
    if pages > 1:
        lines.append(f"页码：第 {current_page}/{pages} 页")
    if not sources:
        lines.append("暂无监听来源，可点击「添加来源」（支持多行批量添加）。")
    await output(event, "\n".join(lines), rows)


async def source_card(
    owner: Any,
    event: Any,
    source_id: int,
    *,
    notice: str = "",
    page: int = 1,
) -> None:
    actor = current_user(owner.settings.allowed_user_id)
    owner.listener.require_admin(actor)
    repo = store(owner)
    s = repo.source(actor, source_id)
    sid, rev = s["id"], s["revision"]
    remark = str(s["config"].get("remark") or "").strip()
    display = source_display_name(s)

    buttons = [
        [
            token_button(
                owner,
                actor,
                "暂停" if s["enabled"] else "启用",
                ("source-enable", sid, rev, not s["enabled"], page),
            ),
            token_button(owner, actor, "测试规则", ("test", sid, page)),
        ],
        [
            token_button(owner, actor, "筛选规则", ("rules", sid, rev, page)),
            token_button(owner, actor, "命名方案", ("profile", sid, rev, page)),
        ],
        [
            token_button(owner, actor, "保存目录", ("source-directory", sid, rev, page)),
            token_button(owner, actor, "切换自动与确认", ("source-confirm", sid, rev, page)),
        ],
        [
            token_button(
                owner,
                actor,
                "修改备注" if remark else "设置备注",
                ("source-remark-prompt", sid, rev, page),
            ),
            token_button(owner, actor, "删除来源", ("delete-offer", sid, rev, page)),
        ],
    ]
    buttons += [
        [
            token_button(owner, actor, "规则方案", ("listen-tool", "templates", sid, page)),
            token_button(owner, actor, "失败恢复", ("listen-tool", "failures", sid, 0, page)),
        ],
        [
            token_button(owner, actor, "历史补拉", ("listen-tool", "history", sid, page)),
            token_button(owner, actor, "命名规则历史与撤销", ("history", sid, page)),
        ],
    ]
    if "目录创建未完成" in s["status"]:
        buttons.append(
            [token_button(owner, actor, "重试创建目录", ("source-directory-retry", sid, rev, page))]
        )
    buttons.append([token_button(owner, actor, "返回监听管理", ("listen", page))])

    with owner.db._lock:
        stats = {
            r[0]: r[1]
            for r in owner.db._conn.execute(
                "SELECT result,count(*) FROM listener_events WHERE source=? GROUP BY result",
                (sid,),
            )
        }
        counts = owner.db._conn.execute(
            "SELECT count(*),COALESCE(sum(is_attachment),0),COALESCE(sum(matched),0) FROM listener_events WHERE source=?",
            (sid,),
        ).fetchone()
        waiting = owner.db._conn.execute(
            "SELECT count(*) FROM transfer_plans WHERE source=? AND status='pending' AND expires>?",
            (sid, time.time()),
        ).fetchone()[0]

    try:
        directory_preview = destination(owner, actor, s)
    except ValueError:
        directory_preview = "目录绑定待核对，请检查保存目录"
    wait_summary = owner.listener.wait_summary(source_id=sid)
    summary = (
        f"收到 {counts[0]} · 附件 {counts[1]} · 匹配 {counts[2]} "
        f"· 跳过 {counts[0] - counts[2]} · 待确认 {waiting} · 入队 {stats.get('已入队', 0)}"
    )
    normal_statuses = {"", "暂停", "正常监听", "等待检查", "暂停；来源目录已就绪"}
    header = [f"📡 {display}（#{sid}）"]
    if remark:
        header.append(f"原名：{s['title']}")
        header.append(f"备注：{remark}")
    if s["status"] not in normal_statuses:
        header.append(f"异常原因：{s['status']}")
    else:
        header.append(f"状态：{s['status']}")

    body = (
        "\n".join(header)
        + f"\n规则版本：{rev} · 模式：{'确认后转存' if s['config']['confirmation'] else '自动转存'}"
        + f"\n目录：{description(s['config'])}\n保存预览：{directory_preview}\n"
        + rule_summary(s["config"]["rules"], compact=True)
        + "\n命名："
        + MODES[s["config"]["profile"]["mode"]]
        + ("\n" + wait_summary if wait_summary else "")
        + f"\n{summary}\n最近接收："
        + ("；".join(f"{key} {value}" for key, value in stats.items()) or "暂无记录")
    )
    await output(event, (notice + "\n\n" if notice else "") + body, buttons)
