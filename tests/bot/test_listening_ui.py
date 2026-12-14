"""No real accounts: metadata, authorization, transactions, cursors and input identity."""

from __future__ import annotations

import asyncio
import time
import unittest
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, patch

from tests.fixtures.telegram import callback_data, event, message
from tests.fixtures.transfer import FakeRclone
from tgcloud.domain import rules
from tgcloud.domain.actors import user_scope
from tgcloud.domain.planning import name_plan
from tgcloud.listening import account
from tgcloud.listening.service import (
    CheckedSource,
    ListenerReadError,
)
from tgcloud.telegram import planning

from ._listening_support import ListenerTestSupport


class ListenerUITests(ListenerTestSupport, unittest.IsolatedAsyncioTestCase):
    async def test_maintenance_backlog_yields_until_next_round(self):
        from tgcloud.listening import service as module
        with patch.object(module, "time", NS(monotonic=lambda: 100)), patch.object(self.repo, "expire", return_value=True) as cleanup:
            self.listener._maintain_if_due()
            self.listener._maintain_if_due()
            self.assertEqual(cleanup.call_count, 1)
            self.assertEqual(self.listener._next_maintenance_at, 105)

    async def test_empty_listener_loop_keeps_enabled_account(self):
        self.repo.change_source(
            self.admin, self.source["id"], self.source["revision"], enabled=False
        )

        async def halt(_):
            self.owner._stop.set()

        self.listener.client = NS(disconnect=AsyncMock())
        with (
            patch.object(self.listener, "connect", new=AsyncMock(return_value=True)),
            patch(
                "tgcloud.listening.service.asyncio.sleep",
                new=AsyncMock(side_effect=halt),
            ),
        ):
            await self.listener.run()
        self.assertTrue(account.state(self.db)["enabled"])

    async def test_flood_wait_persists_cooldown_and_does_not_advance(self):
        from telethon.errors import FloodWaitError

        before = time.time()
        result = await self.listener.source_failure(
            self.source, FloodWaitError(request=None, capture=45)
        )
        self.assertFalse(result)
        self.assertGreaterEqual(account.state(self.db)["cooldown_until"], before + 45)
        self.assertEqual(self.repo.source(self.admin, self.source["id"])["cursor"], 0)

    async def test_source_failure_categories_do_not_store_raw_error(self):
        await self.listener.source_failure(self.source, OSError("PRIVATE_RAW_MESSAGE"))
        row = self.repo.source(self.admin, self.source["id"])
        self.assertIn("网络", row["status"])
        self.assertNotIn("PRIVATE_RAW_MESSAGE", row["status"])
        self.assertTrue(row["enabled"])
        await self.listener.source_failure(
            self.source, ListenerReadError("private source")
        )
        self.assertFalse(self.repo.source(self.admin, self.source["id"])["enabled"])
        self.assertTrue(account.state(self.db)["enabled"])

    async def test_enable_callback_sets_current_cursor_and_keeps_private_scope(self):
        self.listener.client.get_messages.return_value = [message(50)]
        self.repo.change_source(
            self.admin, self.source["id"], self.source["revision"], enabled=False
        )
        source = self.repo.source(self.admin, self.source["id"])
        button = planning.token_button(
            self.owner,
            self.admin,
            "启用",
            ("source-enable", source["id"], source["revision"], True),
        )
        callback = NS(data=callback_data(button), answer=AsyncMock(), edit=AsyncMock())
        with user_scope(self.admin):
            await planning.callback(self.owner, callback)
        row = self.repo.source(self.admin, self.source["id"])
        self.assertTrue(row["enabled"])
        self.assertEqual(row["cursor"], 50)
        self.assertGreater(row["polled_at"], 0)

    async def test_long_offline_gap_is_visible_even_without_new_messages(self):
        self.db._conn.execute(
            "UPDATE listener_sources SET polled_at=?", (time.time() - 7 * 3600,)
        )

        async def history(*_, **__):
            if False:
                yield None

        self.listener.client.iter_messages = history
        await self.listener.poll(self.repo.source(self.admin, self.source["id"]))
        row = self.repo.source(self.admin, self.source["id"])
        self.assertTrue(row["gap"])
        self.assertIn("缺口", row["status"])

    async def test_declared_batch_name_and_directory_edits(self):
        self.repo.set_directory(self.admin, "课程", "课程/光学", [])
        a = message(
            11, chat=self.admin, original="旧主题 第01讲.mp4", caption="", group=77
        )
        b = message(
            12, chat=self.admin, original="旧主题 第02讲.mp4", caption="", group=77
        )
        naming1 = name_plan(a.file.name, "", "fallback.mp4")
        naming2 = name_plan(b.file.name, "", "fallback.mp4")
        p1 = self.repo.create(self.admin, rules.facts(a), naming1, batch="test-course")[
            0
        ]
        p2 = self.repo.create(self.admin, rules.facts(b), naming2, batch="test-course")[
            0
        ]
        with user_scope(self.admin):
            planning.interactions(self.owner)[self.admin] = (
                time.monotonic() + 300,
                (
                    "batch-name",
                    [(p1["id"], p1["revision"]), (p2["id"], p2["revision"])],
                ),
            )
            await planning.text(self.owner, event(self.admin), "新主题")
        self.assertIn(
            "第01讲", self.repo.get(self.admin, p1["id"])["payload"]["file_name"]
        )
        self.assertIn(
            "第02讲", self.repo.get(self.admin, p2["id"])["payload"]["file_name"]
        )

    async def test_submit_listener_plan_passes_chat_id_and_batch_approve_isolates_failures(self):
        self.listener.client.get_messages.side_effect = [message(41), message(42), message(43)]
        await self.listener.receive(self.source, message(41, group=88, original="合集 第01讲.mp4"))
        await self.listener.receive(self.source, message(42, group=88, original="合集 第02讲.mp4"))
        plans = self.repo.pending(self.admin)
        self.assertEqual(len(plans), 2)
        first = plans[0]
        second = plans[1]
        with user_scope(self.admin):
            task, created = await planning.submit(self.owner, self.admin, first["id"], first["revision"])
            self.assertTrue(created)
            self.assertEqual(task["chat_id"], first["chat"])
            self.assertEqual(self.repo.get(self.admin, first["id"])["status"], "submitted")

            # Batch-approve must continue when one item hits PermissionError/TimeoutError.
            await self.listener.receive(self.source, message(43, group=89, original="合集2 第01讲.mp4"))
            third = next(p for p in self.repo.pending(self.admin) if p["message"] == 43)
            with self.owner.db._lock:
                self.owner.db._conn.execute(
                    "UPDATE transfer_plans SET batch=? WHERE id IN (?,?)",
                    ("b-mix", second["id"], third["id"]),
                )
            with patch.object(
                planning,
                "submit",
                new=AsyncMock(side_effect=[PermissionError("denied"), ({"id": 999}, False)]),
            ):
                self.repo.edit(self.admin, second["id"], second["revision"], name="合集 第02讲.mp4")
                second = self.repo.get(self.admin, second["id"])
                reply_event = event(self.admin)
                reply_event.edit = AsyncMock()
                reply_event.answer = AsyncMock()
                reply_event.data = callback_data(
                    planning.token_button(
                        self.owner, self.admin, "确认本批次", ("batch-approve", second["id"], second["revision"]),
                    )
                )
                await planning.callback(self.owner, reply_event)
            self.assertIn("已入队 1/2 项", reply_event.edit.call_args.args[0])

    async def test_batch_edit_rolls_back_all_members_when_one_revision_is_stale(self):
        m1, m2 = message(31, chat=self.admin), message(32, chat=self.admin)
        p1 = self.repo.create(
            self.admin,
            rules.facts(m1),
            name_plan("第一讲.mp4", "", "fallback.mp4"),
            batch="rollback-course",
        )[0]
        p2 = self.repo.create(
            self.admin,
            rules.facts(m2),
            name_plan("第二讲.mp4", "", "fallback.mp4"),
            batch="rollback-course",
        )[0]
        self.repo.edit(self.admin, p2["id"], p2["revision"], name="已经单独修改")
        with user_scope(self.admin):
            planning.interactions(self.owner)[self.admin] = (
                time.monotonic() + 300,
                (
                    "batch-name",
                    [(p1["id"], p1["revision"]), (p2["id"], p2["revision"])],
                ),
            )
            await planning.text(self.owner, event(self.admin), "新共同主题")
        self.assertEqual(
            self.repo.get(self.admin, p1["id"])["payload"]["file_name"],
            p1["payload"]["file_name"],
        )

    async def test_download_flood_wait_is_persisted_without_short_retry(self):
        from telethon.errors import FloodWaitError

        await self.listener.receive(self.source, message())
        plan = self.repo.pending(self.admin)[0]
        task, _ = self.repo.submit(self.admin, plan["id"], plan["revision"])
        self.listener.client.get_messages.return_value = message()
        reader = CheckedSource(self.listener, task)
        m = await reader.get_messages(-1001, ids=1)
        self.listener.client.download_media.side_effect = FloodWaitError(
            request=None, capture=90
        )
        with self.assertRaises(ListenerReadError):
            await reader.download_media(
                m, file="synthetic", progress_callback=lambda *_: None
            )
        self.assertGreater(account.state(self.db)["cooldown_until"], time.time() + 85)
        self.listener.client.download_media.assert_awaited_once()

    async def test_cooldown_queue_waits_and_manual_work_continues_then_resumes(self):
        await self.listener.receive(self.source, message())
        p = self.repo.pending(self.admin)[0]
        watched, _ = self.repo.submit(self.admin, p["id"], p["revision"])
        manual, _ = self.db.create_task(
            chat_id=self.admin,
            message_id=22,
            sender_id=self.admin,
            file_name="manual.mp4",
            file_size=1,
        )
        self.owner.destination_healthy = True
        self.owner._sample_fresh = lambda: True
        self.owner._destination_ready = lambda: True
        self.owner.snapshot = NS(filesystems=[], disk_free=100 * 1024**3, memory_available=4 * 1024**3)
        self.owner.download_window = NS(value=2)
        self.owner.upload_window = NS(value=2)
        self.owner._download_one = AsyncMock()
        account.write_state(self.db, cooldown_until=time.time() + 60)
        with patch(
            "tgcloud.transfer.scheduler.shutil.disk_usage",
            return_value=NS(free=100 * 1024**3),
        ):
            await self.owner._start_downloads()
            await asyncio.gather(*list(self.owner.download_tasks.values()))
            self.assertEqual(self.db.get(watched["id"])["state"], "queued")
            self.assertIn("冷却", self.db.get(watched["id"])["wait_reason"])
            self.owner._download_one.assert_awaited_once_with(manual["id"])
            before_wait = self.db.get(watched["id"])
            changes = self.db._conn.total_changes
            await self.owner._start_downloads()
            self.assertEqual(self.db._conn.total_changes, changes)
            self.assertEqual(self.db.get(watched["id"]), before_wait)
            account.write_state(self.db, cooldown_until=0)
            await self.owner._start_downloads()
            await asyncio.gather(*list(self.owner.download_tasks.values()))
        self.assertEqual(self.db.get(watched["id"])["state"], "reserved")
        self.assertEqual(self.owner._download_one.await_count, 2)

    async def test_manual_compatible_custom_rules_apply_for_owner_and_family(self):
        record = self.db.family_users(self.admin)
        self.db.change_family_user(
            self.admin,
            {"action": "add", "id": 2, "name": "家人", "revision": record["revision"]},
        )
        for actor in (self.admin, 2):
            for confirmation in (False, True):
                mid = 501 + int(confirmation)
                with self.subTest(actor=actor, confirmation=confirmation):
                    self.repo.preferences(
                        actor,
                        {
                            "confirmation": confirmation,
                            "profile": {"prefixes": ["本期推荐"]},
                        },
                    )
                    m = message(
                        mid, chat=actor, original="本期推荐光学实验.mp4", caption=""
                    )
                    m.sender_id = actor
                    await self.owner._on_message(event(actor, m))
                    if confirmation:
                        plan = self.repo.pending(actor)[0]
                        self.assertEqual(plan["payload"]["file_name"], "光学实验.mp4")
                        self.assertEqual(plan["identity"], "bot")
                    else:
                        task = self.db.list_recent(sender_id=actor)[0]
                        self.assertEqual(task["file_name"], "光学实验.mp4")
                        self.assertEqual(task["read_identity"], "bot")
        self.listener.client.get_messages.assert_not_awaited()

    async def test_stop_during_permission_request_does_not_admit_attachment(self):
        async def stop(*_args):
            account.write_state(self.db, enabled=False, status="已停用")
        self.listener._verified_until.clear()
        with patch("tgcloud.listening.service.verified_chat", side_effect=stop):
            await self.listener.receive(self.source, message(100))
        self.assertFalse(self.repo.pending(self.admin))
        self.assertEqual(self.db._conn.execute("SELECT count(*) FROM listener_events").fetchone()[0], 0)

    async def test_explicit_new_start_does_not_admit_older_inflight_updates(self):
        self.repo.change_source(
            self.admin,
            self.source["id"],
            self.source["revision"],
            enabled=True,
            cursor=100,
        )
        await self.listener.receive(self.source, message(2))
        self.assertFalse(self.repo.pending(self.admin))
        await self.listener.receive(self.source, message(101))
        self.assertEqual(self.repo.pending(self.admin)[0]["message"], 101)
        self.assertEqual(self.repo.source(self.admin, self.source["id"])["cursor"], 100)

    async def test_premium_wait_is_classified_at_metadata_boundary_and_preserves_longer_cooldown(self):
        from telethon.errors import FloodPremiumWaitError

        from tgcloud.listening.service import source_error
        await self.listener.receive(self.source, message())
        plan = self.repo.pending(self.admin)[0]
        task, _ = self.repo.submit(self.admin, plan["id"], plan["revision"])
        error = FloodPremiumWaitError(request=None, capture=4)
        self.assertIn("限流", source_error(error))
        account.write_state(self.db, cooldown_until=time.time() + 90)
        deadline = account.state(self.db)["cooldown_until"]
        self.listener.client.get_messages.side_effect = error
        with self.assertRaises(ListenerReadError):
            await CheckedSource(self.listener, task).get_messages(-1001, ids=1)
        self.assertEqual(account.state(self.db)["cooldown_until"], deadline)
        self.assertTrue(account.state(self.db)["enabled"])
        self.assertTrue(self.repo.source(self.admin, self.source["id"])["enabled"])

    async def test_premium_wait_fallback_stops_once_for_local_stream_and_clouddrive2(self):
        from telethon.errors import FloodPremiumWaitError
        for backend in ("clouddrive2",):
            for mode in ("local", "stream"):
                with self.subTest(backend=backend, mode=mode):
                    self.owner.settings = replace(self.settings, storage_backend=backend)
                    mid = 400 + (10 if backend == "unsupported" else 0) + (mode == "stream")
                    m = message(mid)
                    await self.listener.receive(self.source, m)
                    plan = self.repo.pending(self.admin)[0]
                    task, _ = self.repo.submit(self.admin, plan["id"], plan["revision"])
                    self.db.update(task["id"], state="reserved", transfer_mode=mode)
                    self.listener.client.get_messages.return_value = m
                    self.listener.client.download_media = AsyncMock(side_effect=FloodPremiumWaitError(request=None, capture=90))
                    self.owner.rclone = FakeRclone()
                    self.owner._notify = AsyncMock()
                    await self.owner._download_one(task["id"])
                    saved = self.db.get(task["id"])
                    self.assertEqual(saved["state"], "download_failed")
                    self.assertEqual(saved["failure_kind"], "rate_limited")
                    self.assertIn("Telegram 限流", saved["error"])
                    self.listener.client.download_media.assert_awaited_once()
                    self.assertGreater(account.state(self.db)["cooldown_until"], time.time() + 85)
                    self.assertEqual(saved["download_retries"], 0)
                    self.assertTrue(self.repo.source(self.admin, self.source["id"])["enabled"])

    async def test_short_premium_wait_keeps_one_transfer_for_clouddrive2_and_modes(self):
        from telethon import TelegramClient
        from telethon.errors import FloodPremiumWaitError

        from tests.fixtures.telegram import client, request
        self.owner.download_window = NS(value=8)
        for backend in ("clouddrive2",):
            for mode in ("local", "stream"):
                with self.subTest(backend=backend, mode=mode):
                    self.owner.settings = replace(self.settings, storage_backend=backend)
                    mid = 500 + (10 if backend == "unsupported" else 0) + (mode == "stream")
                    m = message(mid)
                    await self.listener.receive(self.source, m)
                    plan = self.repo.pending(self.admin)[0]
                    task, _ = self.repo.submit(self.admin, plan["id"], plan["revision"])
                    self.db.update(task["id"], state="reserved", transfer_mode=mode)
                    self.listener.client.get_messages.return_value = m
                    sdk = client()
                    async def download(msg, *, file, progress_callback, sdk=sdk):
                        if isinstance(file, str):
                            Path(file).write_bytes(b"x" * 50)
                        else:
                            await file.write(b"x" * 50)
                        await sdk._call(sdk._sender, request())
                        if isinstance(file, str):
                            Path(file).write_bytes(Path(file).read_bytes() + b"x" * 50)
                        else:
                            await file.write(b"x" * 50)
                        progress_callback(100, 100)
                        return file
                    self.listener.client.download_media = AsyncMock(side_effect=download)
                    self.owner.rclone = FakeRclone()
                    parent = AsyncMock(side_effect=[FloodPremiumWaitError(request=None, capture=3), object()])
                    with patch.object(TelegramClient, "_call", parent), patch(
                            "tgcloud.listening.transport.asyncio.sleep", new=AsyncMock()), patch(
                            "tgcloud.listening.transport.monotonic", return_value=0):
                        await self.owner._download_one(task["id"])
                        if mode == "local":
                            await self.owner._upload_one(task["id"])
                    saved = self.db.get(task["id"])
                    self.assertEqual(saved["state"], "completed")
                    self.assertEqual(saved["download_retries"], 0)
                    self.assertIsNone(saved["error"])
                    self.assertEqual(saved["verification_method"], "size")
                    self.listener.client.download_media.assert_awaited_once()
                    self.assertEqual(self.owner.rclone.files[saved["remote_path"]], b"x" * 100)
                    self.assertEqual(self.listener.download_backoff.cap, 4)
                    self.assertEqual(self.owner.download_window.value, 8)

    async def test_expired_rate_limit_status_returns_to_normal_but_future_wait_stays(self):
        self.listener.client.is_connected = lambda: True
        for deadline, expected in ((time.time() - 1, "正常监听"),
                                   (time.time() + 90, "Telegram 下载限速冷却")):
            account.write_state(self.db, status="Telegram 下载限速冷却", cooldown_until=deadline)
            await self.listener.connect()
            self.assertEqual(account.state(self.db)["status"], expected)
            self.assertEqual(account.state(self.db)["cooldown_until"], 0 if expected == "正常监听" else deadline)

    async def test_old_premium_rpc_cannot_change_replacement_account(self):
        from telethon.errors import FloodPremiumWaitError
        await self.listener.receive(self.source, message())
        plan = self.repo.pending(self.admin)[0]
        task, _ = self.repo.submit(self.admin, plan["id"], plan["revision"])
        self.listener.client.get_messages.return_value = message()
        reader = CheckedSource(self.listener, task)
        m = await reader.get_messages(-1001, ids=1)
        async def stale(*args, **kwargs):
            account.write_state(self.db, account=999, status="replacement")
            raise FloodPremiumWaitError(request=None, capture=90)
        self.listener.client.download_media.side_effect = stale
        with self.assertRaises(ListenerReadError):
            await reader.download_media(m, file="unused")
        saved = account.state(self.db)
        self.assertEqual(saved["account"], 999)
        self.assertEqual(saved["status"], "replacement")
        self.assertEqual(saved.get("cooldown_until", 0), 0)

    async def test_delayed_errors_cannot_revoke_or_pause_replacement_account_or_client(self):
        from telethon.errors import (
            AuthKeyUnregisteredError,
            ChannelPrivateError,
            SessionRevokedError,
        )
        mid = 700
        for phase in ("permissions", "metadata", "download"):
            for change in ("account", "client", "both"):
                for error_type in (AuthKeyUnregisteredError, SessionRevokedError, ChannelPrivateError):
                    with self.subTest(phase=phase, change=change, error=error_type.__name__):
                        mid += 1
                        account.write_state(self.db, account=42, enabled=True, status="synthetic")
                        original = NS(get_messages=AsyncMock(return_value=message(mid)),
                                      download_media=AsyncMock(), disconnect=AsyncMock())
                        self.listener.client = original
                        await self.listener.receive(self.source, message(mid))
                        plan = self.repo.pending(self.admin)[0]
                        task, _ = self.repo.submit(self.admin, plan["id"], plan["revision"])
                        reader = CheckedSource(self.listener, task)
                        replacement = NS(disconnect=AsyncMock())
                        observed = {}
                        async def late_error(*args, change=change, error_type=error_type,
                                             replacement=replacement, observed=observed, **kwargs):
                            if change in {"account", "both"}:
                                account.write_state(self.db, account=999, enabled=True, status="replacement")
                            if change in {"client", "both"}:
                                self.listener.client = replacement
                            observed["account"] = account.state(self.db)
                            observed["client"] = self.listener.client
                            observed["source"] = self.repo.source(self.admin, self.source["id"])
                            raise error_type(request=None)
                        if phase == "download":
                            media = await reader.get_messages(-1001, ids=mid)
                            original.download_media.side_effect = late_error
                            with self.assertRaises(ListenerReadError):
                                await reader.download_media(media, file="unused")
                        elif phase == "metadata":
                            original.get_messages.side_effect = late_error
                            with self.assertRaises(ListenerReadError):
                                await reader.get_messages(-1001, ids=mid)
                        else:
                            with patch("tgcloud.listening.service.verified_chat", side_effect=late_error), self.assertRaises(ListenerReadError):
                                await reader.get_messages(-1001, ids=mid)
                        self.assertEqual(account.state(self.db), observed["account"])
                        self.assertIs(self.listener.client, observed["client"])
                        self.assertEqual(self.repo.source(self.admin, self.source["id"]), observed["source"])
                        original.disconnect.assert_not_awaited()
                        replacement.disconnect.assert_not_awaited()

    async def test_current_authorization_and_permission_denials_still_stop_safely(self):
        from telethon.errors import AuthKeyUnregisteredError, ChannelPrivateError
        for mid, error_type in enumerate((AuthKeyUnregisteredError, ChannelPrivateError), 800):
            with self.subTest(error=error_type.__name__):
                account.write_state(self.db, account=42, enabled=True, status="synthetic")
                original = NS(get_messages=AsyncMock(side_effect=error_type(request=None)),
                              disconnect=AsyncMock())
                self.listener.client = original
                await self.listener.receive(self.source, message(mid))
                plan = self.repo.pending(self.admin)[0]
                task, _ = self.repo.submit(self.admin, plan["id"], plan["revision"])
                with self.assertRaises(ListenerReadError):
                    await CheckedSource(self.listener, task).get_messages(-1001, ids=mid)
                if error_type is AuthKeyUnregisteredError:
                    self.assertFalse(account.state(self.db)["enabled"])
                    self.assertIsNone(self.listener.client)
                    original.disconnect.assert_awaited_once()
                else:
                    self.assertFalse(self.repo.source(self.admin, self.source["id"])["enabled"])
                    self.assertTrue(account.state(self.db)["enabled"])
                    original.disconnect.assert_not_awaited()

    async def test_temporary_metadata_failures_retry_for_clouddrive2_and_modes(self):
        from telethon.errors import ServerError, TimedOutError
        async def download(msg, *, file, progress_callback):
            if isinstance(file, str):
                Path(file).write_bytes(b"x" * 100)
            else:
                await file.write(b"x" * 100)
            progress_callback(100, 100)
            return file
        mid = 900
        for backend in ("clouddrive2",):
            for mode in ("local", "stream"):
                for phase in ("permissions", "metadata"):
                    for error in (ServerError(request=None, message="PRIVATE_DETAIL", code=500),
                                  TimedOutError(request=None, message="TIMEOUT"), ConnectionError("PRIVATE_DETAIL")):
                        with self.subTest(backend=backend, mode=mode, phase=phase, error=type(error).__name__):
                            mid += 1
                            self.owner.settings = replace(self.settings, storage_backend=backend)
                            m = message(mid)
                            await self.listener.receive(self.source, m)
                            plan = self.repo.pending(self.admin)[0]
                            task, _ = self.repo.submit(self.admin, plan["id"], plan["revision"])
                            self.db.update(task["id"], state="reserved", transfer_mode=mode)
                            self.owner.rclone = FakeRclone()
                            self.listener.client.get_messages = AsyncMock(return_value=m)
                            self.listener.client.download_media = AsyncMock(side_effect=download)
                            if phase == "metadata":
                                self.listener.client.get_messages.side_effect = [error, m]
                            verify = AsyncMock(side_effect=[error, NS()] if phase == "permissions" else [NS(), NS()])
                            with patch("tgcloud.listening.service.verified_chat", verify), patch(
                                    "tgcloud.transfer.download.asyncio.sleep", new=AsyncMock()):
                                await self.owner._download_one(task["id"])
                                if mode == "local":
                                    await self.owner._upload_one(task["id"])
                            saved = self.db.get(task["id"])
                            self.assertEqual(saved["state"], "completed")
                            self.assertEqual(saved["download_retries"], 1)
                            self.assertIsNone(saved["failure_kind"])
                            self.assertIsNone(saved["error"])
                            self.assertEqual(verify.await_count, 2)
                            self.listener.client.download_media.assert_awaited_once()
                            self.assertTrue(account.state(self.db)["enabled"])
                            self.assertTrue(self.repo.source(self.admin, self.source["id"])["enabled"])
                            self.assertIsNone(self.listener.download_backoff.cap)

    async def test_persistent_metadata_error_keeps_safe_source_cause_with_bounded_retries(self):
        from telethon.errors import ServerError
        for mid, mode in enumerate(("local", "stream"), 1000):
            with self.subTest(mode=mode):
                await self.listener.receive(self.source, message(mid))
                plan = self.repo.pending(self.admin)[0]
                task, _ = self.repo.submit(self.admin, plan["id"], plan["revision"])
                self.db.update(task["id"], state="reserved", transfer_mode=mode)
                self.owner.rclone = FakeRclone()
                self.listener.client.get_messages = AsyncMock(side_effect=ServerError(
                    request=None, message="PRIVATE_TOKEN https://private.invalid/secret", code=500))
                self.listener.client.download_media = AsyncMock()
                with patch("tgcloud.transfer.download.asyncio.sleep", new=AsyncMock()):
                    await self.owner._download_one(task["id"])
                saved = self.db.get(task["id"])
                self.assertEqual(saved["state"], "download_failed")
                self.assertEqual(saved["failure_kind"], "server")
                self.assertIn("Telegram 服务端暂时异常", saved["error"])
                self.assertNotIn("PRIVATE_TOKEN", saved["error"])
                self.assertNotIn("private.invalid", str(self.owner.log.warning.call_args_list))
                self.assertEqual(self.listener.client.get_messages.await_count, self.settings.max_retries)
                self.assertEqual(saved["download_retries"], self.settings.max_retries)
                self.listener.client.download_media.assert_not_awaited()
                self.assertTrue(self.repo.source(self.admin, self.source["id"])["enabled"])

    async def test_listener_backoff_admission_recovers_gradually_and_keeps_manual_window(self):
        watched = []
        for mid in range(1100, 1104):
            await self.listener.receive(self.source, message(mid))
            p = self.repo.pending(self.admin)[0]
            task, _ = self.repo.submit(self.admin, p["id"], p["revision"])
            watched.append(task["id"])
        manual, _ = self.db.create_task(chat_id=self.admin, message_id=1200, sender_id=self.admin,
                                       file_name="manual.mp4", file_size=100)
        self.owner.destination_healthy = True
        self.owner._sample_fresh = lambda: True
        self.owner._destination_ready = lambda: True
        self.owner.snapshot = NS(filesystems=[], disk_free=100 * 1024**3, memory_available=4 * 1024**3)
        self.owner.download_window = NS(value=4)
        self.owner.upload_window = NS(value=4)
        release = asyncio.Event()
        async def hold(task_id):
            await release.wait()
        self.owner._download_one = hold
        try:
            with patch("tgcloud.listening.transport.monotonic", return_value=0), patch(
                    "tgcloud.transfer.scheduler.shutil.disk_usage", return_value=NS(free=100 * 1024**3)):
                self.listener.download_limited()
                await self.owner._start_downloads()
                await asyncio.sleep(0)
                self.assertIn(manual["id"], self.owner.download_tasks)
                self.assertEqual(len(set(watched) & self.owner.download_tasks.keys()), 2)
                self.assertEqual(self.owner.download_window.value, 4)
                for task_id in watched[2:]:
                    self.assertEqual(self.db.get(task_id)["state"], "queued")
                    self.assertIn("监听下载限速", self.db.get(task_id)["wait_reason"])
                running = dict(self.owner.download_tasks)
                await self.owner._start_downloads()
                self.assertEqual(self.owner.download_tasks, running)
                self.assertFalse(any(task.cancelled() for task in running.values()))
            with patch("tgcloud.listening.transport.monotonic", return_value=60), patch(
                    "tgcloud.transfer.scheduler.shutil.disk_usage", return_value=NS(free=100 * 1024**3)):
                await self.owner._start_downloads()
                self.assertEqual(len(set(watched) & self.owner.download_tasks.keys()), 3)
                self.assertEqual(self.owner.download_window.value, 4)
        finally:
            release.set()
            await asyncio.gather(*list(self.owner.download_tasks.values()))

    async def test_new_backoff_does_not_cancel_running_listeners_or_block_manual_task(self):
        self.owner.destination_healthy = True
        self.owner._sample_fresh = lambda: True
        self.owner._destination_ready = lambda: True
        self.owner.snapshot = NS(filesystems=[], disk_free=100 * 1024**3, memory_available=4 * 1024**3)
        self.owner.download_window = NS(value=4)
        self.owner.upload_window = NS(value=4)
        release = asyncio.Event()
        async def hold(task_id):
            await release.wait()
        self.owner._download_one = hold
        try:
            with patch("tgcloud.transfer.scheduler.shutil.disk_usage", return_value=NS(free=100 * 1024**3)):
                for mid in range(1300, 1303):
                    await self.listener.receive(self.source, message(mid))
                    p = self.repo.pending(self.admin)[0]
                    self.repo.submit(self.admin, p["id"], p["revision"])
                await self.owner._start_downloads()
                await asyncio.sleep(0)
                running = dict(self.owner.download_tasks)
                self.listener.download_limited()
                await self.listener.receive(self.source, message(1303))
                p = self.repo.pending(self.admin)[0]
                deferred, _ = self.repo.submit(self.admin, p["id"], p["revision"])
                manual, _ = self.db.create_task(chat_id=self.admin, message_id=1400, sender_id=self.admin,
                                               file_name="manual.mp4", file_size=100)
                await self.owner._start_downloads()
                self.assertIn(manual["id"], self.owner.download_tasks)
                self.assertNotIn(deferred["id"], self.owner.download_tasks)
                self.assertFalse(any(task.cancelled() for task in running.values()))
                self.assertEqual(len(self.owner.download_tasks), 4)
        finally:
            release.set()
            await asyncio.gather(*list(self.owner.download_tasks.values()))


if __name__ == "__main__":
    unittest.main()
