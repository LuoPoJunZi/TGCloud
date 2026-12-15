"""No real accounts: metadata, authorization, transactions, cursors and input identity."""

from __future__ import annotations

import time
import unittest
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, patch

from tests.fixtures.telegram import callback_data, event, message
from tgcloud.domain.actors import user_scope
from tgcloud.listening import account
from tgcloud.listening.service import (
    CheckedSource,
    ListenerReadError,
    task_source,
)
from tgcloud.telegram import planning

from ._listening_support import ListenerTestSupport


class ListenerPollingTests(ListenerTestSupport, unittest.IsolatedAsyncioTestCase):
    async def test_album_rule_preview_matches_poll_without_writing(self):
        self.repo.change_source(
            self.admin, self.source["id"], self.source["revision"],
            config={"rules": {"groups": [{"types": ["视频"], "keywords": ["光学"]}]},
                    "profile": {"mode": "caption"}},
        )
        source = self.repo.source(self.admin, self.source["id"])
        video = message(1, caption="", group=91)
        cover = message(2, original="cover.jpg", caption="光学实验演示", kind="photo", group=91)
        messages = [video, cover]
        self.listener.client.get_messages.return_value = list(reversed(messages))
        before = self.db._conn.total_changes
        result = await self.listener.test(self.admin, source["id"])
        self.assertEqual(self.db._conn.total_changes, before)
        preview = next(row for row in result if row[0] == video.id)
        self.assertTrue(preview[1])
        self.assertIn("光学实验", preview[3]["file_name"])

        async def history(*_, **__):
            for item in messages:
                yield item

        self.listener.client.iter_messages = history
        await self.listener.poll(source)
        plans = self.repo.pending(self.admin)
        self.assertEqual(len(plans), 1)
        self.assertEqual(plans[0]["payload"]["file_name"], preview[3]["file_name"])

    async def test_preview_keeps_own_episode_and_does_not_borrow_other_group(self):
        messages = [
            message(1, original="光学实验 第01讲.mp4", caption="", group=91),
            message(2, caption="光学实验 第02讲", group=91),
            message(3, caption="", group=92),
        ]
        self.listener.client.get_messages.return_value = messages
        result = await self.listener.test(self.admin, self.source["id"])
        self.assertIn("第01讲", result[0][3]["file_name"])
        self.assertNotIn("第02讲", result[0][3]["file_name"])
        self.assertNotIn("光学实验", result[2][3]["file_name"])

    async def test_first_notice_after_fresh_boot_keeps_later_throttle(self):
        from tgcloud.listening import service as module
        clock = [10.0]
        with patch.object(module, "time", NS(time=time.time, monotonic=lambda: clock[0])):
            await self.listener.receive(self.source, message(1))
            self.assertEqual(self.owner._notify.await_count, 1)
            clock[0] = 11.0
            await self.listener.receive(self.source, message(2))
            self.assertEqual(self.owner._notify.await_count, 1)
            clock[0] = 71.0
            await self.listener.receive(self.source, message(3))
            self.assertEqual(self.owner._notify.await_count, 2)

    async def test_poll_does_not_overwrite_pause_while_notifying(self):
        saved = {}

        async def pause(_):
            current = self.repo.source(self.admin, self.source["id"])
            self.repo.change_source(self.admin, current["id"], current["revision"], enabled=False)
            saved.update(self.repo.source(self.admin, current["id"]))

        async def history(*_, **__):
            yield message()

        self.owner._notify.side_effect = pause
        self.listener.client.iter_messages = history
        await self.listener.poll(self.source)
        self.assertEqual(self.repo.source(self.admin, self.source["id"]), saved)
        self.assertEqual(len(self.repo.pending(self.admin)), 1)

    async def test_poll_discards_page_fetched_before_configuration_change(self):
        saved = {}

        async def history(*_, **__):
            current = self.repo.source(self.admin, self.source["id"])
            self.repo.change_source(self.admin, current["id"], current["revision"],
                                    config=current["config"] | {"confirmation": False})
            saved.update(self.repo.source(self.admin, current["id"]))
            yield message()

        self.listener.client.iter_messages = history
        await self.listener.poll(self.source)
        self.assertEqual(self.repo.source(self.admin, self.source["id"]), saved)
        self.assertEqual(self.repo.pending(self.admin), [])
        self.assertEqual(self.db.counts(), {})

    async def test_download_rechecks_account_and_client_after_metadata(self):
        await self.listener.receive(self.source, message())
        plan = self.repo.pending(self.admin)[0]
        task, _ = self.repo.submit(self.admin, plan["id"], plan["revision"])
        original_client = self.listener.client
        original_client.get_messages.return_value = message()
        for change in ("account", "client"):
            with self.subTest(change=change):
                account.write_state(self.db, account=42, enabled=True)
                self.listener.client = original_client
                reader = CheckedSource(self.listener, task)
                msg = await reader.get_messages(-1001, ids=1)
                if change == "account":
                    account.write_state(self.db, account=43, enabled=True)
                else:
                    self.listener.client = NS(download_media=AsyncMock())
                with self.assertRaises(ListenerReadError):
                    await reader.download_media(msg, file="unused")
                self.listener.client.download_media.assert_not_awaited()
        original_client.download_media.assert_not_awaited()

    async def test_failed_metadata_recheck_revokes_previous_message(self):
        await self.listener.receive(self.source, message())
        plan = self.repo.pending(self.admin)[0]
        task, _ = self.repo.submit(self.admin, plan["id"], plan["revision"])
        reader = CheckedSource(self.listener, task)
        self.listener.client.get_messages.return_value = message()
        old_message = await reader.get_messages(-1001, ids=1)
        self.listener.client.get_messages.return_value = None
        with self.assertRaises(ListenerReadError):
            await reader.get_messages(-1001, ids=1)
        with self.assertRaises(ListenerReadError):
            await reader.download_media(old_message, file="unused")
        self.listener.client.download_media.assert_not_awaited()

    async def test_stale_poll_failure_does_not_pause_reconfigured_source(self):
        current = self.repo.source(self.admin, self.source["id"])
        self.repo.change_source(self.admin, current["id"], current["revision"],
                                config=current["config"] | {"confirmation": False})
        saved = self.repo.source(self.admin, current["id"])
        await self.listener.source_failure(self.source, ListenerReadError("synthetic refusal"))
        self.assertEqual(self.repo.source(self.admin, current["id"]), saved)

    async def test_metadata_request_cannot_cross_account_change(self):
        await self.listener.receive(self.source, message())
        plan = self.repo.pending(self.admin)[0]
        task, _ = self.repo.submit(self.admin, plan["id"], plan["revision"])
        client = self.listener.client

        async def change_account(*_args, **_kwargs):
            account.write_state(self.db, account=43, enabled=True)
            return message()

        client.get_messages.side_effect = change_account
        reader = CheckedSource(self.listener, task)
        with self.assertRaises(ListenerReadError):
            await reader.get_messages(-1001, ids=1)
        self.assertIsNone(reader.message)
        client.download_media.assert_not_awaited()

    async def test_configuration_changed_during_permission_check_is_retried(self):
        async def change(*_args):
            current = self.repo.source(self.admin, self.source["id"])
            self.repo.change_source(self.admin, current["id"], current["revision"],
                                    config=current["config"] | {"confirmation": False})

        self.listener._verified_until.clear()
        with patch("tgcloud.listening.service.verified_chat", side_effect=change):
            await self.listener.receive(self.source, message())
        self.assertEqual(self.repo.pending(self.admin), [])
        self.assertEqual(self.db.counts(), {})
        self.assertEqual(self.repo.source(self.admin, self.source["id"])["cursor"], 0)
        await self.listener.receive(self.source, message())
        self.assertEqual(len(self.repo.pending(self.admin)), 0)
        self.assertEqual(sum(self.db.counts().values()), 1)

    async def test_repeat_receive_is_one_plan_and_no_early_download(self):
        m = message()
        await self.listener.receive(self.source, m)
        await self.listener.receive(self.source, m)
        self.assertEqual(len(self.repo.pending(self.admin)), 1)
        self.assertEqual(self.db.counts(), {})
        self.listener.client.download_media.assert_not_awaited()

    async def test_test_rules_has_no_side_effects_and_reports_duplicates(self):
        self.listener.client.get_messages.return_value = [message()]
        before = self.db._conn.total_changes
        result = await self.listener.test(self.admin, self.source["id"])
        self.assertTrue(result[0][1])
        self.assertEqual(before, self.db._conn.total_changes)
        await self.listener.receive(self.source, message())
        result = await self.listener.test(self.admin, self.source["id"])
        self.assertIn("重复", result[0][2])
        self.listener.client.download_media.assert_not_awaited()

    async def test_protection_flag_is_accepted_but_nonattachment_still_skips(self):
        await self.listener.receive(self.source, message(protected=True))
        m = message(2)
        m.media = None
        m.file = None
        await self.listener.receive(self.source, m)
        self.assertEqual(len(self.repo.pending(self.admin)), 1)
        self.assertEqual(self.repo.pending(self.admin)[0]["message"], 1)
        self.assertEqual(
            self.db._conn.execute("SELECT count(*) FROM listener_events").fetchone()[0],
            2,
        )

    async def test_cursor_progress_does_not_use_live_max_and_replays_dedupe(self):
        await self.listener.receive(self.source, message(3))

        async def history(*_, **__):
            for mid in (1, 2, 3):
                yield message(mid)

        self.listener.client.iter_messages = history
        await self.listener.poll(self.source)
        self.assertEqual(len(self.repo.pending(self.admin)), 3)
        self.assertEqual(self.repo.source(self.admin, self.source["id"])["cursor"], 3)
        await self.listener.poll(self.source)
        self.assertEqual(len(self.repo.pending(self.admin)), 3)

    async def test_receiving_failure_never_advances_cursor(self):
        async def history(*_, **__):
            yield message()

        self.listener.client.iter_messages = history
        with (
            patch.object(
                self.listener,
                "receive",
                new=AsyncMock(side_effect=OSError("synthetic persistence failure")),
            ),
            self.assertRaises(OSError),
        ):
            await self.listener.poll(self.source)
        self.assertEqual(self.repo.source(self.admin, self.source["id"])["cursor"], 0)

    async def test_paused_source_stops_receive_but_keeps_existing_plan(self):
        await self.listener.receive(self.source, message())
        self.repo.change_source(
            self.admin, self.source["id"], self.source["revision"], enabled=False
        )
        await self.listener.receive(self.source, message(2))
        self.assertEqual(len(self.repo.pending(self.admin)), 1)

    async def test_download_routes_by_identity_and_never_member_or_bot_fallback(self):
        await self.listener.receive(self.source, message())
        p = self.repo.pending(self.admin)[0]
        task, _ = self.repo.submit(self.admin, p["id"], p["revision"])
        self.listener.client.get_messages.return_value = message()
        reader = task_source(self.owner, task)
        self.assertIsInstance(reader, CheckedSource)
        msg = await reader.get_messages(-1001, ids=1)
        await reader.download_media(
            msg, file="synthetic", progress_callback=lambda *_: None
        )
        self.listener.client.download_media.assert_awaited_once()
        with self.assertRaises(ListenerReadError):
            task_source(self.owner, task | {"sender_id": 2})
        account.write_state(self.db, enabled=False)
        with self.assertRaises(ListenerReadError):
            await reader.get_messages(-1001, ids=1)

    async def test_empty_attachment_rechecks_once_and_can_recover_same_identity(self):
        await self.listener.receive(self.source, message())
        plan = self.repo.pending(self.admin)[0]
        task, _ = self.repo.submit(self.admin, plan["id"], plan["revision"])
        media = message()
        self.listener.client.get_messages.side_effect = [None, media]
        reader = CheckedSource(self.listener, task)
        with patch("tgcloud.listening.service.asyncio.sleep", new=AsyncMock()) as sleep:
            self.assertIs(await reader.get_messages(-1001, ids=1), media)
        sleep.assert_awaited_once_with(1)
        self.assertEqual(self.listener.client.get_messages.await_count, 2)
        self.assertEqual(self.db.get(task["id"])["state"], "queued")

    async def test_empty_attachment_recheck_stops_after_identity_is_revoked(self):
        await self.listener.receive(self.source, message())
        plan = self.repo.pending(self.admin)[0]
        task, _ = self.repo.submit(self.admin, plan["id"], plan["revision"])
        self.listener.client.get_messages.return_value = None
        async def revoke(_):
            account.write_state(self.db, enabled=False)
        reader = CheckedSource(self.listener, task)
        with patch("tgcloud.listening.service.asyncio.sleep", side_effect=revoke), self.assertRaises(ListenerReadError):
            await reader.get_messages(-1001, ids=1)
        self.listener.client.get_messages.assert_awaited_once()
        self.listener.client.download_media.assert_not_awaited()
        self.assertIsNone(reader.message)

    async def test_changed_or_deleted_message_blocks_download(self):
        await self.listener.receive(self.source, message())
        p = self.repo.pending(self.admin)[0]
        task, _ = self.repo.submit(self.admin, p["id"], p["revision"])
        reader = CheckedSource(self.listener, task)
        no_media = message()
        no_media.media = None
        for msg in (None, message(2), no_media):
            self.listener.client.get_messages.return_value = msg
            with self.assertRaises(ListenerReadError):
                await reader.get_messages(-1001, ids=1)
        self.listener.client.download_media.assert_not_awaited()

    async def test_missing_session_connect_isolated_from_manual(self):
        self.listener.client = None
        with (
            patch(
                "tgcloud.listening.account.session_lock",
                side_effect=ValueError("synthetic invalid session"),
            ),
            self.assertRaises(ValueError),
        ):
            await self.listener.connect()
        bot = NS(get_messages=AsyncMock())
        self.owner._source = bot
        self.assertIs(task_source(self.owner, {"read_identity": "bot"}), bot)

    async def test_rule_changes_only_new_plan_snapshots(self):
        await self.listener.receive(self.source, message())
        p = self.repo.pending(self.admin)[0]
        self.repo.change_source(
            self.admin,
            self.source["id"],
            self.source["revision"],
            config={"rules": {"groups": [{"types": ["图片"]}]}},
        )
        self.assertEqual(self.repo.get(self.admin, p["id"])["payload"], p["payload"])

        self.repo.edit(self.admin, p["id"], p["revision"], name="人工修正")
        self.assertEqual(
            self.repo.feedback(self.admin)[0]["rule_revision"],
            p["payload"]["source_revision"],
        )

    async def test_member_forged_callbacks_and_cross_user_tokens_are_denied(self):
        record = self.db.family_users(self.admin)
        self.db.change_family_user(
            self.admin,
            {"action": "add", "id": 2, "name": "家人", "revision": record["revision"]},
        )
        button = planning.token_button(
            self.owner, self.admin, "管理", ("source", self.source["id"])
        )
        callback = NS(
            sender_id=2,
            chat_id=2,
            data=callback_data(button),
            answer=AsyncMock(),
            edit=AsyncMock(),
        )
        with user_scope(2):
            self.assertTrue(await planning.callback(self.owner, callback))
        callback.answer.assert_awaited_once()
        self.assertTrue(callback.answer.call_args.kwargs["alert"])
        self.assertEqual(
            self.repo.source(self.admin, self.source["id"])["revision"],
            self.source["revision"],
        )
        home = self.owner._home_buttons(admin=False)
        self.assertNotIn(
            b"menu:listen", [callback_data(b) for row in home for b in row]
        )

    async def test_interactions_never_swallow_private_media(self):
        m = message(chat=self.admin)
        m.sender_id = self.admin
        e = event(self.admin, m)
        with user_scope(self.admin):
            await planning.ask(self.owner, e, ("add",), "来源")
        await self.owner._on_message(e)
        self.assertEqual(sum(self.db.counts().values()), 1)
        self.assertIn(self.admin, planning.interactions(self.owner))
        self.assertEqual(len(self.repo.sources(self.admin)), 1)

    async def test_default_manual_delivery_and_confirmation_are_separate(self):
        m = message(chat=self.admin)
        m.sender_id = self.admin
        e = event(self.admin, m)
        await self.owner._on_message(e)
        self.assertEqual(len(self.repo.pending(self.admin)), 0)
        self.repo.preferences(self.admin, {"confirmation": True})
        m = message(2, chat=self.admin)
        m.sender_id = self.admin
        await self.owner._on_message(event(self.admin, m))
        self.assertEqual(len(self.repo.pending(self.admin)), 1)
        self.assertEqual(sum(self.db.counts().values()), 1)

    async def test_token_single_use_and_expired_interaction_do_not_write(self):
        b = planning.token_button(
            self.owner, self.admin, "设置", ("confirmation", True)
        )
        e = NS(data=callback_data(b), answer=AsyncMock(), edit=AsyncMock())
        with user_scope(self.admin):
            await planning.callback(self.owner, e)
            await planning.callback(self.owner, e)
        self.assertTrue(e.answer.call_args.kwargs["alert"])
        before_sources = len(self.repo.sources(self.admin))
        planning.interactions(self.owner)[self.admin] = (time.monotonic() - 1, ("add",))
        with user_scope(self.admin):
            expired_ev = event(self.admin)
            self.assertTrue(
                await planning.text(self.owner, expired_ev, "@example")
            )
            self.assertEqual(len(self.repo.sources(self.admin)), before_sources)
            self.assertIn("过期", expired_ev.reply.await_args.args[0])
            self.assertEqual(
                expired_ev.reply.await_args.kwargs["buttons"][0][0].text, "重新填写"
            )
            self.assertFalse(
                await planning.text(self.owner, event(self.admin), "@example")
            )


if __name__ == "__main__":
    unittest.main()
