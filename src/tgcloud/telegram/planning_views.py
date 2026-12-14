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
from tgcloud.persistence.plans import Plans
from tgcloud.telegram.formatting import MODES, rule_summary
from tgcloud.telegram.views import format_bytes


def store(owner: Any) -> Plans:
    return Plans(owner.db, owner.settings.allowed_user_id)


def interactions(owner: Any) -> dict[int, tuple[float, Any]]:
    if not hasattr(owner, "_plan_interactions"):
        owner._plan_interactions = {}
    now = time.monotonic()
    owner._plan_interactions = {
        k: v for k, v in owner._plan_interactions.items() if v[0] > now
    }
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


async def ask(owner: Any, event: Any, action: tuple[Any, ...], prompt: str) -> None:
    actor = current_user(owner.settings.allowed_user_id)
    interactions(owner)[actor] = (time.monotonic() + 300, action)
    back = (
        ("source", action[1])
        if action[0] == "tools-name"
        else ("listen",)
        if action[0] == "add"
        else ("view", action[1])
        if action[0] == "rename"
        else ("settings",)
    )
    await output(
        event,
        prompt + "\n5 分钟内回复文本。发送附件仍正常转存。",
        [[token_button(owner, actor, "取消填写", ("cancelinput", back))]],
    )


async def plan_card(owner: Any, event: Any, plan: dict[str, Any]) -> None:
    actor = current_user(owner.settings.allowed_user_id)
    value = plan["payload"]
    rows = []
    if plan["status"] == "pending":
        key = (plan["id"], plan["revision"])
        rows = [
            [
                token_button(owner, actor, "确认转存", ("approve", *key)),
                token_button(owner, actor, "修改名称", ("rename", *key)),
            ],
            [
                token_button(owner, actor, "选择目录", ("directory", *key)),
                token_button(owner, actor, "忽略本次", ("ignore", *key)),
            ],
            [token_button(owner, actor, "批次操作", ("batch", *key))],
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
        text += f"\n监听来源：{source['title']}\n规则快照：版本 {value['source_revision']}；按接收时的规则匹配"
    rows.append([token_button(owner, actor, "返回待确认列表", ("pending", 0))])
    await output(event, text, rows)


async def pending(owner: Any, event: Any, after: int = 0) -> None:
    actor = current_user(owner.settings.allowed_user_id)
    plans = store(owner).pending(actor, after)
    buttons = [
        [
            token_button(
                owner,
                actor,
                f"#{p['id']} {p['payload']['file_name'][:25]}",
                ("view", p["id"]),
            )
        ]
        for p in plans
    ]
    if len(plans) == 10:
        buttons.append(
            [token_button(owner, actor, "下一页", ("pending", plans[-1]["id"]))]
        )
    buttons.append(
        [
            token_button(
                owner,
                actor,
                "返回监听管理" if actor == owner.settings.allowed_user_id else "返回转存设置",
                ("listen",) if actor == owner.settings.allowed_user_id else ("settings",),
            )
        ]
    )
    await output(
        event,
        "待确认转存\n\n"
        + (
            "选择计划；最多保留 7 天，确认前不下载、不预留额度。"
            if plans
            else "暂无待确认记录。"
        ),
        buttons,
    )


async def settings(owner: Any, event: Any) -> None:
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
            token_button(owner, actor, "待确认列表", ("pending", 0)),
            token_button(owner, actor, "修正记录", ("feedback",)),
        ],
    ]
    navigation = []
    if actor == owner.settings.allowed_user_id:
        navigation.append(token_button(owner, actor, "目录别名管理", ("aliases",)))
    navigation.append(Button.inline("返回系统状态", data=b"menu:home"))
    rows.append(navigation)
    await output(
        event,
        "转存设置\n确认模式："
        + ("开启" if prefs["confirmation"] else "关闭（默认自动转存）")
        + "\n命名模式："
        + MODES[prefs["profile"]["mode"]]
        + "\n仅影响新计划；已入队任务保持原名称和目录。",
        rows,
    )


async def listening(owner: Any, event: Any) -> None:
    actor = current_user(owner.settings.allowed_user_id)
    owner.listener.require_admin(actor)
    value = account.state(owner.db)
    rows = [
        [
            token_button(owner, actor, "启用监听账号", ("account", True)),
            token_button(owner, actor, "停用监听账号", ("account", False)),
        ],
        [
            token_button(owner, actor, "添加来源", ("add",)),
            token_button(owner, actor, "待确认列表", ("pending", 0)),
        ],
    ]
    rows.append([Button.inline("返回系统状态", data=b"menu:home")])
    for source in store(owner).sources(actor):
        rows.append(
            [
                token_button(
                    owner,
                    actor,
                    source["title"][:30]
                    + (" · 启用" if source["enabled"] else " · 暂停"),
                    ("source", source["id"]),
                )
            ]
        )
    await output(
        event,
        "监听管理（仅管理员）\n\n账号："
        + value["status"]
        + "\n首次登录：在 VPS 运行 tgcloud，选择“监听管理”→“登录监听账号”。\n默认关闭；仅接收已加入来源的新附件，不读取评论、不自动重处理消息编辑。",
        rows,
    )


async def source_card(owner: Any, event: Any, source_id: int) -> None:
    actor = current_user(owner.settings.allowed_user_id)
    owner.listener.require_admin(actor)
    repo = store(owner)
    s = repo.source(actor, source_id)
    sid, rev = s["id"], s["revision"]
    buttons = [
        [
            token_button(
                owner,
                actor,
                "暂停" if s["enabled"] else "启用",
                ("source-enable", sid, rev, not s["enabled"]),
            ),
            token_button(owner, actor, "测试规则", ("test", sid)),
        ],
        [
            token_button(owner, actor, "筛选规则", ("rules", sid, rev)),
            token_button(owner, actor, "命名方案", ("profile", sid, rev)),
        ],
        [
            token_button(owner, actor, "保存目录", ("source-directory", sid, rev)),
            token_button(owner, actor, "切换自动与确认", ("source-confirm", sid, rev)),
        ],
        [
            token_button(owner, actor, "删除来源", ("delete-offer", sid, rev)),
            token_button(owner, actor, "返回监听管理", ("listen",)),
        ],
    ]
    buttons += [
        [
            token_button(owner, actor, "规则方案", ("listen-tool", "templates", sid)),
            token_button(owner, actor, "失败恢复", ("listen-tool", "failures", sid)),
        ],
        [token_button(owner, actor, "历史补拉", ("listen-tool", "history", sid))],
    ]
    if "目录创建未完成" in s["status"]:
        buttons.append(
            [token_button(owner, actor, "重试创建目录", ("source-directory-retry", sid, rev))]
        )
    buttons.append([token_button(owner, actor, "命名规则历史与撤销", ("history", sid))])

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
    await output(
        event,
        f"来源 #{sid}：{s['title']}\n启用从当前时点开始，暂停期间不补抓；重启补拉最多 6 小时。\n状态：{s['status']}\n规则版本：{rev}\n模式：{'确认后转存' if s['config']['confirmation'] else '自动转存'}"
        f"\n目录：{description(s['config'])}\n视频保存预览：{directory_preview}\n"
        + rule_summary(s["config"]["rules"], compact=True)
        + "\n命名："
        + MODES[s["config"]["profile"]["mode"]]
        + ("\n" + wait_summary if wait_summary else "")
        + f"\n{summary}\n最近接收："
        + ("；".join(f"{key} {value}" for key, value in stats.items()) or "暂无记录"),
        buttons,
    )
