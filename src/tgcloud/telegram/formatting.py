"""Pure label constants, input parsers, and summary formatters for Telegram UI."""
from __future__ import annotations

import re
from decimal import Decimal
from typing import Any

from tgcloud.domain import rules
from tgcloud.domain.planning import PlanningError, profile
from tgcloud.telegram.views import format_bytes

MODES = {
    "compatible": "兼容命名（有效原名优先）",
    "caption": "说明标题优先",
    "template": "字段模板",
}
SCOPES = {"both": "文件名和说明", "name": "文件名", "caption": "说明文字"}
NAMES = {"contains": "包含文字", "exact": "完全相同", "glob": "通配匹配（*、?）"}
LABELS = {
    "keywords": "包含关键词",
    "exclude": "排除关键词",
    "extensions": "文件后缀",
    "names": "文件名条件",
    "prefixes": "清理前缀",
    "suffixes": "清理后缀",
}
FIELD_LABELS = dict(
    zip(
        (
            "title",
            "episode",
            "season",
            "chapter",
            "year",
            "resolution",
            "language",
            "version",
        ),
        ("标题", "集数", "季数", "章节", "年份", "分辨率", "语言", "版本"),
    )
)
TYPES = ("视频", "图片", "音频", "文档", "压缩包", "其他文件")


def size_input(value: str) -> int:
    text = value.strip()
    if text == "0":
        return 0
    match = re.fullmatch(
        r"(\d+(?:\.\d{1,3})?)\s*(B|K|KB|KIB|M|MB|MIB|G|GB|GIB|T|TB|TIB)?",
        text,
        re.IGNORECASE,
    )
    if not match:
        raise PlanningError(
            "请输入大小，例如 100 MB、1.5 GB 或 50m；0 表示不限，纯数字按 MB。"
        )
    power = {
        "B": 0,
        "K": 1,
        "KB": 1,
        "KIB": 1,
        "M": 2,
        "MB": 2,
        "MIB": 2,
        "G": 3,
        "GB": 3,
        "GIB": 3,
        "T": 4,
        "TB": 4,
        "TIB": 4,
    }[match[2].upper() if match[2] else "MB"]
    result = Decimal(match[1]) * 1024**power
    if result != int(result) or not 0 <= result <= 100 * 1024**4:
        raise PlanningError("大小须为有效整数字节，最多 100 TB。")
    return int(result)


def lines_input(text: str, key: str) -> list[str]:
    values = (
        re.split(r"[\s,，、]+", text.strip())
        if key == "extensions"
        else re.split(r"[\r\n,，]+", text)
    )
    values = list(dict.fromkeys(v.strip() for v in values if v.strip()))
    limit, length = (12, 80) if key in {"prefixes", "suffixes"} else (20, 100)
    if (
        not values
        or len(values) > limit
        or any(len(v) > length or any(ord(c) < 32 for c in v) for v in values)
    ):
        raise PlanningError(
            f"请填写内容（支持换行或中英文逗号分隔），最多 {limit} 项，每项最多 {length} 字；清空请使用按钮。"
        )
    if key == "extensions":
        values = [rules.norm(v).lstrip(".") for v in values]
        if any(
            not v or len(v) > 24 or any(not (c.isalnum() or c == ".") for c in v)
            for v in values
        ):
            raise PlanningError("文件后缀格式不正确，例如 mp4、mkv。")
    return values


def rule_summary(value: dict[str, Any], *, compact: bool = False) -> str:
    config = rules.validate(value)
    groups = []
    for i, g in enumerate(config["groups"], 1):
        parts = []
        for key, label in (
            ("types", "类型"),
            ("extensions", "后缀"),
            ("names", "文件名"),
            ("keywords", "关键词"),
        ):
            if g[key]:
                content = (
                    "、".join(v[:40] + ("…" if len(v) > 40 else "") for v in g[key][:3])
                    if compact
                    else "、".join(g[key])
                )
                if compact and len(g[key]) > 3:
                    content += f" 等 {len(g[key])} 项"
                if key == "keywords":
                    content += (
                        "（全部包含）" if g["keyword_mode"] == "all" else "（任意一个）"
                    )
                if key == "names":
                    content += "（" + NAMES[g["name_mode"]] + "）"
                parts.append(label + "：" + content)
        groups.append(f"条件组 {i}：" + "；".join(parts))

    text = "\n".join(groups) if groups else "接收全部附件（仍受下方限制）"
    return (
        text
        + ("\n组内条件全部满足，任意一组满足即可。" if len(groups) > 1 else "")
        + "\n排除："
        + (
            (
                "、".join(config["exclude"][:3])
                + (
                    f" 等 {len(config['exclude'])} 项"
                    if len(config["exclude"]) > 3
                    else ""
                )
            )
            if compact and config["exclude"]
            else "、".join(config["exclude"]) or "无"
        )
        + "\n大小："
        + (format_bytes(config["min_bytes"]) if config["min_bytes"] else "不限下限")
        + " 至 "
        + (format_bytes(config["max_bytes"]) if config["max_bytes"] else "不限上限")
        + "\n文字范围："
        + SCOPES[config["scope"]]
        + (
            "\n排除范围：" + SCOPES[config["exclude_scope"]]
            if config.get("exclude_scope", "same") != "same"
            else ""
        )
    )


def profile_summary(value: dict[str, Any] | None) -> str:
    p = profile(value)
    return (
        "命名："
        + MODES[p["mode"]]
        + "\n模板："
        + p["template"]
        + "\n清理前缀："
        + ("、".join(p["prefixes"]) or "无")
        + "\n清理后缀："
        + ("、".join(p["suffixes"]) or "无")
        + "\n标题标记："
        + (p["label"] or "未设置")
    )
