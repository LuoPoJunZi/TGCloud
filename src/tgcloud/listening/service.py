"""Bounded polling and persisted inbox; transport continues in the existing queue."""

from __future__ import annotations

import asyncio
import time
from collections import OrderedDict
from contextlib import ExitStack
from datetime import datetime, timedelta, timezone
from typing import Any

from tgcloud.domain import rules
from tgcloud.domain.planning import PlanningError, name_plan
from tgcloud.domain.source_directories import media_directory
from tgcloud.listening import account
from tgcloud.listening.source_reader import (
    AUTH_ERRORS,
    CONNECT_TIMEOUT,
    ListenerAttachmentUnavailable,
    ListenerConnectionError,
    ListenerRateLimited,
    ListenerReadError,
    ReceiveLimited,
    SourceAccessDenied,
    album_captions,
    connected_identity,
    destination,
    message_caption,
    source_error,
    verified_chat,
)
from tgcloud.listening.source_reader import CheckedSource as _BaseCheckedSource
from tgcloud.listening.transport import FLOOD_WAITS, DownloadBackoff
from tgcloud.monitoring.observations import record_event
from tgcloud.persistence.inbox import (
    BUFFER_WAIT,
    GAP_STATUS,
    QUEUE_STATES,
    ListenerInbox,
    event_room,
)
from tgcloud.persistence.plans import Plans, source_display_name

__all__ = [
    "AUTH_ERRORS",
    "BATCH",
    "CONNECT_TIMEOUT",
    "LOOKBACK",
    "MAINTENANCE_BACKLOG_INTERVAL",
    "MAINTENANCE_INTERVAL",
    "POLL_ROUND_BUDGET",
    "QUEUE_FULL_STATUS",
    "SOURCE_POLL_TIMEOUT",
    "CheckedSource",
    "Listener",
    "ListenerAttachmentUnavailable",
    "ListenerConnectionError",
    "ListenerRateLimited",
    "ListenerReadError",
    "QueueFull",
    "ReceiveLimited",
    "SourceAccessDenied",
    "album_captions",
    "connected_identity",
    "message_caption",
    "source_error",
    "task_source",
    "verified_chat",
]

BATCH = 100
LOOKBACK = 6 * 3600
SOURCE_POLL_TIMEOUT = 30
POLL_ROUND_BUDGET = 30
MAINTENANCE_INTERVAL = 60
MAINTENANCE_BACKLOG_INTERVAL = 5
QUEUE_FULL_STATUS = "资源受限：监听队列或来源名额已满，保留进度，60 秒后重查"


class QueueFull(ReceiveLimited):
    """The same message must be retried once the shared queue drains."""


class CheckedSource(_BaseCheckedSource):
    async def _verify_chat(self, client: Any, entity: Any) -> Any:
        if self._verifier is not None:
            return await self._verifier(client, entity)
        return await verified_chat(client, entity)


def _chat_kind_label(entity: Any) -> str:
    if getattr(entity, "broadcast", False):
        return "频道"
    if getattr(entity, "megagroup", False) or type(entity).__name__ == "Chat":
        return "群组"
    return "频道/群组"


def task_source(owner: Any, task: dict[str, Any]) -> Any:
    if task.get("read_identity", "bot") == "bot":
        return owner.source
    listener = getattr(owner, "listener", None)
    if listener is None or task["sender_id"] != owner.settings.allowed_user_id:
        raise ListenerReadError("监听任务无法取得匹配的管理员读取身份")
    return CheckedSource(listener, task)


class Listener:
    def __init__(self, owner: Any) -> None:
        self.owner, self.db, self.admin = (
            owner,
            owner.db,
            owner.settings.allowed_user_id,
        )
        self.plans = Plans(self.db, self.admin)
        self.inbox = ListenerInbox(self.plans.c, lock=self.db._lock)
        self.client = None
        self._session = None
        self._last_notice = None
        self._verified_until = {}
        self._poll_after = 0
        self._next_maintenance_at = None
        self._maintenance_warning = False
        self._connect_failures = 0
        self.download_backoff = DownloadBackoff()
        self.chunk_until = self.inbox.chunk_deadline()
        self._slow_poll_until = 0.0
        self.wait_records = OrderedDict()

    def record_wait(self, task: dict[str, Any], seconds: int) -> bool:
        record_event(self.owner, "listener_wait")
        now = time.monotonic()
        record = self.wait_records.setdefault(task["id"], {"source": task["source_id"], "count": 0,
                                                       "seconds": 0, "until": 0, "logged": None})
        self.wait_records.move_to_end(task["id"])
        while len(self.wait_records) > 64:
            self.wait_records.popitem(last=False)
        record["count"] += 1
        record["seconds"] += seconds
        record["until"] = max(record["until"], now + seconds)
        due = record["logged"] is None or now - record["logged"] >= 60
        if due:
            record["logged"] = now
        return due

    def finish_wait(self, task_id: int) -> None:
        record = self.wait_records.get(task_id)
        if record:
            record["until"] = 0
            self.owner.log.info("任务 #%s 本次下载等待结束；本进程累计 %s 次、约 %s 秒，结果见任务状态",
                                task_id, record["count"], record["seconds"])

    def wait_summary(self, *, source_id: int | None = None, task_id: int | None = None) -> str:
        records = [r for key, r in self.wait_records.items()
                   if (task_id is None or key == task_id) and (source_id is None or r["source"] == source_id)]
        if not records:
            return ""
        count = sum(r["count"] for r in records)
        seconds = sum(r["seconds"] for r in records)
        active = sum(r["until"] > time.monotonic() for r in records)
        return f"Telegram 等待：{count} 次、累计约 {seconds} 秒；" + (f"当前 {active} 项等待" if active else "当前无等待") + "（本次进程最近 64 项任务）"

    def download_limited(self, seconds: int = 0, *, cooldown_seconds: int = 0) -> None:
        if seconds:
            until = time.time() + seconds
            if until > self.chunk_until:
                self.chunk_until = until
                self.inbox.remember_chunk_deadline(until)
        self._slow_poll_until = time.monotonic() + self.download_backoff.RECOVER_INTERVAL
        # Keep this signal separate from the resource window shared by manual tasks.
        window = getattr(self.owner, "download_window", None)
        self.download_backoff.limited(getattr(window, "value", 1), seconds, cooldown_seconds=cooldown_seconds)

    def require_admin(self, actor: int) -> None:
        self.plans.authorize(actor, admin=True)
        if actor != self.owner.settings.allowed_user_id or not self.owner._authorized(
            actor
        ):
            raise PermissionError("管理员授权已失效")

    async def close(self) -> None:
        client, session = self.client, self._session
        self.client = self._session = None
        try:
            if client:
                await client.disconnect()
        finally:
            if session:
                session.close()

    async def connect(self) -> bool:
        value = account.state(self.db)
        if not value["enabled"]:
            await self.close()
            return False
        if self.client:
            if self.client.is_connected():
                if (value.get("cooldown_until", 0) <= time.time()
                        and value.get("status") in {"Telegram 限流冷却", "Telegram 下载限速冷却"}):
                    account.write_state(self.db, expected=value, status="正常监听", cooldown_until=0)
                return True
            await self.close()  # Telethon may have exhausted its reconnect attempts.
        stack = ExitStack()
        try:
            path = stack.enter_context(account.session_lock(self.owner.settings))
            if not path.with_suffix(".session").is_file():
                raise ListenerReadError("未登录；请先在 Linux 终端授权")
            self.client = account.client(self.owner.settings, path)
            me = await connected_identity(self.client)
            if account.state(self.db) != value or self.owner._stop.is_set():
                await self.close()
                stack.close()
                return False
            if (
                not me
                or getattr(me, "bot", None) is not False
                or me.id != value["account"]
            ):
                raise ListenerReadError("授权失效或个人账号不匹配")
            self._session = stack
            if account.write_state(self.db, expected=value, status="正常监听", cooldown_until=0) is None:
                await self.close()
                return False
            return True
        except BaseException:
            try:
                await self.close()
            finally:
                stack.close()
            raise

    async def add_source_detailed(
        self, actor: int, reference: str, config: dict[str, Any] | None = None
    ) -> tuple[dict[str, Any], bool, str]:
        self.require_admin(actor)
        normalized = self.plans.source_config(actor, config or {})
        if not self.client:
            raise PlanningError("请先在终端登录并启用监听账号")
        try:
            entity, latest = await self._resolve(reference)
        except Exception as exc:  # noqa: BLE001 - map private Telegram exceptions to fixed safe messages
            if isinstance(exc, FLOOD_WAITS) or type(exc).__name__ in AUTH_ERRORS:
                await self.source_failure(None, exc)
            raise ListenerReadError(source_error(exc)) from None
        from telethon.utils import get_peer_id

        acct = account.state(self.db)["account"]
        chat_id = get_peer_id(entity)
        kind_label = _chat_kind_label(entity)
        for existing in self.plans.sources(actor):
            if existing["account"] == acct and existing["chat"] == chat_id and not existing["deleted"]:
                return existing, False, kind_label
        title = getattr(entity, "title", None) or getattr(entity, "username", None) or str(chat_id)
        source = self.plans.save_source(
            actor,
            account=acct,
            chat=chat_id,
            title=str(title),
            cursor=latest[0].id if latest else 0,
            config=normalized,
            target_base=self.owner.settings.cd2_target,
        )
        try:
            return await self.prepare_directory(actor, source), True, kind_label
        except ListenerReadError:
            # Registration is durable and paused; show the source and a repair button, not a duplicate-add trap.
            return self.plans.source(actor, source["id"]), True, kind_label

    async def add(self, actor: int, reference: str, config: dict[str, Any]) -> dict[str, Any]:
        source, created, _kind = await self.add_source_detailed(actor, reference, config)
        if not created:
            raise PlanningError("来源已经登记；请在原来源中修改或恢复")
        return source

    async def prepare_directory(self, actor: int, source: dict[str, Any]) -> dict[str, Any]:
        self.require_admin(actor)
        source = self.plans.source(actor, source["id"])
        if source["deleted"]:
            raise PlanningError("来源已删除")
        if source["config"].get("directory_mode", "legacy") != "source_type":
            return source
        try:
            media_directory(source["config"], base=self.owner.settings.cd2_target)
        except ValueError:
            self._directory_failed(actor, source, "保存根目录已变化；请恢复原配置后重试")
            raise ListenerReadError("来源保存根目录已变化；来源已暂停，请核对并恢复原 Bot 保存配置") from None
        try:
            await self.owner.rclone.ensure_directory(source["config"]["source_folder"])
        except BaseException as exc:
            self._directory_failed(actor, source, "请检查网关后点击重试创建目录")
            if not isinstance(exc, Exception):
                raise
            raise ListenerReadError("来源已登记并暂停；目录创建未完成，请检查网关连接、权限和保存目录后重试") from None
        current = self.plans.source(actor, source["id"])
        if current["revision"] != source["revision"] or current["deleted"]:
            raise PlanningError("来源配置已变化，请刷新；已创建的空目录保留")
        with self.plans.transaction(actor, admin=True):
            self.db._conn.execute(
                "UPDATE listener_sources SET status=? WHERE id=? AND revision=? AND deleted=0",
                ("等待检查" if current["enabled"] else "暂停；来源目录已就绪", source["id"], source["revision"]),
            )
        return self.plans.source(actor, source["id"])

    def _directory_failed(self, actor: int, source: dict[str, Any], reason: str) -> None:
        with self.plans.transaction(actor, admin=True):
            self.db._conn.execute(
                "UPDATE listener_sources SET enabled=0,status=? WHERE id=? AND revision=? AND deleted=0",
                ("目录创建未完成；" + reason, source["id"], source["revision"]),
            )

    async def _resolve(self, reference: str | int) -> tuple[Any, Any]:
        reference = reference.strip()
        if reference.lstrip("-").isdigit():
            reference = int(reference)
        elif reference.startswith(("https://t.me/+", "https://t.me/joinchat/")):
            # Check invite without joining; already-member result exposes only the allowed chat.
            from telethon.tl.functions.messages import CheckChatInviteRequest
            from telethon.tl.types import ChatInviteAlready

            invite = await self.client(
                CheckChatInviteRequest(reference.rsplit("/", 1)[1].lstrip("+"))
            )
            if not isinstance(invite, ChatInviteAlready):
                raise ListenerReadError("尚未加入该来源；请先在个人 Telegram 中申请加入")
            reference = invite.chat
        entity = await verified_chat(self.client, reference)
        latest = await self.client.get_messages(entity, limit=1)
        return entity, latest

    def preview(self, source: dict[str, Any], message: Any, caption: str | None = None) -> tuple[dict[str, Any], bool, str, dict[str, Any]]:
        item = rules.facts(message, caption)
        matched, reason = rules.evaluate(
            source["config"]["rules"], item, source_allowed=True
        )
        naming = name_plan(
            item["original"],
            item["caption"],
            f"telegram-{item['message_id']}{item['extension'] or '.bin'}",
            kind=item["kind"],
            extension=item["extension"],
            entities=getattr(message, "entities", ())
            if caption is None
            or caption
            == (getattr(message, "raw_text", "") or getattr(message, "message", ""))
            else (),
            options=source["config"]["profile"],
        )
        return item, matched, reason, naming

    async def test(
        self, actor: int, source_id: int, *, config: dict[str, Any] | None = None, limit: int = 20
    ) -> list[tuple[int, bool, str, dict[str, Any]]]:
        self.require_admin(actor)
        source = self.plans.source(actor, source_id)
        if config is not None:
            source = source | {"config": self.plans.source_config(actor, config)}
        if not self.client:
            raise PlanningError("监听账号未连接")
        await verified_chat(self.client, source["chat"])
        bounded_limit = min(max(int(limit), 1), 20)
        messages = await self.client.get_messages(source["chat"], limit=bounded_limit)
        result = []
        captions = album_captions(messages)
        for m in messages:
            item, matched, reason, naming = self.preview(source, m, message_caption(m, captions))
            naming["directory_preview"] = media_directory(source["config"], kind=item["kind"],
                                                         mime=item["mime"], extension=item["extension"],
                                                         base=self.owner.settings.cd2_target)
            naming["effective_destination"] = destination(self.owner, actor, source, kind=item["kind"], mime=item["mime"], extension=item["extension"])
            naming["filter_matched"], naming["filter_reason"] = rules.explain(
                source["config"]["rules"], item, source_allowed=True)
            naming["has_attachment"] = bool(item.get("attachment"))
            naming["duplicate"] = False
            naming["admission_reason"] = "未发现重复，实际入队仍须通过权限、额度与资源检查"
            with self.db._lock:
                if self.db._conn.execute(
                    "SELECT 1 FROM tasks WHERE sender_id=? AND media_key=?",
                    (actor, rules.facts(m)["media_key"]),
                ).fetchone():
                    matched, reason = False, "重复文件（沿用原有去重规则）"
                    naming["duplicate"] = True
                if self.db._conn.execute(
                    "SELECT 1 FROM listener_events WHERE account=? AND chat=? AND message=?",
                    (source["account"], source["chat"], m.id),
                ).fetchone():
                    matched, reason = False, "重复事件（编辑不自动重处理）"
                    naming["duplicate"] = True
            if reason.startswith("重复"):
                naming["admission_reason"] = reason
            result.append((m.id, matched, reason, naming))
        return result

    def journal(self, source: dict[str, Any], message_id: int, result: str, *, attachment: bool = False) -> None:
        with self.plans.transaction(self.admin, admin=True):
            self.db._conn.execute(
                "INSERT OR IGNORE INTO listener_events(account,chat,message,source,result,plan,created,is_attachment) VALUES(?,?,?,?,?,NULL,?,?)",
                (
                    source["account"],
                    source["chat"],
                    message_id,
                    source["id"],
                    result,
                    time.time(),
                    int(attachment),
                ),
            )

    async def receive(self, source: dict[str, Any], message: Any, caption: str | None = None) -> None:
        # Every event decision is persisted before the poll cursor moves; duplicate edits are ignored.
        self.require_admin(self.admin)
        source = self.plans.source(self.admin, source["id"])
        previous_revision = source["revision"]
        if self._verified_until.get(source["chat"], 0) < time.monotonic():
            await verified_chat(self.client, source["chat"])
            self._verified_until[source["chat"]] = time.monotonic() + 10
        source = self.plans.source(self.admin, source["id"])
        if source["revision"] != previous_revision:
            return  # Discard a decision whose rules changed during the permission check.
        current = account.state(self.db)
        if not current["enabled"]:
            return  # A stop during the awaited permission check must not admit a new plan.
        if source["account"] != current["account"]:
            raise PermissionError("监听账号身份发生变化")
        if not source["enabled"] or source["deleted"] or message.id <= source["cursor"]:
            return
        with self.db._lock:
            c = self.db._conn
            if c.execute(
                "SELECT 1 FROM listener_events WHERE account=? AND chat=? AND message=?",
                (source["account"], source["chat"], message.id),
            ).fetchone():
                return
            if not event_room(c):
                raise ReceiveLimited("接收记录达到上限，暂停推进；请处理待确认记录")
        item, matched, reason, naming = self.preview(source, message, caption)
        if not matched:
            self.journal(source, message.id, reason, attachment=item["attachment"])
            return
        soft, _ = self.inbox.limits()
        depth = self.db.count_states(QUEUE_STATES)
        if self.inbox.full(depth, source["id"]):
            raise QueueFull(
                "资源受限：队列达到监听接收上限；保留进度，优先处理手动任务"
            )
        listener_depth = self.db.count_states(QUEUE_STATES, listener_only=True)
        plan, created = self.plans.create(
            self.admin,
            item,
            naming,
            identity="listener:" + str(source["account"]),
            source=source["id"],
            batch=f"{source['id']}:{item['group'] or message.id}",
            directory_alias=source["config"]["directory"],
            target_base=self.owner.settings.cd2_target,
        )
        if not source["config"]["confirmation"]:
            try:
                task, task_created = self.plans.submit(self.admin, plan["id"], plan["revision"])
                if task_created and task and listener_depth >= soft:
                    self.db.set_wait_reason(task["id"], BUFFER_WAIT, states=("queued",))
                if task_created and task and item.get("group"):
                    hook = getattr(self.owner, "_register_batch_task", None)
                    if callable(hook):
                        hook(
                            actor=self.admin,
                            key=f"listen:{source['id']}:{item['group']}",
                            source_name=source_display_name(source),
                            task_id=int(task["id"]),
                            skipped=0,
                        )
            except (ValueError, RuntimeError):
                # Persist the exact admission boundary: registered is not the same as queued.
                with self.plans.transaction(self.admin, admin=True):
                    self.inbox.hold_plan(plan["id"])
        if created and (self._last_notice is None or time.monotonic() - self._last_notice > 60):
            self._last_notice = time.monotonic()
            await self.owner._notify(
                "监听已登记新附件；使用 /pending 查看待确认，/queue 查看已入队任务。"
            )

    def _poll_current(self, source: dict[str, Any], client: Any) -> bool:
        current = self.plans.source(self.admin, source["id"])
        authorization = account.state(self.db)
        return (
            self.client is client
            and current["revision"] == source["revision"]
            and current["enabled"] and not current["deleted"]
            and authorization["enabled"] and authorization["account"] == source["account"]
        )

    async def poll(self, source: dict[str, Any]) -> None:
        client = self.client
        await verified_chat(client, source["chat"])
        if not self._poll_current(source, client):
            return
        self._verified_until[source["chat"]] = time.monotonic() + 10
        gap = bool(source.get("gap")) or bool(
            source.get("polled_at") and time.time() - source["polled_at"] > LOOKBACK
        )
        if gap:
            with self.plans.transaction(self.admin, admin=True):
                self.db._conn.execute(
                    "UPDATE listener_sources SET gap=1,status='超出补拉窗口，可能存在缺口；请核对历史' WHERE id=?",
                    (source["id"],),
                )
        # Ascending pages, never a live-event maximum watermark. A batch is bounded.
        messages = [
            m
            async for m in client.iter_messages(
                source["chat"],
                min_id=source["cursor"],
                offset_date=datetime.now(timezone.utc) - timedelta(seconds=LOOKBACK),
                reverse=True,
                limit=BATCH + 10,
            )
        ]
        if len(messages) > BATCH:
            tail = getattr(messages[BATCH - 1], "grouped_id", None)
            messages = messages[:BATCH] + (
                [m for m in messages[BATCH:] if getattr(m, "grouped_id", None) == tail]
                if tail
                else []
            )
        # Preview and ingestion share the same bounded, per-chat album policy.
        captions = album_captions(messages)
        for m in messages:
            if time.time() - m.date.timestamp() < 2:
                break  # Allow a short bounded wait for Album members on the next poll.
            if not self._poll_current(source, client):
                return
            latest = self.plans.source(self.admin, source["id"])
            if time.time() - m.date.timestamp() > LOOKBACK:
                self.journal(source, m.id, "超过 6 小时补拉窗口，存在缺口")
            else:
                await self.receive(latest, m, message_caption(m, captions))
            with self.plans.transaction(self.admin, admin=True):
                if not self._poll_current(source, client):
                    return  # A notification await may overlap pause/delete/configuration.
                self.db._conn.execute(
                    "UPDATE listener_sources SET cursor=?,status=? WHERE id=? AND cursor<?",
                    (
                        m.id,
                        "补拉窗口外可能存在缺口，请核对历史"
                        if gap
                        else "正常监听"
                        if time.time() - m.date.timestamp() <= LOOKBACK
                        else "补拉窗口外存在缺口",
                        source["id"],
                        m.id,
                    ),
                )

        with self.plans.transaction(self.admin, admin=True):
            if self._poll_current(source, client):
                self.db._conn.execute(
                    "UPDATE listener_sources SET polled_at=?,status=CASE WHEN gap=1 THEN '超出补拉窗口，可能存在缺口；请核对历史' ELSE '正常监听' END WHERE id=?",
                    (time.time(), source["id"]),
                )

    async def source_failure(self, source: dict[str, Any] | None, exc: BaseException) -> bool:
        """Return false when the account needs to cool down or be reauthorized."""

        if isinstance(exc, FLOOD_WAITS):
            current = account.state(self.db)
            account.write_state(
                self.db, expected=current,
                status="Telegram 限流冷却",
                cooldown_until=max(current.get("cooldown_until", 0),
                                   time.time() + max(5, exc.seconds)),
            )
            return False
        if type(exc).__name__ in AUTH_ERRORS:
            account.write_state(
                self.db, enabled=False, status="授权失效，请在终端重新登录"
            )
            await self.close()
            await self.owner._notify(
                "监听账号授权失效，已停止监听；普通 Bot 转存保持可用。请在终端重新登录。"
            )
            return False
        paused = False
        if isinstance(exc, ListenerReadError) or type(exc).__name__ in {
            "ChannelPrivateError",
            "UserNotParticipantError",
            "ChatAdminRequiredError", "ChatForwardsRestrictedError", "MediaEmptyError",
        }:
            status, paused = "来源或附件读取被拒绝，已暂停；核对权限后手动启用", True
        elif isinstance(exc, QueueFull):
            status = QUEUE_FULL_STATUS
        elif (
            isinstance(exc, ReceiveLimited)
            or isinstance(exc, ValueError)
            and str(exc) == "待确认已达 200 项；请先处理"
        ):
            status = "资源受限：队列或待确认达到上限，60 秒后重查"
        elif isinstance(exc, (TimeoutError, asyncio.TimeoutError)):
            status = "来源读取超时，60 秒后重查；保留已登记进度，其他来源继续"
        elif isinstance(exc, ValueError):
            status, paused = "规则或计划配置无效，已暂停；请核对后启用", True
        else:
            status = "网络或接收持久化失败，60 秒后重查；未推进失败消息"
        with self.db._lock:
            self.db._conn.execute(
                "UPDATE listener_sources SET status=?,enabled=CASE WHEN ? THEN 0 ELSE enabled END,next_retry=? WHERE id=? AND revision=? AND deleted=0",
                (status, int(paused), time.time() + 60, source["id"], source["revision"]),
            )
        return True

    def _maintain_if_due(self) -> None:
        now = time.monotonic()
        if self._next_maintenance_at is not None and now < self._next_maintenance_at:
            return
        self._next_maintenance_at = now + MAINTENANCE_INTERVAL
        try:
            # Commit all retention statements together, independently of account state.
            with self.plans.transaction(self.admin, admin=True):
                backlog = self.plans.expire()
            if backlog:
                self._next_maintenance_at = now + MAINTENANCE_BACKLOG_INTERVAL
        except Exception:  # noqa: BLE001 - maintenance must not revoke a valid login
            if not self._maintenance_warning:
                self.owner.log.warning("监听记录维护暂不可用；稍后重试，不影响监听授权")
            self._maintenance_warning = True
        else:
            self._maintenance_warning = False

    async def _poll_sources(self) -> None:
        """Serial requests, bounded source time and a rotating round budget.

        Check the round budget between sources so a source starting near its end
        still gets the full request timeout. No detached requests or parallel
        account clients; wait_for joins cancellation before another source runs.
        """
        started = time.monotonic()
        client = self.client
        sources = self.plans.sources(self.admin)
        sources = ([s for s in sources if s["id"] > self._poll_after]
                   + [s for s in sources if s["id"] <= self._poll_after])
        # Give one due blocked source first access to a newly available slot.
        blocked = self.plans.oldest_blocked(self.admin, QUEUE_FULL_STATUS, time.time())
        if blocked is not None:
            for index, candidate in enumerate(sources):
                if candidate["id"] == blocked:
                    sources.insert(0, sources.pop(index))
                    break
        # Spread large source lists over rotating rounds instead of bursts.
        remaining = 4 if started < self._slow_poll_until else 8
        for saved in sources:
            value = account.state(self.db)
            if (self.owner._stop.is_set() or not value["enabled"]
                    or value.get("cooldown_until", 0) > time.time()
                    or client is None or self.client is not client):
                return
            # An earlier request may have awaited while this source was edited.
            source = self.plans.source(self.admin, saved["id"])
            if (not source["enabled"] or source["deleted"]
                    or source.get("next_retry", 0) > time.time()
                    or source["account"] != value["account"]):
                continue
            self._poll_after = source["id"]
            # Only defer sources already blocked on a matching attachment.
            # Do not refresh polled_at or advance the cursor on a local check.
            if (
                source.get("status") == QUEUE_FULL_STATUS
                and self.inbox.full(self.db.count_states(QUEUE_STATES), source["id"])
            ):
                with self.plans.transaction(self.admin, admin=True):
                    if self.inbox.cursor(source) is not None:
                        if source.get("polled_at") and time.time() - source["polled_at"] > LOOKBACK:
                            self.inbox.mark_gap(source, source["cursor"])
                            status = GAP_STATUS
                        else:
                            status = QUEUE_FULL_STATUS
                        self.inbox.fail(source, status, False)
                remaining -= 1
                if remaining <= 0 or time.monotonic() - started >= POLL_ROUND_BUDGET:
                    return
                continue
            try:
                await asyncio.wait_for(self.poll(source), timeout=SOURCE_POLL_TIMEOUT)
            except Exception as exc:  # noqa: BLE001 - isolate external source failures
                if self.client is not client or account.state(self.db)["account"] != source["account"]:
                    return  # An old request must not revoke a replacement account/client.
                if not await self.source_failure(source, exc):
                    return
            remaining -= 1
            if remaining <= 0 or time.monotonic() - started >= POLL_ROUND_BUDGET:
                return

    async def run(self) -> None:
        try:
            while not self.owner._stop.is_set():
                self._last_loop_at = time.monotonic()
                self._maintain_if_due()
                value = account.state(self.db)
                try:
                    if not value["enabled"]:
                        self._connect_failures = 0
                        await self.close()
                    elif (
                        value.get("cooldown_until", 0) <= time.time()
                        and await self.connect()
                    ):
                        self._connect_failures = 0
                        value = account.state(self.db)
                        await self._poll_sources()
                except Exception as exc:  # noqa: BLE001 - private boundary must not expose credentials
                    await self.close()

                    if self.owner._stop.is_set() or account.state(self.db) != value:
                        continue  # Do not overwrite disable, re-login or account changes.
                    if isinstance(exc, FLOOD_WAITS):
                        account.write_state(
                            self.db, expected=value, status="Telegram 限流冷却",
                            cooldown_until=time.time() + max(5, exc.seconds),
                        )
                    elif isinstance(exc, ListenerConnectionError):
                        self._connect_failures = min(7, self._connect_failures + 1)
                        delay = min(300, 5 * 2 ** (self._connect_failures - 1))
                        account.write_state(
                            self.db, expected=value,
                            status=f"连接暂不可用，{delay} 秒后自动重试",
                            cooldown_until=time.time() + delay,
                        )
                    else:
                        changed = account.write_state(
                            self.db, expected=value, enabled=False,
                            status="授权或配置异常，请在终端检查后重新启用",
                        )
                        if changed is not None:
                            await self.owner._notify(
                                "监听授权或配置异常，已停用监听；普通转存不受影响。"
                                "请在 VPS 终端核对后，从监听管理启用。"
                            )
                await asyncio.sleep(5)
        finally:
            await self.close()
