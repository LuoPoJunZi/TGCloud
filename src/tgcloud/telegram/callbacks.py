"""Telegram inline callback routing and queue pagination mixin for CommandHandlers."""
from __future__ import annotations

import secrets
import time
from typing import Any

from telethon import Button
from telethon.errors import MessageNotModifiedError

from tgcloud.domain.actors import current_user
from tgcloud.telegram import planning
from tgcloud.telegram.views import (
    MAX_QUEUE_PAGE,
    QUEUE_PAGE_SIZE,
    TASK_ACTION_TTL_SECONDS,
    truncate_display,
)

_SIMPLE_CALLBACK_ACTIONS = frozenset({
    "menu:home",
    "menu:status",
    "menu:doctor",
    "menu:orphans",
    "vps_resources",
    "refresh:home",
    "refresh:vps_resources",
})
_ADMIN_CALLBACK_ACTIONS = frozenset({
    "control",
    "menu:doctor",
    "menu:orphans",
    "vps_resources",
    "refresh:vps_resources",
})


def _parse_callback_data(raw: Any) -> tuple[str, Any]:
    data = bytes(raw).decode("ascii")
    parts = data.split(":")
    if data in _SIMPLE_CALLBACK_ACTIONS:
        return (data, None)
    if len(parts) == 2 and parts[0] == "queue":
        page = int(parts[1])
        if not 1 <= page <= MAX_QUEUE_PAGE:
            raise ValueError
        return ("queue", page)
    if len(parts) == 2 and parts[0] == "control" and parts[1] in {"pause", "resume"}:
        return ("control", parts[1])
    if (
        len(parts) == 3
        and parts[0] == "task"
        and parts[1] in {"view", "retry", "stream", "cancel", "restart", "recover"}
    ):
        task_id = int(parts[2])
        if task_id <= 0:
            raise ValueError
        return (f"task:{parts[1]}", task_id)
    if (
        len(parts) == 4
        and parts[0] == "task"
        and parts[1] in {"cancel_yes", "cancel_no", "recover_yes"}
        and parts[3]
    ):
        task_id = int(parts[2])
        if task_id <= 0:
            raise ValueError
        return (f"task:{parts[1]}", (task_id, parts[3]))
    raise ValueError


class _CallbackMixin:
    """Inline button callback dispatch and paginated queue display helpers."""

    @staticmethod
    def _parse_queue_page(parts: list[str]) -> int | None:
        if len(parts) == 1:
            return 1
        if len(parts) != 2:
            return None
        try:
            page = int(parts[1])
        except ValueError:
            return None
        return page if 1 <= page <= MAX_QUEUE_PAGE else None

    def _queue_page(
        self, page: int
    ) -> tuple[str, list[dict[str, Any]], bool]:
        offset = (page - 1) * QUEUE_PAGE_SIZE
        fetched = self.db.list_recent(
            QUEUE_PAGE_SIZE + 1,
            offset=offset,
            sender_id=current_user(self.settings.allowed_user_id),
        )
        tasks = fetched[:QUEUE_PAGE_SIZE]
        has_next = len(fetched) > QUEUE_PAGE_SIZE
        if not tasks:
            return (
                (
                    "最近任务\n\n"
                    f"当前页码：第 {page} 页\n"
                    "任务列表：这一页没有任务"
                ),
                [],
                False,
            )
        text = (
            "最近任务\n\n"
            f"当前页码：第 {page} 页\n\n"
            + "\n\n".join(self._format_queue_task(task) for task in tasks)
        )
        return text, tasks, has_next

    async def _reply_queue(self, event: Any, page: int) -> None:
        text, _, _ = self._queue_page(page)
        await event.reply(text)

    async def _edit_callback(
        self, event: Any, text: str, buttons: list[list[Any]]
    ) -> None:
        try:
            await event.edit(text, buttons=buttons)
        except MessageNotModifiedError:
            return

    async def _callback_command(
        self,
        event: Any,
        handler: Any,
        parts: list[str],
        task_id: int,
    ) -> None:
        owner = self

        class EditReplyProxy:
            async def reply(self, text: str, **options: Any) -> None:
                task = owner.db.get(task_id)
                await owner._edit_callback(event, text, options.get("buttons", owner._task_buttons(task)))

        await handler(EditReplyProxy(), parts)

    async def _show_orphans_callback(self, event: Any) -> None:
        try:
            orphans = await self._find_orphan_staging()
        except NotImplementedError:
            text = "临时巡检\n\n巡检结果：当前目的端不支持巡检"
        except Exception as exc:  # noqa: BLE001 - external diagnostic boundary
            self.log.warning("远端临时文件巡检失败：%s", exc)
            text = "临时巡检\n\n巡检结果：扫描未完成\n安全处理：没有执行删除操作"
        else:
            if not orphans:
                text = (
                    "临时巡检\n\n"
                    "巡检结果：没有发现疑似遗留文件\n"
                    "安全处理：本次只读检查，没有删除内容"
                )
            else:
                shown = "、".join(f"#{task_id}" for task_id, _ in orphans[:20])
                suffix = "（仅显示前 20 项）" if len(orphans) > 20 else ""
                text = (
                    "临时巡检\n\n"
                    f"巡检结果：发现 {len(orphans)} 个疑似遗留文件\n"
                    f"任务编号：{shown}{suffix}\n"
                    "安全处理：本次没有删除任何内容\n"
                    "清理方式：发送 /orphans clean 获取一次性确认码"
                )
        await self._edit_callback(
            event, text + "\n" + self._scan_summary(), self._secondary_buttons(b"menu:orphans")
        )

    async def _prompt_task_cancel(self, event: Any, actor: int, task_id: int) -> None:
        task = self.db.get(task_id)
        if task is None:
            await self._edit_callback(
                event,
                "确认取消\n\n查询结果：没有找到这个任务",
                self._secondary_buttons(b"queue:1"),
            )
            return
        if task["state"] in {"completed", "confirmed", "cleanup_pending", "cancelled"}:
            await self._edit_callback(
                event, self._format_task(task, verbose=True), self._task_buttons(task)
            )
            return
        token = secrets.token_hex(3)
        confirmations = getattr(self, "_cancel_confirmations", {})
        confirmations[int(task["id"])] = {
            "actor": actor,
            "token": token,
            "expires_at": time.monotonic() + TASK_ACTION_TTL_SECONDS,
        }
        self._cancel_confirmations = confirmations
        text = (
            "确认取消\n\n"
            f"任务编号：#{task['id']}\n"
            f"文件名称：{truncate_display(str(task['file_name']))}\n"
            f"当前状态：{self._state_label(task['state'])}\n"
            "操作影响：清理本地临时文件及本任务远端文件\n"
            "安全说明：远端无法确认删除时会中止并保留本地数据\n"
            "有效时间：请在 5 分钟内确认"
        )
        buttons = [[
            Button.inline("确认取消", data=f"task:cancel_yes:{task['id']}:{token}".encode()),
            Button.inline("放弃操作", data=f"task:cancel_no:{task['id']}:{token}".encode()),
        ]]
        await self._edit_callback(event, text, buttons)

    async def _confirm_task_cancel(
        self, event: Any, actor: int, name: str, task_id: int, token: str
    ) -> None:
        plan = getattr(self, "_cancel_confirmations", {}).get(task_id)
        valid = bool(
            plan
            and plan.get("actor", self.settings.allowed_user_id) == actor
            and time.monotonic() <= float(plan["expires_at"])
            and secrets.compare_digest(str(plan["token"]), token)
        )
        if not valid:
            if plan and time.monotonic() > float(plan["expires_at"]):
                self._cancel_confirmations.pop(task_id, None)
            await self._edit_callback(
                event,
                "确认取消\n\n确认状态：按钮不存在或已经过期\n后续操作：请重新打开任务详情",
                self._task_buttons(self.db.get(task_id)),
            )
            return
        self._cancel_confirmations.pop(task_id, None)
        if name == "task:cancel_no":
            task = self.db.get(task_id)
            await self._edit_callback(
                event,
                self._format_operation_result(
                    status="已经放弃",
                    operation="取消任务",
                    note="任务保持原状态，没有删除任何内容",
                    task=task,
                ),
                self._task_buttons(task),
            )
            return
        await self._callback_command(event, self._command_cancel, ["/cancel", str(task_id)], task_id)

    async def _dispatch_callback_action(
        self, event: Any, actor: int, name: str, value: Any
    ) -> None:
        if name in {"task:restart", "task:recover", "task:recover_yes"}:
            if name == "task:recover_yes":
                await self._confirm_recovery(event, *value)
            else:
                await self._offer_recovery(event, value, rename=name == "task:recover", edit=True)
            return
        if name in {"menu:home", "menu:status", "refresh:home"}:
            await self._refresh_destination_for_dashboard()
            await self._edit_callback(event, self._format_status(), self._user_home_buttons())
        elif name in {"vps_resources", "refresh:vps_resources"}:
            self._refresh_resource_snapshot()
            await self._edit_callback(event, self._format_vps_resources(), self._vps_resource_buttons())
        elif name == "menu:doctor":
            await self._edit_callback(event, self._format_doctor(), self._secondary_buttons(b"menu:doctor"))
        elif name == "menu:orphans":
            await self._show_orphans_callback(event)
        elif name == "queue":
            text, tasks, has_next = self._queue_page(value)
            await self._edit_callback(event, text, self._queue_buttons(value, tasks, has_next))
        elif name == "control":
            paused = value == "pause"
            self.db.set_paused(paused)
            text = self._format_operation_result(
                status="操作成功",
                operation="暂停新任务调度" if paused else "恢复任务调度",
                note=(
                    "活动任务继续完成，暂停状态会在重启后保留"
                    if paused
                    else "新任务仍需满足目的端与资源安全条件"
                ),
            )
            await self._edit_callback(event, text, self._user_home_buttons())
        elif name == "task:view":
            task = self.db.get(value)
            text = self._format_task(task, verbose=True) if task else "任务详情\n\n查询结果：没有找到这个任务"
            await self._edit_callback(event, text, self._task_buttons(task))
        elif name in {"task:retry", "task:stream"}:
            command = "/retry" if name == "task:retry" else "/stream"
            handler = self._command_retry if name == "task:retry" else self._command_stream
            await self._callback_command(event, handler, [command, str(value)], value)
        elif name == "task:cancel":
            await self._prompt_task_cancel(event, actor, value)
        else:
            await self._confirm_task_cancel(event, actor, name, *value)

    async def _handle_callback(self, event: Any) -> None:
        if await planning.callback(self, event):
            return
        try:
            name, value = _parse_callback_data(event.data)
        except (UnicodeDecodeError, ValueError, TypeError):
            await event.answer("按钮已经失效，请发送 /help 重新打开菜单。", alert=True)
            return

        await event.answer()
        actor = current_user(self.settings.allowed_user_id)
        if actor != self.settings.allowed_user_id and name in _ADMIN_CALLBACK_ACTIONS:
            await self._edit_callback(
                event, "此操作仅限管理员；你可以转存和管理自己的任务。", self._user_home_buttons()
            )
            return
        if name.startswith("task:"):
            requested_id = value[0] if isinstance(value, tuple) else value
            owned = self.db.get(requested_id)
            if owned and owned["sender_id"] != actor:
                await self._edit_callback(event, "没有找到这个任务。", self._secondary_buttons(b"queue:1"))
                return
        await self._dispatch_callback_action(event, actor, name, value)
