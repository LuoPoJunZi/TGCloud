from __future__ import annotations

import asyncio
import time
import unicodedata
import unittest
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

from telethon.errors import MessageNotModifiedError
from telethon.tl import functions, types

from tests.fixtures.telegram import callback_data
from tgcloud.monitoring.resources import ResourceSnapshot
from tgcloud.persistence.sqlite import TaskDB
from tgcloud.storage.rclone import (
    MoveUncertainError,
)
from tgcloud.telegram.views import BOT_MENU_COMMANDS, truncate_display

from ._optimizations_support import OptimizationTestSupport


class OptimizationTests(OptimizationTestSupport, unittest.IsolatedAsyncioTestCase):
    async def test_group_message_from_allowed_sender_is_ignored(self) -> None:
        event = SimpleNamespace(sender_id=self.settings.allowed_user_id, is_private=False,
                                raw_text="/pause", reply=AsyncMock())
        await self.service._on_message(event)
        self.assertFalse(self.db.is_paused())
        event.reply.assert_not_awaited()

    async def test_private_commands_remain_authorized(self) -> None:
        event = SimpleNamespace(sender_id=self.settings.allowed_user_id, is_private=True,
                                raw_text="/pause", reply=AsyncMock())
        await self.service._on_message(event)
        self.assertTrue(self.db.is_paused())
        event.reply.assert_awaited_once()

    async def test_help_does_not_advertise_retired_manual_confirmation(self) -> None:
        event = SimpleNamespace(reply=AsyncMock())
        await self.service._handle_command(event, "/help")
        text = event.reply.await_args.args[0]
        self.assertIn("TGCloud 使用帮助", text)
        self.assertNotIn("/confirm", text)
        self.assertNotIn("人工确认", text)

    async def test_help_uses_aligned_labels_without_inline_buttons(self) -> None:
        event = SimpleNamespace(reply=AsyncMock())
        await self.service._handle_command(event, "/help")
        text = event.reply.await_args.args[0]
        for line in text.splitlines():
            if "：" in line:
                self.assertEqual(len(line.split("：", 1)[0]), 4, line)
        self.assertNotIn("buttons", event.reply.await_args.kwargs)

    async def test_start_opens_dashboard_with_three_emoji_buttons(self) -> None:
        event = SimpleNamespace(reply=AsyncMock())
        with patch("tgcloud.telegram.views.time.strftime", return_value="21:35:08"):
            await self.service._handle_command(event, "/start")

        text = event.reply.await_args.args[0]
        buttons = event.reply.await_args.kwargs["buttons"]
        self.assertIn("☁️ **TGCloud**", text)
        self.assertIn("🟢 正常运行 · CloudDrive2", text)
        self.assertIn("🕐 更新于 21:35:08", text)
        self.assertEqual([[button.text for button in row] for row in buttons], [["📋", "🖥", "🔄"], ["转存设置", "监听管理"]])
        self.assertEqual(
            [[callback_data(button) for button in row] for row in buttons],
            [[b"queue:1", b"vps_resources", b"refresh:home"], [b"menu:transfer", b"menu:listen"]],
        )

    async def test_dashboard_uses_live_counts_rates_and_cloud_drive_label(self) -> None:
        self.service.db.weekly_failed_count = Mock(return_value=2)
        self.service.db.counts = Mock(
            return_value={
                "queued": 1,
                "reserved": 1,
                "completed": 99,
                "upload_failed_retained": 2,
            }
        )
        self.service.download_tasks = {101: asyncio.create_task(asyncio.sleep(30))}
        self.service.upload_tasks = {102: asyncio.create_task(asyncio.sleep(30))}
        now = time.monotonic()
        self.service._progress = {
            101: {"stage": "download", "speed": 8.25 * 1024**2, "at": now},
            102: {"stage": "upload", "speed": 3.60 * 1024**2, "at": now},
        }
        self.service.snapshot = replace(
            self.service.snapshot,
            network_bytes_per_second=11.85 * 1024**2,
            sampled_at=time.time(),
        )

        with patch("tgcloud.telegram.views.time.strftime", return_value="21:35:08"):
            text = self.service._format_status()

        self.assertIn("🟢 正常运行 · CloudDrive2", text)
        self.assertIn("⏳ 1　⬇️ 1　⬆️ 1　❌ 2", text)
        self.assertIn("⬇️ 8.25 MB/s", text)
        self.assertIn("⬆️ 3.60 MB/s", text)
        self.assertIn("🌐 11.85 MB/s", text)
        self.assertIn("🕐 更新于 21:35:08", text)
        self.assertNotIn("完成 99", text)

    def test_idle_dashboard_keeps_zero_values_visible(self) -> None:
        self.service.db.counts = Mock(return_value={})
        self.service.snapshot = replace(
            self.service.snapshot,
            network_bytes_per_second=0,
            sampled_at=time.time(),
        )

        text = self.service._format_status()

        self.assertIn("⏳ 0　⬇️ 0　⬆️ 0　❌ 0", text)
        self.assertEqual(text.count("0 B/s"), 3)

    def test_dashboard_preserves_runtime_health_states(self) -> None:
        self.service.snapshot = None
        self.service.destination_last_checked = 0
        self.assertIn("🟡 状态检查中", self.service._format_status())

        self.service.snapshot = ResourceSnapshot(
            10, 2 * 1024**3, 0, 60 * 1024**3, 0, time.time() - 100
        )
        self.service.destination_last_checked = time.time()
        self.assertIn("🔴 资源状态异常", self.service._format_status())
        self.assertIn("🌐 --", self.service._format_status())

        self.service.snapshot = replace(self.service.snapshot, sampled_at=time.time())
        self.service.destination_healthy = False
        self.assertIn("🔴 存储连接异常", self.service._format_status())

        self.service.destination_healthy = True
        self.service.db.set_paused(True)
        self.assertIn("🟡 调度已暂停", self.service._format_status())

    async def test_dashboard_callbacks_edit_one_message_and_refresh_data(self) -> None:
        self.service._probe_destination_once = AsyncMock()
        self.service.destination_last_checked = 0  # No cached health observation yet.
        home = SimpleNamespace(
            data=b"refresh:home",
            answer=AsyncMock(),
            edit=AsyncMock(),
        )
        await self.service._handle_callback(home)
        home.answer.assert_awaited_once_with()
        self.service._probe_destination_once.assert_awaited_once_with()
        home.edit.assert_awaited_once()
        self.assertIn("TGCloud", home.edit.await_args.args[0])
        self.assertEqual(
            [button.text for button in home.edit.await_args.kwargs["buttons"][0]],
            ["📋", "🖥", "🔄"],
        )

        refreshed = replace(
            self.service.snapshot,
            cpu_percent=12.5,
            memory_available=int(1.9 * 1024**3),
            disk_free=int(35.7 * 1024**3),
            sampled_at=time.time(),
        )
        self.service.monitor = SimpleNamespace(sample=Mock(return_value=refreshed))
        resources = SimpleNamespace(
            data=b"vps_resources",
            answer=AsyncMock(),
            edit=AsyncMock(),
        )
        await self.service._handle_callback(resources)
        resources.answer.assert_awaited_once_with()
        self.service.monitor.sample.assert_called_once_with()
        resource_text = resources.edit.await_args.args[0]
        self.assertIn("🖥 **VPS 资源**", resource_text)
        self.assertIn("CPU　12.5%", resource_text)
        self.assertIn("内存　1.90 GB 可用", resource_text)
        self.assertIn("磁盘　35.70 GB 可用", resource_text)
        self.assertIn("本地　0.00 / 20.00 GB", resource_text)
        self.assertEqual(
            [button.text for button in resources.edit.await_args.kwargs["buttons"][0]],
            ["🔄", "↩️"],
        )

    def test_resource_page_hides_filesystem_inventory_and_keeps_capacity(self) -> None:
        snapshot = replace(self.service.snapshot, filesystems=(
            ("暂存/数据库/日志/配置", 60 * 1024**3),
            ("独立磁盘", 10 * 1024**3),
        ))
        self.service.snapshot = snapshot
        with patch.object(self.service, "_dashboard_time", return_value="18:13:30"):
            text = self.service._format_vps_resources()
        self.assertEqual(text, (
            "🖥 **VPS 资源**\n\n"
            "CPU　10.0%\n内存　2.00 GB 可用\n磁盘　60.00 GB 可用\n"
            "本地　0.00 / 20.00 GB\n\n🕐 更新于 18:13:30"
        ))
        self.assertEqual(self.service.snapshot.filesystems, snapshot.filesystems)

    def test_resource_page_keeps_safety_warning_without_filesystem_inventory(self) -> None:
        self.service._dashboard_resource_snapshot = replace(self.service.snapshot, filesystems=(("数据库", 1),))
        self.service._resource_pause_reason = "文件系统剩余空间触及安全线，暂停新任务"
        text = self.service._format_vps_resources()
        self.assertIn("⚠️ 磁盘空间不足", text)
        self.assertIn(self.service._resource_pause_reason, self.service._format_doctor())
        self.assertNotIn("文件系统（", text)
        self.assertNotIn("数据库", text)
        self.assertIn("磁盘　60.00 GB 可用", text)

    async def test_resource_refresh_failure_keeps_page_usable(self) -> None:
        self.service.monitor = SimpleNamespace(
            sample=Mock(side_effect=RuntimeError("simulated sample failure"))
        )
        event = SimpleNamespace(
            data=b"refresh:vps_resources",
            answer=AsyncMock(),
            edit=AsyncMock(),
        )

        await self.service._handle_callback(event)

        text = event.edit.await_args.args[0]
        self.assertIn("CPU　--", text)
        self.assertIn("内存　--", text)
        self.assertIn("磁盘　--", text)
        self.assertIn("本地　0.00 / 20.00 GB", text)

    async def test_legacy_status_callback_returns_current_dashboard(self) -> None:
        self.service._probe_destination_once = AsyncMock()
        self.service.destination_last_checked = 0  # Legacy callback must also obtain missing health data.
        event = SimpleNamespace(
            data=b"menu:status",
            answer=AsyncMock(),
            edit=AsyncMock(),
        )

        await self.service._handle_callback(event)

        self.service._probe_destination_once.assert_awaited_once_with()
        self.assertIn("☁️ **TGCloud**", event.edit.await_args.args[0])

    async def test_unchanged_dashboard_edit_is_not_user_visible_error(self) -> None:
        event = SimpleNamespace(
            edit=AsyncMock(side_effect=MessageNotModifiedError(None))
        )

        await self.service._edit_callback(
            event, self.service._format_status(), self.service._home_buttons()
        )

        event.edit.assert_awaited_once()

    async def test_native_menu_uses_equal_length_descriptions(self) -> None:
        requests = []

        class FakeClient:
            async def __call__(self, request):
                requests.append(request)

        self.service.client = FakeClient()
        await self.service._register_bot_menu()

        self.assertEqual({len(description) for _, description in BOT_MENU_COMMANDS}, {6})
        self.assertEqual(
            BOT_MENU_COMMANDS,
            (
                ("status", "查看系统状态"),
                ("queue", "查看最近任务"),
                ("pause", "暂停任务调度"),
                ("resume", "恢复任务调度"),
                ("doctor", "运行系统诊断"),
                ("orphans", "检查临时文件"),
                ("help", "查看使用帮助"),
            ),
        )
        self.assertEqual(len(requests), 2)
        self.assertIsInstance(requests[0], functions.bots.SetBotCommandsRequest)
        self.assertIsInstance(requests[0].scope, types.BotCommandScopeDefault)
        self.assertEqual(
            [(command.command, command.description) for command in requests[0].commands],
            list(BOT_MENU_COMMANDS),
        )
        self.assertIsInstance(requests[1], functions.bots.SetBotMenuButtonRequest)
        self.assertIsInstance(requests[1].button, types.BotMenuButtonCommands)

    async def test_native_menu_failure_does_not_block_service(self) -> None:
        class FailingClient:
            async def __call__(self, _request):
                raise RuntimeError("simulated Telegram failure")

        self.service.client = FailingClient()
        await self.service._register_bot_menu()
        self.service.log.warning.assert_called_once()

    async def test_queue_pages_are_compact_and_navigable(self) -> None:
        for message_id in range(1, 8):
            self.task(message_id=message_id)
        first = SimpleNamespace(reply=AsyncMock())
        await self.service._handle_command(first, "/queue")
        first_text = first.reply.await_args.args[0]
        self.assertIn("当前页码：第 1 页", first_text)
        self.assertIn("#7", first_text)
        self.assertIn("#3", first_text)
        self.assertNotIn("#2｜", first_text)
        self.assertNotIn("buttons", first.reply.await_args.kwargs)

        second = SimpleNamespace(reply=AsyncMock())
        await self.service._handle_command(second, "/queue 2")
        second_text = second.reply.await_args.args[0]
        self.assertIn("当前页码：第 2 页", second_text)
        self.assertIn("#2", second_text)
        self.assertIn("#1", second_text)
        self.assertNotIn("buttons", second.reply.await_args.kwargs)

    async def test_unauthorized_callback_cannot_pause_scheduler(self) -> None:
        event = SimpleNamespace(
            sender_id=self.settings.allowed_user_id + 1,
            chat_id=self.settings.allowed_user_id,
            data=b"control:pause",
            answer=AsyncMock(),
            edit=AsyncMock(),
        )
        await self.service._on_callback(event)
        self.assertFalse(self.db.is_paused())
        event.edit.assert_not_awaited()
        event.answer.assert_awaited_once_with("无权执行这个操作。", alert=True)

    async def test_cancel_button_requires_fresh_second_confirmation(self) -> None:
        task = self.task()
        preview = SimpleNamespace(
            sender_id=self.settings.allowed_user_id,
            chat_id=self.settings.allowed_user_id,
            data=f"task:cancel:{task['id']}".encode(),
            answer=AsyncMock(),
            edit=AsyncMock(),
        )
        await self.service._on_callback(preview)
        self.assertEqual(self.db.get(task["id"])["state"], "queued")
        self.assertIn("确认取消", preview.edit.await_args.args[0])
        confirm_data = callback_data(preview.edit.await_args.kwargs["buttons"][0][0])

        confirm = SimpleNamespace(
            sender_id=self.settings.allowed_user_id,
            chat_id=self.settings.allowed_user_id,
            data=confirm_data,
            answer=AsyncMock(),
            edit=AsyncMock(),
        )
        await self.service._on_callback(confirm)
        self.assertEqual(self.db.get(task["id"])["state"], "cancelled")
        self.assertIn("操作成功", confirm.edit.await_args.args[0])

    async def test_expired_cancel_button_does_not_change_task(self) -> None:
        task = self.task()
        preview = SimpleNamespace(
            sender_id=self.settings.allowed_user_id,
            chat_id=self.settings.allowed_user_id,
            data=f"task:cancel:{task['id']}".encode(),
            answer=AsyncMock(),
            edit=AsyncMock(),
        )
        await self.service._on_callback(preview)
        confirm_data = callback_data(preview.edit.await_args.kwargs["buttons"][0][0])
        self.service._cancel_confirmations[task["id"]]["expires_at"] = 0
        expired = SimpleNamespace(
            sender_id=self.settings.allowed_user_id,
            chat_id=self.settings.allowed_user_id,
            data=confirm_data,
            answer=AsyncMock(),
            edit=AsyncMock(),
        )
        await self.service._on_callback(expired)
        self.assertEqual(self.db.get(task["id"])["state"], "queued")
        self.assertIn("已经过期", expired.edit.await_args.args[0])

    def test_display_width_truncation_limits_long_file_names(self) -> None:
        value = truncate_display("很长的中文文件名称" * 5, max_width=20)
        width = sum(
            2 if unicodedata.east_asian_width(char) in {"W", "F"} else 1
            for char in value
        )
        self.assertLessEqual(width, 20)
        self.assertTrue(value.endswith("…"))

    def test_all_structured_menu_fields_use_four_character_labels(self) -> None:
        task = self.task()
        rendered = (
            self.service._format_help(),
            self.service._queue_page(1)[0],
            self.service._format_task(task, verbose=True),
            self.service._format_status(),
            self.service._format_doctor(),
            self.service._format_operation_result(
                status="操作成功",
                operation="重新加入队列",
                note="等待安全条件",
                task=task,
            ),
        )
        for text in rendered:
            for line in text.splitlines():
                if "：" in line:
                    self.assertEqual(len(line.split("：", 1)[0]), 4, line)

    async def test_pause_survives_restart_and_prevents_new_transfers(self) -> None:
        self.task()
        self.db.set_paused(True)
        another = TaskDB(self.db.path)
        try:
            self.assertTrue(another.is_paused())
        finally:
            another.close()
        await self.service._start_downloads()
        self.assertEqual(self.service.download_tasks, {})
        await self.service._handle_command(SimpleNamespace(reply=AsyncMock()), "/resume")
        self.assertFalse(self.db.is_paused())

    async def test_stale_resource_sample_stops_new_work(self) -> None:
        self.task()
        self.service.snapshot = replace(self.service.snapshot, sampled_at=time.time() - 100)
        await self.service._start_downloads()
        await self.service._start_uploads()
        self.assertFalse(self.service.download_tasks)
        self.assertFalse(self.service.upload_tasks)

    async def test_stale_positive_destination_sample_stops_new_work(self) -> None:
        self.task()
        self.service.destination_last_checked = time.time() - 1000
        await self.service._start_downloads()
        self.assertFalse(self.service.download_tasks)

    async def test_streaming_and_local_upload_share_window(self) -> None:
        task = self.task(size=self.settings.local_budget_bytes + 1)
        self.service.upload_tasks[99] = asyncio.create_task(asyncio.sleep(30))
        await self.service._start_downloads()
        self.assertEqual(self.db.get(task["id"])["state"], "queued")
        self.assertIn("共享上传窗口", self.db.get(task["id"])["wait_reason"])

    async def test_active_stream_prevents_extra_local_upload(self) -> None:
        stream = self.task(message_id=1)
        self.db.update(stream["id"], transfer_mode="stream", state="streaming")
        self.task(message_id=2, local=True)
        self.service.download_tasks[stream["id"]] = asyncio.create_task(asyncio.sleep(30))
        await self.service._start_uploads()
        self.assertFalse(self.service.upload_tasks)

    async def test_remote_probe_cannot_block_resource_sampling(self) -> None:
        self.service.settings = replace(self.settings, control_interval=0.01)
        entered = asyncio.Event()

        async def blocked() -> bool:
            entered.set()
            await asyncio.Event().wait()
            return True

        self.service.rclone.healthy = blocked
        samples = 0

        def sample():
            nonlocal samples
            samples += 1
            if samples >= 3:
                self.service._stop.set()
            return replace(self.service.snapshot, sampled_at=time.time())

        self.service.monitor = SimpleNamespace(sample=sample)
        probe = asyncio.create_task(self.service._destination_loop())
        try:
            await asyncio.wait_for(entered.wait(), 1)
            await asyncio.wait_for(self.service._resource_loop(), 1)
            self.assertGreaterEqual(samples, 3)
            self.assertTrue((self.settings.data_dir / "resource-heartbeat").exists())
        finally:
            probe.cancel()
            await asyncio.gather(probe, return_exceptions=True)

    async def test_doctor_is_read_only_and_does_not_claim_writable(self) -> None:
        text = self.service._format_doctor()
        self.assertIn("只读", text)
        self.assertIn("不代表可写", text)
        self.assertNotIn(self.settings.cd2_password, text)
        self.assertEqual(self.service.rclone.files, {})
        self.service.destination_scope = "target"
        status = self.service._format_status()
        self.assertIn("🟢 正常运行 · CloudDrive2", status)
        self.assertNotIn("只读检查", status)

    async def test_cancel_before_move_cleans_both_recorded_paths(self) -> None:
        task = self.task(local=True)
        original_move = self.service.rclone.move

        async def interrupted(source, destination):
            current = self.db.get(task["id"])
            self.assertEqual(current["remote_temp_path"], source)
            self.assertEqual(current["remote_final_path"], destination)
            raise asyncio.CancelledError

        self.service.rclone.move = interrupted
        with self.assertRaises(asyncio.CancelledError):
            await self.service._upload_one(task["id"])
        self.assertTrue(Path(task["local_path"]).exists())
        self.service.rclone.move = original_move
        await self.service._command_cancel(SimpleNamespace(reply=AsyncMock()), ["/cancel", "1"])
        self.assertFalse(self.service.rclone.files)
        self.assertFalse(Path(task["local_path"]).exists())
        self.assertEqual(self.db.get(1)["state"], "cancelled")

    async def test_crash_after_move_recovers_without_reupload(self) -> None:
        task = self.task(local=True)
        original_move = self.service.rclone.move

        async def interrupted(source, destination):
            await original_move(source, destination)
            raise asyncio.CancelledError

        self.service.rclone.move = interrupted
        with self.assertRaises(asyncio.CancelledError):
            await self.service._upload_one(task["id"])
        self.db.recover(self.settings.download_dir)
        self.service.rclone.upload = AsyncMock(side_effect=AssertionError("unexpected upload"))
        await self.service._upload_one(task["id"])
        self.assertEqual(self.db.get(1)["state"], "completed")
        self.service.rclone.upload.assert_not_awaited()
        self.assertEqual(self.service.rclone.files, {"sample.bin": b"data"})

    async def test_unknown_move_stops_upload_and_survives_restart(self) -> None:
        task = self.task(local=True)
        self.service.rclone.move = AsyncMock(
            side_effect=MoveUncertainError("MOVE_UNCERTAIN: test")
        )
        await self.service._upload_one(task["id"])
        recorded = self.db.get(task["id"])
        self.assertEqual(recorded["state"], "upload_failed_retained")
        self.assertTrue(Path(recorded["local_path"]).is_file())
        self.assertIn(".uploading-1-sample.bin", self.service.rclone.files)
        self.service.rclone.move.assert_awaited_once()
        self.assertEqual(self.db.recover(self.settings.download_dir)["failed"], 1)
        self.assertEqual(self.db.get(task["id"])["state"], "upload_failed_retained")
        event = SimpleNamespace(reply=AsyncMock())
        await self.service._handle_command(event, "/retry all")
        self.assertEqual(self.db.get(task["id"])["state"], "upload_failed_retained")

    async def test_unknown_move_stops_stream_without_remote_cleanup(self) -> None:
        task = self.task()
        self.db.transition(task["id"], "reserved")

        async def download(_message, *, file, progress_callback) -> None:
            await file.write(b"data")

        self.service._source = SimpleNamespace(
            get_messages=AsyncMock(return_value=SimpleNamespace(media=True)),
            download_media=download,
        )
        self.service.rclone.move = AsyncMock(
            side_effect=MoveUncertainError("MOVE_UNCERTAIN: test")
        )
        await self.service._stream_one(task["id"])
        self.assertEqual(self.db.get(task["id"])["state"], "download_failed")
        self.assertIn(".uploading-1-sample.bin", self.service.rclone.files)
        self.service.rclone.move.assert_awaited_once()

    async def test_failed_cancel_is_not_rescheduled_or_recovered(self) -> None:
        task = self.task(local=True)
        self.db.update(1, remote_temp_path=".uploading-1-sample.bin", remote_final_path="sample.bin")
        self.service.rclone.files[".uploading-1-sample.bin"] = b"data"
        self.service.rclone.remove = AsyncMock()
        await self.service._command_cancel(SimpleNamespace(reply=AsyncMock()), ["/cancel", "1"])
        self.db.recover(self.settings.download_dir)
        self.assertTrue(self.db.get(1)["cancel_requested"])
        self.assertTrue(Path(task["local_path"]).is_file())
        self.assertEqual(self.db.list_states(("waiting_upload",), ready_only=True), [])

    async def test_manual_retry_does_not_recover_other_running_tasks(self) -> None:
        first = self.task(local=True)
        second = self.task(message_id=2)
        self.db.update(first["id"], cancel_requested=1)
        self.db.update(second["id"], state="downloading")
        self.assertTrue(self.service._retry_task(self.db.get(1)))
        self.assertFalse(self.db.get(1)["cancel_requested"])
        self.assertEqual(self.db.get(2)["state"], "downloading")


if __name__ == "__main__":
    unittest.main()
