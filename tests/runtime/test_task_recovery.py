"""Offline recovery regressions using real SQLite and bounded streaming fixtures."""
from __future__ import annotations

import asyncio
import json
import tempfile
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from tests.fixtures.telegram import callback_data
from tests.fixtures.transfer import FakeRclone, make_service, make_settings
from tgcloud.domain.errors import StagingScan, failure_kind
from tgcloud.monitoring.resources import ResourceSnapshot
from tgcloud.persistence.sqlite import TaskDB
from tgcloud.storage.rclone import RcloneClient, RcloneError


class RecoveryTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.settings = make_settings(Path(self.temp.name))
        self.db = TaskDB(self.settings.data_dir / "test.db")
        self.addCleanup(self.db.close)
        self.service = make_service(self.settings, self.db)
        self.service.rclone = FakeRclone()
        self.service._notify = AsyncMock()

    def task(self, **fields):
        task, _ = self.db.create_task(chat_id=self.settings.allowed_user_id, message_id=1,
                                    sender_id=self.settings.allowed_user_id, media_key="document:1",
                                    file_name="example.bin", file_size=4)
        self.db.update(task["id"], **fields)
        return self.db.get(task["id"])

    def local(self):
        path = self.settings.download_dir / "1-example.bin"
        path.write_bytes(b"test")
        return path

    async def test_cancelled_reforward_requires_confirmation_and_replay_is_safe(self):
        task = self.task(state="cancelled")
        event = SimpleNamespace(sender_id=self.settings.allowed_user_id, is_private=True,
                                chat_id=self.settings.allowed_user_id, raw_text="", reply=AsyncMock(),
                                message=SimpleNamespace(id=2, media=True, document=SimpleNamespace(id=1),
                                                        file=SimpleNamespace(size=4, ext=".bin", name="example.bin")))
        await self.service._on_message(event)
        self.assertEqual(self.db.get(task["id"])["state"], "cancelled")
        plan = self.service._recovery_confirmations[task["id"]]
        callback = SimpleNamespace(edit=AsyncMock())
        await self.service._confirm_recovery(callback, task["id"], plan["token"])
        await self.service._confirm_recovery(callback, task["id"], plan["token"])
        updated = self.db.get(task["id"])
        self.assertEqual((updated["state"], updated["message_id"]), ("queued", 2))
        self.assertEqual(len(self.db.list_recent()), 1)
        self.assertEqual(len(self.db.events(task["id"])), 2)

    async def test_two_connections_only_one_confirmed_restart_wins(self):
        task = self.task(state="cancelled")
        second = TaskDB(self.db.path)
        try:
            def submit(db):
                return db.requeue(task["id"], sender_id=self.settings.allowed_user_id,
                                  expected_updated_at=task["updated_at"], local_complete=False,
                                  restart_cancelled=True, fresh_path=True)
            with ThreadPoolExecutor(2) as pool:
                self.assertEqual(sorted(pool.map(submit, [self.db, second])), [False, True])
        finally:
            second.close()
        self.db.recover(self.settings.download_dir)
        self.assertEqual(self.db.get(task["id"])["state"], "queued")

    async def test_active_completed_and_cancelling_cannot_restart(self):
        for state in ("uploading", "completed", "confirmed", "queued"):
            task = self.task(state=state)
            self.assertFalse(self.db.requeue(task["id"], sender_id=self.settings.allowed_user_id,
                                            expected_updated_at=task["updated_at"], local_complete=False,
                                            restart_cancelled=True))
        task = self.task(state="cancelled", cancel_requested=1)
        event = SimpleNamespace(reply=AsyncMock())
        await self.service._offer_recovery(event, task["id"])
        self.assertFalse(getattr(self.service, "_recovery_confirmations", {}))

    async def test_final_size_mismatch_never_deletes_final(self):
        task = self.task(state="uploading", local_path=str(self.local()), remote_final_path="example.bin")
        self.service.rclone.files["example.bin"] = b"t"
        await self.service._upload_one(task["id"])
        self.assertEqual(self.db.get(task["id"])["failure_kind"], "remote_conflict")
        self.assertFalse(self.service.rclone.removed)
        self.assertTrue(self.local().exists())

    async def test_reopened_database_retries_legacy_unfinished_upload(self):
        local = self.local()
        original = ".uploading-1-example.bin"
        task = self.task(state="upload_failed_retained", local_path=str(local),
                         remote_path=original, remote_temp_path=original, failure_kind="remote_conflict")
        self.service.rclone.files[original] = b"te"
        self.assertEqual(self.db.recover(self.settings.download_dir)["waiting_upload"], 1)
        scheduled = self.db.get(task["id"])
        self.assertEqual(scheduled["retained_upload_attempts"], 0)
        self.assertEqual(scheduled["next_retry_at"], task["updated_at"] + 300)
        await self.service._upload_one(task["id"])
        finished = self.db.get(task["id"])
        self.assertEqual((finished["state"], finished["retained_upload_attempts"]), ("completed", 1))
        self.assertEqual(self.service.rclone.files, {original: b"te", "example.bin": b"test"})
        self.assertFalse(local.exists())

    async def test_deferred_upload_counts_started_copy_across_restart_and_releases_local_budget(self):
        self.service.settings = replace(self.settings, max_retries=1)
        local = self.local()
        task_id = self.task(state="waiting_upload", local_path=str(local))["id"]
        fake = self.service.rclone
        fake.files["already-stored.bin"] = b"keep"
        self.service.upload_window = SimpleNamespace(value=1)
        self.service.destination_healthy = True
        now = time.time()
        starts = []
        preflight_error = True

        async def failed_copy(path, remote, *, progress=None, on_start=None):
            nonlocal preflight_error
            if on_start and preflight_error:
                preflight_error = False
                raise RcloneError("preflight unavailable")
            if on_start:
                on_start()
                starts.append(self.db.get(task_id)["retained_upload_attempts"])
            raise RcloneError("connection reset after copy started")

        async def download(message, *, file, progress_callback):
            await file.write(b"te")
            await file.write(b"st")

        fake.upload = failed_copy
        self.service._source = SimpleNamespace(
            get_messages=AsyncMock(return_value=SimpleNamespace(media=True)), download_media=download,
        )

        async def tick():
            self.service.snapshot = ResourceSnapshot(0, 2 * 1024**3, 0, 0, 0, now)
            self.service.destination_last_checked = now
            await self.service._start_uploads()
            jobs = list(self.service.upload_tasks.values())
            if jobs:
                await asyncio.gather(*jobs)

        with patch("time.time", side_effect=lambda: now):
            await self.service._upload_one(task_id)
            next_at = self.db.get(task_id)["next_retry_at"]
            self.assertEqual(next_at, now + 300)
            now = next_at - 1
            await tick()
            self.assertTrue(preflight_error)
            now += 1
            self.service.destination_healthy = False
            await tick()
            self.assertEqual(starts, [])
            self.service.destination_healthy = True
            await tick()
            current = self.db.get(task_id)
            self.assertEqual(current["retained_upload_attempts"], 0)
            self.assertFalse(preflight_error)
            now = current["next_retry_at"]
            await tick()
            current = self.db.get(task_id)
            self.assertEqual((current["retained_upload_attempts"], current["next_retry_at"]), (1, now + 900))

            filename = self.db.path
            self.db.close()
            self.db = TaskDB(filename)
            self.addCleanup(self.db.close)
            self.service.db = self.db
            self.db.recover(self.settings.download_dir)
            self.assertEqual(self.db.get(task_id)["next_retry_at"], current["next_retry_at"])
            now = current["next_retry_at"]
            await tick()
            current = self.db.get(task_id)
            self.assertEqual((current["retained_upload_attempts"], current["next_retry_at"]), (2, now + 1800))

            now = current["next_retry_at"]
            await tick()
            self.assertEqual(starts, [1, 2, 3])
            self.assertEqual(self.db.get(task_id)["state"], "retained_cleanup_pending")
            self.assertTrue(local.exists())
            self.assertEqual(self.db.used_local_bytes(), 4)
            self.service.destination_healthy = False
            await tick()

        self.assertEqual(self.db.get(task_id)["state"], "upload_failed_released")
        self.assertFalse(local.exists())
        self.assertEqual(self.db.used_local_bytes(), 0)
        self.assertEqual(fake.files, {"already-stored.bin": b"keep"})
        self.assertEqual(fake.removed, [])
        next_task, _ = self.db.create_task(chat_id=1, message_id=2, sender_id=self.settings.allowed_user_id,
                                          file_name="next.bin", file_size=4)
        ok, _ = self.db.reserve(next_task["id"], budget_bytes=4, current_free_bytes=100, minimum_free_bytes=10)
        self.assertTrue(ok)
        self.assertEqual(self.db.get(next_task["id"])["transfer_mode"], "local")

    async def test_exhausted_upload_keeps_local_copy_when_original_cannot_be_read(self):
        local = self.local()
        task_id = self.task(state="retained_cleanup_pending", local_path=str(local), retained_upload_attempts=3)["id"]
        source = SimpleNamespace(
            get_messages=AsyncMock(return_value=SimpleNamespace(media=True)),
            download_media=AsyncMock(side_effect=OSError("cannot read file")),
        )
        self.service._source = source
        await self.service._upload_one(task_id)
        self.db.recover(self.settings.download_dir)
        status = self.db.get(task_id)
        self.assertEqual((status["state"], status["retained_upload_attempts"], status["next_retry_at"]),
                         ("upload_failed_retained", 3, 0))
        self.assertEqual(local.read_bytes(), b"test")
        self.assertEqual(self.db.used_local_bytes(), 4)
        self.assertIn("已保留 VPS 副本", self.service._notify.await_args.args[0])
        self.assertFalse(self.service.rclone.removed)

    async def test_upload_disconnect_retries_with_a_new_staging_name(self):
        local = self.local()
        task = self.task(state="waiting_upload", local_path=str(local))
        fake = self.service.rclone
        upload = fake.upload
        attempts = []

        async def flaky_upload(path, remote, *, progress=None):
            attempts.append(remote)
            if len(attempts) == 1:
                fake.files[remote] = b"te"
                raise RcloneError("connection reset")
            await upload(path, remote, progress=progress)

        fake.upload = flaky_upload
        with patch("tgcloud.app.asyncio.sleep", new=AsyncMock()) as delay:
            await self.service._upload_one(task["id"])
        delay.assert_awaited_once_with(3)
        self.assertEqual(len(set(attempts)), 2)
        self.assertEqual(self.db.get(task["id"])["state"], "completed")
        self.assertEqual(fake.files, {attempts[0]: b"te", "example.bin": b"test"})
        self.assertFalse(local.exists())

    async def test_reopened_database_recognizes_already_received_final_without_reupload(self):
        local = self.local()
        task = self.task(state="uploading", local_path=str(local), remote_final_path="example.bin",
                         failure_kind=None, verification_method=None, verified_at=None)
        path = self.db.path
        self.db.close()
        self.db = TaskDB(path)
        self.addCleanup(self.db.close)
        self.service.db = self.db
        self.db.recover(self.settings.download_dir)
        self.service.rclone = FakeRclone()
        self.service.rclone.files["example.bin"] = b"test"
        self.service.rclone.upload = AsyncMock(side_effect=AssertionError("must not upload twice"))
        await self.service._upload_one(task["id"])
        final = self.db.get(task["id"])
        self.assertEqual(final["state"], "completed")
        self.assertEqual(final["verification_method"], "size")
        self.assertIsNotNone(final["verified_at"])
        self.service.rclone.upload.assert_not_awaited()
        self.assertFalse(self.service.rclone.removed)
        self.assertFalse(local.exists())

    async def test_auth_permission_and_rate_limit_stop_and_survive_restart(self):
        for code, kind in ((401, "authentication"), (403, "permission"), (429, "rate_limited")):
            task = self.task(
                state="waiting_upload",
                local_path=str(self.local()),
                next_retry_at=0,
                failure_kind=None,
                retained_upload_attempts=None,
                upload_retries=0,
            )
            self.service.rclone.upload = AsyncMock(side_effect=RcloneError(f"HTTP {code}: secret-value"))
            await self.service._upload_one(task["id"])
            self.assertEqual(self.service.rclone.upload.await_count, 1)
            self.assertEqual(self.db.get(task["id"])["failure_kind"], kind)
            self.assertNotIn("secret-value", self.db.get(task["id"])["error"])
            self.db.recover(self.settings.download_dir)
            self.assertEqual(self.db.get(task["id"])["state"], "upload_failed_retained")
        self.assertEqual(failure_kind("503 unavailable"), "server")

    async def test_recovery_foreign_task_and_stale_confirmation_rejected(self):
        task = self.task(state="cancelled")
        self.assertFalse(self.db.requeue(task["id"], sender_id=123,
                                        expected_updated_at=task["updated_at"], local_complete=False,
                                        restart_cancelled=True))
        event = SimpleNamespace(reply=AsyncMock(), edit=AsyncMock())
        await self.service._offer_recovery(event, task["id"])
        plan = self.service._recovery_confirmations[task["id"]]
        self.db.update(task["id"], wait_reason="changed")
        await self.service._confirm_recovery(event, task["id"], plan["token"])
        self.assertEqual(self.db.get(task["id"])["state"], "cancelled")

    async def test_incomplete_orphan_scan_cannot_claim_empty_or_delete(self):
        self.service.rclone.list_staging_objects = AsyncMock(return_value=StagingScan([], 10001, 0, False, "timeout"))
        event = SimpleNamespace(reply=AsyncMock())
        await self.service._command_orphans(event, ["/orphans", "clean"])
        text = event.reply.call_args.args[0]
        self.assertIn("未完成", text)
        self.assertIn("10001", text)
        self.assertNotIn("没有发现", text)
        self.assertFalse(getattr(self.service, "_orphan_cleanup_plan", None))
        self.assertFalse(self.service._is_orphan_staging(99, "../.uploading-99-file"))

    async def test_search_is_literal_owner_scoped_and_paged_across_failures(self):
        for i in range(12):
            task, _ = self.db.create_task(chat_id=1, message_id=i + 20,
                                         sender_id=self.settings.allowed_user_id if i < 11 else 123,
                                         file_name=f"100%_{i}.bin", file_size=4)
            self.db.update(task["id"], state="download_failed" if i % 2 else "upload_failed_retained")
        first = self.db.search(sender_id=self.settings.allowed_user_id, state="failed")
        second = self.db.search(sender_id=self.settings.allowed_user_id, state="failed", after_id=first[-1]["id"])
        self.assertEqual((len(first), len(second)), (6, 5))
        self.assertFalse({t["id"] for t in first} & {t["id"] for t in second})
        self.assertEqual(len(self.db.search(sender_id=self.settings.allowed_user_id, query="%_", limit=50)), 11)
        self.assertFalse(self.db.search(sender_id=self.settings.allowed_user_id, query="' OR 1=1 --"))

    async def test_cancel_race_with_completion_clears_cancellation_flag(self):
        task = self.task(state="uploading", local_path=str(self.local()))
        started = asyncio.Event()
        async def finishing():
            started.set()
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                self.db.update(task["id"], state="cleanup_pending")
        worker = asyncio.create_task(finishing())
        await started.wait()
        self.service.upload_tasks[task["id"]] = worker
        await self.service._command_cancel(SimpleNamespace(reply=AsyncMock()), ["/cancel", str(task["id"])])
        self.assertEqual(self.db.get(task["id"])["cancel_requested"], 0)
        self.assertEqual(self.db.get(task["id"])["state"], "cleanup_pending")
        self.assertFalse(self.service.rclone.removed)

    async def test_cleanup_verification_change_is_held_and_not_false_verified(self):
        task = self.task(state="cleanup_pending", local_path=str(self.local()), remote_path="example.bin",
                         verification_method="size", verified_at=time.time())
        self.service.rclone.files["example.bin"] = b"partial"
        await self.service._upload_one(task["id"])
        saved = self.db.get(task["id"])
        self.assertEqual(saved["failure_kind"], "remote_conflict")
        self.assertIsNone(saved["verified_at"])
        self.assertTrue(Path(saved["local_path"]).exists())
        self.db.recover(self.settings.download_dir)
        self.assertEqual(self.db.get(task["id"])["state"], "verification_failed_retained")

    async def test_missing_remote_reuses_local_complete_file(self):
        task = self.task(state="cleanup_pending", local_path=str(self.local()), remote_path="missing.bin",
                         verification_method="size", verified_at=time.time())
        await self.service._upload_one(task["id"])
        self.assertEqual(self.db.get(task["id"])["state"], "completed")
        self.assertEqual(self.service.rclone.files["example.bin"], b"test")

    async def test_resource_pressure_blocks_new_download_and_recovers(self):
        self.task()
        self.service.destination_healthy = True
        self.service._sample_fresh = lambda: True
        self.service._destination_ready = lambda: True
        self.service.download_window = SimpleNamespace(value=1)
        self.service.upload_window = SimpleNamespace(value=1)
        self.service.snapshot = ResourceSnapshot(1, 1024**3, 0, 100 * 1024**3, 0, time.time(), (("database", 1),))
        self.service._download_one = AsyncMock()
        await self.service._start_downloads()
        self.assertFalse(self.service.download_tasks)
        self.assertIn("安全线", self.service._resource_pause_reason)
        self.service.snapshot = replace(self.service.snapshot, filesystems=(("database", 100 * 1024**3),))
        with patch("tgcloud.transfer.scheduler.shutil.disk_usage", return_value=SimpleNamespace(free=100 * 1024**3)):
            await self.service._start_downloads()
        await asyncio.gather(*self.service.download_tasks.values())
        self.service._download_one.assert_awaited_once()

    async def test_callback_recovery_keeps_confirmation_button(self):
        task = self.task(state="cancelled")
        event = SimpleNamespace(edit=AsyncMock())
        await self.service._callback_command(event, self.service._command_retry, ["/retry", str(task["id"])], task["id"])
        buttons = event.edit.call_args.kwargs["buttons"]
        self.assertTrue(callback_data(buttons[0][0]).startswith(b"task:recover_yes:"))

    async def test_failed_scan_does_not_reuse_previous_complete_summary(self):
        self.service._last_staging_scan = StagingScan([], 100, 0, True)
        self.service.rclone.list_staging_objects = AsyncMock(side_effect=TimeoutError())
        event = SimpleNamespace(reply=AsyncMock())
        await self.service._command_orphans(event, ["/orphans"])
        self.assertIn("未完成", event.reply.call_args.args[0])
        self.assertNotIn("100", event.reply.call_args.args[0])

    async def test_cloud_drive_upload_preserves_internal_write_retries(self):
        client = RcloneClient(self.settings)
        client.prepare_destination = AsyncMock()
        client._run = AsyncMock()
        await client.upload(self.local(), "safe.bin")
        args = client._run.call_args.args
        self.assertEqual(args[args.index("--retries") + 1], "2")
        self.assertEqual(args[args.index("--low-level-retries") + 1], "5")

    async def test_interrupted_stream_retries_without_touching_partial_staging_object(self):
        task = self.task(state="reserved", transfer_mode="stream", remote_path=None,
                         remote_temp_path=None, remote_final_path=None, download_retries=0)
        fake = FakeRclone()
        open_upload_stream = fake.open_upload_stream
        attempts = []

        async def open_stream(path, exact_size):
            attempts.append(path)
            if len(attempts) == 1:
                async def write(data):
                    fake.files[path] = data
                return SimpleNamespace(write=write, abort=AsyncMock())
            return await open_upload_stream(path, exact_size)

        async def interrupted(message, *, file, progress_callback):
            if len(attempts) == 1:
                await file.write(b"pa")
                raise RcloneError("connection reset")
            await file.write(b"test")

        fake.open_upload_stream = open_stream
        self.service.rclone = fake
        self.service._source = SimpleNamespace(get_messages=AsyncMock(return_value=SimpleNamespace(media=True)),
                                               download_media=interrupted)
        with patch("tgcloud.app.asyncio.sleep", new=AsyncMock()):
            await self.service._stream_one(task["id"])
        self.assertEqual(self.db.get(task["id"])["state"], "completed")
        self.assertEqual(len(set(attempts)), 2)
        self.assertEqual(fake.files, {attempts[0]: b"pa", "example.bin": b"test"})
        self.assertFalse(fake.removed)

    async def test_missing_attachment_can_be_retired_after_confirmation(self):
        task = self.task(state="reserved")
        self.service._source = SimpleNamespace(get_messages=AsyncMock(return_value=None))
        with patch("tgcloud.app.asyncio.sleep", new=AsyncMock()):
            await self.service._download_one(task["id"])
        self.assertEqual(self.db.get(task["id"])["failure_kind"], "source_missing")
        event = SimpleNamespace(reply=AsyncMock())
        await self.service._handle_command(event, "/retry all")
        self.assertEqual(self.db.get(task["id"])["state"], "download_failed")
        retained, _ = self.db.create_task(chat_id=1, message_id=2, sender_id=self.settings.allowed_user_id,
                                         file_name="retained.bin", file_size=4)
        remote = f".uploading-{retained['id']}-retained.bin"
        self.service.rclone.files[remote] = b"re"
        self.db.update(retained["id"], state="download_failed", transfer_mode="stream",
                       failure_kind="source_missing", remote_temp_path=remote)
        await self.service._handle_command(event, "/retry clean")
        token = self.service._retry_cleanup_plans[self.settings.allowed_user_id][0]
        await self.service._handle_command(event, f"/retry clean {token}")
        self.assertEqual(self.db.get(task["id"])["state"], "cancelled")
        self.assertEqual(self.db.get(retained["id"])["state"], "download_failed")
        self.assertEqual(self.service.rclone.files[remote], b"re")

    async def test_cancelled_after_failed_state_never_requeues_review_task(self):
        from tgcloud.domain.ports import DestinationProbe

        local = self.local()
        task = self.task(state="waiting_upload", local_path=str(local), remote_path=None)
        self.service.rclone.upload = AsyncMock(side_effect=RuntimeError("401 Unauthorized"))
        self.service._notify = AsyncMock(side_effect=asyncio.CancelledError())
        with self.assertRaises(asyncio.CancelledError):
            await self.service._upload_one(task["id"])
        self.assertEqual(self.db.get(task["id"])["state"], "upload_failed_retained")

        # Verify Authorization Basic/Bearer redaction and 429 destination cooldown.
        from tgcloud.domain.errors import redact_text
        cleaned = redact_text("Authorization: Basic dXNlcjpwYXNz, Authorization: Bearer secret-jwt", self.settings)
        self.assertNotIn("dXNlcjpwYXNz", cleaned)
        self.assertNotIn("secret-jwt", cleaned)

        self.service._destination_next_probe_at = 0.0
        self.service._destination_rate_limit_failures = 0
        probe = AsyncMock(return_value=DestinationProbe(False, "unknown", "429", "rate_limited"))
        self.service.rclone.probe = probe
        await self.service._probe_destination_once(respect_cooldown=True)
        self.assertGreater(self.service._destination_next_probe_at, time.monotonic())
        await self.service._probe_destination_once(respect_cooldown=True)
        self.service.destination_last_checked = 0
        await self.service._refresh_destination_for_dashboard()
        self.assertEqual(probe.await_count, 1)

    async def test_recover_releases_quota_slots_for_cancel_requested_tasks(self):
        task = self.task(state="waiting_upload", local_path=str(self.local()))
        self.assertTrue(self.db.admit_upload(task["id"]))
        self.db.update(task["id"], state="uploading", cancel_requested=1)
        self.db.recover(self.settings.download_dir)
        with self.db._lock:
            row = self.db._conn.execute("SELECT 1 FROM quota_slots WHERE task_id=?", (task["id"],)).fetchone()
        self.assertIsNone(row)


class ScanTests(unittest.IsolatedAsyncioTestCase):
    async def read(self, data: bytes, code=0):
        stream = asyncio.StreamReader()
        stream.feed_data(data)
        stream.feed_eof()
        scan = StagingScan()
        process = SimpleNamespace(stdout=stream, wait=AsyncMock(return_value=code))
        await RcloneClient._read_staging(process, scan)
        return scan

    async def test_more_than_ten_thousand_and_path_scope(self):
        items = [{"Name": f"normal-{i}"} for i in range(10001)]
        items += [{"Name": ".uploading-42-example"}, {"Name": ".uploading-43-../other"},
                  {"Name": ".uploading-44-file", "Path": "outside/.uploading-44-file"}]
        scan = await self.read(json.dumps(items).encode())
        self.assertEqual(scan.checked, 10004)
        self.assertEqual(scan.objects, [(42, ".uploading-42-example")])
        self.assertTrue(scan.complete)

    async def test_truncated_invalid_large_and_failed_lists_rejected(self):
        for data in (b'[', b'[]secret', b'[{"Name":"x"},]', b'["not-an-object"]', b'[{"Name":"' + b'x' * (1024 * 1024 + 1)):
            with self.subTest(length=len(data)), self.assertRaises(ValueError):
                await self.read(data)
        with self.assertRaises(ValueError):
            await self.read(b'[]', code=1)

    async def test_candidate_bound_does_not_report_complete(self):
        items = [{"Name": f".uploading-{i + 1}-test"} for i in range(20001)]
        with self.assertRaisesRegex(ValueError, "candidate limit"):
            await self.read(json.dumps(items).encode())

    async def test_timeout_kills_process_and_returns_incomplete(self):
        with tempfile.TemporaryDirectory() as folder:
            client = RcloneClient(make_settings(Path(folder)))
            client.ensure_config = AsyncMock()
            stderr = asyncio.StreamReader()
            stderr.feed_eof()
            process = SimpleNamespace(stderr=stderr, returncode=None, wait=AsyncMock(return_value=1), kill=lambda: None)
            client._read_staging = AsyncMock(side_effect=TimeoutError())
            with patch("tgcloud.storage.rclone.asyncio.create_subprocess_exec", new=AsyncMock(return_value=process)), \
                    patch.object(process, "kill") as kill:
                result = await client.list_staging_objects()
            self.assertFalse(result.complete)
            kill.assert_called_once()
