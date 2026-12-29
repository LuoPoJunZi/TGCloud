"""Single-task progress message merging and batch completion summary helpers."""
from __future__ import annotations

import secrets
import time
from collections import OrderedDict
from collections.abc import Sequence
from typing import Any

from telethon import Button
from telethon.errors import MessageNotModifiedError

from tgcloud.domain.errors import needs_review, safe_failure
from tgcloud.domain.states import FAILED_STATES
from tgcloud.monitoring.progress import sample_rate
from tgcloud.persistence.plans import Plans
from tgcloud.telegram.views import (
    format_bytes,
    format_rate,
    state_label,
    truncate_filename,
)

BATCH_MAX_ITEMS = 64
BATCH_MAX_TASKS = 100
BATCH_TTL_SECONDS = 24 * 3600
BATCH_PAGE_SIZE = 6
TERMINAL_OR_FAILED = {"completed", "confirmed", "cancelled", *FAILED_STATES}
RETRYABLE_STATES = set(FAILED_STATES)


def _wait_reason_text(owner: Any, task: dict[str, Any]) -> str:
    resolver = getattr(owner, "_effective_wait_reason", None)
    if callable(resolver):
        return str(resolver(task) or "")
    return str(task.get("wait_reason") or "")


def _stage_percent_and_rate(
    owner: Any, task: dict[str, Any], stage: str
) -> tuple[float, str]:
    file_size = max(1, int(task.get("file_size") or 0))
    progress = getattr(owner, "_progress", {}).get(int(task["id"]))
    if progress and progress.get("stage") == stage:
        percent = min(100.0, 100.0 * float(progress.get("bytes") or 0) / file_size)
        rate = format_rate(sample_rate(progress))
        return percent, rate
    done_field = "downloaded_bytes" if stage in {"download", "stream"} else "uploaded_bytes"
    percent = min(100.0, 100.0 * float(task.get(done_field) or 0) / file_size)
    return percent, "--"


def format_watch_card(owner: Any, task: dict[str, Any]) -> str:
    """Format a compact single-message status card suitable for in-place edits."""
    task_id = int(task["id"])
    state = str(task.get("state") or "")
    file_name = str(task.get("file_name") or "")
    size_text = format_bytes(int(task.get("file_size") or 0))
    label = getattr(getattr(owner, "settings", None), "destination_label", "CloudDrive2")

    if state in {"queued", "reserved"}:
        lines = [
            "⏳ 已加入队列",
            "",
            f"#{task_id} {file_name}",
            f"大小：{size_text}",
        ]
        reason = _wait_reason_text(owner, task)
        if reason:
            lines.append(f"状态：{reason}")
        return "\n".join(lines)

    if state in {"downloading", "streaming"}:
        stage = "stream" if state == "streaming" else "download"
        percent, rate = _stage_percent_and_rate(owner, task, stage)
        heading = "🌊 正在流式转存" if state == "streaming" else "⬇️ 正在下载"
        return "\n".join([
            heading,
            "",
            f"#{task_id} {file_name}",
            f"进度：{percent:.1f}%",
            f"速度：{rate}",
        ])

    if state in {"downloaded", "waiting_upload"}:
        lines = [
            "⏳ 等待上传",
            "",
            f"#{task_id} {file_name}",
            f"大小：{size_text}",
        ]
        reason = _wait_reason_text(owner, task)
        if reason:
            lines.append(f"状态：{reason}")
        return "\n".join(lines)

    if state in {"uploading", "verifying", "finalizing", "cleanup_pending"}:
        headings = {
            "uploading": "⬆️ 正在上传",
            "verifying": "🔍 正在校验远端文件",
            "finalizing": "📝 正在生成正式文件名",
            "cleanup_pending": "🧹 远端已接收，正在清理本地副本",
        }
        lines = [headings[state], "", f"#{task_id} {file_name}"]
        if state == "uploading":
            percent, rate = _stage_percent_and_rate(owner, task, "upload")
            lines.extend((f"进度：{percent:.1f}%", f"速度：{rate}"))
        else:
            lines.append(f"大小：{size_text}")
        return "\n".join(lines)

    if state in {"completed", "confirmed"}:
        remote = str(task.get("remote_final_path") or task.get("remote_path") or "")
        directory = remote.rsplit("/", 1)[0] if "/" in remote else (str(task.get("target_directory") or "") or "默认目录")
        return "\n".join([
            "✅ 转存完成",
            "",
            f"#{task_id} {file_name}",
            f"大小：{size_text}",
            f"目录：{directory}",
            "",
            f"Bot 传输已完成（{label} 已接收），WebDAV 大小复验通过。",
        ])

    if state in FAILED_STATES:
        short_heading = {
            "download_failed": "❌ 下载失败",
            "upload_failed_retained": "❌ 上传失败",
            "verification_failed_retained": "❌ 校验失败",
            "upload_failed_released": "❌ 上传失败",
        }.get(state, f"❌ {state_label(state, label)}")
        lines = [short_heading, "", f"#{task_id} {file_name}"]
        error = str(task.get("error") or "")
        if error:
            lines.append(f"原因：{safe_failure(error)}")
        local_check = getattr(owner, "_local_complete", None)
        if (
            state in {"upload_failed_retained", "verification_failed_retained"}
            and not needs_review(task)
            and callable(local_check)
            and local_check(task)
        ):
            lines.append("")
            lines.append("本地文件已保留，无需重新下载。")
        return "\n".join(lines)

    return f"#{task_id} {file_name}\n状态：{state_label(state, label)}"


class BatchTracker:
    """Bounded in-memory tracker that merges completion notices for grouped transfers."""

    def __init__(self) -> None:
        self._batches: OrderedDict[str, dict[str, Any]] = OrderedDict()
        self._by_task: dict[int, str] = {}
        self._by_key: dict[str, str] = {}

    def _prune(self, now: float) -> None:
        expired = [
            bid
            for bid, item in self._batches.items()
            if now - item["created_at"] > BATCH_TTL_SECONDS
        ]
        for bid in expired:
            self._remove(bid)
        while len(self._batches) > BATCH_MAX_ITEMS:
            oldest, _ = next(iter(self._batches.items()))
            self._remove(oldest)

    def _remove(self, batch_id: str) -> None:
        batch = self._batches.pop(batch_id, None)
        if not batch:
            return
        self._by_key.pop(batch["key"], None)
        for tid in batch["task_ids"]:
            if self._by_task.get(tid) == batch_id:
                self._by_task.pop(tid, None)

    def register(
        self,
        *,
        actor: int,
        key: str,
        source_name: str,
        task_ids: Sequence[int],
        skipped: int = 0,
    ) -> str | None:
        now = time.monotonic()
        self._prune(now)
        unique_ids = list(dict.fromkeys(int(t) for t in task_ids if int(t) > 0))[:BATCH_MAX_TASKS]
        if not unique_ids:
            return None
        existing_id = self._by_key.get(key)
        if existing_id and existing_id in self._batches:
            batch = self._batches[existing_id]
            for tid in unique_ids:
                if tid not in batch["task_ids"] and len(batch["task_ids"]) < BATCH_MAX_TASKS:
                    batch["task_ids"].append(tid)
                    self._by_task[tid] = existing_id
            batch["skipped"] += max(0, int(skipped))
            batch["notified"] = False
            self._batches.move_to_end(existing_id)
            return existing_id
        batch_id = secrets.token_hex(4)
        while batch_id in self._batches:
            batch_id = secrets.token_hex(4)
        self._batches[batch_id] = {
            "id": batch_id,
            "actor": int(actor),
            "key": key,
            "source_name": source_name or "批量转存",
            "task_ids": unique_ids,
            "skipped": max(0, int(skipped)),
            "created_at": now,
            "notified": False,
        }
        self._by_key[key] = batch_id
        for tid in unique_ids:
            self._by_task[tid] = batch_id
        return batch_id

    def add_task(
        self,
        *,
        actor: int,
        key: str,
        source_name: str,
        task_id: int,
        skipped: int = 0,
    ) -> str | None:
        return self.register(
            actor=actor,
            key=key,
            source_name=source_name,
            task_ids=[task_id],
            skipped=skipped,
        )

    def get_batch(self, batch_id: str) -> dict[str, Any] | None:
        self._prune(time.monotonic())
        return self._batches.get(batch_id)

    def find_by_task(self, task_id: int) -> dict[str, Any] | None:
        self._prune(time.monotonic())
        batch_id = self._by_task.get(int(task_id))
        if not batch_id:
            return None
        batch = self._batches.get(batch_id)
        if not batch or len(batch["task_ids"]) < 2:
            return None
        return batch

    def mark_retry_round(self, batch_id: str) -> None:
        batch = self._batches.get(batch_id)
        if batch:
            batch["notified"] = False


def get_batch_tracker(owner: Any) -> BatchTracker:
    tracker = getattr(owner, "_batch_tracker", None)
    if not isinstance(tracker, BatchTracker):
        tracker = BatchTracker()
        owner._batch_tracker = tracker
    return tracker


def register_or_add_batch_task(
    owner: Any,
    *,
    actor: int,
    key: str,
    source_name: str,
    task_id: int,
    skipped: int = 0,
) -> str | None:
    return get_batch_tracker(owner).add_task(
        actor=actor,
        key=key,
        source_name=source_name,
        task_id=task_id,
        skipped=skipped,
    )


def register_batch(
    owner: Any,
    *,
    actor: int,
    key: str,
    source_name: str,
    task_ids: Sequence[int],
    skipped: int = 0,
) -> str | None:
    return get_batch_tracker(owner).register(
        actor=actor,
        key=key,
        source_name=source_name,
        task_ids=task_ids,
        skipped=skipped,
    )


def _batch_summary_content(
    owner: Any, batch: dict[str, Any], tasks: list[dict[str, Any]]
) -> tuple[str, list[list[Any]]]:
    succeeded = sum(1 for t in tasks if t["state"] in {"completed", "confirmed"})
    failed = sum(1 for t in tasks if t["state"] in FAILED_STATES)
    cancelled = sum(1 for t in tasks if t["state"] == "cancelled")
    skipped = int(batch.get("skipped") or 0) + cancelled
    total_bytes = sum(int(t.get("file_size") or 0) for t in tasks if t["state"] in {"completed", "confirmed"})
    heading = "✅ 批量转存完成" if failed == 0 else "⚠️ 批量转存完成（部分失败）"
    lines = [
        heading,
        "",
        f"来源：{batch['source_name']}",
        "",
        f"成功：{succeeded} 个",
        f"失败：{failed} 个",
        f"跳过：{skipped} 个",
        f"大小：{format_bytes(total_bytes)}",
    ]
    batch_id = batch["id"]
    row = [Button.inline("查看结果", data=f"batch:view:{batch_id}:1".encode())]
    if failed > 0:
        row.append(Button.inline("重试失败", data=f"batch:retry:{batch_id}".encode()))
    return "\n".join(lines), [row]


async def _send_batch_summary(
    owner: Any, actor: int, text: str, buttons: list[list[Any]]
) -> None:
    client = getattr(owner, "client", None)
    sender = getattr(client, "send_message", None)
    if callable(sender):
        try:
            await sender(actor, text, buttons=buttons, parse_mode=None)
            return
        except Exception as exc:  # noqa: BLE001 - fall back to _notify cleanly
            log = getattr(owner, "log", None)
            if log is not None:
                log.warning("发送批量转存汇总消息失败，回退常规通知：%s", exc)
    notify = getattr(owner, "_notify", None)
    if callable(notify):
        await notify(text)


async def _edit_watch_message(owner: Any, task: dict[str, Any], text: str) -> bool:
    task_id = int(task["id"])
    watches = getattr(owner, "_watch_messages", None)
    if not isinstance(watches, dict) or task_id not in watches:
        return False
    msg = watches[task_id]
    last_texts = getattr(owner, "_watch_last_text", None)
    if isinstance(last_texts, dict) and last_texts.get(task_id) == text:
        return True
    try:
        edited = await msg.edit(text)
    except MessageNotModifiedError:
        if isinstance(last_texts, dict):
            last_texts[task_id] = text
        return True
    except Exception:  # noqa: BLE001 - fall back to plain notification when edit fails
        if watches.get(task_id) is msg:
            watches.pop(task_id, None)
            if isinstance(last_texts, dict):
                last_texts.pop(task_id, None)
        return False
    if watches.get(task_id) is msg:
        if edited is not None:
            watches[task_id] = edited
        if isinstance(last_texts, dict):
            last_texts[task_id] = text
    return True


def _drop_watch(owner: Any, task_id: int) -> None:
    watches = getattr(owner, "_watch_messages", None)
    if isinstance(watches, dict):
        watches.pop(task_id, None)
    last_texts = getattr(owner, "_watch_last_text", None)
    if isinstance(last_texts, dict):
        last_texts.pop(task_id, None)


def _completion_notice_enabled(owner: Any, task: dict[str, Any]) -> bool:
    try:
        admin_id = owner.settings.allowed_user_id
        actor = int(task.get("sender_id") or admin_id)
        options = Plans(owner.db, admin_id).notice_options(actor)
        key = "manual" if task.get("read_identity", "bot") == "bot" else "listener"
        return bool(options.get(key, True))
    except Exception:  # noqa: BLE001 - minimal test doubles may omit Plans tables
        return True


async def notify_or_update_task(
    owner: Any, task_id: int, stage: str, fallback_text: str
) -> None:
    """Update a tracked single-task card or aggregate into its batch completion card."""
    task = owner.db.get(task_id)
    tracker = get_batch_tracker(owner)
    batch = tracker.find_by_task(task_id)
    is_terminal = stage in {"completed", "failed"}
    silent = False
    if task is not None and stage in {"downloaded", "completed"} and not task.get("error"):
        silent = not _completion_notice_enabled(owner, task)

    if batch is not None:
        if task is not None:
            card_text = format_watch_card(owner, task)
            await _edit_watch_message(owner, task, card_text)
        if not is_terminal:
            return
        _drop_watch(owner, task_id)
        if batch["notified"]:
            return
        tasks = [row for tid in batch["task_ids"] if (row := owner.db.get(tid)) is not None]
        if tasks and all(t["state"] in TERMINAL_OR_FAILED for t in tasks):
            batch["notified"] = True
            failed = sum(1 for t in tasks if t["state"] in FAILED_STATES)
            if (
                failed == 0
                and all(t.get("read_identity", "bot") != "bot" for t in tasks)
                and not _completion_notice_enabled(owner, tasks[0])
            ):
                return
            summary_text, summary_buttons = _batch_summary_content(owner, batch, tasks)
            await _send_batch_summary(owner, batch["actor"], summary_text, summary_buttons)
        return

    if task is not None:
        watches = getattr(owner, "_watch_messages", None)
        if isinstance(watches, dict) and task_id in watches:
            card_text = format_watch_card(owner, task)
            edited = await _edit_watch_message(owner, task, card_text)
            if is_terminal:
                _drop_watch(owner, task_id)
            if edited:
                return

    if silent:
        return
    await owner._notify(fallback_text)


def render_batch_page(
    owner: Any, actor: int, batch_id: str, page: int = 1
) -> tuple[str, list[list[Any]]]:
    """Render paginated task list for a batch completion summary."""
    tracker = get_batch_tracker(owner)
    batch = tracker.get_batch(batch_id)
    if not batch or batch["actor"] != actor:
        return (
            "该批量转存汇总已过期或不存在，请查看最近任务列表。",
            [[Button.inline("最近任务", data=b"queue:1"), Button.inline("🔄 刷新菜单", data=b"refresh:home")]],
        )
    tasks = [row for tid in batch["task_ids"] if (row := owner.db.get(tid)) is not None]
    total = len(tasks)
    pages = max(1, (total + BATCH_PAGE_SIZE - 1) // BATCH_PAGE_SIZE)
    current = max(1, min(page, pages))
    start = (current - 1) * BATCH_PAGE_SIZE
    subset = tasks[start:start + BATCH_PAGE_SIZE]
    label = getattr(getattr(owner, "settings", None), "destination_label", "CloudDrive2")
    succeeded = sum(1 for t in tasks if t["state"] in {"completed", "confirmed"})
    failed = sum(1 for t in tasks if t["state"] in FAILED_STATES)
    lines = [
        f"📦 批量结果：{batch['source_name']}（第 {current}/{pages} 页）",
        f"总计 {total} 项 · 成功 {succeeded} · 失败 {failed}",
        "",
    ]
    rows: list[list[Any]] = []
    for task in subset:
        tid = int(task["id"])
        icon = "✅" if task["state"] in {"completed", "confirmed"} else "❌" if task["state"] in FAILED_STATES else "⏳"
        lines.append(
            f"{icon} #{tid} {truncate_filename(str(task['file_name']), 28)} · {format_bytes(int(task['file_size']))} · {state_label(task['state'], label)}"
        )
        rows.append([
            Button.inline(
                truncate_filename(f"#{tid} {task['file_name']}", 26),
                data=f"task:bv:{tid}:{batch_id}:{current}".encode(),
            )
        ])
    nav: list[Any] = []
    if current > 1:
        nav.append(Button.inline("上一页", data=f"batch:view:{batch_id}:{current - 1}".encode()))
    if current < pages:
        nav.append(Button.inline("下一页", data=f"batch:view:{batch_id}:{current + 1}".encode()))
    if nav:
        rows.append(nav)
    if failed > 0:
        rows.append([Button.inline("重试失败", data=f"batch:retry:{batch_id}".encode())])
    rows.append([Button.inline("最近任务", data=b"queue:1"), Button.inline("↩️ 返回首页", data=b"menu:home")])
    return "\n".join(lines), rows


def retry_batch_failed(
    owner: Any, actor: int, batch_id: str
) -> tuple[str, list[list[Any]]]:
    """Retry eligible failed tasks inside a batch without retrying review-required ones."""
    tracker = get_batch_tracker(owner)
    batch = tracker.get_batch(batch_id)
    if not batch or batch["actor"] != actor:
        return (
            "该批量转存汇总已过期或不存在，请查看最近任务列表。",
            [[Button.inline("最近任务", data=b"queue:1"), Button.inline("🔄 刷新菜单", data=b"refresh:home")]],
        )
    retried = 0
    eligible = 0
    for tid in batch["task_ids"]:
        task = owner.db.get(tid)
        if not task or task["state"] not in RETRYABLE_STATES:
            continue
        eligible += 1
        if owner._retry_task(task):
            retried += 1
    if retried > 0:
        tracker.mark_retry_round(batch_id)
    page_text, page_buttons = render_batch_page(owner, actor, batch_id, page=1)
    notice = (
        f"已重新排队 {retried}/{eligible} 个失败任务。"
        if eligible
        else "当前批次内没有待重试的失败任务。"
    )
    return f"{notice}\n\n{page_text}", page_buttons
