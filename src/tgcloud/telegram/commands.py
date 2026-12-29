from __future__ import annotations

import asyncio
import secrets
import time
from typing import Any

from telethon import Button, events
from telethon.tl import functions, types

from tgcloud.domain.actors import current_user
from tgcloud.domain.errors import (
    needs_review,
)
from tgcloud.domain.states import FAILED_STATES
from tgcloud.telegram import planning
from tgcloud.telegram.callbacks import _CallbackMixin
from tgcloud.telegram.quota import format_quota
from tgcloud.telegram.views import (
    BOT_MENU_COMMANDS,
    ORPHAN_CLEANUP_LIMIT,
    ORPHAN_CLEANUP_TTL_SECONDS,
    TASK_ACTION_TTL_SECONDS,
    truncate_filename,
)

RETRY_BATCH_SIZE = 100


class CommandHandlers(_CallbackMixin):
    """Telegram command routing and user-facing status rendering."""

    def _user_home_buttons(self) -> list[list[Any]]:
        return self._home_buttons(admin=current_user(self.settings.allowed_user_id) == self.settings.allowed_user_id)

    async def _register_bot_menu(self) -> None:
        """Install the native Telegram command menu without blocking startup."""
        commands = [
            types.BotCommand(command=command, description=description)
            for command, description in BOT_MENU_COMMANDS
        ]
        try:
            await self.client(
                functions.bots.SetBotCommandsRequest(
                    scope=types.BotCommandScopeDefault(),
                    lang_code="",
                    commands=commands,
                )
            )
            await self.client(
                functions.bots.SetBotMenuButtonRequest(
                    user_id=types.InputUserEmpty(),
                    button=types.BotMenuButtonCommands(),
                )
            )
        except Exception as exc:  # noqa: BLE001 - optional Telegram UI setup
            self.log.warning("注册 Telegram 原生命令菜单失败：%s", exc)

    async def _handle_command(
        self, event: events.NewMessage.Event, text: str
    ) -> None:
        if await planning.command(self, event, text):
            return
        parts = text.split()
        command = parts[0].split("@", 1)[0].lower()
        actor = current_user(self.settings.allowed_user_id)
        if actor != self.settings.allowed_user_id and command in {"/pause", "/resume", "/doctor", "/orphans"}:
            await event.reply("此操作仅限管理员；你可以转存和管理自己的任务。")
            return
        if command in {"/task", "/watch", "/retry", "/cancel", "/stream", "/confirm", "/restart", "/recover"}:
            task_id = self._parse_task_id(parts)
            task = self.db.get(task_id) if task_id and task_id > 0 else None
            if task_id is not None and (task_id <= 0 or task is None or task["sender_id"] != actor):
                await event.reply("没有找到这个任务。")
                return
        if command == "/start":
            await event.reply(self._format_status(), buttons=self._user_home_buttons())
        elif command == "/help":
            await event.reply(self._format_help(admin=actor == self.settings.allowed_user_id))
        elif command == "/quota":
            try:
                text = format_quota(self.db.quota_usage(actor))
            except (ValueError, KeyError):
                text = "个人用量暂时无法核实，请联系管理员核对时区、数据库和版本。"
            await event.reply(text)
        elif command == "/queue":
            page = self._parse_queue_page(parts)
            if page is None:
                await event.reply("使用说明\n\n正确格式：/queue [页码]")
            else:
                await self._reply_queue(event, page)
        elif command in {"/status", "/performance"}:
            await event.reply(self._format_status(), buttons=self._user_home_buttons())
        elif command == "/task":
            await self._command_task(event, parts)
        elif command in {"/restart", "/recover"}:
            task_id = self._parse_task_id(parts)
            if task_id:
                await self._offer_recovery(event, task_id, rename=command == "/recover")
            else:
                await event.reply(f"用法：{command} <任务编号>")
        elif command in {"/search", "/tasks"}:
            await self._command_search(event, parts)
        elif command == "/watch":
            task_id = self._parse_task_id(parts)
            task = self.db.get(task_id) if task_id else None
            if task is None:
                await event.reply("用法：/watch <任务编号>")
            else:
                rendered = self._format_task(task, verbose=True)
                message = await event.reply(rendered)
                self._watch_messages[task_id] = message
                vars(self).setdefault("_watch_last_text", {})[task_id] = rendered
        elif command in {"/pause", "/resume"}:
            self.db.set_paused(command == "/pause")
            await event.reply(
                self._format_operation_result(
                    status="操作成功",
                    operation=(
                        "暂停新任务调度" if command == "/pause" else "恢复任务调度"
                    ),
                    note=(
                        "活动任务继续完成，暂停状态会在重启后保留"
                        if command == "/pause"
                        else "新任务仍需满足目的端与资源安全条件"
                    ),
                )
            )
        elif command == "/doctor":
            await event.reply(self._format_doctor(), buttons=self._secondary_buttons(b"menu:doctor"))
        elif command == "/stream":
            await self._command_stream(event, parts)
        elif command == "/orphans":
            await self._command_orphans(event, parts)
        elif command == "/confirm":
            await self._command_confirm(event, parts)
        elif command == "/retry":
            await self._command_retry(event, parts)
        elif command == "/cancel":
            await self._command_cancel(event, parts)
        else:
            await event.reply("未知命令。发送 /help 查看可用命令。")

    @staticmethod
    def _parse_task_id(parts: list[str]) -> int | None:
        if len(parts) != 2:
            return None
        try:
            return int(parts[1].lstrip("#"))
        except ValueError:
            return None

    async def _command_task(
        self, event: events.NewMessage.Event, parts: list[str]
    ) -> None:
        task_id = self._parse_task_id(parts)
        task = self.db.get(task_id) if task_id else None
        if task is None:
            await event.reply("使用说明\n\n正确格式：/task <任务编号>")
            return
        await event.reply(self._format_task(task, verbose=True), buttons=self._task_buttons(task))

    async def _command_confirm(
        self, event: events.NewMessage.Event, parts: list[str]
    ) -> None:
        if len(parts) == 2 and parts[1].lower() == "all":
            task_ids = self.db.confirm_completed(limit=100, sender_id=current_user(self.settings.allowed_user_id))
            if not task_ids:
                await event.reply("当前没有等待人工确认的已完成任务。")
                return
            await event.reply(
                f"✅ 已批量确认 {len(task_ids)} 个任务。\n"
                "这是你在所用云存储官方客户端集中核验后的人工记录；"
                "如果还有更多，可再次发送 /confirm all。"
            )
            return
        task_id = self._parse_task_id(parts)
        if task_id is None:
            await event.reply(
                "用法：/confirm <任务编号|all>\n"
                "只在所用云存储官方客户端看到文件大小正常、可以打开或播放后使用。"
            )
            return
        result, task = self.db.confirm_115(task_id)
        if result == "missing" or task is None:
            await event.reply("没有找到这个任务。用法：/confirm <任务编号>")
            return
        if result == "already":
            await event.reply(f"任务 #{task_id} 已经由你确认过。")
            return
        if result == "invalid":
            await event.reply(
                f"任务当前状态为“{self._state_label(task['state'])}”，还不能确认。\n"
                "必须先等 Bot 传输完成，并在所用云存储官方客户端看到完整文件。"
            )
            return
        await event.reply(
            f"✅ 任务 #{task_id} 已标记为“云存储官方端已由你确认”。\n"
            "这是你的人工确认记录；Bot 没有调用云存储官方接口复验文件。"
        )

    async def _command_stream(
        self, event: events.NewMessage.Event, parts: list[str]
    ) -> None:
        task_id = self._parse_task_id(parts)
        if task_id is None:
            await event.reply("用法：/stream <任务编号>")
            return
        result, task = self.db.request_stream(task_id)
        if result == "missing" or task is None:
            await event.reply("没有找到这个任务。用法：/stream <任务编号>")
        elif result == "retained":
            await event.reply(
                self._format_operation_result(
                    status="没有执行",
                    operation="切换流式传输",
                    note="已有完整本地文件，应保留可恢复上传能力",
                    task=task,
                )
            )
        elif result == "invalid":
            await event.reply(
                self._format_operation_result(
                    status="没有执行",
                    operation="切换流式传输",
                    note="当前任务状态不支持切换流式模式",
                    task=task,
                )
            )
        else:
            await event.reply(
                self._format_operation_result(
                    status="操作成功",
                    operation="切换流式传输",
                    note="已重新排队；中断后通常需要从头传输",
                    task=task,
                )
            )



    async def _command_orphans(
        self, event: events.NewMessage.Event, parts: list[str] | None = None
    ) -> None:
        parts = parts or ["/orphans"]
        if len(parts) not in {1, 2, 3} or (
            len(parts) >= 2 and parts[1].lower() != "clean"
        ):
            await event.reply(
                "使用说明\n\n"
                "只读巡检：/orphans\n"
                "准备清理：/orphans clean\n"
                "确认清理：按 Bot 返回的一次性确认码操作"
            )
            return
        if len(parts) == 3:
            await self._confirm_orphan_cleanup(event, parts[2])
            return
        try:
            orphans = await self._find_orphan_staging()
        except NotImplementedError:
            await event.reply("临时巡检\n\n巡检结果：当前目的端不支持巡检")
            return
        except Exception as exc:  # noqa: BLE001 - external diagnostic boundary
            self.log.warning("远端临时文件巡检失败：%s", exc)
            await event.reply(
                "临时巡检\n\n巡检结果：远端巡检失败，扫描未完成\n" + self._scan_summary() +
                "安全处理：未执行任何删除操作"
            )
            return
        if not orphans:
            await event.reply(
                "临时巡检\n\n"
                + self._scan_summary() +
                "巡检结果：没有发现疑似遗留文件\n"
                "安全处理：本次只读检查，没有删除内容",
                buttons=self._secondary_buttons(b"menu:orphans"),
            )
            return
        shown = "、".join(f"#{task_id}" for task_id, _ in orphans[:20])
        suffix = "（仅显示前 20 项）" if len(orphans) > 20 else ""
        if len(parts) == 1:
            await event.reply(
                "临时巡检\n\n"
                + self._scan_summary() +
                f"巡检结果：发现 {len(orphans)} 个疑似遗留文件\n"
                f"任务编号：{shown}{suffix}\n"
                "安全处理：本次没有删除任何内容\n"
                "清理方式：发送 /orphans clean 获取一次性确认码",
                buttons=self._secondary_buttons(b"menu:orphans"),
            )
            return
        planned = tuple(orphans[:ORPHAN_CLEANUP_LIMIT])
        token = secrets.token_hex(3)
        self._orphan_cleanup_plan = {
            "token": token,
            "expires_at": time.monotonic() + ORPHAN_CLEANUP_TTL_SECONDS,
            "objects": planned,
        }
        limited = (
            f"；本次只计划前 {ORPHAN_CLEANUP_LIMIT} 个"
            if len(orphans) > ORPHAN_CLEANUP_LIMIT else ""
        )
        await event.reply(
            "清理确认\n\n"
            f"待清数量：{len(planned)} 个疑似遗留文件{limited}\n"
            "有效时间：5 分钟\n"
            f"确认命令：/orphans clean {token}\n"
            "安全说明：确认时重新扫描，活动任务文件不会删除"
        )


    async def _command_retry(
        self, event: events.NewMessage.Event, parts: list[str]
    ) -> None:
        if len(parts) >= 2 and parts[1].lower() == "clean":
            await self._command_retry_cleanup(event, parts[2:])
            return
        if len(parts) == 2 and parts[1].lower() == "all":
            count = await self._retry_failed_tasks(current_user(self.settings.allowed_user_id))
            await event.reply(
                self._format_operation_result(
                    status="操作成功",
                    operation="批量重试失败任务",
                    note=f"已重新排队 {count} 个，优先重传已有完整本地副本的任务。",
                )
            )
            return
        task_id = self._parse_task_id(parts)
        task = self.db.get(task_id) if task_id else None
        if task is None:
            await event.reply("用法：/retry <任务编号>")
            return
        if task["state"] == "cancelled" or needs_review(task):
            await self._offer_recovery(event, task_id, rename=needs_review(task))
            return
        if self._retry_task(task):
            updated = self.db.get(task_id)
            await event.reply(
                self._format_operation_result(
                    status="操作成功",
                    operation="重新加入队列",
                    note="满足目的端与资源安全条件后自动开始",
                    task=updated,
                )
            )
        else:
            await event.reply(
                self._format_operation_result(
                    status="没有执行",
                    operation="重新加入队列",
                    note="状态不适用、任务仍在执行或个人配额不足；可用 /quota 核对",
                    task=task,
                )
            )

    async def _retry_failed_tasks(self, actor: int) -> int:
        count = 0
        retained_states = ("upload_failed_retained", "verification_failed_retained")
        for states, prioritize_local in ((retained_states, True), (FAILED_STATES, False)):
            after_id = 0
            while page := self.db.list_states(states, sender_id=actor, limit=RETRY_BATCH_SIZE, after_id=after_id):
                for task in page:
                    if task.get("cancel_requested") or needs_review(task):
                        continue
                    complete = self._local_complete(task)
                    if (complete and task["state"] in retained_states) != prioritize_local:
                        continue
                    if not complete and task.get("failure_kind") == "source_missing":
                        continue
                    count += self._retry_task(task)
                after_id = int(page[-1]["id"])
                if len(page) < RETRY_BATCH_SIZE:
                    break
                await asyncio.sleep(0)
        return count

    async def _command_retry_cleanup(self, event: Any, args: list[str]) -> None:
        actor = current_user(self.settings.allowed_user_id)
        plans = vars(self).setdefault("_retry_cleanup_plans", {})
        if not args:
            snapshot = self.db.missing_source_failures(actor, limit=RETRY_BATCH_SIZE)
            plans.pop(actor, None)
            if not snapshot:
                await event.reply("没有可清理的缺少源附件任务。")
                return
            token = secrets.token_hex(3)
            plans[actor] = (token, time.monotonic() + TASK_ACTION_TTL_SECONDS, snapshot)
            await event.reply(
                f"本次可结束 {len(snapshot)} 个缺少源附件且无文件记录的失败任务。"
                f"任务历史会保留。5 分钟内发送 /retry clean {token} 确认。"
            )
            return
        plan = plans.get(actor)
        if (len(args) != 1 or not plan or plan[1] < time.monotonic()
                or not secrets.compare_digest(plan[0].encode(), args[0].encode())):
            await event.reply("确认码无效或已过期。请重新发送 /retry clean。")
            return
        plans.pop(actor, None)
        count = self.db.retire_missing_sources(actor, plan[2])
        await event.reply(f"已结束 {count} 个缺少源附件的失败任务，保留任务历史。")

    async def _offer_recovery(
        self,
        event: Any,
        task_id: int,
        *,
        rename: bool = False,
        edit: bool = False,
        message_id: int | None = None,
        page: int = 1,
    ) -> None:
        task = self.db.get(task_id)
        actor = current_user(self.settings.allowed_user_id)
        back_data = f"queue:{page}".encode()
        if task and task["sender_id"] != actor:
            if edit:
                await self._edit_callback(event, "没有找到这个任务。", self._secondary_buttons(back_data))
            else:
                await event.reply("没有找到这个任务。")
            return
        valid = task and task["sender_id"] == actor and (
            task["state"] in FAILED_STATES if rename else task["state"] == "cancelled"
        )
        if not valid or task.get("cancel_requested") or task_id in getattr(self, "_cancelling", set()):
            text = "任务状态不支持此操作；取消处理中请等待结果。"
            buttons = self._task_buttons(task, back_data=back_data, page=page)
        else:
            token = secrets.token_hex(6)
            plans = getattr(self, "_recovery_confirmations", {})
            now = time.monotonic()
            for stale_id in [k for k, v in list(plans.items()) if float(v.get("expires", 0)) < now]:
                plans.pop(stale_id, None)
            plans[task_id] = {
                "token": token,
                "expires": now + TASK_ACTION_TTL_SECONDS,
                "revision": task["updated_at"],
                "rename": rename,
                "message_id": message_id,
                "actor": actor,
            }
            self._recovery_confirmations = plans
            text = (
                f"确认{'换名重传' if rename else '重新转存'} · #{task_id}\n"
                "保留历史记录和原远端文件；完整本地副本优先复用，否则重新下载。\n"
                "新传输使用不冲突的文件名。请在 5 分钟内确认。"
            )
            buttons = [[
                Button.inline("确认恢复", data=f"task:recover_yes:{task_id}:{token}:{page}".encode()),
                Button.inline("查看详情" if not edit else "返回详情", data=f"task:view:{task_id}:{page}".encode()),
            ]]
        if edit:
            await self._edit_callback(event, text, buttons)
        else:
            await event.reply(text, buttons=buttons)

    async def _confirm_recovery(
        self, event: Any, task_id: int, token: str, *, page: int = 1
    ) -> None:
        plans = getattr(self, "_recovery_confirmations", {})
        plan = plans.get(task_id)
        task = self.db.get(task_id)
        actor = current_user(self.settings.allowed_user_id)
        valid = (plan and task and time.monotonic() <= plan["expires"]
                 and task["sender_id"] == actor and plan.get("actor", self.settings.allowed_user_id) == actor
                 and secrets.compare_digest(plan["token"], token))
        updated = False
        if valid:
            plans.pop(task_id, None)  # Consume before mutation, including failed CAS.
            if (task_id not in getattr(self, "_cancelling", set())
                    and task_id not in self.download_tasks and task_id not in self.upload_tasks):
                updated = self.db.requeue(
                    task_id, sender_id=actor,
                    expected_updated_at=plan["revision"], local_complete=self._local_complete(task),
                    fresh_path=True, restart_cancelled=not plan["rename"], message_id=plan["message_id"],
                )
        text = "已确认恢复；原远端文件保持不变，等待调度。" if updated else "确认已失效、任务状态已改变或个人配额不足；请查看 /quota 并刷新详情。"
        await self._edit_callback(
            event,
            text,
            self._task_buttons(self.db.get(task_id), back_data=f"queue:{page}".encode(), page=page),
        )

    def _prune_search_sessions(self) -> dict[str, dict[str, Any]]:
        now = time.monotonic()
        sessions: dict[str, dict[str, Any]] = {
            k: v
            for k, v in vars(self).get("_search_sessions", {}).items()
            if float(v.get("expires_at", 0)) > now
        }
        while len(sessions) >= 16:
            oldest = next(iter(sessions))
            sessions.pop(oldest, None)
        self._search_sessions = sessions
        return sessions

    def _render_search_page(
        self, actor: int, token: str, page: int
    ) -> tuple[str, list[list[Any]]]:
        sessions = self._prune_search_sessions()
        session = sessions.get(token)
        if not session or session.get("actor") != actor:
            return (
                "搜索结果已过期，请重新发送 /search 或 /tasks。",
                [[Button.inline("最近任务", data=b"queue:1"), Button.inline("🔄 刷新菜单", data=b"refresh:home")]],
            )
        cursors: list[int] = session["cursors"]
        page = max(1, min(page, len(cursors)))
        session["current_page"] = page
        session["expires_at"] = time.monotonic() + TASK_ACTION_TTL_SECONDS
        cursor = cursors[page - 1]
        fetched = self.db.search(
            sender_id=actor,
            query=session["query"],
            state=session["state"],
            after_id=cursor,
            limit=6,
        )
        tasks = fetched[:5]
        has_next = len(fetched) > 5
        if has_next and len(cursors) == page:
            cursors.append(int(tasks[-1]["id"]))
        if not tasks:
            return (
                "任务查询\n\n没有匹配任务",
                [[Button.inline("↩️ 返回首页", data=b"menu:home")]],
            )
        text = (
            f"任务查询（第 {page} 页）\n\n"
            + "\n\n".join(self._format_queue_task(t) for t in tasks)
        )
        buttons = [
            Button.inline(
                f"#{t['id']} {truncate_filename(str(t['file_name']), 18)}",
                data=f"task:sv:{t['id']}:{token}".encode(),
            )
            for t in tasks
        ]
        rows = [buttons[i:i + 2] for i in range(0, len(buttons), 2)]
        nav: list[Any] = []
        if page > 1:
            nav.append(Button.inline("上一页", data=f"search:page:{token}:{page - 1}".encode()))
        if has_next:
            nav.append(Button.inline("下一页", data=f"search:page:{token}:{page + 1}".encode()))
        if nav:
            rows.append(nav)
        rows.append([Button.inline("↩️ 返回首页", data=b"menu:home")])
        return text, rows

    async def _command_search(self, event: Any, parts: list[str]) -> None:
        state, query, after_id = "", "", 0
        actor = current_user(self.settings.allowed_user_id)
        try:
            if parts[0].split("@", 1)[0].lower() == "/tasks":
                if len(parts) not in {2, 3}:
                    raise ValueError
                state = parts[1].lower()
                after_id = int(parts[2].lstrip("#")) if len(parts) == 3 else 0
                if after_id < 0:
                    raise ValueError
            else:
                query = " ".join(parts[1:])[:200]
                if not query:
                    raise ValueError
            sessions = self._prune_search_sessions()
            token = secrets.token_hex(4)
            sessions[token] = {
                "actor": actor,
                "query": query,
                "state": state,
                "cursors": [after_id],
                "current_page": 1,
                "expires_at": time.monotonic() + TASK_ACTION_TTL_SECONDS,
            }
            text, buttons = self._render_search_page(actor, token, 1)
        except ValueError:
            await event.reply("用法：/search <文件名> 或 /tasks <状态> [最后编号]；编号查询使用 /task。")
            return
        await event.reply(text, buttons=buttons)



    async def _refresh_destination_for_dashboard(self) -> None:
        if float(getattr(self, "_destination_next_probe_at", 0.0) or 0.0) > time.monotonic():
            return  # Respect active rate-limit/auth cooldown; dashboard refresh never bypasses it.
        last = getattr(self, "destination_last_checked", 0)
        interval = self.settings.remote_health_interval
        if last > 0 and 0 <= time.time() - last <= interval:
            return  # Refresh speeds immediately using a still-fresh health result.
        refresh = getattr(self, "_probe_destination_once", None)
        if callable(refresh):
            await refresh()

    def _refresh_resource_snapshot(self) -> None:
        try:
            self._dashboard_resource_snapshot = self.monitor.sample()
        except Exception:
            self._dashboard_resource_snapshot = None
            self.log.exception("手动刷新 VPS 资源失败")
