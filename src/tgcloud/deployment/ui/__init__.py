"""Shared host terminal UI helpers and signal-interruption handler."""
from __future__ import annotations

from typing import Any


def interrupted(_signal: int, _frame: Any) -> None:
    raise KeyboardInterrupt


def choose(ui: Any, prompt: str, values: tuple[str, ...], default: str = "") -> str:
    def validate(value):
        if value not in values:
            raise ValueError("请选择菜单中的序号")
        return value
    return ui.ask(prompt, default=default, validate=validate)
