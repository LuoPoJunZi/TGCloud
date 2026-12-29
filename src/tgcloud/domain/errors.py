"""Small shared recovery policies; no remote mutations or backend assumptions."""

from __future__ import annotations

from tgcloud.domain.models import STAGING_PATTERN, StagingScan

__all__ = ["STAGING_PATTERN", "DownloadStalledError", "RemoteReviewRequired", "SourceTemporaryError", "StagingScan", "failure_kind", "needs_review", "redact_text", "safe_failure"]

import re
from pathlib import Path
from typing import Any, ClassVar
from urllib.parse import quote


class RemoteReviewRequired(RuntimeError):
    """The recorded object must be kept until the owner chooses a recovery action."""


class DownloadStalledError(TimeoutError):
    """Only raised after the idle source operation has actually terminated."""

    def __init__(self) -> None:
        super().__init__("Telegram 下载长时间无数据进度；本次尝试已安全回收，按现有次数限制重试")

class SourceAttachmentMissing(RuntimeError):
    """Telegram returned the message without a usable attachment."""


class SourceTemporaryError(ConnectionError):
    """A fixed, safe source error that retains the existing bounded retries."""
    MESSAGES: ClassVar[dict[str, str]] = {
        "server": "Telegram 服务端暂时异常；已保留任务信息供有限重试",
        "network": "Telegram 连接失败或请求超时；已保留任务信息供有限重试",
    }

    def __init__(self, kind: str) -> None:
        if kind not in self.MESSAGES:
            raise ValueError("未知临时来源错误类别")
        self.kind = kind
        super().__init__(self.MESSAGES[kind])


def failure_kind(error: BaseException | str) -> str:
    if isinstance(error, SourceAttachmentMissing):
        return "source_missing"
    if isinstance(error, SourceTemporaryError):
        return error.kind
    text = str(error)
    if isinstance(error, RemoteReviewRequired) or text.startswith(("REMOTE_REVIEW:", "MOVE_UNCERTAIN:")):
        return "remote_conflict"
    # Explicit response codes outrank incidental numbers in paths or tracebacks.
    response = re.search(
        r"\b(?:http(?:/\d+(?:\.\d+)?)?(?:\s+status)?|status)(?:\s+code)?"
        r"(?:\s*[:=]\s*|\s+)(401|403|409|412|429|5\d\d)(?![\w./-])",
        text, re.IGNORECASE,
    )
    if response:
        return {"401": "authentication", "403": "permission", "429": "rate_limited",
                "409": "remote_conflict", "412": "remote_conflict"}.get(response[1], "server")
    for pattern, kind in (
        (r"(?<![.\-:/\w#])401(?![\-/\w]|(?:\s*(?:秒|分钟|小时|字节|MB|GB|[!=<>])))|unauthorized", "authentication"),
        (r"(?<![.\-:/\w#])403(?![\-/\w]|(?:\s*(?:秒|分钟|小时|字节|MB|GB|[!=<>])))|forbidden", "permission"),
        (r"(?<![.\-:/\w#])429(?![\-/\w]|(?:\s*(?:秒|分钟|小时|字节|MB|GB|[!=<>])))|too many requests", "rate_limited"),
        (r"(?<![.\-:/\w#])5\d\d(?![\-/\w]|(?:\s*(?:秒|分钟|小时|字节|MB|GB|[!=<>])))", "server"),
        (r"(?<![.\-:/\w#])(?:409|412)(?![\-/\w]|(?:\s*(?:秒|分钟|小时|字节|MB|GB|[!=<>])))|immutable|already exists", "remote_conflict"),
    ):
        if re.search(pattern, text, re.IGNORECASE):
            return kind
    if isinstance(error, FileNotFoundError):
        return "local_missing"
    return "network"

FAILURE_MESSAGES = {
    "authentication": "WebDAV 认证失败（401）；请核对凭据后手动重试",
    "permission": "WebDAV 权限不足（403）；请核对目录和用户权限",
    "rate_limited": "WebDAV 请求受限（429）；暂停自动重试，等待服务端解除限流",
    "server": "存储服务暂时异常（5xx）；已保留任务信息",
    "remote_conflict": "远端文件不完整或结果不确定；保留远端和本地文件，请核对后选择换名重传",
    "local_missing": "本地文件不可访问；请检查磁盘和挂载状态",
    "source_missing": "Telegram 源消息没有返回可用附件",
    "network": "传输连接或验证失败；已保留任务信息供重试",
}

def safe_failure(error: BaseException | str) -> str:
    """Never persist/forward external stderr, URLs, tokens or passwords."""
    if isinstance(error, DownloadStalledError):
        return str(error)
    if isinstance(error, SourceTemporaryError):
        return SourceTemporaryError.MESSAGES[error.kind]
    kind = failure_kind(error)
    prefix = "REMOTE_REVIEW: " if kind == "remote_conflict" else ""
    return prefix + FAILURE_MESSAGES[kind]

def needs_review(task: dict) -> bool:
    return task.get("failure_kind") == "remote_conflict" or str(task.get("error") or "").startswith(
        ("REMOTE_REVIEW:", "MOVE_UNCERTAIN:")
    )

def unfinished_staging_path(task: dict[str, Any]) -> str | None:
    """Require the recorded staging identity before replacing an incomplete upload."""
    path = str(task.get("remote_temp_path") or "")
    match = STAGING_PATTERN.fullmatch(path)
    if (match and int(match[1]) == task["id"] and path == task.get("remote_path")
            and not task.get("remote_final_path") and not task.get("cancel_requested")
            and task.get("state") not in {"finalizing", "cleanup_pending"}
            and not str(task.get("error") or "").startswith("MOVE_UNCERTAIN:")):
        return path
    return None


def local_copy_complete(task: dict[str, Any], download_dir: Path) -> bool:
    if not task.get("local_path"):
        return False
    path = Path(task["local_path"])
    try:
        return (path.resolve().is_relative_to(download_dir.resolve())
                and not path.is_symlink() and not path.name.endswith(".part")
                and path.is_file() and path.stat().st_size == task["file_size"])
    except (OSError, RuntimeError):
        return False


def redact_text(text: str, settings: Any) -> str:
    # Mask labelled values before exact replacement can obscure the label itself.
    text = re.sub(r"https?://[^\s\"'<>]+", "[URL]", text)
    text = re.sub(
        r"(?i)(authorization|token|password|cookie)([=:]\s*)(?:(?:Basic|Bearer|Digest)\s+)?[^\s,;]+",
        r"\1\2[REDACTED]", text,
    )
    for key in ("bot_token", "api_hash", "cd2_password"):
        value = getattr(settings, key, "")
        if isinstance(value, str) and value:
            for variant in (value, quote(value, safe="")):
                text = text.replace(variant, "[REDACTED]")
    return text
