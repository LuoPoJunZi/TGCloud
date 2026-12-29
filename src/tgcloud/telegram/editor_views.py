"""Page renderers and input prompts for the interactive Telegram editor."""
from __future__ import annotations

import time
from collections.abc import Callable
from typing import Any

from tgcloud.domain.planning import PlanningError
from tgcloud.domain.source_directories import description
from tgcloud.persistence.plans import source_display_name
from tgcloud.telegram.views import format_bytes, truncate_display

from .editor_state import (
    FIELD_LABELS,
    LABELS,
    MODES,
    NAMES,
    SCOPES,
    TYPES,
    aliases,
    button,
    group,
    profile_summary,
    require,
    rule_summary,
    target_list,
    ui,
)

TITLE = "设置草稿（保存后生效，5 分钟无操作过期）\n"


def _render_rules_pages(
    b: Callable[..., Any], d: Any, page: str, *, can_copy: bool = False
) -> tuple[str, list[Any], bool] | None:
    if page == "rules":
        try:
            summary = rule_summary(d.config["rules"], compact=True)
        except PlanningError:
            summary = "尚有未完成的条件组，请逐项填写；空条件不会接收全部附件。"
        if d.config["rules"]["groups"]:
            text = TITLE + "筛选规则\n当前编辑：条件组 " + str(d.group + 1) + "\n" + summary
            rows = [
                [b("媒体类型", "page", "types"), b("文件后缀", "list", "extensions")],
                [b("包含关键词", "list", "keywords"), b("排除关键词", "list", "exclude")],
                [b("文件名条件", "list", "names"), b("文件大小", "page", "sizes")],
                [b("匹配范围", "page", "scope"), b("组合条件", "page", "groups")],
            ]
        else:
            text = (
                TITLE
                + "筛选规则\n当前状态：未设置包含条件组（接收全部附件）\n"
                + summary
                + "\n如需按类型、后缀或关键词筛选，请先在「组合条件」添加条件组。"
            )
            rows = [
                [b("排除关键词", "list", "exclude"), b("文件大小", "page", "sizes")],
                [b("匹配范围", "page", "scope"), b("组合条件", "page", "groups")],
            ]
        if can_copy:
            rows.append([b("复制已有规则", "copy-rules", 1), b("测试规则", "page", "sample")])
        else:
            rows.append([b("测试规则", "page", "sample")])
        return text, rows, True
    if page == "types":
        selected = group(d)["types"]
        text = TITLE + "媒体类型（多选）；不限制类型时仍须有其他筛选条件。"
        rows = [[b(("☑ " if value in selected else "☐ ") + value, "type", value)] for value in TYPES]
        rows += [[b("不限类型", "type", ""), b("返回规则", "page", "rules")]]
        return text, rows, False
    if page == "sizes":
        r = d.config["rules"]
        text = (
            TITLE + "文件大小\n最小："
            + (format_bytes(r["min_bytes"]) if r["min_bytes"] else "不限")
            + "\n最大："
            + (format_bytes(r["max_bytes"]) if r["max_bytes"] else "不限")
        )
        rows = [
            [b("修改最小值", "input", "min_bytes"), b("修改最大值", "input", "max_bytes")],
            [b("返回规则", "page", "rules")],
        ]
        return text, rows, False
    if page == "scope":
        text = TITLE + "文字匹配范围：" + SCOPES[d.config["rules"]["scope"]]
        rows = [[b(label, "choice", "scope", key)] for key, label in SCOPES.items()] + [
            [b("返回规则", "page", "rules")]
        ]
        return text, rows, False
    if page == "exclude-scope":
        text = TITLE + "排除词匹配范围；只改排除词，不改变包含条件的文字范围。"
        rows = [[b(label, "choice", "exclude_scope", key)] for key, label in {"same": "沿用文字范围", **SCOPES}.items()]
        rows += [[b("返回排除关键词", "list", "exclude")]]
        return text, rows, False
    if page == "groups":
        text = TITLE + "组合条件：组内全部满足，组间满足任意一组。最多 8 组；新组必须填写条件后才能保存。"
        rows = [
            [b(f"编辑条件组 {i + 1}", "group", i), b("删除此组", "drop-group", i)]
            for i in range(len(d.config["rules"]["groups"]))
        ]
        rows += [
            [b("添加条件组", "add-group"), b("接收全部附件", "page", "all-offer")],
            [b("返回规则", "page", "rules")],
        ]
        return text, rows, False
    if page == "all-offer":
        return (
            "确认清除包含条件、接收所有类型附件？排除词和大小限制继续有效。仅保存后生效。",
            [[b("确认接收全部", "all")], [b("返回组合条件", "page", "groups")]],
            False,
        )
    return None


def _render_list_pages(b: Callable[..., Any], d: Any, page: str) -> tuple[str, list[Any], bool] | None:
    if page.startswith("list:"):
        key = page.split(":", 1)[1]
        values = target_list(d, key)
        text = TITLE + LABELS[key] + "\n" + ("\n".join(f"{i}. {v}" for i, v in enumerate(values, 1)) or "未设置")
        rows: list[list[Any]] = [
            [b("添加", "input", key, "add"), b("替换列表", "input", key, "replace")],
        ]
        if values:
            rows.append([b("删除一项", "page", "delete:" + key), b("清空列表", "clear", key)])
        if key == "keywords":
            rows += [[
                b("☑ 任意一个" if group(d)["keyword_mode"] == "any" else "任意一个", "choice", "keyword_mode", "any"),
                b("☑ 全部包含" if group(d)["keyword_mode"] == "all" else "全部包含", "choice", "keyword_mode", "all"),
            ]]
        if key == "exclude":
            rows += [[b("排除匹配范围", "page", "exclude-scope")]]
        if key == "names":
            rows += [[b(label, "choice", "name_mode", mode)] for mode, label in NAMES.items()]
        rows += [[b("返回编辑", "page", "naming" if key in {"prefixes", "suffixes"} else "rules")]]
        return text, rows, False
    if page.startswith("delete:"):
        key = page.split(":", 1)[1]
        rows = [[b(f"{i + 1}. {v[:35]}", "remove", key, i)] for i, v in enumerate(target_list(d, key))]
        rows += [[b("返回列表", "list", key)]]
        return "选择要删除的一项：", rows, False
    return None


def _render_naming_pages(b: Callable[..., Any], d: Any, page: str) -> tuple[str, list[Any], bool] | None:
    if page == "naming":
        text = TITLE + profile_summary(d.config["profile"]) + "\n目录：" + (d.config["profile"]["directory"] or "沿用默认")
        rows = [
            [b("命名方式", "page", "naming-mode"), b("模板字段", "page", "template")],
            [b("清理前缀", "list", "prefixes"), b("清理后缀", "list", "suffixes")],
            [b("标题标记", "input", "label"), b("保存目录", "page", "profile-directory")],
            [b("预览命名", "page", "sample"), b("恢复默认方案", "page", "reset-profile")],
        ]
        return text, rows, True
    if page == "naming-mode":
        rows = [[b(label, "choice", "mode", key)] for key, label in MODES.items()] + [[b("返回命名", "page", "naming")]]
        return TITLE + "选择命名方式：", rows, False
    if page == "template":
        text = TITLE + "命名模板：" + d.config["profile"]["template"] + "\n点击增减字段；也可填写自定义模板。缺少的可选字段会省略。"
        rows = [
            [b(("☑ " if "{" + key + "}" in d.config["profile"]["template"] else "☐ ") + label, "template", key)]
            for key, label in FIELD_LABELS.items()
        ]
        rows += [[b("自定义模板", "input", "template"), b("返回命名", "page", "naming")]]
        return text, rows, False
    if page == "reset-profile":
        return (
            "恢复兼容命名默认方案？将清除本草稿的模板定制、清理词和命名目录覆盖；保存前仍可取消整个草稿。",
            [[b("确认恢复默认", "reset-profile")], [b("返回命名", "page", "naming")]],
            False,
        )
    return None


def _render_other_pages(b: Callable[..., Any], d: Any, repo: Any, actor: int, page: str) -> tuple[str, list[Any], bool]:
    if page.startswith("copy-rules:"):
        target_page = max(1, int(page.split(":", 1)[1]))
        others = [s for s in repo.sources(actor) if s["id"] != d.source]
        pages = max(1, (len(others) + 7) // 8)
        current = min(target_page, pages)
        subset = others[(current - 1) * 8:current * 8]
        lines = [
            TITLE + f"复制已有来源规则（第 {current}/{pages} 页）",
            "仅复制筛选规则到当前草稿；保存目录、转存模式、命名与启停状态保持不变。",
        ]
        rows: list[list[Any]] = []
        for s in subset:
            name = truncate_display(source_display_name(s), 24)
            rows.append([b(f"📋 {name}", "copy-rules-apply", s["id"])])
        if pages > 1:
            nav = []
            if current > 1:
                nav.append(b("上一页", "copy-rules", current - 1))
            if current < pages:
                nav.append(b("下一页", "copy-rules", current + 1))
            if nav:
                rows.append(nav)
        if not subset:
            lines.append("暂无其他可复制的监听来源。")
        rows.append([b("返回规则", "page", "rules")])
        return "\n".join(lines), rows, False
    if page in {"directory", "profile-directory"}:
        current = d.config["profile"]["directory"] if page == "profile-directory" else d.config["directory"]
        text = TITLE + "选择已授权目录\n当前：" + (description(d.config) if page == "directory" else current or "沿用默认")
        rows = [[b(alias, "directory", page, alias)] for alias in repo.directories(actor)]
        rows += [[b("沿用默认设置", "directory", page, "")]]
        if page == "directory":
            text += "\n来源目录分类独立于手动转存；只改变新计划，不移动已有文件。"
            rows.insert(0, [b("来源名称下按类型保存", "source-layout")])
            if d.config.get("directory_mode") == "source_type":
                text += "\n命名方案中的目录覆盖在此模式下不生效。"
        if page == "profile-directory":
            return text, rows + [[b("返回命名", "page", "naming")]], False
        return text, rows, True
    if page == "mode":
        text = TITLE + "转存模式：" + ("确认后转存" if d.config["confirmation"] else "自动转存")
        rows = [[b("自动转存", "choice", "confirmation", False), b("确认后转存", "choice", "confirmation", True)]]
        return text, rows, True
    if page == "sample":
        sample = d.sample
        text = (
            TITLE + "离线测试样例\n文件名：" + sample["original"] + "\n说明：" + sample["caption"]
            + "\n类型：" + sample["kind"] + "\n大小：" + format_bytes(sample["size"])
            + "\n不下载、不创建任务；不代表真实来源权限已通过。"
        )
        rows = [
            [b("修改文件名", "input", "sample-name"), b("修改说明", "input", "sample-caption")],
            [b("修改大小", "input", "sample-size"), b("修改类型", "page", "sample-type")],
            [b("测试当前样例", "preview")],
        ]
        if d.source is not None:
            rows += [[b("测试最近消息（草稿）", "recent")]]
        rows += [[b("返回编辑", "page", "naming" if d.kind in {"profile", "personal"} else "rules")]]
        return text, rows, False
    if page == "sample-type":
        rows = [[b(value, "sample-type", value)] for value in TYPES] + [[b("返回样例", "page", "sample")]]
        return "选择样例媒体类型：", rows, False
    if page == "aliases":
        text = "目录别名管理\n仅管理员；路径是 Bot 上传根目录内的相对子目录，不是服务器绝对路径。"
        rows = [[b(row["alias"], "alias", row["alias"])] for row in aliases(repo)]
        rows += [[b("新增目录别名", "alias", "")], [b("返回转存设置", "cancel")]]
        return text, rows, False
    if page == "alias-edit":
        text = (
            TITLE + "目录别名\n名称：" + (d.config["alias"] or "待填写")
            + "\n相对目录：" + (d.config["path"] or "待填写")
            + "\n授权：" + ("、".join(str(i) for i in d.config["owners"]) or "仅管理员")
        )
        rows = [
            [b("填写别名", "input", "alias-name"), b("填写相对目录", "input", "alias-path")],
            [b("选择授权成员", "page", "alias-users")],
        ]
        return text, rows, True
    if page == "alias-users":
        rows = [
            [b(("☑ " if user["id"] in d.config["owners"] else "☐ ") + user["name"], "alias-user", user["id"])]
            for user in repo.db.family_users(repo.admin)["users"]
            if user["enabled"]
        ]
        rows += [[b("返回目录设置", "page", "alias-edit")]]
        return TITLE + "点击选择已授权家人；不选择表示仅管理员。", rows, False
    raise PlanningError("编辑页面已失效，请重新打开。")


async def show(owner: Any, event: Any, d: Any, page: str, notice: str = "") -> None:
    actor, repo, d = require(owner, d.id, d.version)
    ui().interactions(owner).pop(actor, None)
    d.version += 1
    d.expires = time.monotonic() + 300

    def b(label: str, op: str, *args: Any) -> Any:
        return button(owner, actor, d, label, op, *args)

    can_copy = bool(
        page == "rules"
        and d.source is not None
        and sum(1 for s in repo.sources(actor) if s["id"] != d.source) > 0
    )
    rendered = (
        _render_rules_pages(b, d, page, can_copy=can_copy)
        or _render_list_pages(b, d, page)
        or _render_naming_pages(b, d, page)
        or _render_other_pages(b, d, repo, actor, page)
    )
    d.page = page
    text, rows, include_footer = rendered
    footer = [[b("保存修改", "save"), b("取消返回", "cancel")]] if include_footer else []
    await ui().output(event, (notice + "\n\n" if notice else "") + text, rows + footer)


async def prompt(owner: Any, event: Any, d: Any, key: str, operation: str = "replace") -> None:
    actor, _, d = require(owner, d.id, d.version)
    d.version += 1
    hints = {
        "min_bytes": "输入最小大小，例如 100 MB、1.5 GB；0 表示不限，纯数字按 MB。",
        "max_bytes": "输入最大大小，例如 2 GB；0 表示不限，纯数字按 MB。",
        "label": "输入说明中的标题标记，例如 标题：；输入 清空 取消标记。",
        "template": "填写模板，可使用 {title}、{episode} 等页面列出的字段，例如 {title} {episode}。",
        "sample-name": "输入样例文件名（包含后缀），例如 课程第1集.mp4；不是实际上传文件。",
        "sample-caption": "输入样例说明文字；输入 清空 表示没有说明。",
        "sample-size": "输入样例大小，例如 100 MB；需大于 0。",
        "alias-name": "输入便于选择的目录别名，例如 课程。",
        "alias-path": "输入 Bot 上传根目录内的相对目录，例如 课程/物理；不能以 / 开头。",
    }
    message = hints.get(
        key,
        "请输入"
        + LABELS.get(key, "内容")
        + "（支持换行或中英文逗号分隔），可填写多项。"
        + ("本次追加到列表。" if operation == "add" else "本次替换整份列表。"),
    )
    ui().interactions(owner)[actor] = (
        time.monotonic() + 300,
        ("editor-input", d.id, d.version, key, operation),
    )
    d.expires = time.monotonic() + 300
    await ui().output(
        event,
        message + "\n5 分钟内回复，填写完成后仍须保存草稿。",
        [[button(owner, actor, d, "取消填写", "page", d.page)]],
    )
