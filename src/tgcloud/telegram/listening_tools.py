"""Administrator button flows for rules, testing summaries, recovery, and historical intake."""
from __future__ import annotations

import copy
import time
from collections import Counter
from collections.abc import Sequence
from typing import Any

from tgcloud.domain.actors import current_user
from tgcloud.domain.errors import safe_failure
from tgcloud.domain.planning import PlanningError
from tgcloud.listening import management as service
from tgcloud.listening.service import source_error
from tgcloud.monitoring.observations import (
    flow_summary,
    pressure_summary,
    queue_summary,
)
from tgcloud.persistence.inbox import QUEUE_PRESETS, QUEUE_STATES
from tgcloud.persistence.plans import source_display_name
from tgcloud.telegram import planning_views
from tgcloud.telegram.formatting import rule_summary

TEST_DETAIL_PAGE_SIZE = 5
TEST_CACHE_TTL_SECONDS = 300


def test_result(mid: int, matched: bool, reason: str, naming: dict[str, Any]) -> str:
    text = f"#{mid} {'匹配' if matched else '跳过'}：{reason}"
    if "filter_matched" in naming:
        text += "\n筛选规则：" + ("通过；" if naming["filter_matched"] else "未通过；") + naming["filter_reason"]
        text += "\n接收判断：" + naming["admission_reason"]
    return text + "\n" + naming["file_name"] + " → " + naming.get("effective_destination", naming.get("directory_preview") or "Bot 保存目录")


def classify_skip_reason(reason: str, *, has_attachment: bool = True) -> str:
    if not has_attachment or "没有附件" in reason or "不含附件" in reason or "不可下载" in reason:
        return "不含附件"
    if "受保护" in reason or "不允许" in reason:
        return "来源受限"
    if "至少" in reason or "小于最小" in reason or "过小" in reason:
        return "文件过小"
    if "上限" in reason or "超过最大" in reason or "过大" in reason:
        return "文件过大"
    if "大小" in reason:
        return "文件大小不符"
    if "排除" in reason:
        return "排除关键词"
    if "类型" in reason:
        return "类型不符"
    if "后缀" in reason:
        return "后缀不符"
    if "关键词" in reason:
        return "关键词未命中"
    if "文件名" in reason:
        return "文件名不符"
    return reason[:18] or "未命中规则"


def test_summary_text(
    title: str,
    results: Sequence[tuple[int, bool, str, dict[str, Any]]],
    *,
    header: str = "🧪 规则测试",
    footer: str = "只读测试，未创建任何转存任务。",
) -> str:
    total = len(results)
    if not total:
        return f"{header} · {title}\n\n测试消息：0 条\n暂无可测试的最近消息。\n{footer}"
    matched_rule = 0
    actionable = 0
    dup_count = 0
    unmatched = 0
    skips: Counter[str] = Counter()
    for _mid, matched, reason, naming in results:
        rule_ok = bool(naming.get("filter_matched", matched))
        admission = str(naming.get("admission_reason") or "")
        is_dup = bool(naming.get("duplicate")) or reason.startswith("重复") or admission.startswith("重复")
        if rule_ok:
            matched_rule += 1
            if is_dup:
                dup_count += 1
            else:
                actionable += 1
        else:
            unmatched += 1
            cat = classify_skip_reason(
                str(naming.get("filter_reason") or reason),
                has_attachment=bool(naming.get("has_attachment", True)),
            )
            skips[cat] += 1
    lines = [
        f"{header} · {title}",
        "",
        f"测试消息：{total} 条",
        "",
        f"✅ 符合条件：{matched_rule} 条",
        f"   可转存：{actionable} 条",
        f"   已转存：{dup_count} 条",
        "",
        f"⏭ 不符合条件（跳过）：{unmatched} 条",
    ]
    for reason_label, count in skips.most_common():
        lines.append(f"   {reason_label}：{count} 条")
    if footer:
        lines.extend(("", footer))
    return "\n".join(lines)


def cache_test_results(
    owner: Any,
    actor: int,
    title: str,
    results: Sequence[tuple[int, bool, str, dict[str, Any]]],
) -> None:
    store = vars(owner).setdefault("_rule_test_cache", {})
    now = time.monotonic()
    for key in [k for k, v in store.items() if float(v.get("expires", 0)) <= now]:
        store.pop(key, None)
    while len(store) >= 8:
        store.pop(next(iter(store)), None)
    store[int(actor)] = {
        "title": title,
        "results": list(results),
        "expires": now + TEST_CACHE_TTL_SECONDS,
    }


def render_test_detail_page(
    owner: Any,
    actor: int,
    *,
    page: int = 1,
    back_action: tuple[Any, ...],
    edit_action: tuple[Any, ...] | None = None,
) -> tuple[str, list[list[Any]]]:
    store = vars(owner).get("_rule_test_cache", {})
    entry = store.get(int(actor))
    if not entry or float(entry.get("expires", 0)) <= time.monotonic():
        return (
            "规则测试明细已过期，请重新测试规则。",
            [[planning_views.token_button(owner, actor, "返回来源", back_action)]],
        )
    results: list[tuple[int, bool, str, dict[str, Any]]] = entry["results"]
    total = len(results)
    pages = max(1, (total + TEST_DETAIL_PAGE_SIZE - 1) // TEST_DETAIL_PAGE_SIZE)
    current = max(1, min(page, pages))
    start = (current - 1) * TEST_DETAIL_PAGE_SIZE
    subset = results[start:start + TEST_DETAIL_PAGE_SIZE]
    body = (
        f"🧪 规则测试详情 · {entry['title']}（第 {current}/{pages} 页）\n\n"
        + ("\n\n".join(test_result(mid, m, reason, naming) for mid, m, reason, naming in subset) or "暂无明细。")
    )
    rows: list[list[Any]] = []
    nav: list[Any] = []
    if current > 1:
        nav.append(
            planning_views.token_button(
                owner, actor, "上一页", ("listen-tool", "test-detail", current - 1, back_action, edit_action)
            )
        )
    if current < pages:
        nav.append(
            planning_views.token_button(
                owner, actor, "下一页", ("listen-tool", "test-detail", current + 1, back_action, edit_action)
            )
        )
    if nav:
        rows.append(nav)
    footer: list[Any] = []
    if edit_action is not None:
        footer.append(planning_views.token_button(owner, actor, "修改规则", edit_action))
    footer.append(planning_views.token_button(owner, actor, "返回来源", back_action))
    rows.append(footer)
    return body, rows


async def templates(
    owner: Any, event: Any, sid: int, notice: str = "", *, back_page: int = 1
) -> None:
    actor = current_user(owner.settings.allowed_user_id)
    repo = service.repository(owner, actor)
    source = repo.source(actor, sid)
    _, value = service.template_store(repo, actor)
    b = lambda label, *action: planning_views.token_button(owner, actor, label, ("listen-tool", *action))
    rows = [[b("保存当前已生效规则为方案", "save-name", sid, source["revision"], back_page)]]
    rows += [[b(item["name"], "choose-template", sid, item["id"], value["revision"], back_page)] for item in value["items"]]
    rows += [[planning_views.token_button(owner, actor, "返回来源", ("source", sid, back_page))]]
    header = (notice + "\n\n") if notice else ""
    empty_note = "\n暂无已保存方案。" if not value["items"] else ""
    await planning_views.output(
        event,
        header + "规则方案（仅管理员）\n最多保存 8 个方案；仅复制筛选条件，不改命名、保存目录或自动／确认模式。\n点击方案可选择来源、预览并应用。" + empty_note,
        rows,
    )


async def selection(owner: Any, event: Any, context: dict[str, Any]) -> None:
    actor = current_user(owner.settings.allowed_user_id)
    repo = service.repository(owner, actor)
    _, store = service.template_store(repo, actor)
    item = next((x for x in store["items"] if x["id"] == context["template"]), None)
    if item is None or store["revision"] != context["revision"]:
        raise PlanningError("规则方案已变化，请重新打开。")
    back_page = int(context.get("back_page", 1))
    b = lambda label, *action: planning_views.token_button(owner, actor, label, ("listen-tool", *action))
    rows = []
    for source in repo.sources(actor):
        label = ("☑ " if source["id"] in context["targets"] else "☐ ") + source_display_name(source)[:24]
        rows.append([b(label, "toggle-source", context, source["id"], source["revision"])])
    rows += [
        [b("预览所选来源变化", "template-offer", context)],
        [b("删除此方案", "template-delete-offer", context)],
        [b("返回规则方案", "templates", context["sid"], back_page)],
    ]
    await planning_views.output(
        event,
        "应用规则方案：" + item["name"] + "\n" + rule_summary(item["rules"], compact=True)
        + f"\n已选 {len(context['targets'])} 个来源，一次最多 8 个；预览确认后生效。",
        rows,
    )


async def failures(
    owner: Any,
    event: Any,
    sid: int,
    before: int = 0,
    notice: str = "",
    *,
    back_page: int = 1,
    before_stack: tuple[int, ...] | None = None,
) -> None:
    actor = current_user(owner.settings.allowed_user_id)
    stack = before_stack if before_stack else (before,)
    rows = service.failed_page(owner, actor, sid, stack[-1])
    source = service.repository(owner, actor).source(actor, sid)
    b = lambda label, *action: planning_views.token_button(owner, actor, label, ("listen-tool", *action))
    text = (notice + "\n\n" if notice else "") + f"监听失败恢复（第 {len(stack)} 页）\n只恢复确认过的下载失败；授权错误和远端不确定文件需单独核对。\n"
    buttons: list[list[Any]] = []
    candidates = []
    back_failures = ("listen-tool", "failures", sid, stack[-1], back_page, stack)
    for task in rows[:5]:
        reason = service.recovery_reason(task)
        text += f"\n#{task['id']} {task['file_name'][:80]}\n{safe_failure(task.get('error') or '')}\n{reason}\n"
        row = [planning_views.token_button(owner, actor, f"查看任务 #{task['id']}", ("task-detail", task["id"], back_failures))]
        if reason in {"可确认重试", "旧版下载失败；确认后仍需重新核验来源"}:
            snapshot = (task["id"], task["updated_at"])
            candidates.append(snapshot)
            row.append(b(f"预览恢复 #{task['id']}", "retry-offer", sid, source["revision"], [snapshot], back_page, stack))
        buttons.append(row)
    if candidates:
        buttons.append([b("预览恢复本页可重试任务", "retry-offer", sid, source["revision"], candidates, back_page, stack)])
    nav: list[Any] = []
    if len(stack) > 1:
        nav.append(b("上一页", "failures", sid, stack[-2], back_page, stack[:-1]))
    if len(rows) > 5:
        next_before = int(rows[4]["id"])
        nav.append(b("下一页", "failures", sid, next_before, back_page, (*stack, next_before)))
    if nav and rows:
        buttons.append(nav)
    buttons.append([planning_views.token_button(owner, actor, "返回来源", ("source", sid, back_page))])
    await planning_views.output(event, text + ("暂无失败记录。" if not rows else ""), buttons)


async def _handle_template_callbacks(
    owner: Any, event: Any, actor: int, repo: Any, action: str, values: list[Any]
) -> bool:
    b = lambda label, *a: planning_views.token_button(owner, actor, label, ("listen-tool", *a))
    if action == "templates":
        sid = values[0]
        back_page = int(values[1]) if len(values) > 1 else 1
        await templates(owner, event, sid, back_page=back_page)
    elif action == "save-name":
        sid, rev = values[0], values[1]
        back_page = int(values[2]) if len(values) > 2 else 1
        await planning_views.ask(
            owner,
            event,
            ("tools-name", sid, rev, back_page),
            "填写规则方案名称（1～32 字）；保存当前来源已生效的筛选条件。",
        )
    elif action == "choose-template":
        sid, identity, revision = values[:3]
        back_page = int(values[3]) if len(values) > 3 else 1
        await selection(
            owner,
            event,
            {"sid": sid, "template": identity, "revision": revision, "targets": {}, "back_page": back_page},
        )
    elif action == "toggle-source":
        context, sid, revision = values
        context = copy.deepcopy(context)
        if sid in context["targets"]:
            context["targets"].pop(sid)
        elif len(context["targets"]) < 8:
            context["targets"][sid] = revision
        else:
            raise PlanningError("一次最多选择 8 个来源。")
        await selection(owner, event, context)
    elif action == "template-offer":
        context = values[0]
        _, store = service.template_store(repo, actor)
        item = next((x for x in store["items"] if x["id"] == context["template"]), None)
        if not context["targets"] or item is None or store["revision"] != context["revision"]:
            raise PlanningError("请选择来源；方案变化后请重新预览。")
        text = "确认应用以下筛选变化？命名、目录、启停和转存模式保持原值。\n新规则：\n" + rule_summary(item["rules"], compact=True)
        for sid, revision in context["targets"].items():
            source = repo.source(actor, sid)
            if source["deleted"] or source["revision"] != revision:
                raise PlanningError("来源已变化，请重新选择。")
            text += "\n\n" + source_display_name(source) + " 原规则：\n" + rule_summary(source["config"]["rules"], compact=True)
        await planning_views.output(
            event,
            text,
            [[b("确认应用所选来源", "template-apply", context)], [b("返回选择", "selection", context)]],
        )
    elif action == "selection":
        await selection(owner, event, values[0])
    elif action == "template-apply":
        context = values[0]
        count = service.apply_template(owner, actor, context["template"], context["revision"], list(context["targets"].items()))
        await templates(
            owner,
            event,
            context["sid"],
            f"已应用 {count} 个来源；历史任务保持接收时的规则。",
            back_page=int(context.get("back_page", 1)),
        )
    elif action == "template-delete-offer":
        context = values[0]
        await planning_views.output(
            event,
            "确认删除这个规则方案？已应用到来源的规则继续保留。",
            [[b("确认删除方案", "template-delete", context)], [b("取消返回", "selection", context)]],
        )
    elif action == "template-delete":
        context = values[0]
        service.delete_template(owner, actor, context["template"], context["revision"])
        await templates(
            owner,
            event,
            context["sid"],
            "规则方案已删除。",
            back_page=int(context.get("back_page", 1)),
        )
    else:
        return False
    return True


async def callback(owner: Any, event: Any, args: Sequence[Any]) -> None:
    actor = current_user(owner.settings.allowed_user_id)
    repo = service.repository(owner, actor)
    action, *values = args
    b = lambda label, *a: planning_views.token_button(owner, actor, label, ("listen-tool", *a))
    try:
        if await _handle_template_callbacks(owner, event, actor, repo, action, values):
            return
        if action == "backlog":
            page_idx = int(values[0]) if values else 0
            back_page = int(values[1]) if len(values) > 1 else 1
            entries = repo.deleted_backlog(actor)
            size = planning_views.LISTEN_PAGE_SIZE
            page_idx = max(0, min(page_idx, max(0, (len(entries) - 1) // size)))
            rows = [
                [b(f"#{s['id']} {str(s['title'])[:20]} · {s['total']} 项", "backlog-offer", s["id"], s["revision"], page_idx, back_page)]
                for s in entries[page_idx * size:(page_idx + 1) * size]
            ]
            nav = [
                b(label, "backlog", n, back_page)
                for label, n in (("上一页", page_idx - 1), ("下一页", page_idx + 1))
                if 0 <= n * size < len(entries)
            ]
            if nav:
                rows.append(nav)
            rows.append([b("返回监听队列", "queue", back_page)])
            await planning_views.output(
                event,
                "已删除来源 · 选择来源核对排队任务" if entries else "已无已删除来源的排队任务。",
                rows,
            )
        elif action == "backlog-offer":
            sid, rev, page_idx = int(values[0]), int(values[1]), int(values[2])
            back_page = int(values[3]) if len(values) > 3 else 1
            source = repo.source(actor, sid)
            if not source["deleted"] or source["revision"] != rev:
                raise PlanningError("来源已变化，请刷新。")
            pending_ids = repo.pending_downloads(actor, sid)
            rows = [[b("确认取消排队", "cancel-backlog", sid, rev, pending_ids, False, back_page)]] if pending_ids else []
            rows.append([b("返回已删除来源", "backlog", page_idx, back_page)])
            await planning_views.output(
                event,
                f"#{sid} {str(source['title'])[:30]} · 可取消 {len(pending_ids)} 项\n"
                "仅取消未开始的任务，包括仍可读取的任务。保留回队任务、本地和云端文件。",
                rows,
            )
        elif action == "cancel-backlog":
            sid, rev, pending_ids, delete = int(values[0]), int(values[1]), values[2], bool(values[3])
            back_page = int(values[4]) if len(values) > 4 else 1
            count = repo.cancel_backlog(actor, sid, rev, pending_ids, delete=delete)
            rows = [[planning_views.token_button(owner, actor, "返回监听管理", ("listen", back_page))]]
            if not delete:
                rows.insert(0, [b("返回已删除来源", "backlog", 0, back_page)])
            await planning_views.output(
                event,
                ("来源已删除。" if delete else "") + f"已取消 {count} 项排队任务。",
                rows,
            )
        elif action in {"queue", "queue-set"}:
            inbox = owner.listener.inbox
            if action == "queue-set":
                expected, target_preset = str(values[0]), str(values[1])
                back_page = int(values[2]) if len(values) > 2 else 1
                current = inbox.preset()
                if current != expected:
                    raise PlanningError("队列设置已变化，请刷新。")
                if target_preset != current:
                    with repo.transaction(actor, admin=True):
                        if inbox.preset() != expected:
                            raise PlanningError("队列设置已变化，请刷新。")
                        inbox.configure(target_preset)
            else:
                back_page = int(values[0]) if values else 1
            current = inbox.preset()
            soft, hard = inbox.limits()
            depth = owner.db.count_states(QUEUE_STATES)
            pressure = pressure_summary(depth, hard)
            rows = [
                [b(("✓ " if key == current else "") + f"{label} · {a} / {z}", "queue-set", current, key, back_page)]
                for (key, (a, z)), label in zip(QUEUE_PRESETS.items(), ("小队列", "标准", "大队列"))
            ]
            backlog = sum(int(row["total"]) for row in repo.deleted_backlog(actor))
            if backlog:
                rows.append([b(f"已删除来源 · {backlog} 项排队", "backlog", 0, back_page)])
            rows.append([planning_views.token_button(owner, actor, "返回监听管理", ("listen", back_page))])
            await planning_views.output(
                event,
                f"监听队列 · 当前 {depth} / {hard}（含手动下载）\n"
                f"{queue_summary(owner)}\n"
                f"{flow_summary(owner)}\n"
                + (pressure + "\n" if pressure else "")
                + f"优先调度 {soft} 项，其他任务仅登记，不预占下载空间。"
                "达到接收上限会延后处理，超过 6 小时可能漏收。\n"
                "选择调度范围 / 接收上限，立即生效。调小不删除已有任务。",
                rows,
            )
        elif action == "test-detail":
            page, back_action, edit_action = values
            text, rows = render_test_detail_page(
                owner, actor, page=page, back_action=back_action, edit_action=edit_action
            )
            await planning_views.output(event, text, rows)
        elif action == "failures":
            sid = values[0]
            before = int(values[1]) if len(values) > 1 else 0
            back_page = int(values[2]) if len(values) > 2 else 1
            stack = tuple(values[3]) if len(values) > 3 else None
            await failures(owner, event, sid, before, back_page=back_page, before_stack=stack)
        elif action == "retry-offer":
            sid, revision, snapshots = values[:3]
            back_page = int(values[3]) if len(values) > 3 else 1
            stack = tuple(values[4]) if len(values) > 4 else (0,)
            service.live(owner, actor, sid, revision)
            await planning_views.output(
                event,
                f"确认恢复 {len(snapshots)} 个下载失败任务？\n将逐项重新核验附件；只排队原任务，不新建副本。限流、资源与额度检查继续有效。",
                [
                    [b("确认小批恢复", "retry-commit", sid, revision, snapshots, back_page, stack)],
                    [b("取消返回失败列表", "failures", sid, stack[-1], back_page, stack)],
                ],
            )
        elif action == "retry-commit":
            sid, revision, snapshots = values[:3]
            back_page = int(values[3]) if len(values) > 3 else 1
            stack = tuple(values[4]) if len(values) > 4 else (0,)
            await planning_views.output(event, "正在逐项核验原附件；本批最多 5 项、30 秒，尚未核验的任务保持原状态。")
            count = await service.retry_confirmed(owner, actor, sid, revision, snapshots)
            await failures(
                owner,
                event,
                sid,
                stack[-1],
                notice=f"已重新排队 {count}/{len(snapshots)} 项；变化、受限或需核对的任务保持原记录。",
                back_page=back_page,
                before_stack=stack,
            )
        elif action == "history":
            sid = values[0]
            back_page = int(values[1]) if len(values) > 1 else 1
            service.live(owner, actor, sid)
            await planning_views.output(
                event,
                "历史补拉（管理员手动操作）\n先只读预览，最多检查 100 条、20 秒；确认后最多登记 5 个待确认计划，不改变正常监听进度。",
                [[b(f"预览最近 {hours} 小时", "history-preview", sid, hours, back_page)] for hours in (1, 6, 24)]
                + [[planning_views.token_button(owner, actor, "返回来源", ("source", sid, back_page))]],
            )
        elif action == "history-preview":
            sid, hours = values[:2]
            back_page = int(values[2]) if len(values) > 2 else 1
            await planning_views.output(event, "正在只读预览历史；最多检查 100 条、20 秒，不会开始下载。")
            preview = await service.history_preview(owner, actor, sid, hours)
            text = (
                f"历史预览：最近 {hours} 小时\n已检查 {preview['checked']} 条；符合且未重复 {preview['found']} 个附件。\n"
                + ("本次范围扫描完成。" if preview["complete"] else preview["notice"])
                + "\n本页最多登记 5 项，余下可重新预览；全部进入待确认，不自动转存。"
            )
            for key, count in preview["skips"].items():
                text += f"\n{key}：{count}"
            for candidate in preview["candidates"]:
                text += f"\n#{candidate['item']['message_id']} {candidate['naming']['file_name']}"
            rows = [[b("确认登记本页待确认计划", "history-commit", preview, back_page)]] if preview["candidates"] else []
            rows += [[b("返回时间范围", "history", sid, back_page)]]
            await planning_views.output(event, text, rows)
        elif action == "history-commit":
            preview = values[0]
            back_page = int(values[1]) if len(values) > 1 else 1
            count = await service.register_history(owner, actor, preview)
            await planning_views.output(
                event,
                f"已登记 {count} 个待确认计划；没有推进正常监听进度。\n请在待确认列表核对名称、目录并确认转存。",
                [
                    [planning_views.token_button(owner, actor, "打开待确认列表", ("pending", 0, (0,), ("source", preview["source"], back_page)))],
                    [b("继续历史预览", "history", preview["source"], back_page)],
                ],
            )
        else:
            raise PlanningError("监听操作无效，请刷新。")
    except Exception as exc:  # noqa: BLE001 - never expose remote exceptions/credentials
        message = str(exc) if isinstance(exc, PlanningError) else source_error(exc)
        await planning_views.output(
            event,
            "操作未完成：" + message,
            [[planning_views.token_button(owner, actor, "返回监听管理", ("listen", 1))]],
        )


async def name_input(owner: Any, event: Any, args: Sequence[Any], value: str) -> None:
    actor = current_user(owner.settings.allowed_user_id)
    sid, revision = args[0], args[1]
    back_page = int(args[2]) if len(args) > 2 else 1
    service.save_template(owner, actor, sid, revision, value)
    planning_views.interactions(owner).pop(actor, None)
    await templates(owner, event, sid, "规则方案已保存。", back_page=back_page)


async def run_source_test(
    owner: Any, event: Any, actor: int, repo: Any, sid: int, page: int = 1
) -> None:
    source = repo.source(actor, sid)
    title = source_display_name(source)
    results = await owner.listener.test(actor, sid)
    cache_test_results(owner, actor, title, results)
    summary = test_summary_text(title, results)
    back_act = ("source", sid, page)
    edit_act = ("rules", sid, source["revision"], page)
    buttons: list[list[Any]] = []
    if results:
        buttons.append([
            planning_views.token_button(
                owner, actor, "查看详情", ("listen-tool", "test-detail", 1, back_act, edit_act)
            )
        ])
    buttons.append([
        planning_views.token_button(owner, actor, "修改规则", edit_act),
        planning_views.token_button(owner, actor, "返回来源", back_act),
    ])
    await planning_views.output(event, summary, buttons)
