"""Offline regression suite for Bot UX optimizations across dashboard, listener, editor, and tasks."""
from __future__ import annotations

import tempfile
import time
import unittest
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, patch

from tests.fixtures.telegram import callback_data, event, message
from tests.fixtures.transfer import FakeRclone, make_service, make_settings
from tgcloud.domain import rules
from tgcloud.domain.actors import user_scope
from tgcloud.domain.planning import name_plan
from tgcloud.listening import account
from tgcloud.listening.service import Listener
from tgcloud.monitoring.resources import ResourceSnapshot
from tgcloud.persistence.plans import Plans
from tgcloud.persistence.sqlite import TaskDB
from tgcloud.telegram import editor, planning


class BotUxOptimizationTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.settings = make_settings(Path(self.temp.name))
        self.db = TaskDB(self.settings.data_dir / "ux.db")
        self.addCleanup(self.db.close)
        self.owner = make_service(self.settings, self.db)
        self.admin = self.settings.allowed_user_id
        self.owner.rclone = FakeRclone()
        self.owner.rclone.ensure_directory = AsyncMock()
        self.owner.download_window = NS(value=2)
        self.owner.upload_window = NS(value=2)
        self.owner.destination_healthy = True
        self.owner.destination_failure_kind = ""
        self.owner.destination_error = ""
        self.owner._destination_next_probe_at = 0.0
        self.owner.snapshot = ResourceSnapshot(
            10, 2 * 1024**3, 0, 60 * 1024**3, 0, time.time(),
            (("downloads", 60 * 1024**3),),
        )
        self.owner.listener = Listener(self.owner)
        self.repo = Plans(self.db, self.admin)
        self.scope = user_scope(self.admin)
        self.scope.__enter__()
        self.addCleanup(self.scope.__exit__, None, None, None)

    @staticmethod
    def _cb(actor: int, btn: object | None = None, *, data: bytes | None = None) -> NS:
        raw = callback_data(btn) if btn is not None else data
        return NS(
            sender_id=actor,
            chat_id=actor,
            data=raw,
            answer=AsyncMock(),
            edit=AsyncMock(),
            reply=AsyncMock(),
            respond=AsyncMock(),
        )

    @staticmethod
    def _find_btn(rows: list[list[object]], text_sub: str) -> object:
        for row in rows:
            for btn in row:
                if text_sub in btn.text:
                    return btn
        raise AssertionError(
            f"Button containing {text_sub!r} not found in {[b.text for r in rows for b in r]}"
        )

    def _task(self, mid: int = 1, *, file_name: str = "sample.mp4", size: int = 1024**2, **fields: object) -> dict:
        task, _ = self.db.create_task(
            chat_id=self.admin,
            message_id=mid,
            sender_id=self.admin,
            file_name=file_name,
            file_size=size,
        )
        if fields:
            self.db.update(task["id"], **fields)
        return self.db.get(task["id"])

    def _local_file(self, task_id: int, name: str = "sample.mp4", data: bytes = b"abcd") -> Path:
        self.settings.download_dir.mkdir(parents=True, exist_ok=True)
        path = self.settings.download_dir / f"{task_id}-{name}"
        path.write_bytes(data)
        return path

    # 1. Homepage dynamic abnormal status reasons
    def test_homepage_shows_specific_abnormal_reasons_without_extra_buttons(self) -> None:
        self.assertEqual(len(self.owner._user_home_buttons()), 2)
        self.owner.destination_healthy = False
        self.owner.destination_failure_kind = "unauthorized"
        self.assertIn("🔴 WebDAV 认证异常", self.owner._format_status())

        self.owner.destination_failure_kind = "permission"
        self.assertIn("🔴 WebDAV 权限异常", self.owner._format_status())

        self.owner.destination_failure_kind = "rate_limited"
        self.owner._destination_next_probe_at = time.monotonic() + 25
        status = self.owner._format_status()
        self.assertIn("🟡 网关冷却中（剩余", status)

        self.owner.destination_healthy = True
        self.owner.destination_failure_kind = ""
        self.owner.snapshot = replace(self.owner.snapshot, memory_available=1024)
        self.assertIn("🔴 内存保护触发", self.owner._format_status())

        self.owner.snapshot = replace(
            self.owner.snapshot, memory_available=2 * 1024**3, disk_free=1024
        )
        self.assertIn("🔴 磁盘空间不足", self.owner._format_status())

    # 2. Listening management dynamic buttons, 8/page pagination, remarks, and page preservation
    async def test_listening_dynamic_buttons_pagination_and_remarks(self) -> None:
        for i in range(1, 11):
            src = self.repo.save_source(
                self.admin, account=42, chat=-1000 - i, title=f"原始频道名称_{i}",
                cursor=0, config={"rules": rules.defaults()},
            )
            if i == 10:
                self.db._conn.execute(
                    "UPDATE listener_sources SET status='来源或附件读取被拒绝，已暂停' WHERE id=?",
                    (src["id"],),
                )

        # Not logged in: shows login tutorial and only 启用监听 + 刷新状态
        e = event(self.admin)
        await planning.listening(self.owner, e, page=1)
        text_unauth = e.reply.await_args.args[0]
        rows_unauth = e.reply.await_args.kwargs["buttons"]
        self.assertIn("首次登录", text_unauth)
        self.assertEqual([b.text for b in rows_unauth[0]], ["启用监听", "刷新状态"])
        self.assertEqual(callback_data(rows_unauth[-1][0]), b"menu:home")

        # Logged in but disabled: hides login tutorial & disable button
        account.write_state(self.db, account=42, enabled=False, status="已停用")
        e = event(self.admin)
        await planning.listening(self.owner, e, page=1)
        rows_disabled = e.reply.await_args.kwargs["buttons"]
        self.assertNotIn("首次登录", e.reply.await_args.args[0])
        self.assertEqual([b.text for b in rows_disabled[0]], ["启用监听"])
        self.assertEqual([b.text for b in rows_disabled[1]], ["添加来源", "待确认列表"])

        # Enabled: hides enable button, 8 items per page
        account.write_state(self.db, account=42, enabled=True, status="正常监听")
        e = event(self.admin)
        await planning.listening(self.owner, e, page=1)
        rows_p1 = e.reply.await_args.kwargs["buttons"]
        self.assertEqual([b.text for b in rows_p1[0]], ["添加来源", "待确认列表"])
        self.assertEqual([b.text for b in rows_p1[1]], ["停用监听", "刷新状态"])
        source_btns_p1 = [r[0].text for r in rows_p1 if "原始频道" in r[0].text]
        self.assertEqual(len(source_btns_p1), 8)
        self.assertIn("原始频道名称_1", source_btns_p1[0])
        self.assertEqual(callback_data(rows_p1[-1][0]), b"menu:home")

        # Go to page 2 -> open source 10 -> return to page 2 -> verify remark display
        next_ev = self._cb(self.admin, self._find_btn(rows_p1, "下一页"))
        await planning.callback(self.owner, next_ev)
        rows_p2 = next_ev.edit.await_args.kwargs["buttons"]
        self.assertIn("🔴", self._find_btn(rows_p2, "原始频道名称_10").text)

        open_s10 = self._cb(self.admin, self._find_btn(rows_p2, "原始频道名称_10"))
        await planning.callback(self.owner, open_s10)
        s10_text = open_s10.edit.await_args.args[0]
        s10_rows = open_s10.edit.await_args.kwargs["buttons"]
        self.assertIn("异常原因：来源或附件读取被拒绝", s10_text)

        # Set remark on source 10 while preserving source_folder & page
        s10_before = self.repo.sources(self.admin)[-1]
        remark_ev = self._cb(self.admin, self._find_btn(s10_rows, "设置备注"))
        await planning.callback(self.owner, remark_ev)
        saved_ev = event(self.admin)
        self.assertTrue(await planning.text(self.owner, saved_ev, "电影精简备注"))
        self.assertIn("备注：电影精简备注", saved_ev.reply.await_args.args[0])
        self.assertIn(f"原名：{s10_before['title']}", saved_ev.reply.await_args.args[0])
        s10_after = self.repo.source(self.admin, s10_before["id"])
        self.assertEqual(s10_after["config"].get("source_folder"), s10_before["config"].get("source_folder"))

        back_ev = self._cb(
            self.admin,
            self._find_btn(saved_ev.reply.await_args.kwargs["buttons"], "返回监听管理"),
        )
        await planning.callback(self.owner, back_ev)
        back_rows = back_ev.edit.await_args.kwargs["buttons"]
        self.assertIn("电影精简备注", " ".join(b.text for r in back_rows for b in r))
        self.assertIn("第 2/2 页", back_ev.edit.await_args.args[0])

    # 3 & 4. Post-add direct setup card & batch add (up to 10, duplicate safe, flood stop)
    async def test_single_add_onboarding_and_batch_add_sources(self) -> None:
        from telethon.errors import FloodWaitError

        account.write_state(self.db, account=42, enabled=True, status="正常监听")
        self.owner.listener.client = NS(
            get_messages=AsyncMock(return_value=[message(77)]),
            is_connected=lambda: True,
        )

        # Single add shows onboarding card, remains paused, allows 1-click auto enable
        existing = self.repo.save_source(
            self.admin, account=42, chat=-9001, title="已存在频道",
            cursor=0, config={"rules": rules.defaults(), "confirmation": False},
        )
        new_entity = NS(id=-9002, title="电影资源分享", broadcast=True, megagroup=False, left=False, deactivated=False)

        async def resolve(ref: str):
            mapping = {
                "@new_channel": (new_entity, [message(77)]),
                "@existing": (NS(id=-9001, title="已存在频道", broadcast=True), [message(10)]),
                "https://t.me/batch1": (NS(id=-9003, title="合集频道1", broadcast=True), [message(1)]),
                "https://t.me/batch2": (NS(id=-9004, title="合集频道2", broadcast=False, megagroup=True), [message(2)]),
            }
            if ref == "@bad_ref":
                raise ValueError("invalid ref")
            if ref == "@flood_ref":
                raise FloodWaitError(request=None, capture=30)
            return mapping[ref]

        with (
            patch.object(self.owner.listener, "_resolve", side_effect=resolve),
            patch("telethon.utils.get_peer_id", side_effect=lambda ent: ent.id),
            patch("tgcloud.listening.service.verified_chat", new=AsyncMock()),
            patch("tgcloud.telegram.listening_onboarding.asyncio.sleep", new=AsyncMock()),
        ):
            planning.interactions(self.owner)[self.admin] = (time.monotonic() + 300, ("add", 1))
            e1 = event(self.admin)
            await planning.text(self.owner, e1, "@new_channel")
            onboarding_text = e1.reply.await_args.args[0]
            onboarding_rows = e1.reply.await_args.kwargs["buttons"]
            self.assertIn("已添加监听来源", onboarding_text)
            self.assertIn("类型：频道", onboarding_text)
            added_src = next(s for s in self.repo.sources(self.admin) if s["chat"] == -9002)
            self.assertFalse(added_src["enabled"])

            enable_ev = self._cb(self.admin, self._find_btn(onboarding_rows, "启用自动转存"))
            await planning.callback(self.owner, enable_ev)
            enabled_src = self.repo.source(self.admin, added_src["id"])
            self.assertTrue(enabled_src["enabled"])
            self.assertFalse(enabled_src["config"]["confirmation"])

            # Over-limit (>10) keeps input active
            planning.interactions(self.owner)[self.admin] = (time.monotonic() + 300, ("add", 1))
            over_ev = event(self.admin)
            await planning.text(self.owner, over_ev, "\n".join(f"@ch{i}" for i in range(11)))
            self.assertIn("一次最多添加 10 个来源", over_ev.reply.await_args.args[0])
            self.assertIn(self.admin, planning.interactions(self.owner))

            # Batch add with ok + duplicate + flood stop
            batch_ev = event(self.admin)
            await planning.text(
                self.owner,
                batch_ev,
                "https://t.me/batch1\n@existing\nhttps://t.me/batch2\n@flood_ref\n@bad_ref",
            )
            batch_text = batch_ev.reply.await_args.args[0]
            batch_rows = batch_ev.reply.await_args.kwargs["buttons"]
            self.assertIn("✅ 合集频道1", batch_text)
            self.assertIn("⏭ 已存在频道 · 已存在", batch_text)
            self.assertIn("✅ 合集频道2", batch_text)
            self.assertIn("成功 2 · 重复 1 · 失败 2", batch_text)
            # Duplicate source config must not be overwritten
            self.assertFalse(self.repo.source(self.admin, existing["id"])["config"]["confirmation"])
            self.find_and_check = self._find_btn(batch_rows, "全部启用自动转存")

    # 5, 6, 7. Rule test summary, comma+newline keyword parsing, copy rules from source
    async def test_rule_test_summary_comma_keywords_and_copy_rules(self) -> None:
        account.write_state(self.db, account=42, enabled=True, status="正常监听")
        s1 = self.repo.save_source(
            self.admin, account=42, chat=-8001, title="主测试频道",
            cursor=0, config={"rules": rules.defaults(), "confirmation": True},
        )
        other_rules = {"groups": [{"types": ["文档"], "extensions": ["pdf"], "names": [], "name_mode": "contains", "keywords": ["机器学习"], "keyword_mode": "any"}], "exclude": ["试看"], "min_bytes": 1024, "max_bytes": 0, "scope": "both", "all_attachments": False}
        self.repo.save_source(
            self.admin, account=42, chat=-8002, title="学术资料频道",
            cursor=0, config={"rules": other_rules, "confirmation": False},
        )
        # Create a duplicate task in DB matching one of the messages
        dup_msg = message(10, original="dup.mp4", size=60 * 1024**2)
        self.db.create_task(
            chat_id=self.admin, message_id=99, sender_id=self.admin,
            media_key=rules.facts(dup_msg)["media_key"], file_name="dup.mp4", file_size=60 * 1024**2,
        )
        m_new = message(11, original="good.mp4", size=60 * 1024**2)
        m_small = message(12, original="tiny.mp4", size=1024)
        m_ad = message(13, original="promo.mp4", caption="广告", size=60 * 1024**2)
        self.owner.listener.client = NS(get_messages=AsyncMock(return_value=[dup_msg, m_new, m_small, m_ad]))

        with patch("tgcloud.listening.service.verified_chat", new=AsyncMock()):
            btn = planning.token_button(self.owner, self.admin, "测试", ("test", s1["id"], 1))
            ev = self._cb(self.admin, btn)
            await planning.callback(self.owner, ev)
        summary = ev.edit.await_args.args[0]
        rows = ev.edit.await_args.kwargs["buttons"]
        self.assertIn("测试消息：4 条", summary)
        self.assertIn("✅ 符合条件：2 条", summary)
        self.assertIn("可转存：1 条", summary)
        self.assertIn("已转存：1 条", summary)
        self.assertIn("⏭ 不符合条件（跳过）：2 条", summary)
        self.assertIn("文件过小：1 条", summary)
        self.assertIn("排除关键词：1 条", summary)

        # Detail pagination from summary
        det_ev = self._cb(self.admin, self._find_btn(rows, "查看详情"))
        await planning.callback(self.owner, det_ev)
        self.assertIn("规则测试详情", det_ev.edit.await_args.args[0])

        # Editor: Chinese & English commas + preserve internal spaces + copy rules without overwriting confirmation
        await editor.start(self.owner, event(self.admin), "rules", s1["id"], s1["revision"], back_page=2)
        d = editor.drafts(self.owner)[self.admin]
        await editor.text(
            self.owner, event(self.admin),
            (d.id, d.version, "keywords", "replace"),
            "AI course，深度学习, Machine Learning\nAI course",
        )
        self.assertEqual(
            d.config["rules"]["groups"][0]["keywords"],
            ["AI course", "深度学习", "Machine Learning"],
        )

        open_copy = self._cb(self.admin, editor.button(self.owner, self.admin, d, "复制", "copy-rules", 1))
        await planning.callback(self.owner, open_copy)
        pick_btn = self._find_btn(open_copy.edit.await_args.kwargs["buttons"], "学术资料频道")
        pick_ev = self._cb(self.admin, pick_btn)
        await planning.callback(self.owner, pick_ev)
        self.assertEqual(editor.drafts(self.owner)[self.admin].config["rules"]["groups"][0]["types"], ["文档"])
        self.assertTrue(editor.drafts(self.owner)[self.admin].config["confirmation"])
        self.assertIn("已复制「学术资料频道」", pick_ev.edit.await_args.args[0])

    # 8, 9, 10. Return page/position, smart failure buttons, pin/discard, clear wait reasons
    async def test_return_positions_smart_failure_buttons_and_wait_reasons(self) -> None:
        # Recent queue page 2 -> task detail -> back button targets queue:2
        for mid in range(1, 8):
            self._task(mid, file_name=f"very_long_movie_title_part_{mid}_1080p_release.mp4")
        q2 = self._cb(self.admin, data=b"queue:2")
        await self.owner._handle_callback(q2)
        q2_rows = q2.edit.await_args.kwargs["buttons"]
        self.assertIn("…", q2.edit.await_args.args[0])
        self.assertIn(".mp4", q2.edit.await_args.args[0])
        t_btn = self._find_btn(q2_rows, "#2 ")
        detail_ev = self._cb(self.admin, t_btn)
        await self.owner._handle_callback(detail_ev)
        detail_rows = detail_ev.edit.await_args.kwargs["buttons"]
        self.assertEqual(callback_data(self._find_btn(detail_rows, "最近任务")), b"queue:2")

        # Download failed -> 重新下载
        dl_fail = self._task(20, state="download_failed", error="network error")
        dl_labels = [b.text for r in self.owner._task_buttons(dl_fail) for b in r]
        self.assertIn("重新下载", dl_labels)
        self.assertNotIn("永久保留", dl_labels)

        # Upload failed with complete local copy -> 重新上传 + 永久保留 + 放弃本地副本
        local_ok = self._task(21, size=4, state="upload_failed_retained", retained_upload_attempts=2)
        path_ok = self._local_file(local_ok["id"], "sample.mp4", b"abcd")
        self.db.update(local_ok["id"], local_path=str(path_ok))
        local_ok = self.db.get(local_ok["id"])
        up_labels = [b.text for r in self.owner._task_buttons(local_ok) for b in r]
        self.assertIn("重新上传", up_labels)
        self.assertIn("永久保留", up_labels)
        self.assertIn("放弃本地副本", up_labels)
        self.assertIn("本地文件已保留，无需重新下载", self.owner._format_task(local_ok))

        # Pinning protects retained task from retained_cleanup_pending after 3 attempts
        pin_ev = self._cb(self.admin, data=f"task:pin:{local_ok['id']}:1".encode())
        await self.owner._handle_callback(pin_ev)
        self.assertTrue(self.db.is_retained_pinned(local_ok["id"]))
        from tgcloud.transfer.upload import _defer_retained_upload

        self.db.update(local_ok["id"], retained_upload_attempts=3)
        self.assertTrue(_defer_retained_upload(self.owner, local_ok["id"], "timeout", "network", failed_copy=True))
        self.assertEqual(self.db.get(local_ok["id"])["state"], "upload_failed_retained")

        # Discard retained local copy with 2-step confirmation
        discard_prompt = self._cb(self.admin, data=f"task:discard:{local_ok['id']}:2".encode())
        await self.owner._handle_callback(discard_prompt)
        confirm_btn = self._find_btn(discard_prompt.edit.await_args.kwargs["buttons"], "确认放弃本地副本")
        discard_yes = self._cb(self.admin, confirm_btn)
        await self.owner._handle_callback(discard_yes)
        self.assertFalse(path_ok.exists())
        self.assertEqual(self.db.get(local_ok["id"])["state"], "upload_failed_released")
        rel_labels = [b.text for r in self.owner._task_buttons(self.db.get(local_ok["id"])) for b in r]
        self.assertIn("重新转存", rel_labels)

        # Wait reasons
        q_task = self._task(22, state="queued", next_retry_at=time.time() + 45, failure_kind="rate_limited")
        self.assertIn("Telegram 限流，剩余", self.owner._effective_wait_reason(q_task))
        q_retry = self._task(23, state="queued", next_retry_at=time.time() + 30)
        self.assertIn("等待重试，剩余", self.owner._effective_wait_reason(q_retry))
        self.db.set_paused(True)
        q_paused = self._task(24, state="queued")
        self.assertEqual(self.owner._effective_wait_reason(q_paused), "任务调度已暂停")
        self.db.set_paused(False)
        self.owner.download_tasks = {901: object(), 902: object()}
        self.assertEqual(self.owner._effective_wait_reason(q_paused), "等待下载位置")

    # 11 & 12. Merged single-task progress edits, batch summary, duplicate button, expired input
    async def test_single_message_merge_batch_summary_duplicate_and_expired_input(self) -> None:
        self.owner._notify = AsyncMock()
        self.owner.client = NS(send_message=AsyncMock())

        # Single file forwarded -> editable reply message -> edited across stages with 0 spam notifications
        single_msg = message(101, original="single_video.mp4", size=4)
        single_reply = NS(id=501, edit=AsyncMock())
        single_ev = NS(
            sender_id=self.admin, chat_id=self.admin, is_private=True,
            message=single_msg, raw_text="", reply=AsyncMock(return_value=single_reply),
        )
        await self.owner._on_message(single_ev)
        single_task = self.db.list_recent(limit=1)[0]
        self.assertIn(single_task["id"], self.owner._watch_messages)

        local_single = self._local_file(single_task["id"], "single_video.mp4", b"abcd")
        self.db.update(single_task["id"], state="uploading", local_path=str(local_single))
        await self.owner._complete_cloud_receive(single_task["id"], self.db.get(single_task["id"]), local_single, "single_video.mp4")
        self.assertGreaterEqual(single_reply.edit.await_count, 1)
        self.assertIn("✅ 转存完成", single_reply.edit.await_args.args[0])
        self.owner._notify.assert_not_awaited()
        self.assertNotIn(single_task["id"], self.owner._watch_messages)

        # Duplicate submission offers "查看原任务" button
        dup_ev = NS(
            sender_id=self.admin, chat_id=self.admin, is_private=True,
            message=single_msg, raw_text="", reply=AsyncMock(),
        )
        await self.owner._on_message(dup_ev)
        dup_rows = dup_ev.reply.await_args.kwargs["buttons"]
        self.assertEqual(dup_rows[0][0].text, "查看原任务")
        self.assertEqual(callback_data(dup_rows[0][0]), f"task:view:{single_task['id']}:1".encode())

        # Album batch summary: 2 items finish -> 1 batch summary sent with [查看结果], no [重试失败] when failed=0
        m1 = message(201, original="part1.mp4", size=4, chat=self.admin, group=777)
        m2 = message(202, original="part2.mp4", size=4, chat=self.admin, group=777)
        for m in (m1, m2):
            m.sender_id = self.admin
            m.reply = AsyncMock()
            m.entities = []
        album_ev = NS(
            sender_id=self.admin, chat_id=self.admin, is_private=True,
            grouped_id=777, messages=[m1, m2], reply=AsyncMock(),
        )
        await self.owner._on_album(album_ev)
        recent = self.db.list_recent(limit=2)
        self.assertEqual(len(recent), 2)
        for t in recent:
            lf = self._local_file(t["id"], t["file_name"], b"abcd")
            self.db.update(t["id"], state="uploading", local_path=str(lf))
            await self.owner._complete_cloud_receive(t["id"], self.db.get(t["id"]), lf, t["file_name"])
        self.owner.client.send_message.assert_awaited_once()
        batch_text = self.owner.client.send_message.await_args.args[1]
        batch_btns = self.owner.client.send_message.await_args.kwargs["buttons"]
        self.assertIn("批量转存完成", batch_text)
        self.assertIn("成功：2 个", batch_text)
        self.assertEqual([b.text for r in batch_btns for b in r], ["查看结果"])

        # Expired pending input prompts clear message + 重新填写 button
        planning.interactions(self.owner)[self.admin] = (time.monotonic() - 10, ("add", 1))
        exp_ev = event(self.admin)
        handled = await planning.text(self.owner, exp_ev, "@late_channel")
        self.assertTrue(handled)
        self.assertIn("已过期", exp_ev.reply.await_args.args[0])
        self.assertEqual(exp_ev.reply.await_args.kwargs["buttons"][0][0].text, "重新填写")

    async def test_search_pending_pagination_natural_size_and_batch_retry(self) -> None:
        # Natural size shorthands
        self.assertEqual(editor.size_input("50m"), 50 * 1024**2)
        self.assertEqual(editor.size_input("1.5g"), 3 * 1024**3 // 2)

        # Search page 2 -> task detail -> back to search page 2
        for idx in range(1, 8):
            self._task(300 + idx, file_name=f"search_movie_{idx}.mp4")
        search_ev = event(self.admin)
        await self.owner._command_search(search_ev, ["/search", "search_movie"])
        p1_rows = search_ev.reply.await_args.kwargs["buttons"]
        p2_ev = self._cb(self.admin, self._find_btn(p1_rows, "下一页"))
        await self.owner._handle_callback(p2_ev)
        p2_rows = p2_ev.edit.await_args.kwargs["buttons"]
        task_btn = self._find_btn(p2_rows, "search_movie_2")
        view_ev = self._cb(self.admin, task_btn)
        await self.owner._handle_callback(view_ev)
        back_search = self._find_btn(view_ev.edit.await_args.kwargs["buttons"], "返回搜索结果")
        self.assertTrue(callback_data(back_search).endswith(b":2"))

        # Pending list page 2 -> plan detail -> back to pending list page 2
        for pid in range(401, 413):
            item = rules.facts(message(pid, chat=self.admin, original=f"pending_{pid}.mp4", size=1024))
            self.repo.create(
                self.admin,
                item,
                name_plan(item["original"], "", "fallback.mp4"),
                target_base=self.settings.cd2_target,
            )
        pend1 = event(self.admin)
        await planning.pending(self.owner, pend1)
        pend2 = self._cb(self.admin, self._find_btn(pend1.reply.await_args.kwargs["buttons"], "下一页"))
        await planning.callback(self.owner, pend2)
        self.assertIn("第 2 页", pend2.edit.await_args.args[0])
        plan_btn = self._find_btn(pend2.edit.await_args.kwargs["buttons"], "pending_")
        card_ev = self._cb(self.admin, plan_btn)
        await planning.callback(self.owner, card_ev)
        back_pend = self._cb(
            self.admin, self._find_btn(card_ev.edit.await_args.kwargs["buttons"], "返回待确认列表")
        )
        await planning.callback(self.owner, back_pend)
        self.assertIn("第 2 页", back_pend.edit.await_args.args[0])

        # Editor save returns directly to settings page with notice banner
        ed_ev = event(self.admin)
        await editor.start(self.owner, ed_ev, "personal", page="mode")
        d = editor.drafts(self.owner)[self.admin]
        save_ev = self._cb(self.admin, editor.button(self.owner, self.admin, d, "保存修改", "save"))
        await planning.callback(self.owner, save_ev)
        self.assertIn("✅ 设置已保存", save_ev.edit.await_args.args[0])
        self.assertIn("转存设置", save_ev.edit.await_args.args[0])

        # Batch summary with failure offers [查看结果] + [重试失败] and retries failed item
        self.owner.client = NS(send_message=AsyncMock())
        self.owner._notify = AsyncMock()
        t_ok = self._task(501, file_name="batch_ok.mp4", size=4)
        t_fail = self._task(502, file_name="batch_fail.mp4", size=4)
        from tgcloud.telegram import task_feedback

        task_feedback.register_batch(
            self.owner,
            actor=self.admin,
            key="manual-test-fail",
            source_name="测试批次",
            task_ids=[t_ok["id"], t_fail["id"]],
        )
        lf_ok = self._local_file(t_ok["id"], "batch_ok.mp4", b"abcd")
        self.db.update(t_ok["id"], state="uploading", local_path=str(lf_ok))
        await self.owner._complete_cloud_receive(t_ok["id"], self.db.get(t_ok["id"]), lf_ok, "batch_ok.mp4")
        self.db.update(t_fail["id"], state="download_failed", error="network")
        await self.owner._notify_task_event(t_fail["id"], "failed", "failed")
        self.owner.client.send_message.assert_awaited_once()
        b_btns = self.owner.client.send_message.await_args.kwargs["buttons"]
        labels = [b.text for r in b_btns for b in r]
        self.assertEqual(labels, ["查看结果", "重试失败"])
        retry_ev = self._cb(self.admin, self._find_btn(b_btns, "重试失败"))
        await self.owner._handle_callback(retry_ev)
        self.assertEqual(self.db.get(t_fail["id"])["state"], "queued")


if __name__ == "__main__":
    unittest.main()
