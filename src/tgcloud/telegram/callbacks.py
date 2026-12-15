"""Telegram inline callback routing and queue pagination mixin for CommandHandlers."""
from __future__ import annotations

import secrets
import time
from typing import Any

from telethon import Button
from telethon.errors import MessageNotModifiedError

from tgcloud.domain.actors import current_user
from tgcloud.telegram import planning, task_feedback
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
_TASK_SIMPLE_OPS = frozenset({
    "view", "retry", "retry_now", "stream", "cancel",
    "restart", "recover", "pin", "unpin", "discard",
})
_TASK_TOKEN_OPS = frozenset({
    "cancel_yes", "cancel_no", "recover_yes", "discard_yes", "discard_no",
})
_BUSY_ANSWER_ACTIONS = frozenset({
    "task:retry",
    "task:retry_now",
    "task:stream",
    "task:pin",
    "task:unpin",
    "task:cancel_yes",
    "task:recover_yes",
    "task:discard_yes",
    "batch:retry",
})


def _positive_int(raw: str, *, upper: int | None = None) -> int:
    value = int(raw)
    if value <= 0 or (upper is not None and value > upper):
        raise ValueError
    return value


def _parse_callback_data(raw: Any) -> tuple[str, Any]:
    data = bytes(raw).decode("ascii")
    parts = data.split(":")
    if data in _SIMPLE_CALLBACK_ACTIONS:
        return (data, None)
    if len(parts) == 2 and parts[0] == "queue":
        return ("queue", _positive_int(parts[1], upper=MAX_QUEUE_PAGE))
    if len(parts) == 2 and parts[0] == "control" and parts[1] in {"pause", "resume"}:
        return ("control", parts[1])
    if len(parts) == 4 and parts[0] == "batch" and parts[1] == "view" and parts[3]:
        return ("batch:view", (parts[2], _positive_int(parts[3], upper=MAX_QUEUE_PAGE)))
    if len(parts) == 3 and parts[0] == "batch" and parts[1] == "retry" and parts[2]:
        return ("batch:retry", parts[2])
    if len(parts) == 4 and parts[0] == "search" and parts[1] == "page" and parts[2]:
        return ("search:page", (parts[2], _positive_int(parts[3], upper=MAX_QUEUE_PAGE)))
    if parts[0] == "task" and len(parts) >= 3:
        op = parts[1]
        if op == "sv" and len(parts) == 4 and parts[3]:
            return ("task:sv", (_positive_int(parts[2]), parts[3]))
        if op == "bv" and len(parts) == 5 and parts[3]:
            return ("task:bv", (_positive_int(parts[2]), parts[3], _positive_int(parts[4], upper=MAX_QUEUE_PAGE)))
        if op in _TASK_SIMPLE_OPS and len(parts) in {3, 4}:
            page = _positive_int(parts[3], upper=MAX_QUEUE_PAGE) if len(parts) == 4 else 1
            return (f"task:{op}", (_positive_int(parts[2]), page))
        if op in _TASK_TOKEN_OPS and len(parts) in {4, 5} and parts[3]:
            page = _positive_int(parts[4], upper=MAX_QUEUE_PAGE) if len(parts) == 5 else 1
            return (f"task:{op}", (_positive_int(parts[2]), parts[3], page))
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
        *,
        page: int = 1,
    ) -> None:
        owner = self

        class EditReplyProxy:
            async def reply(self, text: str, **options: Any) -> None:
                task = owner.db.get(task_id)
                default_buttons = owner._task_buttons(
                    task,
                    back_label="最近任务",
                    back_data=f"queue:{page}".encode(),
                    page=page,
                )
                await owner._edit_callback(event, text, options.get("buttons", default_buttons))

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

    async def _prompt_task_cancel(
        self, event: Any, actor: int, task_id: int, *, page: int = 1
    ) -> None:
        task = self.db.get(task_id)
        back_data = f"queue:{page}".encode()
        if task is None:
            await self._edit_callback(
                event,
                "确认取消\n\n查询结果：没有找到这个任务",
                self._secondary_buttons(back_data),
            )
            return
        if task["state"] in {"completed", "confirmed", "cleanup_pending", "retained_cleanup_pending", "cancelled"}:
            await self._edit_callback(
                event,
                self._format_task(task, verbose=True),
                self._task_buttons(task, back_data=back_data, page=page),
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
            Button.inline("确认取消", data=f"task:cancel_yes:{task['id']}:{token}:{page}".encode()),
            Button.inline("放弃操作", data=f"task:cancel_no:{task['id']}:{token}:{page}".encode()),
        ]]
        await self._edit_callback(event, text, buttons)

    async def _confirm_task_cancel(
        self, event: Any, actor: int, name: str, task_id: int, token: str, *, page: int = 1
    ) -> None:
        plan = getattr(self, "_cancel_confirmations", {}).get(task_id)
        valid = bool(
            plan
            and plan.get("actor", self.settings.allowed_user_id) == actor
            and time.monotonic() <= float(plan["expires_at"])
            and secrets.compare_digest(str(plan["token"]), token)
        )
        back_data = f"queue:{page}".encode()
        if not valid:
            if plan and time.monotonic() > float(plan["expires_at"]):
                self._cancel_confirmations.pop(task_id, None)
            await self._edit_callback(
                event,
                "确认取消\n\n确认状态：按钮不存在或已经过期\n后续操作：请刷新任务详情后重新操作",
                self._task_buttons(self.db.get(task_id), back_data=back_data, page=page),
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
                self._task_buttons(task, back_data=back_data, page=page),
            )
            return
        await self._callback_command(
            event, self._command_cancel, ["/cancel", str(task_id)], task_id, page=page
        )

    async def _prompt_task_discard(
        self, event: Any, actor: int, task_id: int, *, page: int = 1
    ) -> None:
        task = self.db.get(task_id)
        back_data = f"queue:{page}".encode()
        if task is None or task["state"] not in {"upload_failed_retained", "verification_failed_retained"}:
            await self._edit_callback(
                event,
                self._format_task(task, verbose=True) if task else "没有找到这个任务",
                self._task_buttons(task, back_data=back_data, page=page),
            )
            return
        token = secrets.token_hex(3)
        confirms = vars(self).setdefault("_discard_confirmations", {})
        confirms[task_id] = {
            "actor": actor,
            "token": token,
            "updated_at": task["updated_at"],
            "expires_at": time.monotonic() + TASK_ACTION_TTL_SECONDS,
        }
        text = (
            "确认放弃本地副本\n\n"
            f"任务编号：#{task['id']}\n"
            f"文件名称：{truncate_display(str(task['file_name']))}\n"
            "操作影响：删除 VPS 上已保留的本地文件并释放本地占用额度。\n"
            "恢复说明：任务记录继续保留，之后仍可使用「重新转存」从 Telegram 重新下载。\n"
            "有效时间：请在 5 分钟内确认"
        )
        buttons = [[
            Button.inline("确认放弃本地副本", data=f"task:discard_yes:{task['id']}:{token}:{page}".encode()),
            Button.inline("保留本地文件", data=f"task:discard_no:{task['id']}:{token}:{page}".encode()),
        ]]
        await self._edit_callback(event, text, buttons)

    async def _confirm_task_discard(
        self, event: Any, actor: int, name: str, task_id: int, token: str, *, page: int = 1
    ) -> None:
        confirms = vars(self).setdefault("_discard_confirmations", {})
        plan = confirms.get(task_id)
        valid = bool(
            plan
            and plan.get("actor") == actor
            and time.monotonic() <= float(plan["expires_at"])
            and secrets.compare_digest(str(plan["token"]), token)
        )
        back_data = f"queue:{page}".encode()
        if not valid:
            if plan and time.monotonic() > float(plan["expires_at"]):
                confirms.pop(task_id, None)
            await self._edit_callback(
                event,
                "确认放弃本地副本\n\n确认状态：按钮不存在或已过期\n后续操作：请刷新任务详情后重新选择",
                self._task_buttons(self.db.get(task_id), back_data=back_data, page=page),
            )
            return
        confirms.pop(task_id, None)
        if name == "task:discard_no":
            task = self.db.get(task_id)
            await self._edit_callback(
                event,
                self._format_operation_result(
                    status="已经放弃",
                    operation="放弃本地副本",
                    note="本地副本保持保留，没有删除任何内容",
                    task=task,
                ),
                self._task_buttons(task, back_data=back_data, page=page),
            )
            return
        ok, message = self._discard_retained_local_copy(
            task_id, actor, float(plan["updated_at"])
        )
        updated = self.db.get(task_id)
        await self._edit_callback(
            event,
            self._format_operation_result(
                status="操作成功" if ok else "没有执行",
                operation="放弃本地副本",
                note=message,
                task=updated,
            ),
            self._task_buttons(updated, back_data=back_data, page=page),
        )

    async def _handle_task_pin(
        self, event: Any, actor: int, task_id: int, *, pinned: bool, page: int = 1
    ) -> None:
        ok = bool(
            callable(getattr(self.db, "set_retained_pinned", None))
            and self.db.set_retained_pinned(task_id, pinned, sender_id=actor)
        )
        task = self.db.get(task_id)
        op = "永久保留本地副本" if pinned else "取消永久保留"
        note = (
            "已标记永久保留；补传耗尽后不会自动清理本地文件。"
            if ok and pinned
            else "已取消永久保留标记。"
            if ok
            else "任务状态已变化或不支持此操作，请刷新后重试。"
        )
        await self._edit_callback(
            event,
            self._format_operation_result(
                status="操作成功" if ok else "没有执行",
                operation=op,
                note=note,
                task=task,
            ),
            self._task_buttons(task, back_data=f"queue:{page}".encode(), page=page),
        )

    async def _handle_retry_now(
        self, event: Any, actor: int, task_id: int, *, page: int = 1
    ) -> None:
        task = self.db.get(task_id)
        ok = bool(
            task
            and callable(getattr(self.db, "retry_now_queued", None))
            and self.db.retry_now_queued(
                task_id, sender_id=actor, expected_updated_at=task["updated_at"]
            )
        )
        updated = self.db.get(task_id)
        await self._edit_callback(
            event,
            self._format_operation_result(
                status="操作成功" if ok else "没有执行",
                operation="立即重试",
                note="已清除等待倒计时，等待调度放行。" if ok else "任务状态已变化或处于限流冷却期，无法提前跳过。",
                task=updated,
            ),
            self._task_buttons(updated, back_data=f"queue:{page}".encode(), page=page),
        )

    async def _dispatch_callback_action(
        self, event: Any, actor: int, name: str, value: Any
    ) -> None:
        if name == "task:restart" or name == "task:recover":
            task_id, page = value
            await self._offer_recovery(
                event, task_id, rename=name == "task:recover", edit=True, page=page
            )
            return
        if name == "task:recover_yes":
            task_id, token, page = value
            await self._confirm_recovery(event, task_id, token, page=page)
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
        elif name == "search:page":
            token, page = value
            text, buttons = self._render_search_page(actor, token, page)
            await self._edit_callback(event, text, buttons)
        elif name == "batch:view":
            batch_id, page = value
            text, buttons = task_feedback.render_batch_page(self, actor, batch_id, page)
            await self._edit_callback(event, text, buttons)
        elif name == "batch:retry":
            text, buttons = task_feedback.retry_batch_failed(self, actor, value)
            await self._edit_callback(event, text, buttons)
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
            task_id, page = value
            task = self.db.get(task_id)
            text = self._format_task(task, verbose=True) if task else "任务详情\n\n查询结果：没有找到这个任务"
            await self._edit_callback(
                event, text, self._task_buttons(task, back_label="最近任务", back_data=f"queue:{page}".encode(), page=page)
            )
        elif name == "task:sv":
            task_id, token = value
            task = self.db.get(task_id)
            session = vars(self).get("_search_sessions", {}).get(token)
            spage = int(session.get("current_page", 1)) if session and session.get("actor") == actor else 1
            back_data = f"search:page:{token}:{spage}".encode() if session else b"queue:1"
            back_label = "返回搜索结果" if session else "最近任务"
            text = self._format_task(task, verbose=True) if task else "任务详情\n\n查询结果：没有找到这个任务"
            await self._edit_callback(
                event, text, self._task_buttons(task, back_label=back_label, back_data=back_data, refresh_data=f"task:sv:{task_id}:{token}".encode())
            )
        elif name == "task:bv":
            task_id, batch_id, bpage = value
            task = self.db.get(task_id)
            text = self._format_task(task, verbose=True) if task else "任务详情\n\n查询结果：没有找到这个任务"
            await self._edit_callback(
                event,
                text,
                self._task_buttons(
                    task,
                    back_label="返回批次结果",
                    back_data=f"batch:view:{batch_id}:{bpage}".encode(),
                    refresh_data=f"task:bv:{task_id}:{batch_id}:{bpage}".encode(),
                ),
            )
        elif name in {"task:retry", "task:stream"}:
            task_id, page = value
            command = "/retry" if name == "task:retry" else "/stream"
            handler = self._command_retry if name == "task:retry" else self._command_stream
            await self._callback_command(event, handler, [command, str(task_id)], task_id, page=page)
        elif name == "task:retry_now":
            task_id, page = value
            await self._handle_retry_now(event, actor, task_id, page=page)
        elif name in {"task:pin", "task:unpin"}:
            task_id, page = value
            await self._handle_task_pin(event, actor, task_id, pinned=name == "task:pin", page=page)
        elif name == "task:discard":
            task_id, page = value
            await self._prompt_task_discard(event, actor, task_id, page=page)
        elif name in {"task:discard_yes", "task:discard_no"}:
            task_id, token, page = value
            await self._confirm_task_discard(event, actor, name, task_id, token, page=page)
        elif name == "task:cancel":
            task_id, page = value
            await self._prompt_task_cancel(event, actor, task_id, page=page)
        else:
            task_id, token, page = value
            await self._confirm_task_cancel(event, actor, name, task_id, token, page=page)

    async def _handle_callback(self, event: Any) -> None:
        if await planning.callback(self, event):
            return
        try:
            name, value = _parse_callback_data(event.data)
        except (UnicodeDecodeError, ValueError, TypeError):
            await event.answer("按钮已过期或失效，请发送 /status 或刷新菜单。", alert=True)
            return

        if name in _BUSY_ANSWER_ACTIONS:
            await event.answer("处理中…")
        else:
            await event.answer()
        actor = current_user(self.settings.allowed_user_id)
        if actor != self.settings.allowed_user_id and name in _ADMIN_CALLBACK_ACTIONS:
            await self._edit_callback(
                event, "此操作仅限管理员；你可以转存和管理自己的任务。", self._user_home_buttons()
            )
            return
        if name.startswith("task:"):
            requested_id = value[0]
            owned = self.db.get(requested_id)
            if owned and owned["sender_id"] != actor:
                await self._edit_callback(event, "没有找到这个任务。", self._secondary_buttons(b"queue:1"))
                return
        await self._dispatch_callback_action(event, actor, name, value)
