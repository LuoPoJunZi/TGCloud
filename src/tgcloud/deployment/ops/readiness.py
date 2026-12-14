"""Single-shot offline-manager view of the Bot's recent read-only observations."""
from __future__ import annotations

import json
import shlex
from collections.abc import Callable
from typing import Any

from tgcloud.deployment.ui.presentation import status_rows
from tgcloud.domain.readiness_schema import (  # noqa: F401 - re-exported for host callers
    BLOCKER_LABELS,
    CONTAINER_HEALTH,
    CONTAINER_STATES,
    EVENT_LABELS,
    LABELS,
    LISTENER_STATES,
    PER_KIND,
    STATES,
    WAIT_LABELS,
    admission_lines,
    container_state,
    listener_line,
    transfer_lines,
    unknown_listener,
    validate_events,
    validate_listener,
    validated_admission,
    validated_transfers,
    waiting_lines,
)


def parse_report(output: str, instance: Any) -> dict[str, Any] | None:
    try:
        if len(output) > 16384:
            raise ValueError
        report = json.loads(output)
        checks = report["checks"]
        if (type(report.get("schema")) is not int or report["schema"] != 1
                or report.get("version") != instance.version or set(checks) != set(LABELS)
                or any(value not in STATES for value in checks.values())
                or type(report.get("ready")) is not bool):
            raise ValueError
        if report.get("edition") not in {None, instance.product.key}:
            raise ValueError
    except (ValueError, KeyError, TypeError):
        return None
    return report


def inspect(instance: Any, session: Any, *, details: bool = False) -> dict[str, Any] | None:
    """Read one bounded local observation; never trigger a network probe or retry."""
    command = "docker exec " + shlex.quote(instance.product.bot_container) + " python -B -m tgcloud.monitoring.readiness"
    try:
        code, output = session.run(command, timeout=20)
    except (ValueError, KeyError, TypeError, OSError, RuntimeError, TimeoutError):
        return None
    report = None if code else parse_report(output, instance)
    if report is None:
        return None
    checks = report["checks"]
    return report if details else {key: checks[key] for key in LABELS}


def check(instance: Any, session: Any, log: Callable[[str], None]) -> bool:
    return show_report(inspect(instance, session, details=True), log)


def show_report(report: dict[str, Any] | None, log: Callable[[str], None]) -> bool:
    if report is None:
        log("业务就绪未核实：运行中的 Bot 可能未支持本协议，或返回不完整；请核对版本与运行日志，不重启／重装。")
        return False
    checks = report["checks"]
    for line in status_rows(((label, STATES[checks[key]]) for key, label in LABELS.items()), indent=""):
        log(line)
    log(listener_line(report.get("listener")))
    for line in admission_lines(report.get("admission")):
        log(line)
    for line in transfer_lines(report.get("transfers")):
        log(line)
    if report.get("queue_wait") in {"download_slots", "download_stall"}:
        log("队列等待原因：" + WAIT_LABELS[report["queue_wait"]])
    ready = all(value == "ok" for value in checks.values())
    log("业务就绪：" + ("基础条件通过" if ready else "尚未全部确认")
        + "；以上为 Bot 基础条件，个人监听单独观察；不额外请求 Telegram/WebDAV，不代表实际转存完成。")
    return ready
