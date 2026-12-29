from __future__ import annotations

import time
import unicodedata
from pathlib import Path
from typing import Any

from telethon import Button

from tgcloud.domain.actors import current_user
from tgcloud.domain.errors import (
    needs_review,
    safe_failure,
)
from tgcloud.domain.states import FAILED_STATES, STATE_LABELS
from tgcloud.listening import account as listener_account
from tgcloud.monitoring.observations import (
    flow_summary,
    queue_summary,
    recent_events,
    schedule_summary,
)
from tgcloud.monitoring.progress import dashboard_rates, sample_rate, traffic_summary
from tgcloud.monitoring.watchdog import timing_summary

ORPHAN_CLEANUP_LIMIT = 100
ORPHAN_CLEANUP_TTL_SECONDS = 5 * 60
TASK_ACTION_TTL_SECONDS = 5 * 60
QUEUE_PAGE_SIZE = 5
MAX_QUEUE_PAGE = 10_000
TERMINAL_TASK_STATES = {"completed", "confirmed", "cancelled"}
BOT_MENU_COMMANDS = (
    ("status", "查看系统状态"),
    ("queue", "查看最近任务"),
    ("pause", "暂停任务调度"),
    ("resume", "恢复任务调度"),
    ("doctor", "运行系统诊断"),
    ("orphans", "检查临时文件"),
    ("help", "查看使用帮助"),
)

def state_label(state: str, destination_label: str = "CloudDrive2") -> str:
    # Keep the persisted legacy state distinct for recovery compatibility, but
    # do not expose the retired manual-confirmation workflow in normal Bot UI.
    if state == "confirmed":
        state = "completed"
    return STATE_LABELS.get(state, state).format(destination=destination_label)

def format_bytes(value: float) -> str:
    size = float(value)
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if size < 1024 or unit == "TB":
            return f"{size:.2f}{unit}"
        size /= 1024
    return f"{size:.2f}TB"

def format_rate(value: float | None) -> str:
    return "--" if value is None else "0B/s" if value <= 0 else f"{format_bytes(value)}/s"

def format_dashboard_bytes(value: float | None) -> str:
    if value is None:
        return "--"
    size = max(0.0, float(value))
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if size < 1024 or unit == "TB":
            return f"{size:.0f} {unit}" if unit == "B" else f"{size:.2f} {unit}"
        size /= 1024
    return f"{size:.2f} TB"

def format_dashboard_rate(value: float | None) -> str:
    return "--" if value is None else f"{format_dashboard_bytes(value)}/s"

def format_countdown(seconds: float) -> str:
    remaining = max(1, int(seconds + 0.999))
    if remaining < 60:
        return f"{remaining} 秒"
    minutes, secs = divmod(remaining, 60)
    return f"{minutes} 分 {secs} 秒" if secs else f"{minutes} 分钟"

def _map_persisted_wait_reason(reason: str) -> str:
    if reason == "等待个人并发额度":
        return "等待个人额度恢复"
    if reason == "等待本地临时空间额度" or "等待真实磁盘空间" in reason:
        return "磁盘空间不足，等待释放"
    if reason == "流式任务等待共享上传窗口":
        return "等待上传位置"
    return reason

def truncate_display(text: str, max_width: int = 32) -> str:
    """Truncate a Telegram label by approximate rendered character width."""
    if max_width < 2:
        raise ValueError("max_width 必须至少为 2")
    current = 0
    result: list[str] = []
    for index, char in enumerate(text):
        width = 0 if unicodedata.combining(char) else (
            2 if unicodedata.east_asian_width(char) in {"W", "F"} else 1
        )
        if current + width > max_width or (
            index < len(text) - 1 and current + width >= max_width
        ):
            return "".join(result) + "…"
        result.append(char)
        current += width
    return "".join(result)


def truncate_filename(name: str, max_width: int = 32) -> str:
    """Truncate long file names for compact lists while preserving short extensions."""
    suffix = Path(name).suffix
    if not suffix or len(suffix) > 8 or len(suffix) >= len(name):
        return truncate_display(name, max_width)
    suffix_width = sum(
        2 if unicodedata.east_asian_width(c) in {"W", "F"} else 1
        for c in suffix
    )
    if suffix_width + 4 >= max_width:
        return truncate_display(name, max_width)
    stem = name[: -len(suffix)]
    truncated_stem = truncate_display(stem, max_width - suffix_width)
    if truncated_stem == stem:
        return name
    return truncated_stem + suffix

class TaskViews:
    @staticmethod
    def _format_help(*, admin: bool = True) -> str:
        text = (
            "TGCloud 使用帮助\n\n"
            "提交文件：直接发送或转发视频、文档等文件\n"
            "状态查看：/status、/queue [页码]\n"
            "任务查看：/task <编号>\n"
            "个人配额：/quota\n"
            "进度跟踪：/watch <编号>\n"
            "失败重试：/retry <编号|all>\n"
            "失效清理：/retry clean（需确认）\n"
            "重新转存：/restart <编号>（已取消任务，需确认）\n"
            "冲突恢复：/recover <编号>（保留原文件，换名重传，需确认）\n"
            "任务搜索：/search <文件名>；/tasks <状态> [最后编号]\n"
            "取消任务：/cancel <编号>\n"
            "流式传输：/stream <编号>\n"
            "调度控制：/pause、/resume\n"
            "运行诊断：/doctor\n"
            "临时巡检：/orphans\n"
            "快捷菜单：使用输入框左侧原生命令菜单"
        )
        if not admin:
            text = "\n".join(line for line in text.splitlines() if not line.startswith(("调度控制", "运行诊断", "临时巡检")))
            text += "\n家庭成员：仅管理自己的任务，文件保存到共同目录。"
        return text

    @staticmethod
    def _home_buttons(*, admin: bool = True) -> list[list[Any]]:
        return [
            [
                Button.inline("📋", data=b"queue:1"),
                *([Button.inline("🖥", data=b"vps_resources")] if admin else []),
                Button.inline("🔄", data=b"refresh:home"),
            ],
            [Button.inline("转存设置", data=b"menu:transfer"),
             *([Button.inline("监听管理", data=b"menu:listen")] if admin else [])],
        ]

    @staticmethod
    def _vps_resource_buttons() -> list[list[Any]]:
        return [
            [
                Button.inline("🔄", data=b"refresh:vps_resources"),
                Button.inline("↩️", data=b"menu:home"),
            ]
        ]

    @staticmethod
    def _secondary_buttons(refresh_data: bytes) -> list[list[Any]]:
        return [
            [
                Button.inline("刷新页面", data=refresh_data),
                Button.inline("返回菜单", data=b"menu:home"),
            ]
        ]

    def _task_buttons(
        self,
        task: dict[str, Any] | None,
        *,
        back_label: str = "最近任务",
        back_data: bytes = b"queue:1",
        page: int = 1,
        refresh_data: bytes | None = None,
    ) -> list[list[Any]]:
        if task is None:
            return [[Button.inline(back_label, data=back_data), Button.inline("返回菜单", data=b"menu:home")]]
        task_id = int(task["id"])
        state = str(task.get("state") or "")
        view_data = refresh_data or f"task:view:{task_id}:{page}".encode()
        rows: list[list[Any]] = [
            [
                Button.inline("刷新状态", data=view_data),
                Button.inline(back_label, data=back_data),
            ]
        ]
        actions: list[Any] = []
        now = time.time()
        local_complete = bool(callable(getattr(self, "_local_complete", None)) and self._local_complete(task))
        is_pinned = bool(callable(getattr(self.db, "is_retained_pinned", None)) and self.db.is_retained_pinned(task_id))

        if state == "cancelled":
            actions.append(Button.inline("重新转存", data=f"task:restart:{task_id}:{page}".encode()))
        elif needs_review(task):
            actions.append(Button.inline("换名重传", data=f"task:recover:{task_id}:{page}".encode()))
        elif state == "download_failed":
            actions.append(Button.inline("重新下载", data=f"task:retry:{task_id}:{page}".encode()))
        elif state in {"upload_failed_retained", "verification_failed_retained"}:
            if local_complete:
                actions.append(Button.inline("重新上传", data=f"task:retry:{task_id}:{page}".encode()))
                can_retry_now = (
                    float(task.get("next_retry_at") or 0) > now
                    and not is_pinned
                    and hasattr(self, "destination_healthy")
                    and hasattr(self, "destination_last_checked")
                    and self._destination_ready()
                )
                if can_retry_now:
                    actions.append(Button.inline("立即重试", data=f"task:retry:{task_id}:{page}".encode()))
                retain_action = (
                    Button.inline("取消永久保留", data=f"task:unpin:{task_id}:{page}".encode())
                    if is_pinned
                    else Button.inline("永久保留", data=f"task:pin:{task_id}:{page}".encode())
                )
                rows.append(actions)
                actions = [
                    retain_action,
                    Button.inline("放弃本地副本", data=f"task:discard:{task_id}:{page}".encode()),
                ]
            else:
                actions.append(Button.inline("重新转存", data=f"task:retry:{task_id}:{page}".encode()))
        elif state == "upload_failed_released":
            actions.append(Button.inline("重新转存", data=f"task:retry:{task_id}:{page}".encode()))
        elif (
            state == "queued"
            and float(task.get("next_retry_at") or 0) > now
            and task.get("failure_kind") != "rate_limited"
            and not task.get("cancel_requested")
        ):
            actions.append(Button.inline("立即重试", data=f"task:retry_now:{task_id}:{page}".encode()))
        elif task.get("cancel_requested"):
            actions.append(Button.inline("重新转存", data=f"task:retry:{task_id}:{page}".encode()))

        if (
            state in {"queued", "download_failed"}
            and not task.get("local_path")
            and task.get("transfer_mode") != "stream"
            and not task.get("cancel_requested")
        ):
            actions.append(Button.inline("切换流式", data=f"task:stream:{task_id}:{page}".encode()))
        if actions:
            rows.append(actions)
        if not needs_review(task) and state not in {
            "completed",
            "confirmed",
            "cleanup_pending",
            "retained_cleanup_pending",
            "cancelled",
        }:
            rows.append([Button.inline("取消任务", data=f"task:cancel:{task_id}:{page}".encode())])
        rows.append([Button.inline("返回菜单", data=b"menu:home")])
        return rows

    def _format_operation_result(
        self,
        *,
        status: str,
        operation: str,
        note: str,
        task: dict[str, Any] | None = None,
    ) -> str:
        lines = ["操作结果", "", f"执行状态：{status}"]
        if task is not None:
            lines.extend(
                (
                    f"任务编号：#{task['id']}",
                    f"执行操作：{operation}",
                    f"当前状态：{self._state_label(task['state'])}",
                )
            )
        else:
            lines.append(f"执行操作：{operation}")
        lines.append(f"后续说明：{note}")
        return "\n".join(lines)

    def _state_label(self, state: str) -> str:
        return state_label(
            state, getattr(self.settings, "destination_label", "CloudDrive2")
        )

    def _queue_buttons(
        self, page: int, tasks: list[dict[str, Any]], has_next: bool
    ) -> list[list[Any]]:
        task_buttons = [
            Button.inline(
                f"#{task['id']} {truncate_filename(str(task['file_name']), 18)}",
                data=f"task:view:{task['id']}:{page}".encode(),
            )
            for task in tasks
        ]
        rows = [task_buttons[index:index + 2] for index in range(0, len(task_buttons), 2)]
        navigation: list[Any] = []
        if page > 1 and (tasks or page > 1):
            navigation.append(Button.inline("上一页", data=f"queue:{page - 1}".encode()))
        if has_next and tasks:
            navigation.append(Button.inline("下一页", data=f"queue:{page + 1}".encode()))
        if navigation:
            rows.append(navigation)
        rows.append([Button.inline("↩️", data=b"menu:home")])
        return rows

    def _scan_summary(self) -> str:
        scan = getattr(self, "_last_staging_scan", None)
        if scan is None:
            return ""
        return (f"扫描范围：配置目标目录第一层；已检查 {scan.checked} 项，"
                f"发现 {scan.found} 项临时文件；{'完整' if scan.complete else '未完成'}\n")

    def _effective_wait_reason(self, task: dict[str, Any]) -> str:
        state = str(task.get("state") or "")
        if state not in {"queued", "downloaded", "waiting_upload", "upload_failed_retained"}:
            return str(task.get("wait_reason") or "")
        now = time.time()
        next_retry = float(task.get("next_retry_at") or 0)
        persisted = str(task.get("wait_reason") or "")
        is_pinned = bool(callable(getattr(self.db, "is_retained_pinned", None)) and self.db.is_retained_pinned(int(task["id"])))
        if is_pinned and state == "upload_failed_retained":
            return "已永久保留本地副本，不再自动清理"
        if next_retry > now:
            countdown = format_countdown(next_retry - now)
            if task.get("failure_kind") == "rate_limited" or "限流" in persisted:
                return f"Telegram 限流，剩余 {countdown}"
            return f"等待重试，剩余 {countdown}"
        if state == "queued" and task.get("read_identity", "bot") != "bot":
            cooldown = float(listener_account.state(self.db).get("cooldown_until") or 0)
            if cooldown > now:
                return f"Telegram 限流，剩余 {format_countdown(cooldown - now)}"
        is_paused = callable(getattr(self.db, "is_paused", None)) and self.db.is_paused()
        if is_paused and state in {"queued", "waiting_upload", "downloaded"}:
            return "任务调度已暂停"
        if (
            state in {"queued", "waiting_upload", "downloaded"}
            and hasattr(self, "destination_healthy")
            and hasattr(self, "destination_last_checked")
            and not self._destination_ready()
        ):
            if getattr(self, "destination_failure_kind", "") == "rate_limited":
                left = float(getattr(self, "_destination_next_probe_at", 0.0) or 0.0) - time.monotonic()
                if left > 0:
                    return f"等待存储网关冷却（剩余 {format_countdown(left)}）"
            return "等待存储网关恢复"
        snap = getattr(self, "snapshot", None)
        if snap is not None and state == "queued":
            hard_mem = getattr(self.settings, "memory_hard_min_bytes", 0) or 0
            min_free = getattr(self.settings, "min_free_disk_bytes", 0) or 0
            if snap.memory_available < hard_mem:
                return "可用内存不足，等待恢复"
            if snap.disk_free <= min_free or any(free <= min_free for _, free in (snap.filesystems or ())):
                return "磁盘空间不足，等待释放"
        if state == "queued" and task.get("source_id"):
            listener = getattr(self, "listener", None)
            seconds = int(max(0, (float(getattr(listener, "chunk_until", 0.0) or 0.0) - time.time()) + 0.999))
            if seconds > 0 and persisted.startswith(("监听分块等待", "监听下载限速")):
                return f"监听分块等待，剩余 {seconds} 秒"
            if persisted.startswith("监听分块等待"):
                persisted = ""
            if (
                listener
                and getattr(listener, "inbox", None) is not None
                and persisted.startswith("已登记，等待进入")
            ):
                soft, _ = listener.inbox.limits()
                if self.db.count_states(("queued",), listener_only=True) <= soft:
                    persisted = ""
        if persisted:
            return _map_persisted_wait_reason(persisted)
        if (
            state == "queued"
            and hasattr(self, "download_window")
            and len(getattr(self, "download_tasks", {})) >= int(self.download_window.value)
        ):
            return "等待下载位置"
        if state in {"waiting_upload", "downloaded"} and hasattr(self, "upload_window"):
            streams = self._stream_count() if callable(getattr(self, "_stream_count", None)) else 0
            if len(getattr(self, "upload_tasks", {})) + streams >= int(self.upload_window.value):
                return "等待上传位置"
        return ""

    def _format_queue_task(self, task: dict[str, Any]) -> str:
        label = self._state_label(task["state"])
        if task.get("transfer_mode") == "stream" and task["state"] in FAILED_STATES:
            label = "流式传输失败"
        text = (
            f"任务编号：#{task['id']}｜{label}｜{format_bytes(task['file_size'])}\n"
            f"文件名称：{truncate_filename(str(task['file_name']))}"
        )
        progress = getattr(self, "_progress", {}).get(int(task["id"]))
        if progress and task["state"] in {"downloading", "uploading", "streaming"}:
            speed = sample_rate(progress)
            percent = min(100, 100 * progress["bytes"] / max(1, task["file_size"]))
            text += f"\n传输进度：{percent:.1f}%｜{format_rate(speed)}"
        else:
            reason = self._effective_wait_reason(task)
            if reason:
                text += f"\n等待原因：{truncate_display(reason)}"
        return text

    def _format_task(self, task: dict[str, Any], verbose: bool = False) -> str:
        label = self._state_label(task["state"])
        if task.get("transfer_mode") == "stream" and task["state"] in FAILED_STATES:
            label = "流式传输失败；无完整本地副本，远端路径记录已保留"
        text = (
            "任务详情\n\n"
            f"任务编号：#{task['id']}\n"
            f"文件名称：{task['file_name']}\n"
            f"文件大小：{format_bytes(task['file_size'])}\n"
            f"当前状态：{label}"
        )
        listener = getattr(self, "listener", None)
        if listener and hasattr(listener, "wait_summary"):
            wait_summary = listener.wait_summary(task_id=task["id"])
            if wait_summary:
                text += "\n" + wait_summary
        reason = self._effective_wait_reason(task)
        error = task.get("error")
        if reason:
            text += f"\n等待原因：{reason}"
        if error:
            text += f"\n失败原因：{safe_failure(str(error))}"
        local_complete = bool(callable(getattr(self, "_local_complete", None)) and self._local_complete(task))
        if (
            task["state"] in {"upload_failed_retained", "verification_failed_retained"}
            and not needs_review(task)
            and local_complete
        ):
            text += "\n本地说明：本地文件已保留，无需重新下载。"
            if callable(getattr(self.db, "is_retained_pinned", None)) and self.db.is_retained_pinned(int(task["id"])):
                text += "\n保留策略：已永久保留（不自动清理）"
        text += (
            "\n传输模式：流式传输（不占用本地任务额度）"
            if task.get("transfer_mode") == "stream"
            else "\n传输模式：普通落盘"
        )
        progress = getattr(self, "_progress", {}).get(int(task["id"]))
        if progress and task["state"] in {"downloading", "uploading", "streaming"}:
            speed = sample_rate(progress)
            percent = min(100, 100 * progress["bytes"] / max(1, task["file_size"]))
            text += (
                f"\n传输进度：{percent:.1f}%｜{format_rate(speed)}"
                f"\n已经耗时：{int(time.monotonic() - progress['started'])} 秒"
            )
        if verbose:
            timing = timing_summary(self, int(task["id"]))
            if timing:
                text += "\n" + timing
            monitoring = getattr(self.db, "monitoring", None)
            if monitoring is not None:
                text += monitoring.recovery_summary(int(task["id"]), float(task.get("created_at") or 0))
            original = task.get("original_file_name")
            if original and original != task["file_name"]:
                text += f"\n原文件名称：{original}"
            method = task.get("verification_method")
            verified = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(task["verified_at"])) if task.get("verified_at") else "无记录"
            text += (f"\n本地副本：{'完整，已保留' if self._local_complete(task) else '无完整本地副本'}"
                     f"\n验证等级：{'远端大小已验证（非内容哈希）' if method == 'size' else '尚无验证记录'}"
                     f"\n验证时间：{verified}"
                     + ("\n远端状态：需要核对；可换名重传，原文件保持不变" if needs_review(task) else ""))
            text += (
                f"\n已经下载：{format_bytes(task['downloaded_bytes'])}"
                f"\n重试次数：下载 {task['download_retries']}，上传 {task['upload_retries']}"
            )
            if task.get("remote_path"):
                text += f"\n远端路径：{task['remote_path']}"
            if hasattr(self.db, "events"):
                history = self.db.events(int(task["id"]), limit=4)
                if history:
                    if task["state"] in FAILED_STATES:
                        previous = next(
                            (row["old_state"] for row in history
                             if row["new_state"] == task["state"] and row["old_state"] != task["state"]),
                            None,
                        )
                        phase = {
                            "waiting_upload": "上传前检查",
                            "uploading": "上传写入",
                            "verifying": "远端大小校验",
                            "finalizing": "改名或改名后复验",
                            "cleanup_pending": "已接收文件复核或清理",
                            "streaming": "流式传输",
                            "reserved": "下载前检查",
                            "downloading": "Telegram 下载",
                        }.get(previous)
                        if phase:
                            text += "\n失败阶段：" + phase
                    text += "\n状态记录：" + " → ".join(
                        self._state_label(row["new_state"])
                        for row in reversed(history)
                    )
        return text

    @staticmethod
    def _dashboard_time() -> str:
        return time.strftime("%H:%M:%S", time.localtime())

    def _runtime_status_line(self) -> str:
        destination = getattr(self.settings, "destination_label", "CloudDrive2")
        if self.snapshot is None or not self.destination_last_checked:
            return f"🟡 状态检查中 · {destination}"
        if not self._sample_fresh():
            return f"🔴 资源状态异常 · {destination}"
        if not self._destination_ready():
            kind = getattr(self, "destination_failure_kind", "")
            if kind == "rate_limited":
                left = float(getattr(self, "_destination_next_probe_at", 0.0) or 0.0) - time.monotonic()
                if left > 0:
                    return f"🟡 网关冷却中（剩余 {format_countdown(left)}） · {destination}"
                return f"🔴 WebDAV 限流异常 · {destination}"
            if kind == "unauthorized":
                return f"🔴 WebDAV 认证异常 · {destination}"
            if kind == "permission":
                return f"🔴 WebDAV 权限异常 · {destination}"
            return f"🔴 存储连接异常 · {destination}"
        if self.db.is_paused():
            monitoring = getattr(self.db, "monitoring", None)
            if getattr(self, "gateway_guard", None) and monitoring is not None and monitoring.gateway_state().get("reason"):
                return f"🟡 网关保护暂停 · {destination}"
            return f"🟡 调度已暂停 · {destination}"
        hard_mem = getattr(self.settings, "memory_hard_min_bytes", 0) or 0
        min_free = getattr(self.settings, "min_free_disk_bytes", 0) or 0
        if self.snapshot.memory_available < hard_mem:
            return f"🔴 内存保护触发 · {destination}"
        if self.snapshot.disk_free <= min_free or any(
            free <= min_free for _, free in (self.snapshot.filesystems or ())
        ):
            return f"🔴 磁盘空间不足 · {destination}"
        return f"🟢 正常运行 · {destination}"

    def _format_status(self) -> str:
        actor = current_user(self.settings.allowed_user_id)
        member = actor != self.settings.allowed_user_id
        if member:
            counts = self.db.counts(sender_id=actor)
            downloading = counts.get("downloading", 0)
            uploading = sum(counts.get(s, 0) for s in ("uploading", "streaming", "verifying", "finalizing", "cleanup_pending"))
            failed = self.db.weekly_failed_count(sender_id=actor)
            download_rate, upload_rate = dashboard_rates(self, counts, sender_id=actor)
            network_rate = (download_rate + upload_rate) if download_rate is not None and upload_rate is not None else None
        else:
            counts = self.db.counts()
            downloading = len(self.download_tasks)
            uploading = len(self.upload_tasks) + self._stream_count()
            failed = self.db.weekly_failed_count()
            download_rate, upload_rate = dashboard_rates(self, counts)
            network_rate = self.snapshot.network_bytes_per_second if self._sample_fresh() else None
        queued = counts.get("queued", 0)
        return (
            "☁️ **TGCloud**\n"
            f"{self._runtime_status_line()}\n\n"
            "📋 **任务**\n"
            f"⏳ {queued}　⬇️ {downloading}　⬆️ {uploading}　❌ {failed}\n\n"
            "📊 **实时状态**\n"
            f"⬇️ {format_dashboard_rate(download_rate)}\n"
            f"⬆️ {format_dashboard_rate(upload_rate)}\n"
            f"🌐 {format_dashboard_rate(network_rate)}\n\n"
            f"🕐 更新于 {self._dashboard_time()}"
        )

    def _listener_resources(self, *, details: bool = False) -> str:
        listener = getattr(self, "listener", None)
        if not getattr(listener, "inbox", None):
            return ""
        state = listener_account.state(self.db)
        if not state.get("enabled"):
            return ""
        window = self.download_window.value
        cap = min(listener.download_backoff.cap or window, window)
        now = time.time()
        cooldown = int(max(0, (float(state.get("cooldown_until", 0) or 0) - now) + 0.999))
        wait = int(max(0, (float(getattr(listener, "chunk_until", 0.0) or 0.0) - now) + 0.999))
        if not details:
            if cooldown > 0:
                return "监听账号冷却中"
            if wait > 0 or cap < window:
                return "Telegram 下载限速中"
            return ""
        rate, count, seconds = listener.download_backoff.recent()
        soft, hard = listener.inbox.limits()
        last_trial = getattr(listener.download_backoff, "last_trial", None)
        trial = (
            f"上次试探：{last_trial[0]}→{last_trial[0] + 1} 路，"
            f"{format_rate(last_trial[1])}→{format_rate(last_trial[2])}（{last_trial[3]}）\n"
            if last_trial
            else ""
        )
        return (
            f"监听窗口 {cap} · 调度 {soft} / 接收 {hard}\n"
            + trial
            + f"近 5 分钟监听等待占比 {listener.download_backoff.wait_share():.0%}（重叠只计一次）\n"
            + (f"监听账号冷却剩余 {cooldown} 秒\n" if cooldown > 0 else "")
            + (f"分块等待剩余 {wait} 秒\n" if wait > 0 else "")
            + f"近 60 秒监听均速 {format_rate(rate)} · 分块等待 {count} 次，合计请求 {seconds} 秒（可重叠）\n"
        )

    def _resource_details(self) -> str:
        try:
            queued = self.db.count_states(("queued",)) if hasattr(self.db, "count_states") else 0
            return (
                f"排队 {queued} · 下载 {len(self.download_tasks)} · 上传 {len(self.upload_tasks)}\n"
                f"{queue_summary(self)}\n"
                f"{schedule_summary(self)}"
                f"{traffic_summary(self)}"
                f"{flow_summary(self)}\n"
            )
        except Exception:
            self.log.exception("读取 TGCloud 资源详情失败")
            return "暂存与队列详情暂不可用\n"

    def _format_vps_resources(self) -> str:
        snapshot = getattr(self, "_dashboard_resource_snapshot", self.snapshot)
        cpu = f"{snapshot.cpu_percent:.1f}%" if snapshot else "--"
        memory = (
            f"{format_dashboard_bytes(snapshot.memory_available)} 可用"
            if snapshot
            else "--"
        )
        disk = (
            f"{format_dashboard_bytes(snapshot.disk_free)} 可用"
            if snapshot
            else "--"
        )
        try:
            used = self.db.used_local_bytes() / 1024**3
            budget = self.settings.local_budget_bytes / 1024**3
            local = f"{used:.2f} / {budget:.2f} GB"
        except Exception:
            local = "--"
            self.log.exception("读取 TGCloud 本地额度失败")
        alert = ""
        if snapshot is not None:
            hard_mem = getattr(self.settings, "memory_hard_min_bytes", 0) or 0
            min_free = getattr(self.settings, "min_free_disk_bytes", 0) or 0
            if snapshot.disk_free <= min_free or any(free <= min_free for _, free in (snapshot.filesystems or ())):
                alert = "磁盘空间不足"
            elif snapshot.memory_available < hard_mem:
                alert = "可用内存不足"
            elif self.db.is_paused():
                alert = "调度已暂停"
            elif hasattr(self, "destination_healthy") and getattr(self, "destination_healthy", None) is False:
                alert = "WebDAV 暂未就绪"
            elif getattr(self, "_resource_pause_reason", "") and not str(self._resource_pause_reason).startswith("等待下载并发窗口"):
                alert = str(self._resource_pause_reason)
            else:
                alert = self._listener_resources()
        warning = f"⚠️ {alert}\n" if alert else ""
        return (
            "🖥 **VPS 资源**\n\n"
            f"CPU　{cpu}\n"
            f"内存　{memory}\n"
            f"磁盘　{disk}\n"
            f"本地　{local}\n"
            f"{warning}\n"
            f"🕐 更新于 {self._dashboard_time()}"
        )

    def _format_doctor(self) -> str:
        checked = self.destination_last_checked
        age = f"{max(0, int(time.time() - checked))} 秒前" if checked else "尚未完成"
        kind = getattr(self, "destination_failure_kind", "")
        label = {"rate_limited": "限流等待（HTTP 429）", "unauthorized": "凭据需核对（HTTP 401）"}.get(
            kind, "只读探测通过" if self._destination_ready() else "未就绪"
        )
        remaining = max(0, int(getattr(self, "_destination_next_probe_at", 0) - time.monotonic() + 0.999))
        timestamp = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(checked)) if checked else "尚未完成"
        probe_details = (
            f"网关探测：{label}\n探测时间：{timestamp}（VPS 本地时间）\n"
            + (f"下次探测：约 {remaining} 秒后；刷新不会绕过冷却\n" if remaining else "下次探测：可执行；等待后台检查或主动刷新\n")
            + ("冷却结束不代表服务端已经解除限流。\n" if kind == "rate_limited" else "")
        )
        auth = recent_events(self).get("destination_authentication")
        if auth:
            minutes = max(0, int((time.time() - auth["last_at"]) / 60))
            status = "当前目录探测通过" if self._destination_ready() else "当前未就绪，请核对最新探测"
            probe_details += f"上次 WebDAV 认证异常：{minutes} 分钟前 · {status}\n"
        return (
            "运行诊断\n\n"
            f"资源采样：{'正常' if self._sample_fresh() else '过期或未就绪，停止放行'}\n"
            f"检查时间：{age}\n"
            f"目的目录：{'可以访问（只读检查）' if self._destination_ready() else '未就绪或检查已过期'}\n"
            f"检查说明：{self.destination_error or '目录探测通过，不代表可写'}\n"
            f"{probe_details}"
            f"{self._resource_details()}"
            f"并发窗口：下载 {self.download_window.value}，上传 {self.upload_window.value}\n"
            f"{self._listener_resources(details=True)}"
            f"队列状态：{'用户暂停' if self.db.is_paused() else '调度启用'}\n"
            f"资源保护：{getattr(self, '_resource_pause_reason', '') or '无额外阻塞'}\n"
            "写入验收：请在宿主机执行 tgcloud（选 WebDAV 验收）\n"
            "敏感信息：不会在诊断结果中显示"
        )
