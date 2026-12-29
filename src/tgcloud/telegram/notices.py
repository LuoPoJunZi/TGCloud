"""Per-user transfer completion notification settings and periodic summaries."""
from __future__ import annotations

import asyncio
import time
from typing import Any

from telethon import Button

from tgcloud.telegram import planning_views
from tgcloud.telegram.views import format_bytes

INTERVALS: dict[int, str] = {0: "关", 1: "每小时", 6: "每6小时", 24: "每24小时"}


async def settings(
    owner: Any, event: Any, actor: int, key: str | None = None, value: Any = None
) -> None:
    repo = planning_views.store(owner)

    def button(label: str, *args: Any) -> Any:
        return planning_views.token_button(owner, actor, label, ("notice", *args))

    if key == "interval":
        rows = [[button("关闭" if not n else label, "hours", n)] for n, label in INTERVALS.items()]
        rows.append([button("返回通知设置")])
        await planning_views.output(event, "定时汇总\n从设置时起计算，没有新结果时不发送。", rows)
        return
    if key:
        repo.set_notice(actor, key, value)
    options = repo.notice_options(actor)
    toggles = [
        button("手动成功：" + ("开" if options["manual"] else "关"), "manual", not options["manual"])
    ]
    if actor == repo.admin:
        toggles.append(
            button("监听成功：" + ("开" if options["listener"] else "关"), "listener", not options["listener"])
        )
    rows = [
        toggles,
        [button("定时汇总：" + INTERVALS[options["hours"]], "interval")],
        [button("恢复默认", "reset"), planning_views.token_button(owner, actor, "返回转存设置", ("settings",))],
    ]
    await planning_views.output(
        event,
        "通知设置\n关闭成功通知后仅更新已有回执，失败仍提醒。\n查看记录：最近任务 → 筛选或查看任务详情",
        rows,
    )


async def send_digests(owner: Any, now: float) -> None:
    repo = planning_views.store(owner)
    for actor in repo.notice_users():
        if not owner._authorized(actor):
            continue
        try:
            batch = repo.digest(actor, now)
            if batch is None:
                continue
            previous, end, (manual, listener, failed, size) = batch
            if manual or listener or failed:
                text = f"转存汇总\n成功 {manual + listener} · 失败 {failed} · 已转存 {format_bytes(size)}"
                if actor == repo.admin:
                    text += f"\n手动成功 {manual} · 监听成功 {listener}"
                await owner.client.send_message(
                    actor,
                    text,
                    parse_mode=None,
                    buttons=[[Button.inline("最近任务", data=b"queue:1")]],
                )
            repo.finish_digest(actor, previous, end, now)
        except Exception:  # noqa: BLE001 - isolate delivery failures between recipients
            owner.log.warning("转存汇总未完成，下次检查时重试。")


async def digest_loop(owner: Any) -> None:
    while not owner._stop.is_set():
        try:
            await send_digests(owner, time.time())
        except Exception:  # noqa: BLE001 - optional reporting must not stop transfers
            owner.log.warning("无法读取转存汇总设置。")
        try:
            await asyncio.wait_for(owner._stop.wait(), timeout=60)
        except (TimeoutError, asyncio.TimeoutError):
            pass
