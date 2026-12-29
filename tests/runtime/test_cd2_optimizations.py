"""Unit tests for ported CloudDrive2 optimizations across domain, persistence, listening, transfer, monitoring, and notices."""
from __future__ import annotations

import asyncio
import json
import logging
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

from tgcloud.config import Settings
from tgcloud.domain.errors import failure_kind
from tgcloud.domain.readiness_schema import admission_lines, validated_admission
from tgcloud.listening import transport
from tgcloud.monitoring import gateway, observations, progress, watchdog
from tgcloud.persistence.inbox import QUEUE_PRESETS, ListenerInbox
from tgcloud.persistence.plans import Plans
from tgcloud.persistence.sqlite import TaskDB
from tgcloud.storage.rclone import RcloneUploadStream
from tgcloud.telegram import notices, task_feedback
from tgcloud.transfer import download, scheduler, upload


def _make_settings(root: Path, **overrides: object) -> Settings:
    data = root / "data"
    downloads = root / "downloads"
    logs = root / "logs"
    config = root / "config"
    for d in (data, downloads, logs, config):
        d.mkdir(parents=True, exist_ok=True)
    kwargs: dict[str, object] = {
        "api_id": 123,
        "api_hash": "hash",
        "bot_token": "123:token",
        "allowed_user_id": 1001,
        "data_dir": data,
        "download_dir": downloads,
        "log_dir": logs,
        "rclone_config_path": config / "rclone.conf",
        "cd2_url": "http://127.0.0.1:19798/dav",
        "cd2_user": "u",
        "cd2_password": "p",
        "cd2_target": "uploads",
        "local_budget_bytes": 10 * 1024**3,
        "min_free_disk_bytes": 1024**3,
        "cpu_target_low": 60.0,
        "cpu_target_high": 80.0,
        "cpu_pressure": 90.0,
        "memory_soft_min_bytes": 512 * 1024**2,
        "memory_hard_min_bytes": 128 * 1024**2,
        "ramp_up_step": 1,
        "ramp_down_factor": 0.5,
        "control_interval": 10.0,
        "remote_health_interval": 30.0,
        "max_retries": 3,
    }
    kwargs.update(overrides)
    return Settings(**kwargs)


def _seed_listener(db: TaskDB, *, account_id: int = 999, chat_id: int = -1001, title: str = "Channel") -> int:
    with db._lock:
        db._conn.execute(
            "INSERT OR REPLACE INTO service_meta(key,value) VALUES('listener_account',?)",
            (json.dumps({"enabled": True, "account": account_id, "status": "正常监听", "cooldown_until": 0}),),
        )
    plans = Plans(db, 1001)
    source = plans.save_source(
        1001, account=account_id, chat=chat_id, title=title, cursor=1,
        config={"rules": {"all_attachments": True}},
    )
    plans.change_source(1001, source["id"], source["revision"], enabled=True)
    return int(source["id"])


class FailureKindTests(unittest.TestCase):
    def test_explicit_http_status_outranks_incidental_numbers(self) -> None:
        self.assertEqual(failure_kind("file_401.mp4 failed with HTTP 503"), "server")
        self.assertEqual(failure_kind("status code: 429 on item 500"), "rate_limited")
        self.assertEqual(failure_kind("http/1.1 403 forbidden for /path/401/a"), "permission")
        self.assertEqual(failure_kind("HTTP Status 401 unauthorized"), "authentication")
        self.assertEqual(failure_kind("401 秒后重试"), "network")
        self.assertEqual(failure_kind("/dir/502/video.mp4 timeout"), "network")


class ReadinessSchemaTests(unittest.TestCase):
    def test_validated_admission_accepts_listener_fields_and_rejects_dups(self) -> None:
        base = {
            "download_window": 2,
            "upload_window": 1,
            "memory_available_bytes": 512 * 1024**2,
            "memory_hard_min_bytes": 128 * 1024**2,
            "memory_limit_bytes": 1024**3,
            "blocked_by": ["download_busy"],
        }
        self.assertIsNotNone(validated_admission(base))
        extended = base | {
            "listener_window": 1,
            "chunk_wait_seconds": 12,
            "listener_soft": 100,
            "listener_hard": 2000,
        }
        self.assertIsNotNone(validated_admission(extended))
        lines = admission_lines(extended)
        self.assertTrue(any("监听下载上限：1，分块等待 12 秒，调度范围 / 接收上限 100 / 2000" in line for line in lines))
        self.assertIsNone(validated_admission(extended | {"blocked_by": ["download_busy", "download_busy"]}))
        self.assertIsNone(validated_admission(extended | {"listener_soft": 3000, "listener_hard": 2000}))


class InboxAndBacklogTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.settings = _make_settings(self.root)
        self.db = TaskDB(self.settings.data_dir / "tgcloud.db")
        self.addCleanup(self.db.close)

    def test_presets_live_reserve_and_chunk_deadline_clamping(self) -> None:
        inbox = ListenerInbox(self.db._conn, lock=self.db._lock)
        self.assertEqual(inbox.limits(), QUEUE_PRESETS["normal"])
        self.assertEqual(QUEUE_PRESETS, {"small": (50, 500), "normal": (100, 2000), "large": (150, 5000)})
        inbox.configure("small")
        self.assertEqual(inbox.limits(), (50, 500))
        s1 = _seed_listener(self.db, chat_id=-1001, title="One")
        s2 = _seed_listener(self.db, chat_id=-1002, title="Two")
        self.assertFalse(inbox.full(449, s1))
        self.assertFalse(inbox.full(450, s1))  # source 1 has 0 active tasks
        self.assertTrue(inbox.full(450, s1, history=True))
        self.assertTrue(inbox.full(500, s1))
        # Saturate s1 to 450 tasks while s2 stays enabled.
        now = time.time()
        with self.db._lock:
            self.db._conn.executemany(
                "INSERT INTO tasks(chat_id,message_id,sender_id,file_name,file_size,state,read_identity,source_id,created_at,updated_at) "
                "VALUES(-1001,?,1001,'f.mp4',100,'queued','listener:999',?,?,?)",
                [(i, s1, now, now) for i in range(1, 451)],
            )
        self.assertTrue(inbox.full(450, s1))
        self.assertFalse(inbox.full(450, s2))  # last 10% reserved for other sources

        inbox.remember_chunk_deadline(time.time() + 500)
        self.assertLessEqual(inbox.chunk_deadline(), time.time() + 61)
        inbox.remember_chunk_deadline(float("nan"))
        self.assertLessEqual(inbox.chunk_deadline(), time.time() + 61)

    def test_deleted_source_backlog_cancellation_and_defer_inaccessible(self) -> None:
        s1 = _seed_listener(self.db, chat_id=-1001, title="DelMe")
        plans = Plans(self.db, 1001)
        t_clean, _ = self.db.create_task(
            chat_id=-1001, message_id=10, sender_id=1001, file_name="a.mp4",
            file_size=100, read_identity="listener:999", source_id=s1,
        )
        t_touched, _ = self.db.create_task(
            chat_id=-1001, message_id=11, sender_id=1001, file_name="b.mp4",
            file_size=100, read_identity="listener:999", source_id=s1,
        )
        self.db.transition(t_touched["id"], "reserved")
        self.db.transition(t_touched["id"], "queued")

        src = plans.source(1001, s1)
        plans.defer_inaccessible(1001, src)
        self.assertGreater(self.db.get(t_clean["id"])["next_retry_at"], time.time() + 1700)

        preview = plans.pending_downloads(1001, s1)
        self.assertEqual(preview, (t_clean["id"],))
        cancelled = plans.cancel_backlog(1001, s1, src["revision"], preview, delete=True)
        self.assertEqual(cancelled, 1)
        self.assertEqual(self.db.get(t_clean["id"])["state"], "cancelled")
        self.assertEqual(self.db.get(t_touched["id"])["state"], "queued")
        # Deleted backlog still lists the untouched row? No, only untouched was cancelled; touched remains queued.
        backlog = plans.deleted_backlog(1001)
        self.assertEqual(len(backlog), 1)
        self.assertEqual(backlog[0]["total"], 1)


class BackoffAndFairSchedulingTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.settings = _make_settings(self.root)
        self.db = TaskDB(self.settings.data_dir / "tgcloud.db")
        self.addCleanup(self.db.close)

    def test_download_backoff_metrics_sustained_probe_and_proven_retention(self) -> None:
        fake_now = [1000.0]
        with patch.object(transport, "monotonic", side_effect=lambda: fake_now[0]):
            b = transport.DownloadBackoff()
            b.limited(4, seconds=5)
            self.assertEqual(b.cap, 2)
            fake_now[0] += 2.0
            self.assertGreater(b.wait_share(), 0.0)
            b.progress(10000)
            rate, waits, secs = b.recent()
            self.assertGreater(rate, 0)
            self.assertEqual((waits, secs), (1, 5))
            # Stay within RECOVER_INTERVAL gaps until passing SUSTAINED_SECONDS (300s).
            for _ in range(6):
                fake_now[0] += 50.0
                b.limited(4, seconds=4)
            b.progress(60000)
            # Inside active == cap and now >= _next_probe and now < _recover_after
            self.assertEqual(b.allowed(4, active=b.cap), 2)
            fake_now[0] += 61.0
            # Underperforming sustained trial rolls back and records last_trial.
            allowed = b.allowed(4, active=b.cap)
            self.assertEqual(allowed, 1)
            self.assertIsNotNone(b.last_trial)
            self.assertEqual(b.last_trial[3], "回退")

            # Verify proven retention keeps cap across short wait until expiry.
            b._proven = (1000, 1, fake_now[0] + 60.0)
            b.cap = 2
            b.limited(4, seconds=5)
            self.assertEqual(b.cap, 2)

    def test_listener_order_and_next_listener_head(self) -> None:
        s1 = _seed_listener(self.db, chat_id=-1001, title="One")
        s2 = _seed_listener(self.db, chat_id=-1002, title="Two")
        t1, _ = self.db.create_task(chat_id=-1001, message_id=1, sender_id=1001, file_name="big.mp4", file_size=5000, read_identity="listener:999", source_id=s1)
        t2, _ = self.db.create_task(chat_id=-1001, message_id=2, sender_id=1001, file_name="small.mp4", file_size=100, read_identity="listener:999", source_id=s1)
        t3, _ = self.db.create_task(chat_id=-1002, message_id=3, sender_id=1001, file_name="other.mp4", file_size=3000, read_identity="listener:999", source_id=s2)
        head = self.db.next_listener_head(s1)
        self.assertIsNotNone(head)
        self.assertEqual(head["id"], t3["id"])

        owner = SimpleNamespace(
            _last_listener_source=s1,
            _listener_turn=1,
            listener=SimpleNamespace(download_backoff=SimpleNamespace(cap=1)),
        )
        ordered = scheduler._listener_order(owner, [t1, t2, t3])
        # Round-robin starts at next source (s2), then alternates small/oldest across slots.
        self.assertEqual([t["id"] for t in ordered], [t3["id"], t1["id"], t2["id"]])
        owner._last_listener_source = s2
        ordered_small = scheduler._listener_order(owner, [t1, t2, t3])
        self.assertEqual(ordered_small[0]["id"], t2["id"])


class TransferRecoveryAndAbortTests(unittest.IsolatedAsyncioTestCase):
    async def test_listener_deferrals_separate_from_network_retries_and_early_slot_release(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            settings = _make_settings(root, max_retries=3)
            db = TaskDB(settings.data_dir / "tgcloud.db")
            try:
                s1 = _seed_listener(db)
                task, _ = db.create_task(
                    chat_id=-1001, message_id=1, sender_id=1001, file_name="v.mp4",
                    file_size=100, read_identity="listener:999", source_id=s1,
                )
                db.transition(task["id"], "reserved")
                self.assertTrue(db.defer_listener_download(
                    task["id"], sender_id=1001, expected_updated_at=db.get(task["id"])["updated_at"],
                    retry_after_seconds=10, maximum_attempts=3,
                ))
                self.assertEqual(db.listener_deferrals(task["id"]), 1)
                self.assertEqual(db.get(task["id"])["download_retries"], 1)
                self.assertIn("监听限流", db.monitoring.recovery_summary(task["id"], task["created_at"]))

                # Verify early download slot release happens before awaiting notification.
                db.transition(task["id"], "reserved")
                current_task = asyncio.current_task()
                slot_released_before_notify: list[bool] = []

                async def fake_notify(*_args: object) -> None:
                    slot_released_before_notify.append(task["id"] not in service.download_tasks)

                class FakeRateLimited(Exception):
                    failure_kind = "rate_limited"
                    retry_after_seconds = 10

                service = SimpleNamespace(
                    db=db,
                    settings=settings,
                    log=logging.getLogger("test"),
                    download_tasks={task["id"]: current_task},
                    _progress={task["id"]: {"stage": "download", "bytes": 0, "at": time.monotonic(), "started": time.monotonic(), "speed": 0}},
                    _notify_task_event=fake_notify,
                )
                requeued = await download._handle_download_listener_error(
                    service, task["id"], db.get(task["id"]), root / "downloads" / f"{task['id']}.part",
                    FakeRateLimited("wait"), FakeRateLimited,
                )
                self.assertTrue(requeued)
                self.assertEqual(slot_released_before_notify, [True])
                self.assertEqual(db.listener_deferrals(task["id"]), 2)
            finally:
                db.close()

    async def test_upload_preflight_transient_deferral_and_identity_verification(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            settings = _make_settings(root, max_retries=3)
            db = TaskDB(settings.data_dir / "tgcloud.db")
            try:
                local_file = settings.download_dir / "1-video.mp4"
                local_file.write_bytes(b"hello")
                task, _ = db.create_task(
                    chat_id=1001, message_id=1, sender_id=1001, file_name="video.mp4", file_size=5,
                )
                db.transition(task["id"], "reserved")
                db.transition(task["id"], "downloading", local_path=str(local_file))
                db.transition(task["id"], "waiting_upload", local_path=str(local_file), downloaded_bytes=5)

                service = SimpleNamespace(
                    db=db,
                    settings=settings,
                    log=logging.getLogger("test"),
                    recent_upload_errors=[],
                    _local_complete=lambda t: True,
                    _resume_remote=AsyncMock(side_effect=OSError("connection reset")),
                    _hold_transfer_failure=AsyncMock(return_value=False),
                    _notify=AsyncMock(),
                )
                await upload._execute_upload(service, task["id"], db.get(task["id"]))
                after = db.get(task["id"])
                self.assertEqual(after["state"], "waiting_upload")
                self.assertEqual(after["failure_kind"], "network")
                self.assertGreater(after["next_retry_at"], time.time() + 30)
                self.assertIn("网关网络", db.monitoring.recovery_summary(task["id"], task["created_at"]))

                # Restart recovery preserves deferred preflight task.
                recovered = db.recover(settings.download_dir)
                self.assertEqual(recovered["waiting_upload"], 1)
                self.assertGreater(db.get(task["id"])["next_retry_at"], time.time() + 30)

                # Mutating the file triggers mismatch detection on resume.
                db._conn.execute("UPDATE tasks SET next_retry_at=1 WHERE id=?", (task["id"],))
                local_file.write_bytes(b"world")
                await upload._execute_upload(service, task["id"], db.get(task["id"]))
                service._hold_transfer_failure.assert_awaited()
            finally:
                db.close()

    async def test_rclone_stream_abort_cleans_up_on_cancellation(self) -> None:
        proc = SimpleNamespace(
            stdin=Mock(),
            stdout=None,
            stderr=None,
            returncode=None,
            terminate=Mock(),
            kill=Mock(),
            wait=AsyncMock(side_effect=[asyncio.CancelledError(), 0]),
        )
        stream = RcloneUploadStream(proc)
        with self.assertRaises(asyncio.CancelledError):
            await stream.abort()
        proc.stdin.close.assert_called_once()
        proc.kill.assert_called_once()
        self.assertTrue(stream._finished)


class GatewayGuardAndNoticesTests(unittest.IsolatedAsyncioTestCase):
    async def test_gateway_guard_cache_log_and_repeated_write_failures(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            settings = _make_settings(root, local_budget_bytes=2 * 1024**3, min_free_disk_bytes=1024**3)
            cache = root / "gateway-temp"
            logs = root / "gateway-log"
            cache.mkdir()
            logs.mkdir()
            log_file = logs / "cd2.log"
            log_file.write_text("boot\n", encoding="utf-8")

            guard = gateway.GatewayGuard(cache=cache, logs=logs)
            self.assertEqual(guard.sample(), (False, (0, shutil_free := guard.sample()[1][1])))
            self.assertGreater(shutil_free, 0)
            log_file.write_text("boot\nupload error status(403) denied\n", encoding="utf-8")
            failed, _ = guard.sample()
            self.assertTrue(failed)
            self.assertIsNone(guard.evaluate(100.0, True, None, settings))
            self.assertIsNone(guard.evaluate(110.0, True, None, settings))
            self.assertEqual(guard.evaluate(120.0, True, None, settings), "upstream")

            # Test DB repeated_upload_failure (3 distinct tasks) and pause/resume reset.
            db = TaskDB(settings.data_dir / "tgcloud.db")
            try:
                for mid in (1, 2, 3):
                    t, _ = db.create_task(chat_id=1001, message_id=mid, sender_id=1001, file_name=f"{mid}.mp4", file_size=10)
                    db.transition(t["id"], "reserved")
                    db.transition(t["id"], "downloading")
                    db.transition(t["id"], "waiting_upload")
                    db.transition(t["id"], "uploading")
                    db.transition(t["id"], "upload_failed_retained", failure_kind="server")
                self.assertTrue(db.monitoring.repeated_upload_failure(0.0))
                prev = db.monitoring.gateway_state()
                self.assertTrue(db.monitoring.pause_gateway("writes", time.time(), prev))
                self.assertTrue(db.is_paused())
                self.assertEqual(db.monitoring.controls()[-1][0], "网关保护暂停")
                db.set_paused(False)
                self.assertFalse(db.is_paused())
                self.assertIn("resumed", db.monitoring.gateway_state())
                self.assertEqual(db.monitoring.controls()[-1][0], "手动恢复")
            finally:
                db.close()

    async def test_per_user_notices_quiet_listener_and_digest(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            settings = _make_settings(root)
            db = TaskDB(settings.data_dir / "tgcloud.db")
            try:
                plans = Plans(db, 1001)
                opts = plans.notice_options(1001)
                self.assertEqual((opts["manual"], opts["listener"], opts["hours"]), (True, False, 0))
                plans.set_notice(1001, "hours", 1)

                s1 = _seed_listener(db)
                t_listen, _ = db.create_task(
                    chat_id=-1001, message_id=1, sender_id=1001, file_name="l.mp4",
                    file_size=1000, read_identity="listener:999", source_id=s1,
                )
                db.transition(t_listen["id"], "reserved")
                db.transition(t_listen["id"], "downloading")
                db.transition(t_listen["id"], "waiting_upload")
                db.transition(t_listen["id"], "uploading")
                db.transition(t_listen["id"], "verifying")
                db.transition(t_listen["id"], "finalizing")
                db.transition(t_listen["id"], "cleanup_pending")
                db.transition(t_listen["id"], "completed", verification_method="size", verified_at=time.time())

                owner = SimpleNamespace(
                    db=db,
                    settings=settings,
                    client=SimpleNamespace(send_message=AsyncMock()),
                    log=logging.getLogger("test"),
                    _authorized=lambda actor: actor == 1001,
                    _notify=AsyncMock(),
                    _watch_messages={},
                    _watch_last_text={},
                )
                # Listener completion notice suppressed when listener=False.
                await task_feedback.notify_or_update_task(owner, t_listen["id"], "completed", "done")
                owner._notify.assert_not_awaited()
                # Failure notice still delivered.
                await task_feedback.notify_or_update_task(owner, t_listen["id"], "failed", "boom")
                owner._notify.assert_awaited_once_with("boom")

                await notices.send_digests(owner, time.time() + 3601)
                owner.client.send_message.assert_awaited_once()
                sent_text = owner.client.send_message.call_args.args[1]
                self.assertIn("转存汇总", sent_text)
                self.assertIn("监听成功 1", sent_text)
            finally:
                db.close()

    async def test_observations_progress_and_timing_helpers(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            settings = _make_settings(root)
            db = TaskDB(settings.data_dir / "tgcloud.db")
            try:
                self.assertFalse(observations.poll_stale(time.time() - 200, 0, time.time(), 20))
                self.assertTrue(observations.poll_stale(time.time() - 250, 0, time.time(), 20))
                self.assertEqual(observations.pressure_summary(900, 1000), "优先接收实时消息，暂停新增历史补拉")

                service = SimpleNamespace(
                    db=db,
                    settings=settings,
                    log=logging.getLogger("test"),
                    download_tasks={},
                    upload_tasks={},
                    _destination_ready=lambda: True,
                    _progress={},
                )
                progress._record_progress(service, 1, "download", 1024, 512)
                service._traffic_since = time.monotonic() - 10
                self.assertIn("下载均速", progress.traffic_summary(service))
                progress.sample_concurrency(service)
                observations.sample_queue(service, 1)
                self.assertIn("排队容量", observations.queue_summary(service))
                await watchdog.retry_sleep(service, 7, 0.0)
                self.assertIn("重试退避", watchdog.timing_summary(service, 7))
            finally:
                db.close()
