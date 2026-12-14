from __future__ import annotations

# The tests insert the CloudDrive2 payload path before importing the shared app.
import os
import sqlite3
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

from tgcloud.config import Settings
from tgcloud.monitoring.resources import AdaptiveWindow, ResourceSnapshot
from tgcloud.persistence.backup import backup_database
from tgcloud.persistence.sqlite import TaskDB

from ._core_support import encoded


class DatabaseTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.db = TaskDB(self.root / "tasks.db")

    def tearDown(self) -> None:
        self.db.close()
        self.temp.cleanup()

    def make_task(self, message_id: int, size: int) -> dict:
        task, created = self.db.create_task(
            chat_id=1,
            message_id=message_id,
            sender_id=9,
            file_name=f"{message_id}.bin",
            file_size=size,
        )
        self.assertTrue(created)
        return task

    def test_duplicate_message_returns_original_task(self) -> None:
        first = self.make_task(100, 1000)
        second, created = self.db.create_task(
            chat_id=1,
            message_id=100,
            sender_id=9,
            file_name="changed.bin",
            file_size=9999,
        )
        self.assertFalse(created)
        self.assertEqual(first["id"], second["id"])
        self.assertEqual(second["file_size"], 1000)

    def test_online_database_backup_includes_wal_and_passes_integrity_check(self) -> None:
        task = self.make_task(77, 10)
        destination = self.root / "backups" / "tgcloud.db"
        backup_database(self.db.path, destination)
        with closing(sqlite3.connect(destination)) as copied:
            self.assertEqual(copied.execute("PRAGMA quick_check").fetchone()[0], "ok")
            row = copied.execute(
                "SELECT file_name FROM tasks WHERE id=?", (task["id"],)
            ).fetchone()
            self.assertEqual(row[0], task["file_name"])

    def test_same_telegram_media_id_is_not_downloaded_twice(self) -> None:
        first, created = self.db.create_task(
            chat_id=1,
            message_id=1,
            sender_id=9,
            media_key="document:123456",
            file_name="first.mp4",
            file_size=1000,
        )
        self.assertTrue(created)
        second, created = self.db.create_task(
            chat_id=1,
            message_id=2,
            sender_id=9,
            media_key="document:123456",
            file_name="second.mp4",
            file_size=1000,
        )
        self.assertFalse(created)
        self.assertEqual(second["id"], first["id"])
        self.assertEqual(self.db.counts(), {"queued": 1})

    def test_existing_v1_database_is_migrated_without_losing_tasks(self) -> None:
        self.db.close()
        legacy_path = self.root / "legacy.db"
        connection = sqlite3.connect(legacy_path)
        connection.executescript(
            """
            CREATE TABLE tasks (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                chat_id INTEGER NOT NULL,
                message_id INTEGER NOT NULL,
                sender_id INTEGER NOT NULL,
                file_name TEXT NOT NULL,
                file_size INTEGER NOT NULL,
                state TEXT NOT NULL,
                local_path TEXT,
                remote_path TEXT,
                downloaded_bytes INTEGER NOT NULL DEFAULT 0,
                uploaded_bytes INTEGER NOT NULL DEFAULT 0,
                download_retries INTEGER NOT NULL DEFAULT 0,
                upload_retries INTEGER NOT NULL DEFAULT 0,
                error TEXT,
                wait_reason TEXT,
                created_at REAL NOT NULL,
                updated_at REAL NOT NULL,
                next_retry_at REAL NOT NULL DEFAULT 0,
                UNIQUE(chat_id, message_id)
            );
            INSERT INTO tasks (
                chat_id, message_id, sender_id, file_name, file_size,
                state, created_at, updated_at
            ) VALUES (1, 1, 9, 'legacy.bin', 10, 'queued', 1, 1);
            """
        )
        connection.commit()
        connection.close()

        migrated = TaskDB(legacy_path)
        columns = {
            row[1]
            for row in migrated._conn.execute("PRAGMA table_info(tasks)").fetchall()
        }
        self.assertIn("media_key", columns)
        self.assertIn("transfer_mode", columns)
        self.assertEqual(migrated.get(1)["transfer_mode"], "local")
        self.assertEqual(migrated.get(1)["file_name"], "legacy.bin")
        migrated.close()
        self.db = TaskDB(self.root / "tasks.db")

    def test_atomic_budget_reservation(self) -> None:
        gb = 1024**3
        first = self.make_task(1, 4 * gb)
        second = self.make_task(2, 4 * gb)
        ok, _ = self.db.reserve(
            first["id"],
            budget_bytes=6 * gb,
            current_free_bytes=50 * gb,
            minimum_free_bytes=20 * gb,
        )
        self.assertTrue(ok)
        ok, reason = self.db.reserve(
            second["id"],
            budget_bytes=6 * gb,
            current_free_bytes=50 * gb,
            minimum_free_bytes=20 * gb,
        )
        self.assertFalse(ok)
        self.assertIn("本地临时空间", reason)
        self.assertEqual(self.db.used_local_bytes(), 4 * gb)

    def test_twenty_gb_budget_batches_fifteen_four_gb_tasks(self) -> None:
        gb = 1024**3
        tasks = [self.make_task(index, 4 * gb) for index in range(1, 16)]
        results = [
            self.db.reserve(
                task["id"],
                budget_bytes=20 * gb,
                current_free_bytes=50 * gb,
                minimum_free_bytes=20 * gb,
            )
            for task in tasks
        ]
        self.assertEqual(sum(ok for ok, _ in results), 5)
        self.assertEqual(self.db.counts()["queued"], 10)

    def test_twenty_gb_budget_batches_seven_three_gb_tasks(self) -> None:
        gb = 1024**3
        tasks = [self.make_task(index, 3 * gb) for index in range(1, 8)]
        results = [
            self.db.reserve(
                task["id"],
                budget_bytes=20 * gb,
                current_free_bytes=50 * gb,
                minimum_free_bytes=20 * gb,
            )
            for task in tasks
        ]
        self.assertEqual(sum(ok for ok, _ in results), 6)
        self.assertEqual(self.db.counts()["queued"], 1)

    def test_real_disk_safety_line(self) -> None:
        gb = 1024**3
        task = self.make_task(1, 4 * gb)
        ok, reason = self.db.reserve(
            task["id"],
            budget_bytes=20 * gb,
            current_free_bytes=22 * gb,
            minimum_free_bytes=20 * gb,
        )
        self.assertFalse(ok)
        self.assertIn("磁盘", reason)

    def test_single_file_larger_than_budget_switches_to_stream_mode(self) -> None:
        gb = 1024**3
        task = self.make_task(1, 21 * gb)
        ok, reason = self.db.reserve(
            task["id"],
            budget_bytes=20 * gb,
            current_free_bytes=50 * gb,
            minimum_free_bytes=20 * gb,
        )
        self.assertTrue(ok)
        self.assertIn("流式模式", reason)
        reserved = self.db.get(task["id"])
        self.assertEqual(reserved["state"], "reserved")
        self.assertEqual(reserved["transfer_mode"], "stream")
        self.assertEqual(self.db.used_local_bytes(), 0)

    def test_large_stream_file_waits_at_real_disk_safety_line(self) -> None:
        gb = 1024**3
        task = self.make_task(1, 100 * gb)
        ok, reason = self.db.reserve(
            task["id"],
            budget_bytes=20 * gb,
            current_free_bytes=20 * gb,
            minimum_free_bytes=20 * gb,
        )
        self.assertFalse(ok)
        self.assertIn("磁盘", reason)
        self.assertEqual(self.db.get(task["id"])["transfer_mode"], "local")

    def test_disk_safety_counts_reserved_growth_in_same_cycle(self) -> None:
        gb = 1024**3
        tasks = [self.make_task(index, 4 * gb) for index in range(1, 6)]
        results = [
            self.db.reserve(
                task["id"],
                budget_bytes=20 * gb,
                current_free_bytes=35 * gb,
                minimum_free_bytes=20 * gb,
            )
            for task in tasks
        ]
        self.assertEqual(sum(ok for ok, _ in results), 3)
        self.assertEqual(self.db.used_local_bytes(), 12 * gb)
        self.assertIn("磁盘", results[3][1])

    def test_disk_safety_does_not_double_count_complete_local_file(self) -> None:
        gb = 1024**3
        first = self.make_task(1, 4 * gb)
        second = self.make_task(2, 4 * gb)
        ok, _ = self.db.reserve(
            first["id"],
            budget_bytes=20 * gb,
            current_free_bytes=50 * gb,
            minimum_free_bytes=20 * gb,
        )
        self.assertTrue(ok)
        self.db.update(
            first["id"],
            state="waiting_upload",
            downloaded_bytes=4 * gb,
        )
        ok, _ = self.db.reserve(
            second["id"],
            budget_bytes=20 * gb,
            current_free_bytes=46 * gb,
            minimum_free_bytes=20 * gb,
        )
        self.assertTrue(ok)

    def test_restart_recovery_keeps_complete_local_file(self) -> None:
        task = self.make_task(1, 10)
        local = self.root / "downloads" / "1-file.bin"
        local.parent.mkdir()
        local.write_bytes(b"0123456789")
        self.db.update(
            task["id"], state="uploading", local_path=str(local)
        )
        result = self.db.recover(local.parent)
        recovered = self.db.get(task["id"])
        self.assertEqual(result["waiting_upload"], 1)
        self.assertEqual(recovered["state"], "waiting_upload")
        self.assertEqual(recovered["upload_retries"], 0)

    def test_restart_recovery_requeues_truncated_local_file(self) -> None:
        task = self.make_task(1, 10)
        local = self.root / "downloads" / "1-file.bin"
        local.parent.mkdir()
        local.write_bytes(b"too-short")
        self.db.update(
            task["id"],
            state="uploading",
            local_path=str(local),
            downloaded_bytes=9,
            download_retries=2,
            upload_retries=2,
        )
        result = self.db.recover(local.parent)
        recovered = self.db.get(task["id"])
        self.assertEqual(result["queued"], 1)
        self.assertEqual(recovered["state"], "queued")
        self.assertIsNone(recovered["local_path"])
        self.assertEqual(recovered["downloaded_bytes"], 0)
        self.assertEqual(recovered["download_retries"], 0)
        self.assertEqual(recovered["upload_retries"], 0)

    def test_restart_recovers_file_renamed_before_database_commit(self) -> None:
        task = self.make_task(1, 10)
        downloads = self.root / "downloads"
        downloads.mkdir()
        part = downloads / f"{task['id']}.part"
        final = downloads / f"{task['id']}-{task['file_name']}"
        self.db.update(
            task["id"],
            state="downloading",
            local_path=str(part),
            downloaded_bytes=10,
        )
        final.write_bytes(b"0123456789")

        result = self.db.recover(downloads)
        recovered = self.db.get(task["id"])

        self.assertEqual(result["waiting_upload"], 1)
        self.assertEqual(recovered["state"], "waiting_upload")
        self.assertEqual(recovered["local_path"], str(final))
        self.assertTrue(final.exists())

    def test_missing_retained_file_is_requeued_and_releases_budget(self) -> None:
        gb = 1024**3
        task = self.make_task(1, 8 * gb)
        self.db.update(
            task["id"],
            state="verification_failed_retained",
            local_path=str(self.root / "missing.bin"),
        )
        self.assertEqual(self.db.used_local_bytes(), 8 * gb)

        result = self.db.recover(self.root / "downloads")

        self.assertEqual(result["queued"], 1)
        self.assertEqual(self.db.get(task["id"])["state"], "queued")
        self.assertEqual(self.db.used_local_bytes(), 0)

    def test_only_completed_task_can_be_confirmed_for_115(self) -> None:
        completed = self.make_task(20, 10)
        active = self.make_task(21, 10)
        self.db.update(
            completed["id"],
            state="completed",
            remote_path="video.mp4",
            uploaded_bytes=10,
        )
        self.db.update(active["id"], state="uploading")

        result, confirmed = self.db.confirm_115(completed["id"])
        self.assertEqual(result, "confirmed")
        self.assertEqual(confirmed["state"], "confirmed")
        self.assertEqual(confirmed["remote_path"], "video.mp4")

        result, repeated = self.db.confirm_115(completed["id"])
        self.assertEqual(result, "already")
        self.assertEqual(repeated["state"], "confirmed")

        result, unchanged = self.db.confirm_115(active["id"])
        self.assertEqual(result, "invalid")
        self.assertEqual(unchanged["state"], "uploading")
        self.assertEqual(self.db.get(active["id"])["state"], "uploading")

    def test_restart_recovery_does_not_change_confirmed_task(self) -> None:
        task = self.make_task(30, 10)
        self.db.update(
            task["id"],
            state="completed",
            remote_path="confirmed.mp4",
            uploaded_bytes=10,
        )
        result, _ = self.db.confirm_115(task["id"])
        self.assertEqual(result, "confirmed")

        recovered = self.db.recover(self.root / "downloads")

        self.assertEqual(recovered, {"queued": 0, "waiting_upload": 0, "failed": 0})
        current = self.db.get(task["id"])
        self.assertEqual(current["state"], "confirmed")
        self.assertEqual(current["remote_path"], "confirmed.mp4")


class AdaptiveWindowTests(unittest.TestCase):
    def settings(self) -> Settings:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            env = {
                "TELEGRAM_API_ID": "1",
                "TELEGRAM_API_HASH_B64": encoded("a" * 32),
                "BOT_TOKEN_B64": encoded("1:" + "a" * 25),
                "ALLOWED_USER_ID": "2",
                "CD2_WEBDAV_URL_B64": encoded("http://cd2/dav"),
                "CD2_WEBDAV_USERNAME_B64": encoded("u"),
                "CD2_WEBDAV_PASSWORD_B64": encoded("p"),
                "CD2_TARGET_PATH_B64": encoded("115/T"),
                "DATA_DIR": str(root / "data"),
                "DOWNLOAD_DIR": str(root / "downloads"),
                "LOG_DIR": str(root / "logs"),
                "RCLONE_CONFIG_PATH": str(root / "rclone.conf"),
            }
            with patch.dict(os.environ, env, clear=True):
                return Settings.from_env()

    @staticmethod
    def snapshot(cpu: float, memory_mb: int = 2048) -> ResourceSnapshot:
        return ResourceSnapshot(
            cpu_percent=cpu,
            memory_available=memory_mb * 1024**2,
            swap_used=0,
            disk_free=30 * 1024**3,
            network_bytes_per_second=100 * 1024**2,
            sampled_at=0,
        )

    def test_ramps_up_and_stops_when_destination_unhealthy(self) -> None:
        window = AdaptiveWindow(self.settings(), "download")
        self.assertEqual(
            window.update(
                self.snapshot(20),
                recent_errors=0,
                destination_healthy=True,
                demand_present=True,
            ),
            2,
        )
        self.assertEqual(
            window.update(
                self.snapshot(20),
                recent_errors=0,
                destination_healthy=False,
                demand_present=True,
            ),
            0,
        )

    def test_sustained_pressure_shrinks_window(self) -> None:
        window = AdaptiveWindow(self.settings(), "upload")
        window.value = 8
        window.update(
            self.snapshot(95),
            recent_errors=0,
            destination_healthy=True,
            demand_present=True,
        )
        reduced = window.update(
            self.snapshot(95),
            recent_errors=0,
            destination_healthy=True,
            demand_present=True,
        )
        self.assertEqual(reduced, 4)

    def test_download_stops_but_upload_continues_at_disk_safety_line(self) -> None:
        settings = self.settings()
        download = AdaptiveWindow(settings, "download")
        upload = AdaptiveWindow(settings, "upload")
        snapshot = self.snapshot(20)
        snapshot = ResourceSnapshot(
            cpu_percent=snapshot.cpu_percent,
            memory_available=snapshot.memory_available,
            swap_used=snapshot.swap_used,
            disk_free=settings.min_free_disk_bytes,
            network_bytes_per_second=snapshot.network_bytes_per_second,
            sampled_at=snapshot.sampled_at,
        )
        self.assertEqual(
            download.update(
                snapshot,
                recent_errors=0,
                destination_healthy=True,
                demand_present=True,
            ),
            0,
        )
        self.assertGreater(
            upload.update(
                snapshot,
                recent_errors=0,
                destination_healthy=True,
                demand_present=True,
            ),
            0,
        )

    def test_idle_service_does_not_preinflate_concurrency_window(self) -> None:
        window = AdaptiveWindow(self.settings(), "download")
        for _ in range(1000):
            window.update(
                self.snapshot(5),
                recent_errors=0,
                destination_healthy=True,
                demand_present=False,
            )
        self.assertEqual(window.value, 1)

    def test_memory_ceiling_has_no_fixed_256_task_cap(self) -> None:
        self.assertEqual(
            AdaptiveWindow._memory_derived_ceiling(16 * 1024**3),
            512,
        )

    def test_low_memory_profile_keeps_worker_alive_above_hard_floor(self) -> None:
        from dataclasses import replace

        settings = replace(
            self.settings(),
            memory_soft_min_bytes=384 * 1024**2,
            memory_hard_min_bytes=192 * 1024**2,
        )
        window = AdaptiveWindow(settings, "download")
        self.assertEqual(
            window.update(
                self.snapshot(10.0, memory_mb=300),
                recent_errors=0,
                destination_healthy=True,
                demand_present=True,
            ),
            1,
        )
        self.assertEqual(
            window.update(
                self.snapshot(10.0, memory_mb=150),
                recent_errors=0,
                destination_healthy=True,
                demand_present=True,
            ),
            0,
        )



if __name__ == "__main__":
    unittest.main()
