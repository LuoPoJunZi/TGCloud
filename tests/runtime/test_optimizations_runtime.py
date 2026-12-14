from __future__ import annotations

import asyncio
import json
import os
import sqlite3
import sys
import time
import unittest
from contextlib import closing
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

from tests.fixtures import ROOT as SOURCE
from tgcloud.deployment.ops.check import code_fingerprint, mismatched_keys
from tgcloud.domain.ports import DestinationProbe
from tgcloud.domain.states import LEGAL_TRANSITIONS, STATE_LABELS
from tgcloud.monitoring.healthcheck import healthy
from tgcloud.persistence.sqlite import SCHEMA_VERSION, TaskDB
from tgcloud.storage.rclone import (
    RcloneClient,
    RcloneError,
    _read_progress_tail,
    parse_progress,
)

from ._optimizations_support import OptimizationTestSupport


class OptimizationRuntimeTests(OptimizationTestSupport, unittest.IsolatedAsyncioTestCase):
    async def test_retry_cannot_race_an_in_progress_cancel(self) -> None:
        self.task(local=True)
        self.db.update(1, remote_path=".uploading-1-sample.bin")
        self.service.rclone.files[".uploading-1-sample.bin"] = b"data"
        entered, release = asyncio.Event(), asyncio.Event()
        original_remove = self.service.rclone.remove

        async def delayed(path):
            entered.set()
            await release.wait()
            await original_remove(path)

        self.service.rclone.remove = delayed
        cancel = asyncio.create_task(self.service._command_cancel(
            SimpleNamespace(reply=AsyncMock()), ["/cancel", "1"],
        ))
        try:
            await asyncio.wait_for(entered.wait(), 1)
            self.assertFalse(self.service._retry_task(self.db.get(1)))
            await self.service._start_uploads()
            self.assertFalse(self.service.upload_tasks)
        finally:
            release.set()
            await cancel
        self.assertEqual(self.db.get(1)["state"], "cancelled")

    async def test_unknown_states_and_modes_are_rejected(self) -> None:
        self.task()
        with self.assertRaises(ValueError):
            self.db.update(1, state="typo")
        with self.assertRaises(ValueError):
            self.db.update(1, transfer_mode="typo")

    async def test_illegal_state_transition_is_rejected_atomically(self) -> None:
        self.task()
        with self.assertRaisesRegex(ValueError, "queued -> completed"):
            self.db.transition(1, "completed")
        self.assertEqual(self.db.get(1)["state"], "queued")
        self.assertEqual(self.db.events(1), [])

    async def test_transition_graph_covers_only_known_states(self) -> None:
        self.assertEqual(set(LEGAL_TRANSITIONS), set(STATE_LABELS))
        self.assertLessEqual(
            {state for targets in LEGAL_TRANSITIONS.values() for state in targets},
            set(STATE_LABELS),
        )
        source = "\n".join(
            (SOURCE / relative).read_text(encoding="utf-8")
            for relative in (
                "src/tgcloud/transfer/service.py",
                "src/tgcloud/transfer/scheduler.py",
                "src/tgcloud/transfer/download.py",
                "src/tgcloud/transfer/upload.py",
                "src/tgcloud/transfer/streaming.py",
                "src/tgcloud/transfer/recovery.py",
                "src/tgcloud/transfer/actions.py",
                "src/tgcloud/telegram/commands.py",
            )
        )
        self.assertNotRegex(source, r"self\.db\.update\([\s\S]{0,80}?state=")

    async def test_manual_stream_mode_bypasses_local_budget_wait(self) -> None:
        task = self.task(size=4)
        event = SimpleNamespace(reply=AsyncMock())
        await self.service._command_stream(event, ["/stream", str(task["id"])])
        current = self.db.get(task["id"])
        self.assertEqual(current["state"], "queued")
        self.assertEqual(current["transfer_mode"], "stream")
        ok, reason = self.db.reserve(
            task["id"], budget_bytes=100, current_free_bytes=100,
            minimum_free_bytes=10,
        )
        self.assertTrue(ok)
        self.assertIn("用户选择", reason)
        self.assertEqual(self.db.get(task["id"])["transfer_mode"], "stream")

    async def test_retained_failures_trigger_streaming_when_upload_slot_and_disk_are_available(self) -> None:
        self.service.settings = replace(self.settings, local_budget_bytes=4, min_free_disk_bytes=10)
        held = self.task(local=True)
        self.db.update(held["id"], state="upload_failed_retained")
        new = self.task(message_id=2)
        self.service._download_one = AsyncMock()
        self.service.upload_window.value = 0
        await self.service._start_downloads()
        self.assertIn("共享上传窗口", self.db.get(new["id"])["wait_reason"])
        self.service.upload_window.value = 1
        good_snapshot = self.service.snapshot
        self.service.snapshot = replace(good_snapshot, disk_free=10)
        await self.service._start_downloads()
        self.assertEqual(self.db.get(new["id"])["state"], "queued")
        self.service.snapshot = good_snapshot
        await self.service._start_downloads()
        self.assertEqual(self.db.get(new["id"])["transfer_mode"], "stream")
        self.assertEqual(self.db.used_local_bytes(), 4)

    async def test_manual_stream_still_uses_shared_upload_window(self) -> None:
        task = self.task(size=4)
        self.db.request_stream(task["id"])
        self.service.upload_tasks[99] = asyncio.create_task(asyncio.sleep(30))
        await self.service._start_downloads()
        self.assertEqual(self.db.get(task["id"])["state"], "queued")
        self.assertIn("共享上传窗口", self.db.get(task["id"])["wait_reason"])

    async def test_confirm_all_batches_completed_tasks(self) -> None:
        first = self.task(message_id=1)
        second = self.task(message_id=2)
        pending = self.task(message_id=3)
        self.db.update(first["id"], state="completed")
        self.db.update(second["id"], state="completed")
        event = SimpleNamespace(reply=AsyncMock())
        await self.service._command_confirm(event, ["/confirm", "all"])
        self.assertEqual(self.db.get(first["id"])["state"], "confirmed")
        self.assertEqual(self.db.get(second["id"])["state"], "confirmed")
        self.assertEqual(self.db.get(pending["id"])["state"], "queued")
        self.assertIn("2 个任务", event.reply.await_args.args[0])
        rendered = self.service._format_task(self.db.get(first["id"]), verbose=True)
        self.assertIn("Bot 传输已完成", rendered)
        self.assertNotIn("115 核验", rendered)

    async def test_orphan_audit_is_read_only_and_hides_file_names(self) -> None:
        tracked = self.task()
        tracked_name = f".uploading-{tracked['id']}-private-name.bin"
        self.db.update(tracked["id"], remote_temp_path=tracked_name)
        self.service.rclone.files[tracked_name] = b"data"
        self.service.rclone.files[".uploading-999-secret-title.bin"] = b"data"
        event = SimpleNamespace(reply=AsyncMock())
        await self.service._command_orphans(event)
        text = event.reply.await_args.args[0]
        self.assertIn("#999", text)
        self.assertNotIn("secret-title", text)
        self.assertIn(tracked_name, self.service.rclone.files)
        self.assertIn(".uploading-999-secret-title.bin", self.service.rclone.files)

    async def test_active_task_id_protects_unrecorded_staging_file(self) -> None:
        active = self.task()
        staging = f".uploading-{active['id']}-not-recorded-yet.bin"
        self.service.rclone.files[staging] = b"data"
        event = SimpleNamespace(reply=AsyncMock())
        await self.service._command_orphans(event)
        self.assertIn("没有发现", event.reply.await_args.args[0])
        self.assertIn(staging, self.service.rclone.files)

    async def test_orphan_cleanup_requires_one_time_confirmation(self) -> None:
        staging = ".uploading-999-private-title.bin"
        self.service.rclone.files[staging] = b"data"
        preview = SimpleNamespace(reply=AsyncMock())
        await self.service._command_orphans(preview, ["/orphans", "clean"])
        self.assertIn(staging, self.service.rclone.files)
        token = self.service._orphan_cleanup_plan["token"]

        confirm = SimpleNamespace(reply=AsyncMock())
        await self.service._command_orphans(
            confirm, ["/orphans", "clean", str(token)]
        )
        self.assertNotIn(staging, self.service.rclone.files)
        self.assertIn(staging, self.service.rclone.removed)
        self.assertIn("已删除并复查 1 个", confirm.reply.await_args.args[0])
        replay = SimpleNamespace(reply=AsyncMock())
        await self.service._command_orphans(
            replay, ["/orphans", "clean", str(token)]
        )
        self.assertIn("不存在或已过期", replay.reply.await_args.args[0])

    async def test_wrong_orphan_cleanup_token_does_not_delete(self) -> None:
        staging = ".uploading-999-private-title.bin"
        self.service.rclone.files[staging] = b"data"
        await self.service._command_orphans(
            SimpleNamespace(reply=AsyncMock()), ["/orphans", "clean"]
        )
        event = SimpleNamespace(reply=AsyncMock())
        await self.service._command_orphans(
            event, ["/orphans", "clean", "wrong-token"]
        )
        self.assertIn(staging, self.service.rclone.files)
        self.assertIn("未删除任何内容", event.reply.await_args.args[0])

    async def test_orphan_cleanup_rechecks_task_ownership(self) -> None:
        task = self.task()
        staging = f".uploading-{task['id']}-old.bin"
        self.db.update(task["id"], state="completed")
        self.service.rclone.files[staging] = b"data"
        await self.service._command_orphans(
            SimpleNamespace(reply=AsyncMock()), ["/orphans", "clean"]
        )
        token = self.service._orphan_cleanup_plan["token"]
        self.db.update(task["id"], remote_temp_path=staging)

        event = SimpleNamespace(reply=AsyncMock())
        await self.service._command_orphans(
            event, ["/orphans", "clean", str(token)]
        )
        self.assertIn(staging, self.service.rclone.files)
        self.assertEqual(self.service.rclone.removed, [])
        self.assertIn("跳过 1 个", event.reply.await_args.args[0])

    async def test_orphan_cleanup_stops_when_deletion_cannot_be_verified(self) -> None:
        staging = ".uploading-999-private-title.bin"
        self.service.rclone.files[staging] = b"data"
        self.service.rclone.remove = AsyncMock()
        await self.service._command_orphans(
            SimpleNamespace(reply=AsyncMock()), ["/orphans", "clean"]
        )
        token = self.service._orphan_cleanup_plan["token"]

        event = SimpleNamespace(reply=AsyncMock())
        await self.service._command_orphans(
            event, ["/orphans", "clean", str(token)]
        )
        self.assertIn(staging, self.service.rclone.files)
        self.assertIn("清理在删除 0 个后停止", event.reply.await_args.args[0])

    async def test_reserved_remote_names_are_not_reused(self) -> None:
        self.task()
        self.db.update(1, remote_final_path="sample.bin")
        self.assertEqual(await self.service._choose_remote_final("sample.bin", 2), "sample (task-2).bin")

    async def test_completed_state_survives_notification_cancellation(self) -> None:
        task = self.task(local=True)
        self.service._notify = AsyncMock(side_effect=asyncio.CancelledError)
        with self.assertRaises(asyncio.CancelledError):
            await self.service._upload_one(task["id"])
        self.assertEqual(self.db.get(1)["state"], "completed")
        self.assertFalse(Path(task["local_path"]).exists())

    async def test_changed_final_size_fails_closed_during_cleanup(self) -> None:
        task = self.task(local=True)
        self.db.update(1, state="cleanup_pending", remote_path="sample.bin", remote_final_path="sample.bin")
        self.service.rclone.files["sample.bin"] = b"wrong-size"
        await self.service._upload_one(1)
        self.assertTrue(Path(task["local_path"]).exists())
        self.assertEqual(self.db.get(1)["state"], "verification_failed_retained")
        self.assertEqual(self.db.get(1)["remote_final_path"], "sample.bin")

    async def test_retry_all_skips_unfinished_cancellations(self) -> None:
        self.task()
        self.task(message_id=2)
        self.db.update(1, state="download_failed")
        self.db.update(2, state="download_failed", cancel_requested=1)
        await self.service._command_retry(SimpleNamespace(reply=AsyncMock()), ["/retry", "all"])
        self.assertEqual(self.db.get(1)["state"], "queued")
        self.assertEqual(self.db.get(2)["state"], "download_failed")

    async def test_retry_all_prioritizes_retained_copy_and_reaches_beyond_first_page(self) -> None:
        for message_id in range(1, 102):
            task = self.task(message_id=message_id)
            self.db.update(task["id"], state="download_failed")
        held = self.task(message_id=102, local=True)
        self.db.update(held["id"], state="upload_failed_retained")
        with patch.object(self.service, "_retry_task", wraps=self.service._retry_task) as retry:
            await self.service._command_retry(SimpleNamespace(reply=AsyncMock()), ["/retry", "all"])
        self.assertEqual(retry.call_args_list[0].args[0]["id"], held["id"])
        self.assertEqual(self.db.get(held["id"])["state"], "waiting_upload")
        self.assertEqual(self.db.count_states(("queued",)), 101)

    async def test_watch_edits_existing_message_and_stops_at_completion(self) -> None:
        self.task()
        self.db.update(1, state="completed")
        message = SimpleNamespace(raw_text="old", edit=AsyncMock())
        self.service._watch_messages[1] = message

        async def stop(_):
            self.service._stop.set()

        with patch("tgcloud.app.asyncio.sleep", side_effect=stop):
            await self.service._watch_loop()
        message.edit.assert_awaited_once()
        self.assertFalse(self.service._watch_messages)

    async def test_schema_version_and_state_history(self) -> None:
        self.task()
        self.db.update(1, state="reserved")
        self.db.update(1, downloaded_bytes=1)
        self.assertEqual(len(self.db.events(1)), 1)
        with closing(sqlite3.connect(self.db.path)) as connection:
            self.assertEqual(connection.execute("PRAGMA user_version").fetchone()[0], SCHEMA_VERSION)

    async def test_newer_schema_is_rejected(self) -> None:
        path = self.settings.data_dir / "future.db"
        with closing(sqlite3.connect(path)) as connection:
            connection.execute(f"PRAGMA user_version={SCHEMA_VERSION + 1}")
        with self.assertRaisesRegex(RuntimeError, "数据库版本"):
            TaskDB(path)

    async def test_legacy_remote_paths_are_backfilled(self) -> None:
        self.task()
        self.db.update(1, remote_path=".uploading-1-sample.bin")
        other = TaskDB(self.db.path)
        try:
            self.assertEqual(other.get(1)["remote_temp_path"], ".uploading-1-sample.bin")
        finally:
            other.close()

    async def test_growth_probe_rolls_back_without_throughput_gain(self) -> None:
        window = self.service.download_window
        args = {"recent_errors": 0, "destination_healthy": True, "demand_present": True,
                "throughput": 100, "active_count": 2}
        with patch("tgcloud.monitoring.resources.time.monotonic", return_value=0):
            self.assertEqual(window.update(self.service.snapshot, **args), 2)
        with patch("tgcloud.monitoring.resources.time.monotonic", return_value=5):
            self.assertEqual(window.update(self.service.snapshot, **args), 2)
        with patch("tgcloud.monitoring.resources.time.monotonic", return_value=11):
            self.assertEqual(window.update(self.service.snapshot, **args), 1)

    async def test_upload_backlog_prevents_download_window_growth(self) -> None:
        self.assertEqual(self.service.download_window.update(
            self.service.snapshot, recent_errors=0, destination_healthy=True,
            demand_present=True, throughput=100, active_count=1, backlog_pressure=True,
        ), 1)

    async def test_zero_throughput_does_not_inflate_window(self) -> None:
        for _ in range(20):
            self.service.download_window.update(
                self.service.snapshot, recent_errors=0, destination_healthy=True,
                demand_present=True, throughput=0, active_count=1,
            )
        self.assertEqual(self.service.download_window.value, 1)

    async def test_health_requires_both_fresh_heartbeats_from_current_container(self) -> None:
        root = self.settings.data_dir
        (root / "heartbeat").touch()
        now = time.time()
        self.assertFalse(healthy(root, now=now))
        (root / "resource-heartbeat").touch()
        self.assertTrue(healthy(root, now=time.time()))
        self.assertFalse(healthy(root, now=time.time(), started_at=time.time() + 1))
        os.utime(root / "resource-heartbeat", (now - 100, now - 100))
        self.assertFalse(healthy(root, now=time.time()))

    async def test_health_probe_never_creates_remote_directory(self) -> None:
        client = RcloneClient(self.settings)
        client.ensure_config = AsyncMock()
        client._run = AsyncMock(side_effect=[(3, "", ""), (0, "", "")])
        self.assertTrue(await client.healthy())
        self.assertTrue(all(call.args[0] == "lsd" for call in client._run.call_args_list))

    async def test_destination_probe_distinguishes_root_fallback(self) -> None:
        client = RcloneClient(self.settings)
        client.ensure_config = AsyncMock()
        client._run = AsyncMock(side_effect=[(3, "", ""), (0, "", "")])
        result = await client.probe()
        self.assertEqual(result, DestinationProbe(
            True, "root_fallback", "WebDAV 根目录可访问；配置的目标目录尚未创建，不代表可写",
        ))

    async def test_configured_webdav_root_is_not_reported_as_missing_target(self) -> None:
        client = RcloneClient(replace(self.settings, cd2_target=""))
        client.ensure_config = AsyncMock()
        client._run = AsyncMock(return_value=(0, "", ""))
        result = await client.probe()
        self.assertEqual(result.scope, "root")
        self.service.destination_scope = result.scope
        self.assertNotIn("尚未创建", self.service._format_status())

    async def test_staging_listing_returns_only_tgcloud_temp_objects(self) -> None:
        client = RcloneClient(self.settings)
        client.ensure_config = AsyncMock()
        stream = asyncio.StreamReader()
        stream.feed_data(json.dumps([
            {"Name": ".uploading-12-video.bin"},
            {"Name": ".uploading-13-../outside.bin"},
            {"Name": ".uploading-14-dir\\outside.bin"},
            {"Name": "normal.bin"},
            {"Name": ".uploading-invalid.bin"},
        ]).encode())
        stream.feed_eof()
        process = SimpleNamespace(stdout=stream, stderr=None, returncode=0, wait=AsyncMock(return_value=0))
        with patch("tgcloud.storage.rclone.asyncio.create_subprocess_exec", new=AsyncMock(return_value=process)):
            scan = await client.list_staging_objects()
        self.assertTrue(scan.complete)
        self.assertEqual(scan.checked, 5)
        self.assertEqual(scan.objects, [(12, ".uploading-12-video.bin")])

    async def test_streaming_json_stats_are_parsed_incrementally_and_bounded(self) -> None:
        stream = asyncio.StreamReader()
        stream.feed_data(b"x" * 100000 + b"\n")
        stream.feed_data(json.dumps({"stats": {"bytes": 4, "speed": 2}}).encode() + b"\n")
        stream.feed_eof()
        callback = Mock()
        result = await _read_progress_tail(stream, callback)
        self.assertLessEqual(len(result), 65536)
        callback.assert_called_once_with(4, 2)
        self.assertIsNone(parse_progress(b'{"stats": {"bytes": -1}}'))
        self.assertIsNone(parse_progress(b'{"stats": {"bytes": 1, "speed": "nan"}}'))

    async def test_configuration_comparison_outputs_only_field_names(self) -> None:
        self.assertEqual(mismatched_keys({"TEST_SECRET": "new"}, {"TEST_SECRET": "old"}), ["TEST_SECRET"])
        self.assertRegex(code_fingerprint(), r"^tgcloud-code-v2:sha256:[0-9a-f]{64}$")

    async def test_subprocess_timeout_terminates_child(self) -> None:
        client = RcloneClient(self.settings)
        create = asyncio.create_subprocess_exec
        children = []

        async def launch(*_, **options):
            child = await create(sys.executable, "-c", "import time; time.sleep(30)", **options)
            children.append(child)
            return child

        with (
            patch("tgcloud.storage.rclone.asyncio.create_subprocess_exec", side_effect=launch),
            self.assertRaises(RcloneError),
        ):
            await client._run("version", timeout=0.05, progress=lambda *_: None)
        self.assertIsNotNone(children[0].returncode)

    async def test_cancelling_progress_upload_terminates_child(self) -> None:
        client = RcloneClient(self.settings)
        create = asyncio.create_subprocess_exec
        started = asyncio.Event()
        children = []

        async def launch(*_, **options):
            child = await create(sys.executable, "-c", "import time; time.sleep(30)", **options)
            children.append(child)
            started.set()
            return child

        with patch("tgcloud.storage.rclone.asyncio.create_subprocess_exec", side_effect=launch):
            running = asyncio.create_task(client._run("copyto", progress=lambda *_: None))
            try:
                await asyncio.wait_for(started.wait(), 2)
            finally:
                running.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await asyncio.wait_for(running, 3)
        self.assertIsNotNone(children[0].returncode)


if __name__ == "__main__":
    unittest.main()
