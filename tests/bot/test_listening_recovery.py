"""No real accounts: metadata, authorization, transactions, cursors and input identity."""

from __future__ import annotations

import asyncio
import sqlite3
import time
import unittest
from dataclasses import replace
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, patch

from tests.fixtures.telegram import message
from tests.fixtures.transfer import FakeRclone
from tgcloud.listening import account
from tgcloud.listening.service import (
    Listener,
    ListenerReadError,
    verified_chat,
)

from ._listening_support import ListenerTestSupport


class ListenerRecoveryTests(ListenerTestSupport, unittest.IsolatedAsyncioTestCase):
    async def test_listener_download_uses_existing_backend_pipeline(self):
        for backend in ("clouddrive2",):
            for stream in (False, True):
                with self.subTest(backend=backend, stream=stream):
                    mid = (
                        100
                        + (10 if backend == "unsupported" else 0)
                        + (1 if stream else 0)
                    )
                    m = message(mid)
                    await self.listener.receive(self.source, m)
                    p = next(
                        p for p in self.repo.pending(self.admin) if p["message"] == mid
                    )
                    task, _ = self.repo.submit(self.admin, p["id"], p["revision"])
                    self.db.update(
                        task["id"],
                        state="reserved",
                        transfer_mode="stream" if stream else "local",
                    )
                    self.owner.settings = replace(
                        self.settings,
                        storage_backend=backend,
                        destination_label="UnsupportedGateway"
                        if backend == "unsupported"
                        else "CloudDrive2",
                    )
                    self.owner.rclone = FakeRclone()
                    self.listener.client.get_messages.return_value = m

                    async def download(_message, *, file, progress_callback):
                        if isinstance(file, str):
                            Path(file).write_bytes(b"x" * 100)
                        else:
                            await file.write(b"x" * 100)
                        progress_callback(100, 100)
                        return file

                    self.listener.client.download_media = download
                    await self.owner._download_one(task["id"])
                    if not stream:
                        await self.owner._upload_one(task["id"])
                    final = self.db.get(task["id"])
                    self.assertEqual(final["state"], "completed")
                    self.assertEqual(final["read_identity"], "listener:42")
                    self.assertEqual(final["verification_method"], "size")
                    self.assertEqual(len(self.owner.rclone.files), 1)

    async def test_group_member_episode_not_borrowed_and_filter_is_per_file(self):
        a = message(1, original="光学实验 第01讲.mp4", caption="", group=99)
        b = message(
            2, original="光学实验 第02讲.mp4", caption="光学实验 第02讲", group=99
        )
        c = message(3, original="合成封面.jpg", caption="", group=99, kind="photo")

        async def history(*_, **__):
            for m in (a, b, c):
                yield m

        self.listener.client.iter_messages = history
        await self.listener.poll(self.source)
        plans = self.repo.pending(self.admin)
        self.assertEqual(len(plans), 2)
        self.assertIn("第01讲", plans[0]["payload"]["file_name"])
        self.assertIn("第02讲", plans[1]["payload"]["file_name"])
        self.assertEqual(
            self.db._conn.execute(
                "SELECT result FROM listener_events WHERE message=3"
            ).fetchone()[0],
            "类型、名称或关键词不符",
        )

    async def test_global_disable_releases_client_and_loop_exits_without_manual_restart(
        self,
    ):
        personal = NS(disconnect=AsyncMock())
        self.listener.client = personal
        account.write_state(self.db, enabled=False)
        await self.listener.connect()
        personal.disconnect.assert_awaited_once()
        self.assertIsNone(self.listener.client)

    async def test_chat_protection_and_membership_check_use_real_types(self):
        self.verify.stop()
        from telethon.tl import types

        c = NS(get_entity=AsyncMock(), get_permissions=AsyncMock())
        for e in (
            types.User(id=1),
            types.Channel(
                id=1,
                title="fixture",
                photo=types.ChatPhotoEmpty(),
                date=datetime.now(timezone.utc),
                left=True,
            ),
        ):
            c.get_entity.return_value = e
            with self.assertRaises(ListenerReadError):
                await verified_chat(c, "@fixture")
        c.get_entity.return_value = types.Channel(
            id=1,
            title="fixture",
            photo=types.ChatPhotoEmpty(),
            date=datetime.now(timezone.utc),
            left=False,
            noforwards=False,
        )
        from telethon.tl.custom.participantpermissions import ParticipantPermissions

        c.get_permissions.return_value = ParticipantPermissions(
            types.ChannelParticipant(user_id=42, date=datetime.now(timezone.utc)),
            chat=False,
        )
        for flag in (False, True, None):
            c.get_entity.return_value.noforwards = flag
            await verified_chat(c, "@fixture")
        self.assertEqual(c.get_permissions.await_count, 3)
        for left, denied in ((True, False), (False, True), (False, None)):
            member = types.ChannelParticipantBanned(
                peer=types.PeerUser(42),
                kicked_by=1,
                date=datetime.now(timezone.utc),
                banned_rights=types.ChatBannedRights(
                    until_date=None, view_messages=denied
                ),
                left=left,
            )
            c.get_permissions.return_value = ParticipantPermissions(member, chat=False)
            with self.assertRaises(ListenerReadError):
                await verified_chat(c, "@fixture")
        # A joined reader restricted from sending is supported; restriction != unreadability.
        member = types.ChannelParticipantBanned(
            peer=types.PeerUser(42),
            kicked_by=1,
            date=datetime.now(timezone.utc),
            banned_rights=types.ChatBannedRights(
                until_date=None, view_messages=False, send_messages=True
            ),
            left=False,
        )
        c.get_permissions.return_value = ParticipantPermissions(member, chat=False)
        await verified_chat(c, "@fixture")
        c.get_permissions.return_value = None
        with self.assertRaises(ListenerReadError):
            await verified_chat(c, "@fixture")

    async def test_manual_priority_and_backpressure(self):
        self.listener.inbox.configure("small")
        s = self.source
        cfg = s["config"] | {"confirmation": False}
        self.repo.change_source(self.admin, s["id"], s["revision"], config=cfg)
        await self.listener.receive(s, message(1))
        self.db.create_task(
            chat_id=self.admin,
            message_id=2,
            sender_id=self.admin,
            file_name="manual.mp4",
            file_size=1,
        )
        batch = next(self.owner._queued_batches(("queued",)))
        self.assertEqual(batch[0]["read_identity"], "bot")
        with (
            patch.object(self.db, "count_states", return_value=500),
            self.assertRaises(ValueError),
        ):
            await self.listener.receive(s, message(3))
        self.assertFalse(
            self.db._conn.execute(
                "SELECT 1 FROM listener_events WHERE message=3"
            ).fetchone()
        )

    async def test_queue_limit_counts_active_states_and_ignores_history(self):
        from tgcloud.listening.service import ReceiveLimited

        self.listener.inbox.configure("small")
        c = self.db._conn
        c.executemany(
            "INSERT INTO tasks(chat_id,message_id,sender_id,file_name,file_size,state,created_at,updated_at) "
            "VALUES(777,?,?,'synthetic.bin',1,'completed',0,0)",
            ((i, self.admin) for i in range(2000)),
        )
        active = []
        for i in range(500):
            task, _ = self.db.create_task(chat_id=778, message_id=i, sender_id=self.admin,
                                         file_name="synthetic.bin", file_size=1)
            self.db.update(task["id"], state=("queued", "reserved", "downloading", "streaming")[i % 4])
            active.append(task)
        with patch.object(self.db, "counts", side_effect=AssertionError("must not scan historical counts")):
            with self.assertRaises(ReceiveLimited):
                await self.listener.receive(self.source, message(999))
            self.assertEqual(self.repo.pending(self.admin), [])
            self.assertEqual(c.execute("SELECT COUNT(*) FROM listener_events").fetchone()[0], 0)
            self.db.update(active[0]["id"], state="completed")
            await self.listener.receive(self.source, message(999))
        self.assertEqual(len(self.repo.pending(self.admin)), 1)

    async def test_maintenance_runs_once_per_minute_and_after_restart(self):
        from tgcloud.listening import service as module

        with patch.object(module, "time", NS(monotonic=lambda: 100)), patch.object(self.repo, "expire", wraps=self.repo.expire) as cleanup:
            for _ in range(12):
                self.listener._maintain_if_due()
            self.assertEqual(cleanup.call_count, 1)
            self.assertEqual(self.listener._next_maintenance_at, 160)
        with patch.object(module, "time", NS(monotonic=lambda: 160)), patch.object(self.repo, "expire", wraps=self.repo.expire) as cleanup:
            self.listener._maintain_if_due()
            self.assertEqual(cleanup.call_count, 1)
        replacement = Listener(self.owner)
        with patch.object(replacement.plans, "expire", wraps=replacement.plans.expire) as cleanup:
            replacement._maintain_if_due()
            self.assertEqual(cleanup.call_count, 1)

    async def test_maintenance_failure_rolls_back_without_revoking_account(self):
        from tgcloud.listening import service as module

        await self.listener.receive(self.source, message())
        plan = self.repo.pending(self.admin)[0]
        self.db._conn.execute("UPDATE transfer_plans SET expires=0 WHERE id=?", (plan["id"],))
        before = account.state(self.db)
        def fail():
            self.repo.expire_pending()
            raise sqlite3.OperationalError("PRIVATE_DETAIL")
        with patch.object(module, "time", NS(monotonic=lambda: 100)), patch.object(self.repo, "expire", side_effect=fail) as cleanup:
            self.listener._maintain_if_due()
            self.listener._maintain_if_due()
            self.assertEqual(cleanup.call_count, 1)
        self.assertFalse(self.db._conn.in_transaction)
        self.assertEqual(self.db._conn.execute("SELECT status FROM transfer_plans WHERE id=?", (plan["id"],)).fetchone()[0], "pending")
        self.assertEqual(account.state(self.db), before)
        self.assertNotIn("PRIVATE_DETAIL", str(self.owner.log.warning.call_args))
        with patch.object(module, "time", NS(monotonic=lambda: 160)):
            self.listener._maintain_if_due()
        self.assertEqual(self.db._conn.execute("SELECT status FROM transfer_plans WHERE id=?", (plan["id"],)).fetchone()[0], "expired")

    async def test_poll_budget_rotates_sources_without_starving_later_ids(self):
        second, third = self.another_source(), self.another_source(-1003)
        with patch.object(self.listener, "poll", new=AsyncMock()) as poll, patch("tgcloud.listening.service.POLL_ROUND_BUDGET", 0):
            for _ in range(4):
                await self.listener._poll_sources()
        self.assertEqual([call.args[0]["id"] for call in poll.await_args_list],
                         [self.source["id"], second["id"], third["id"], self.source["id"]])

    async def test_slow_source_is_cancelled_before_next_source_runs(self):
        second = self.another_source()
        cancelled = asyncio.Event()
        seen = []
        async def poll(source):
            seen.append(source["id"])
            if source["id"] == self.source["id"]:
                try:
                    await asyncio.Event().wait()
                finally:
                    cancelled.set()
            else:
                self.assertTrue(cancelled.is_set())
        with patch.object(self.listener, "poll", new=poll), patch("tgcloud.listening.service.SOURCE_POLL_TIMEOUT", 0.02):
            await self.listener._poll_sources()
        self.assertEqual(seen, [self.source["id"], second["id"]])
        current = self.repo.source(self.admin, self.source["id"])
        self.assertTrue(current["enabled"])
        self.assertEqual(current["cursor"], 0)
        self.assertIn("超时", current["status"])
        self.assertGreater(current["next_retry"], time.time())
        with patch.object(self.listener, "poll", new=AsyncMock()) as poll:
            await self.listener._poll_sources()
        self.assertEqual([call.args[0]["id"] for call in poll.await_args_list], [second["id"]])

    async def test_poll_timeout_after_registration_replays_without_duplicate_plan(self):
        async def history(*_, **__):
            yield message()
        async def stalled_notice(_):
            await asyncio.Event().wait()
        self.listener.client.iter_messages = history
        self.owner._notify.side_effect = stalled_notice
        with patch("tgcloud.listening.service.SOURCE_POLL_TIMEOUT", 0.02):
            await self.listener._poll_sources()
        plans = self.repo.pending(self.admin)
        self.assertEqual(len(plans), 1)
        self.assertEqual(self.repo.source(self.admin, self.source["id"])["cursor"], 0)
        # Persisted inbox survives replacement of the worker (as on restart).
        self.db._conn.execute("UPDATE listener_sources SET next_retry=0")
        replacement = Listener(self.owner)
        replacement.client = self.listener.client
        self.owner._notify.side_effect = None
        await replacement._poll_sources()
        self.assertEqual([p["id"] for p in self.repo.pending(self.admin)], [plans[0]["id"]])
        self.assertEqual(self.repo.source(self.admin, self.source["id"])["cursor"], 1)

    async def test_account_cooldown_stops_remaining_source_requests(self):
        from telethon.errors import FloodWaitError

        self.another_source()
        with patch.object(self.listener, "poll", new=AsyncMock(side_effect=FloodWaitError(request=None, capture=45))) as poll:
            await self.listener._poll_sources()
            await self.listener._poll_sources()
        self.assertEqual(poll.await_count, 1)
        self.assertTrue(account.state(self.db)["enabled"])
        self.assertGreater(account.state(self.db)["cooldown_until"], time.time())

    async def test_poll_rechecks_source_and_account_changes_between_requests(self):
        second = self.another_source()
        seen = []
        async def pause_next(source):
            seen.append(source["id"])
            self.repo.change_source(self.admin, second["id"], second["revision"], enabled=False)
        with patch.object(self.listener, "poll", new=pause_next):
            await self.listener._poll_sources()
        self.assertEqual(seen, [self.source["id"]])
        async def disable(_):
            account.write_state(self.db, enabled=False)
        second = self.repo.source(self.admin, second["id"])
        self.repo.change_source(self.admin, second["id"], second["revision"], enabled=True)
        self.listener._poll_after = 0
        with patch.object(self.listener, "poll", new=AsyncMock(side_effect=disable)) as poll:
            await self.listener._poll_sources()
        self.assertEqual(poll.await_count, 1)

    async def test_revoked_authorization_stops_round_without_polling_other_sources(self):
        from telethon.errors import SessionRevokedError

        self.another_source()
        self.listener.client.disconnect = AsyncMock()
        with patch.object(self.listener, "poll", new=AsyncMock(side_effect=SessionRevokedError(request=None))) as poll:
            await self.listener._poll_sources()
        self.assertEqual(poll.await_count, 1)
        self.assertFalse(account.state(self.db)["enabled"])
        self.assertIsNone(self.listener.client)

    async def test_old_request_failure_cannot_revoke_replacement_account(self):
        from telethon.errors import SessionRevokedError

        async def replaced(_):
            account.write_state(self.db, account=43, enabled=True)
            raise SessionRevokedError(request=None)
        with patch.object(self.listener, "poll", new=replaced), patch.object(self.listener, "source_failure", new=AsyncMock()) as failure:
            await self.listener._poll_sources()
            failure.assert_not_awaited()
        self.assertEqual(account.state(self.db)["account"], 43)
        self.assertTrue(account.state(self.db)["enabled"])

    async def test_external_cancellation_joins_poll_and_does_not_record_failure(self):
        entered, finished = asyncio.Event(), asyncio.Event()
        async def poll(_):
            entered.set()
            try:
                await asyncio.Event().wait()
            finally:
                finished.set()
        with patch.object(self.listener, "poll", new=poll), patch.object(self.listener, "source_failure", new=AsyncMock()) as failure:
            worker = asyncio.create_task(self.listener._poll_sources())
            await entered.wait()
            worker.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await worker
            self.assertTrue(finished.is_set())
            failure.assert_not_awaited()
        self.assertEqual(self.repo.source(self.admin, self.source["id"])["cursor"], 0)

    async def test_connection_backoff_recovers_without_revoking_authorization(self):
        from tgcloud.listening import service as module
        now = [1000.0]
        delays = []
        calls = 0

        async def connect():
            nonlocal calls
            calls += 1
            if calls <= 8:
                raise module.ListenerConnectionError("PRIVATE_DETAIL")
            account.write_state(self.db, status="正常监听", cooldown_until=0)
            return True

        async def sleep(_):
            value = account.state(self.db)
            if value.get("cooldown_until", 0) > now[0]:
                delays.append(value["cooldown_until"] - now[0])
                self.assertTrue(value["enabled"])
                self.assertNotIn("PRIVATE_DETAIL", value["status"])
                now[0] = value["cooldown_until"]

        async def polled():
            self.owner._stop.set()

        with (
            patch.object(module, "time", NS(time=lambda: now[0], monotonic=lambda: now[0])),
            patch.object(self.listener, "connect", side_effect=connect),
            patch.object(self.listener, "close", new=AsyncMock()),
            patch.object(self.listener, "_poll_sources", side_effect=polled),
            patch.object(module.asyncio, "sleep", side_effect=sleep),
        ):
            await self.listener.run()
        self.assertEqual(delays, [5, 10, 20, 40, 80, 160, 300, 300])
        self.assertEqual(calls, 9)
        self.assertEqual(self.listener._connect_failures, 0)
        self.assertTrue(account.state(self.db)["enabled"])
        self.owner._notify.assert_not_awaited()

    async def test_failed_connection_does_not_overwrite_changed_account(self):
        from tgcloud.listening.service import ListenerConnectionError
        for enabled, identity in ((False, 42), (True, 43)):
            self.owner._stop.clear()
            account.write_state(self.db, enabled=True, account=42)
            async def connect(enabled=enabled, identity=identity):
                account.write_state(self.db, enabled=enabled, account=identity, status="new state")
                self.owner._stop.set()
                raise ListenerConnectionError("PRIVATE_DETAIL")
            with patch.object(self.listener, "connect", side_effect=connect), patch.object(self.listener, "close", new=AsyncMock()):
                await self.listener.run()
            current = account.state(self.db)
            self.assertEqual((current["enabled"], current["account"], current["status"]), (enabled, identity, "new state"))

    async def test_connection_auth_and_local_errors_still_disable(self):
        from telethon.errors import AuthKeyUnregisteredError
        for exc in (AuthKeyUnregisteredError(request=None), PermissionError("PRIVATE_DETAIL"),
                    ValueError("PRIVATE_DETAIL"), ListenerReadError("invalid account")):
            self.owner._stop.clear()
            account.write_state(self.db, enabled=True)
            async def halt(_):
                self.owner._stop.set()
            with (
                patch.object(self.listener, "connect", new=AsyncMock(side_effect=exc)),
                patch.object(self.listener, "close", new=AsyncMock()),
                patch("tgcloud.listening.service.asyncio.sleep", side_effect=halt),
            ):
                await self.listener.run()
            self.assertFalse(account.state(self.db)["enabled"])
            self.assertNotIn("PRIVATE_DETAIL", str(account.state(self.db)))

    async def test_disconnected_client_is_replaced_and_healthy_client_reused(self):
        from contextlib import contextmanager
        path = self.settings.data_dir / "synthetic-reconnect"
        path.with_suffix(".session").touch()
        released = []
        @contextmanager
        def lock(_):
            try:
                yield path
            finally:
                released.append(True)
        stale = NS(is_connected=lambda: False, disconnect=AsyncMock())
        client = NS(is_connected=lambda: True, connect=AsyncMock(),
                    get_me=AsyncMock(return_value=NS(id=42, bot=False)), disconnect=AsyncMock())
        self.listener.client = stale
        with patch.object(account, "session_lock", lock), patch.object(account, "client", return_value=client) as factory:
            self.assertTrue(await self.listener.connect())
            self.assertTrue(await self.listener.connect())
            factory.assert_called_once()
        stale.disconnect.assert_awaited_once()
        client.connect.assert_awaited_once()
        self.assertIs(self.listener.client, client)
        self.assertTrue(account.state(self.db)["enabled"])
        await self.listener.close()
        self.assertEqual(released, [True])

    async def test_real_telethon_retry_exhaustion_preserves_server_error(self):
        from telethon.errors import ServerError

        from tgcloud.listening.service import (
            ListenerConnectionError,
            connected_identity,
        )
        client = account.client(self.settings, self.settings.data_dir / "offline-test-session")
        self.addCleanup(client.session.close)
        self.assertTrue(client._raise_last_call_error)
        async def failed_request(*_args, **_kwargs):
            raise ServerError(request=None, message="synthetic", code=500)
        # Exercise actual get_me/_call with an offline sender, including retry
        # exhaustion; no Telegram connection or real Session is used.
        sender = NS(send=AsyncMock(side_effect=failed_request))
        with (
            patch.object(client, "connect", new=AsyncMock()),
            patch.object(client, "_sender", sender),
            patch("telethon.client.users.asyncio.sleep", new=AsyncMock()),
            self.assertRaises(ListenerConnectionError),
        ):
            await connected_identity(client)
        self.assertEqual(sender.send.await_count, 3)

    async def test_connection_network_boundary_and_timeout(self):
        from telethon.errors import FloodWaitError, ServerError

        from tgcloud.listening import service as module
        client = NS(connect=AsyncMock(), get_me=AsyncMock())
        for exc in (OSError("PRIVATE_DETAIL"), ServerError(request=None, message="PRIVATE_DETAIL", code=500)):
            client.get_me.side_effect = exc
            with self.assertRaises(module.ListenerConnectionError):
                await module.connected_identity(client)
        client.get_me.side_effect = FloodWaitError(request=None, capture=45)
        with self.assertRaises(FloodWaitError):
            await module.connected_identity(client)
        client.get_me.side_effect = PermissionError("PRIVATE_DETAIL")
        with self.assertRaises(PermissionError):
            await module.connected_identity(client)
        finished = asyncio.Event()
        async def stalled():
            try:
                await asyncio.Event().wait()
            finally:
                finished.set()
        client.get_me.side_effect = stalled
        with patch.object(module, "CONNECT_TIMEOUT", 0.01), self.assertRaises(module.ListenerConnectionError):
            await module.connected_identity(client)
        self.assertTrue(finished.is_set())
        client.get_me.side_effect = None
        client.get_me.return_value = None
        self.assertIsNone(await module.connected_identity(client))

    async def test_connection_success_rechecks_identity_after_await(self):
        from contextlib import contextmanager
        path = self.settings.data_dir / "synthetic-personal"
        path.with_suffix(".session").touch()
        released = []
        @contextmanager
        def lock(_):
            try:
                yield path
            finally:
                released.append(True)
        client = NS(connect=AsyncMock(), get_me=AsyncMock(), disconnect=AsyncMock())
        async def changed():
            account.write_state(self.db, enabled=False, status="disabled by user")
            return NS(id=42, bot=False)
        client.get_me.side_effect = changed
        self.listener.client = None
        with patch.object(account, "session_lock", lock), patch.object(account, "client", return_value=client):
            self.assertFalse(await self.listener.connect())
        self.assertEqual(released, [True])
        self.assertFalse(account.state(self.db)["enabled"])
        self.assertIsNone(self.listener.client)
        client.disconnect.assert_awaited_once()

    async def test_connection_cooldown_does_not_attempt_early_reconnect(self):
        account.write_state(self.db, cooldown_until=time.time() + 3600, status="Telegram 限流冷却")
        async def halt(_):
            self.owner._stop.set()
        with (
            patch.object(self.listener, "connect", new=AsyncMock()) as connect,
            patch.object(self.listener, "close", new=AsyncMock()),
            patch("tgcloud.listening.service.asyncio.sleep", side_effect=halt),
        ):
            await self.listener.run()
        connect.assert_not_awaited()
        self.assertEqual(account.state(self.db)["status"], "Telegram 限流冷却")
        self.assertTrue(account.state(self.db)["enabled"])

    async def test_cancelled_connect_releases_client_and_session_without_revoking(self):
        from contextlib import contextmanager
        path = self.settings.data_dir / "synthetic-cancelled"
        path.with_suffix(".session").touch()
        released = []
        @contextmanager
        def lock(_):
            try:
                yield path
            finally:
                released.append(True)
        entered, finished = asyncio.Event(), asyncio.Event()
        async def stalled():
            entered.set()
            try:
                await asyncio.Event().wait()
            finally:
                finished.set()
        client = NS(connect=AsyncMock(side_effect=stalled), disconnect=AsyncMock())
        self.listener.client = None
        with patch.object(account, "session_lock", lock), patch.object(account, "client", return_value=client):
            task = asyncio.create_task(self.listener.run())
            await entered.wait()
            task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await task
        self.assertTrue(finished.is_set())
        self.assertEqual(released, [True])
        self.assertIsNone(self.listener.client)
        self.assertIsNone(self.listener._session)
        client.disconnect.assert_awaited_once()
        self.assertTrue(account.state(self.db)["enabled"])

    async def test_account_conditional_write_rejects_stale_state(self):
        old = account.state(self.db)
        account.write_state(self.db, enabled=False)
        self.assertIsNone(account.write_state(self.db, expected=old, enabled=True, status="stale"))
        self.assertFalse(account.state(self.db)["enabled"])
        self.assertFalse(self.db._conn.in_transaction)


if __name__ == "__main__":
    unittest.main()
