"""Authenticated personal-account source reader, error mapper, and album helpers."""
from __future__ import annotations

import asyncio
import time
from collections.abc import Callable, Iterable
from typing import Any

from tgcloud.domain import rules
from tgcloud.domain.classification import directory as classified_directory
from tgcloud.domain.errors import SourceTemporaryError
from tgcloud.domain.planning import fields
from tgcloud.domain.source_directories import media_directory
from tgcloud.listening import account
from tgcloud.listening.transport import FLOOD_WAITS, download_scope
from tgcloud.monitoring.observations import record_event
from tgcloud.monitoring.watchdog import note_wait
from tgcloud.persistence.plans import Plans

CONNECT_TIMEOUT = 30
AUTH_ERRORS = {
    "AuthKeyUnregisteredError",
    "SessionRevokedError",
    "SessionExpiredError",
    "UserDeactivatedError",
    "UserDeactivatedBanError",
    "AuthKeyDuplicatedError",
}


class ReceiveLimited(ValueError):
    """Durable backpressure: retry later without consuming a message cursor."""


class ListenerConnectionError(ConnectionError):
    """Only transient failures inside Telegram connection/authentication I/O."""


async def connected_identity(client: Any) -> Any:
    from telethon.errors import ServerError, TimedOutError

    async def request():
        await client.connect()
        # is_user_authorized() collapses all RPCError (including server failures)
        # into False. get_me() only translates UnauthorizedError into None.
        return await client.get_me()

    try:
        return await asyncio.wait_for(request(), CONNECT_TIMEOUT)
    except (PermissionError, FileNotFoundError):
        raise  # Local permission/configuration failures must not become network retries.
    except (OSError, asyncio.TimeoutError, ServerError, TimedOutError):
        raise ListenerConnectionError("Telegram 连接暂不可用") from None


class ListenerReadError(RuntimeError):
    """Authorization/content failures require review, not automatic identity fallback."""

    failure_kind = "source_access"


class SourceAccessDenied(ListenerReadError):
    """Membership check failed for the source, not just one message."""


class ListenerRateLimited(ListenerReadError):
    """A bounded wait ended; preserve the cooldown without blaming permissions."""

    failure_kind = "rate_limited"

    def __init__(self, message: str, *, retry_after_seconds: int = 0) -> None:
        super().__init__(message)
        self.retry_after_seconds = retry_after_seconds


class ListenerAttachmentUnavailable(ListenerReadError):
    failure_kind = "source_missing"

    def __init__(self) -> None:
        super().__init__("来源消息或附件暂不可读；可能已删除或不再包含附件，请核对原消息")


def source_error(exc: BaseException) -> str:
    if isinstance(exc, FLOOD_WAITS):
        return f"Telegram 限流，请等待 {max(5, exc.seconds)} 秒后重试；账号冷却期间不会接收新任务"
    name = type(exc).__name__
    if name in AUTH_ERRORS:
        return "个人监听账号授权失效；请在 tgcloud 的监听管理中重新登录"
    if name in {
        "UsernameInvalidError",
        "UsernameNotOccupiedError",
        "InviteHashInvalidError",
        "InviteHashExpiredError",
        "PeerIdInvalidError",
    }:
        return "来源用户名、聊天 ID 或邀请链接无效或已失效；请核对后重新填写"
    if name in {"ChatForwardsRestrictedError", "MediaEmptyError"}:
        return "Telegram 拒绝读取此附件；请核对来源权限，本程序不会绕过服务端拒绝"
    if name in {"ChannelPrivateError", "UserNotParticipantError", "ChatAdminRequiredError"}:
        return "监听账号尚未加入来源，或没有读取权限；请先在该个人账号中加入并核对权限"
    if isinstance(exc, ListenerReadError):
        return str(exc)  # Only fixed, locally produced messages use this type.
    if isinstance(exc, (OSError, asyncio.TimeoutError)):
        return "连接 Telegram 失败或超时；请检查 VPS 网络后重试，来源尚未添加"
    if isinstance(exc, ValueError):
        return "无法解析来源；请填写当前个人账号已加入的 @用户名、聊天 ID 或有效链接"
    return "来源核验未完成；请检查监听账号与来源后重试，未显示内部错误或凭据"


async def verified_chat(client: Any, reference: Any) -> Any:
    from telethon.tl import types

    entity = await client.get_entity(reference)
    if (
        not isinstance(entity, (types.Channel, types.Chat))
        or getattr(entity, "left", True)
        or getattr(entity, "deactivated", False)
    ):
        raise SourceAccessDenied("来源不是已加入且可访问的频道或群组")
    from telethon.tl.custom.participantpermissions import ParticipantPermissions

    permissions = await client.get_permissions(entity, "me")
    if not isinstance(permissions, ParticipantPermissions) or permissions.has_left:
        raise ListenerReadError("无法确认账号仍在来源中；停止接收")
    if permissions.is_banned:
        # Telegram also uses the banned participant type for restricted, still joined readers.
        member = permissions.participant
        rights = member.banned_rights
        if (
            getattr(member, "left", None) is not False
            or getattr(rights, "view_messages", None) is not False
        ):
            raise SourceAccessDenied("账号已退出或不能读取此来源")
    elif not (permissions.has_default_permissions or permissions.is_admin):
        raise ListenerReadError("无法确认来源成员权限")
    return entity


class CheckedSource:
    def __init__(self, listener: Any, task: dict[str, Any], *, verifier: Callable[..., Any] | None = None) -> None:
        self.listener, self.task = listener, task
        self.message = None
        self._client = None
        self._verifier = verifier

    def _identity(self) -> tuple[Any, dict[str, Any]]:
        """Recheck durable authorization at every async metadata/download boundary."""
        l, task = self.listener, self.task
        if (
            not l.client
            or l.admin != l.owner.settings.allowed_user_id
            or not l.owner._authorized(l.admin)
            or task["sender_id"] != l.admin
        ):
            raise ListenerReadError("监听账号未连接或任务归属不匹配")
        current = account.state(l.db)
        if not current["enabled"] or task["read_identity"] != "listener:" + str(
            current["account"]
        ):
            raise ListenerReadError(
                "监听授权已停用或读取身份变化，请重新授权后手动重试"
            )
        source = l.plans.source(l.admin, task["source_id"])
        if source["chat"] != task["chat_id"] or source["account"] != current["account"]:
            raise ListenerReadError("来源身份不一致")
        return l.client, source

    async def _verify_chat(self, client: Any, entity: Any) -> Any:
        verify = self._verifier or verified_chat
        return await verify(client, entity)

    async def get_messages(self, entity: Any, *, ids: int) -> Any:
        # Failed revalidation must not leave an earlier message authorized.
        self.message = self._client = None
        client, source = self._identity()
        if source["chat"] != entity or self.task["message_id"] != ids:
            raise ListenerReadError("来源身份不一致")
        try:
            await self._verify_chat(client, entity)
            if self._identity()[0] is not client:
                raise ListenerReadError("监听连接已变化；请重新核验附件")
            message = await client.get_messages(entity, ids=ids)
            if self._identity()[0] is not client:
                raise ListenerReadError("监听连接已变化；请重新核验附件")
            if not message or not rules.facts(message)["attachment"]:
                # One bounded recheck for a transient empty metadata response.
                # No alternate identity, historical scan or unbounded polling.
                await asyncio.sleep(1)
                if self._identity()[0] is not client:
                    raise ListenerReadError("监听连接已变化；请重新核验附件")
                await self._verify_chat(client, entity)
                if self._identity()[0] is not client:
                    raise ListenerReadError("监听连接已变化；请重新核验附件")
                message = await client.get_messages(entity, ids=ids)
                if self._identity()[0] is not client:
                    raise ListenerReadError("监听连接已变化；请重新核验附件")
        except SourceAccessDenied:
            if self._identity()[0] is client:
                defer = getattr(self.listener.plans, "defer_inaccessible", None)
                if callable(defer):
                    defer(self.listener.admin, source)
            raise
        except ListenerReadError:
            raise
        except Exception as exc:
            await self.classify_error(source, exc, client=client)
            if isinstance(exc, (OSError, asyncio.TimeoutError)):
                raise
            raise ListenerReadError("监听来源不可访问，请检查来源或账号状态") from None
        if not message or not rules.facts(message)["attachment"]:
            raise ListenerAttachmentUnavailable()
        if rules.facts(message)["media_key"] != self.task["media_key"]:
            raise ListenerReadError("来源附件已变化；停止原任务，避免下载错误文件")
        self.message, self._client = message, client
        return message

    async def download_media(self, message: Any, **options: Any) -> Any:
        client, _ = self._identity()
        if message is None or message is not self.message or client is not self._client:
            raise ListenerReadError("未核验的监听附件不能下载")

        def validate():
            if self._identity()[0] is not client or self._client is not client:
                raise ListenerReadError("监听连接已变化；停止下载，不切换读取身份")
            current = self.listener.db.get(self.task["id"])
            if not current or current.get("cancel_requested"):
                raise ListenerReadError("任务已取消；停止监听下载")

        def waiting(seconds: int) -> None:
            note_wait(self.listener.owner, self.task["id"], seconds)
            self.listener.download_limited(seconds)
            should_log = self.listener.record_wait(self.task, seconds)
            if should_log:
                self.listener.owner.log.info(
                    "任务 #%s Telegram 下载限速，等待 %s 秒；后续等待按任务汇总",
                    self.task["id"],
                    seconds,
                )

        callback = options.get("progress_callback")
        received = 0

        def measured(count: int, total: int) -> Any:
            nonlocal received
            if count > received:
                self.listener.download_backoff.progress(count - received)
                received = count
            return callback(count, total)

        if callback:
            options["progress_callback"] = measured
        try:
            validate()
            with download_scope(validate, waiting):
                return await client.download_media(message, **options)
        except Exception as exc:
            source = self.listener.plans.source(
                self.listener.admin, self.task["source_id"]
            )
            await self.classify_error(source, exc, client=client)
            raise
        finally:
            self.listener.finish_wait(self.task["id"])

    async def classify_error(self, source: dict[str, Any], exc: BaseException, *, client: Any) -> None:
        # Every delayed error belongs to the client which issued the request.
        # In particular, an old authorization error must not revoke a new login.
        if self._identity()[0] is not client:
            raise ListenerReadError("监听连接已变化；忽略旧请求错误，请重新核验任务")
        if isinstance(exc, FLOOD_WAITS):
            self.listener.download_limited(cooldown_seconds=max(5, exc.seconds))
            await self.listener.source_failure(source, exc)
            raise ListenerRateLimited(
                f"Telegram 限流，需等待至少 {max(5, exc.seconds)} 秒；已记录账号冷却",
                retry_after_seconds=max(5, exc.seconds),
            ) from None
        if type(exc).__name__ in AUTH_ERRORS | {
            "ChannelPrivateError",
            "UserNotParticipantError",
            "ChatAdminRequiredError",
            "ChatForwardsRestrictedError",
            "MediaEmptyError",
        }:
            if type(exc).__name__ in {"ChannelPrivateError", "UserNotParticipantError"}:
                defer = getattr(self.listener.plans, "defer_inaccessible", None)
                if callable(defer):
                    defer(self.listener.admin, source)
            await self.listener.source_failure(source, exc)
            raise ListenerReadError(source_error(exc)) from None
        from telethon.errors import ServerError, TimedOutError

        if isinstance(exc, (TimeoutError, TimedOutError)):
            record_event(self.listener.owner, "listener_network")
            raise SourceTemporaryError("network") from None
        if isinstance(exc, ServerError):
            record_event(self.listener.owner, "listener_server")
            raise SourceTemporaryError("server") from None
        if isinstance(exc, OSError) and not isinstance(exc, (PermissionError, FileNotFoundError)):
            record_event(self.listener.owner, "listener_network")
            raise SourceTemporaryError("network") from None


def album_captions(messages: Iterable[Any]) -> dict[tuple[Any, Any], str]:
    """Only associate text from this bounded page and the same chat/album."""
    captions = {}
    for message in sorted(messages, key=lambda item: item.id):
        group = getattr(message, "grouped_id", None)
        text = getattr(message, "raw_text", "") or getattr(message, "message", "")
        if group and text:
            captions.setdefault((message.chat_id, group), text)
    return captions


def message_caption(message: Any, captions: dict[tuple[Any, Any], str]) -> str | None:
    text = getattr(message, "raw_text", "") or getattr(message, "message", "")
    if text:
        return text
    original = fields(getattr(getattr(message, "file", None), "name", "") or "")
    if original["episode"] or original["chapter"]:
        return None  # Never borrow a different episode's title.
    return captions.get((message.chat_id, getattr(message, "grouped_id", None)))


def repository(owner: Any, actor: int) -> Plans:
    repo = Plans(owner.db, owner.settings.allowed_user_id)
    repo.authorize(actor, admin=True)
    return repo


def destination(owner: Any, actor: int, source: dict[str, Any], *, kind: str = "视频", mime: str = "video/mp4", extension: str = ".mp4") -> str:
    repo = repository(owner, actor)
    cfg = source["config"]
    relative = media_directory(
        cfg, kind=kind, mime=mime, extension=extension, base=owner.settings.cd2_target
    )
    if relative is None:
        relative = (
            repo.directory(actor, cfg["directory"])
            or cfg["profile"]["directory"]
            or classified_directory(
                owner.db.feature_settings(),
                time.time(),
                kind=kind,
                mime=mime,
                extension=extension,
            )
        )
    return "Bot 保存目录" + ("/" + relative if relative else "（无附加子目录）")
