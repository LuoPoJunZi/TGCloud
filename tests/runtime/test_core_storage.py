from __future__ import annotations

# The tests insert the CloudDrive2 payload path before importing the shared app.
import asyncio
import tempfile
import unittest
from collections import deque
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

from tgcloud.app import TransferService
from tgcloud.storage.rclone import RcloneClient, RcloneError
from tgcloud.storage.verify_destination import (
    DestinationVerificationError,
    verify_destination,
)


class RcloneConfigTests(unittest.TestCase):
    def test_blank_target_writes_directly_to_webdav_root(self) -> None:
        settings = SimpleNamespace(
            rclone_config_path=Path("rclone.conf"),
            cd2_target="",
            cd2_password="password",  # pragma: allowlist secret
        )
        client = RcloneClient(settings)
        self.assertEqual(client.remote(), "cd2:")
        self.assertEqual(client.remote("video.mp4"), "cd2:video.mp4")

    def test_target_path_normalization_and_root_preparation(self) -> None:
        for target, expected in (
            ("", "cd2:video.mp4"),
            ("Telegram", "cd2:Telegram/video.mp4"),
            ("Media/Telegram", "cd2:Media/Telegram/video.mp4"),
            ("/Telegram", "cd2:Telegram/video.mp4"),
        ):
            with self.subTest(target=target):
                settings = SimpleNamespace(cd2_target=target)
                client = RcloneClient(settings)
                client.ensure_config = AsyncMock()
                client._run = AsyncMock(return_value=(0, "", ""))
                self.assertEqual(client.remote("video.mp4"), expected)
                asyncio.run(client.prepare_destination())
                commands = [call.args[0] for call in client._run.call_args_list]
                self.assertEqual(commands, ["lsd"] if not target else ["mkdir", "lsd"])
                client._run.reset_mock()
                client.prepare_destination = AsyncMock()
                asyncio.run(client.upload(Path("sample.bin"), "video.mp4"))
                self.assertEqual(client._run.call_args.args[2], expected)

    def test_cloud_drive_move_preserves_verified_retry_arguments(self) -> None:
        client = RcloneClient(SimpleNamespace(cd2_target="Telegram", storage_backend="clouddrive2"))
        client._run = AsyncMock(return_value=(0, "", ""))
        client.remote_size = AsyncMock(side_effect=AssertionError("unexpected pre-MOVE size probe"))
        asyncio.run(client.move(".uploading-1-file.bin", "file.bin"))
        client._run.assert_awaited_once_with(
            "moveto", "cd2:Telegram/.uploading-1-file.bin", "cd2:Telegram/file.bin",
            "--retries", "3", timeout=120,
        )
        client.remote_size.assert_not_awaited()

    def test_cloud_drive_move_reconciles_uncertain_failures(self) -> None:
        from tgcloud.storage.rclone import MoveUncertainError, RcloneError

        client = RcloneClient(SimpleNamespace(cd2_target="Telegram", storage_backend="clouddrive2"))
        client._run = AsyncMock(side_effect=RcloneError("timeout"))

        # Completed rename discovered via post-error probe returns cleanly for size verification.
        client.exists = AsyncMock(side_effect=[False, True])
        asyncio.run(client.move(".uploading-1-file.bin", "file.bin"))

        # Still at source only -> re-raise retryable RcloneError.
        client.exists = AsyncMock(side_effect=[True, False])
        with self.assertRaises(RcloneError) as ctx:
            asyncio.run(client.move(".uploading-1-file.bin", "file.bin"))
        self.assertNotIsInstance(ctx.exception, MoveUncertainError)

        # Ambiguous outcomes (both exist, neither exists, or probe failure) -> MoveUncertainError.
        for outcomes in ([True, True], [False, False], [RcloneError("probe failed")]):
            with self.subTest(outcomes=outcomes):
                client.exists = AsyncMock(side_effect=outcomes)
                with self.assertRaises(MoveUncertainError):
                    asyncio.run(client.move(".uploading-1-file.bin", "file.bin"))

    def test_existing_config_is_reconciled_with_new_settings(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            config_path = Path(temp) / "rclone.conf"
            config_path.write_text(
                "[cd2]\nurl = http://old.example/dav\nuser = old\n",
                encoding="utf-8",
            )
            settings = SimpleNamespace(
                rclone_config_path=config_path,
                cd2_url="http://new.example/dav",
                cd2_user="new-user",
                cd2_password="new-password",  # pragma: allowlist secret
                cd2_target="115/Telegram",
            )
            client = RcloneClient(settings)
            calls: list[tuple[str, ...]] = []

            async def fake_run(
                *args: str,
                timeout: float | None = None,
                check: bool = True,
                input_data: bytes | None = None,
            ) -> tuple[int, str, str]:
                calls.append(args)
                self.assertEqual(input_data, b"new-password\n")
                return 0, "A" * 32, ""

            client._run = fake_run  # type: ignore[method-assign]
            asyncio.run(client.ensure_config())

            self.assertTrue(calls)
            flattened = [item for call in calls for item in call]
            self.assertEqual(flattened, ["obscure", "-"])
            self.assertNotIn("new-password", flattened)
            updated = config_path.read_text(encoding="utf-8")
            self.assertIn("url = http://new.example/dav", updated)
            self.assertIn("user = new-user", updated)
            self.assertNotIn("new-password", updated)

    def test_exists_distinguishes_missing_from_remote_failure(self) -> None:
        settings = SimpleNamespace(
            rclone_config_path=Path("rclone.conf"),
            cd2_target="115/Telegram",
            cd2_password="password",  # pragma: allowlist secret
        )
        client = RcloneClient(settings)

        async def missing_run(*args: str, **_: object) -> tuple[int, str, str]:
            return 3, "", "directory not found"

        client._run = missing_run  # type: ignore[method-assign]
        self.assertFalse(asyncio.run(client.exists("missing.mp4")))

        async def missing_file_run(*args: str, **_: object) -> tuple[int, str, str]:
            return 4, "", "file not found"

        client._run = missing_file_run  # type: ignore[method-assign]
        self.assertFalse(asyncio.run(client.exists("missing-file.mp4")))

        async def failed_run(*args: str, **_: object) -> tuple[int, str, str]:
            return 1, "", "connection refused"

        client._run = failed_run  # type: ignore[method-assign]
        with self.assertRaisesRegex(RcloneError, "connection refused"):
            asyncio.run(client.exists("unknown.mp4"))

    def test_stream_upload_uses_rcat_with_exact_size_and_backpressure(self) -> None:
        settings = SimpleNamespace(
            rclone_config_path=Path("rclone.conf"),
            cd2_target="Telegram",
            cd2_password="password",  # pragma: allowlist secret
        )
        client = RcloneClient(settings)
        client._config_ready = True
        client.prepare_destination = AsyncMock()

        class Stdin:
            def __init__(self) -> None:
                self.data = bytearray()

            def write(self, data: bytes) -> None:
                self.data.extend(data)

            async def drain(self) -> None:
                return None

            def close(self) -> None:
                return None

            async def wait_closed(self) -> None:
                return None

        class Process:
            def __init__(self) -> None:
                self.stdin = Stdin()
                self.stdout = asyncio.StreamReader()
                self.stderr = asyncio.StreamReader()
                self.stdout.feed_eof()
                self.stderr.feed_eof()
                self.returncode = None

            async def wait(self) -> int:
                self.returncode = 0
                return 0

        async def scenario() -> tuple[tuple[object, ...], bytearray]:
            process = Process()
            spawn = AsyncMock(return_value=process)
            with patch(
                "tgcloud.storage.rclone.asyncio.create_subprocess_exec",
                new=spawn,
            ):
                stream = await client.open_upload_stream("large.bin", 7)
                await stream.write(b"123")
                await stream.write(b"4567")
                await stream.finish()
            return spawn.await_args.args, process.stdin.data

        arguments, data = asyncio.run(scenario())
        self.assertIn("rcat", arguments)
        self.assertIn("cd2:Telegram/large.bin", arguments)
        size_index = arguments.index("--size")
        self.assertEqual(arguments[size_index + 1], "7")
        self.assertEqual(arguments[arguments.index("--retries") + 1], "1")
        self.assertEqual(arguments[arguments.index("--low-level-retries") + 1], "5")
        self.assertEqual(data, b"1234567")


class DestinationVerificationTests(unittest.TestCase):
    class FakeRclone:
        def __init__(self, *, wrong_size: bool = False):
            self.files: dict[str, bytes] = {}
            self.authenticated = False
            self.prepared = False
            self.wrong_size = wrong_size
            self.removed: list[str] = []

        async def verify_authentication(self) -> None:
            self.authenticated = True

        async def prepare_destination(self) -> None:
            self.prepared = True

        async def upload(self, local_path: Path, remote_path: str) -> None:
            self.files[remote_path] = local_path.read_bytes()

        async def remote_size(self, remote_path: str) -> int:
            size = len(self.files[remote_path])
            return size - 1 if self.wrong_size else size

        async def move(self, source: str, destination: str) -> None:
            self.files[destination] = self.files.pop(source)

        async def remove(self, remote_path: str) -> None:
            self.removed.append(remote_path)
            self.files.pop(remote_path, None)

        async def exists(self, remote_path: str) -> bool:
            return remote_path in self.files

    def test_real_destination_verification_writes_moves_checks_and_cleans(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            settings = SimpleNamespace(data_dir=Path(temp))
            client = self.FakeRclone()
            reports: list[str] = []
            remote_path = asyncio.run(
                verify_destination(settings, client, reports.append)  # type: ignore[arg-type]
            )
            self.assertTrue(client.authenticated)
            self.assertTrue(client.prepared)
            self.assertTrue(remote_path.endswith(".ok"))
            self.assertEqual(client.files, {})
            self.assertEqual(client.removed, [remote_path])
            self.assertEqual(list(Path(temp).iterdir()), [])
            for marker in (
                "TGCLOUD_WEBDAV=OK",
                "TGCLOUD_UPLOAD=OK",
                "TGCLOUD_RENAME=OK",
                "TGCLOUD_DELETE=OK",
            ):
                self.assertIn(marker, reports)
            self.assertTrue(all(marker.startswith("TGCLOUD_") for marker in reports))

    def test_destination_verification_rejects_invalid_backend_before_any_io(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            for backend in ("unsupported", "unknown", "", None):
                settings = SimpleNamespace(data_dir=Path(temp), storage_backend=backend)
                client = self.FakeRclone()
                with self.subTest(backend=backend), self.assertRaises(ValueError):
                    asyncio.run(verify_destination(settings, client))
                self.assertFalse(client.authenticated)
                self.assertFalse(client.prepared)
                self.assertEqual(client.files, {})
                self.assertEqual(client.removed, [])
                self.assertEqual(list(Path(temp).iterdir()), [])

    def test_real_destination_verification_fails_closed_and_cleans(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            settings = SimpleNamespace(data_dir=Path(temp))
            client = self.FakeRclone(wrong_size=True)
            with self.assertRaisesRegex(RuntimeError, "大小错误"):
                asyncio.run(
                    verify_destination(settings, client)  # type: ignore[arg-type]
                )
            self.assertEqual(client.files, {})
            self.assertTrue(any(path.endswith(".uploading") for path in client.removed))
            self.assertEqual(list(Path(temp).iterdir()), [])

    def test_destination_verification_reports_auth_failure_before_listing(
        self,
    ) -> None:
        class AuthenticationFailure(self.FakeRclone):
            async def verify_authentication(self) -> None:
                raise RcloneError("401 Unauthorized")

        with tempfile.TemporaryDirectory() as temp:
            settings = SimpleNamespace(data_dir=Path(temp))
            client = AuthenticationFailure()
            report: list[str] = []
            with self.assertRaises(DestinationVerificationError) as raised:
                asyncio.run(
                    verify_destination(  # type: ignore[arg-type]
                        settings, client, report.append
                    )
                )
            self.assertEqual(raised.exception.stage, "AUTH")
            self.assertEqual(report, [])
            self.assertFalse(client.prepared)
            self.assertEqual(client.removed, [])
            self.assertEqual(list(Path(temp).iterdir()), [])

    def test_destination_verification_does_not_cleanup_uncreated_remote_files(
        self,
    ) -> None:
        class ListingFailure(self.FakeRclone):
            async def prepare_destination(self) -> None:
                raise RcloneError("429 Too Many Requests")

        with tempfile.TemporaryDirectory() as temp:
            settings = SimpleNamespace(data_dir=Path(temp))
            client = ListingFailure()
            report: list[str] = []
            with self.assertRaises(DestinationVerificationError) as raised:
                asyncio.run(
                    verify_destination(  # type: ignore[arg-type]
                        settings, client, report.append
                    )
                )
            self.assertEqual(raised.exception.stage, "LIST")
            self.assertEqual(report, ["TGCLOUD_WEBDAV_AUTH=OK"])
            self.assertEqual(client.removed, [])
            self.assertEqual(list(Path(temp).iterdir()), [])


class FlatDestinationTests(unittest.TestCase):
    class FakeRclone:
        def __init__(self, existing: set[str]):
            self.existing = existing

        async def exists(self, remote_path: str) -> bool:
            return remote_path in self.existing

    def service(self, existing: set[str]) -> TransferService:
        service = TransferService.__new__(TransferService)
        service.rclone = self.FakeRclone(existing)  # type: ignore[assignment]
        service.db = SimpleNamespace(get=lambda _: {"target_directory": ""})
        service.settings = SimpleNamespace(cd2_target="")
        return service

    def test_new_file_is_saved_directly_in_configured_target(self) -> None:
        service = self.service(set())
        remote = asyncio.run(
            service._choose_remote_final("video.mp4", task_id=7)
        )
        self.assertEqual(remote, "video.mp4")

    def test_duplicate_name_gets_task_suffix_without_date_folders(self) -> None:
        service = self.service({"video.mp4"})
        remote = asyncio.run(
            service._choose_remote_final("video.mp4", task_id=7)
        )
        self.assertEqual(remote, "video (task-7).mp4")

    def test_repeated_duplicate_gets_incremented_suffix(self) -> None:
        service = self.service({"video.mp4", "video (task-7).mp4"})
        remote = asyncio.run(
            service._choose_remote_final("video.mp4", task_id=7)
        )
        self.assertEqual(remote, "video (task-7-2).mp4")


class UploadRecoveryTests(unittest.TestCase):
    class FakeDB:
        def __init__(self, task: dict[str, object]):
            self.task = task

        def get(self, _: int) -> dict[str, object]:
            return dict(self.task)

        def update(self, _: int, **fields: object) -> None:
            self.task.update(fields)

        def transition(self, _: int, new_state: str, **fields: object) -> None:
            self.task.update(state=new_state, **fields)

    @staticmethod
    def service(task: dict[str, object]) -> TransferService:
        service = TransferService.__new__(TransferService)
        # Production task rows always include immutable sender ownership.
        task.setdefault("sender_id", 123)
        service.settings = SimpleNamespace(max_retries=1)
        service.db = UploadRecoveryTests.FakeDB(task)  # type: ignore[assignment]
        service.db.staging_name = lambda task_id, name: f".uploading-{task_id}-{name}"
        service._finalize_lock = asyncio.Lock()
        service.recent_upload_errors = deque(maxlen=50)
        service.log = Mock()

        async def notify(_: str) -> None:
            return None

        service._notify = notify  # type: ignore[method-assign]
        return service

    def test_truncated_file_is_removed_and_automatically_requeued(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            local = Path(temp) / "1-video.mp4"
            local.write_bytes(b"123")
            task: dict[str, object] = {
                "id": 1,
                "file_name": "video.mp4",
                "file_size": 4,
                "local_path": str(local),
                "remote_path": None,
                "upload_retries": 0,
            }
            service = self.service(task)
            asyncio.run(service._upload_one(1))
            self.assertFalse(local.exists())
            self.assertEqual(service.db.task["state"], "queued")
            self.assertIn("自动重新排队", str(service.db.task["wait_reason"]))

    def test_completed_remote_move_is_resumed_without_reupload(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            local = Path(temp) / "1-video.mp4"
            local.write_bytes(b"1234")
            task: dict[str, object] = {
                "id": 1,
                "file_name": "video.mp4",
                "file_size": 4,
                "local_path": str(local),
                "remote_path": "video.mp4",
                "upload_retries": 0,
            }
            service = self.service(task)

            class FakeRclone:
                async def exists(self, _: str) -> bool:
                    return True

                async def remote_size(self, _: str) -> int:
                    return 4

                async def upload(self, *_: object) -> None:
                    raise AssertionError("不应重新上传")

                async def remove(self, _: str) -> None:
                    return None

            service.rclone = FakeRclone()  # type: ignore[assignment]
            asyncio.run(service._upload_one(1))
            self.assertFalse(local.exists())
            self.assertEqual(service.db.task["state"], "completed")
            self.assertEqual(service.db.task["remote_path"], "video.mp4")

    def test_restart_after_local_delete_finishes_cleanup_without_reupload(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as temp:
            missing_local = Path(temp) / "already-deleted.mp4"
            task: dict[str, object] = {
                "id": 1,
                "state": "cleanup_pending",
                "file_name": "video.mp4",
                "file_size": 4,
                "local_path": str(missing_local),
                "remote_path": "video.mp4",
                "upload_retries": 0,
            }
            service = self.service(task)

            class FakeRclone:
                async def exists(self, _: str) -> bool:
                    return True

                async def remote_size(self, _: str) -> int:
                    return 4

                async def upload(self, *_: object) -> None:
                    raise AssertionError("不应重新上传")

            service.rclone = FakeRclone()  # type: ignore[assignment]
            asyncio.run(service._upload_one(1))
            self.assertEqual(service.db.task["state"], "completed")
            self.assertIsNone(service.db.task["local_path"])

    def test_local_cleanup_failure_is_persisted_and_automatically_retryable(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as temp:
            local = Path(temp) / "1-video.mp4"
            local.write_bytes(b"1234")
            task: dict[str, object] = {
                "id": 1,
                "state": "finalizing",
                "file_name": "video.mp4",
                "file_size": 4,
                "local_path": str(local),
                "remote_path": "video.mp4",
                "upload_retries": 0,
            }
            service = self.service(task)
            with patch.object(Path, "unlink", side_effect=PermissionError("locked")):
                asyncio.run(
                    service._complete_cloud_receive(
                        1, task, local, "video.mp4"
                    )
                )
            self.assertEqual(service.db.task["state"], "cleanup_pending")
            self.assertIn("本地文件暂时无法清理", str(service.db.task["error"]))
            self.assertGreater(float(service.db.task["next_retry_at"]), 0)

    def test_failed_upload_preserves_uncertain_remote_temporary_file(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            local = Path(temp) / "1-video.mp4"
            local.write_bytes(b"1234")
            task: dict[str, object] = {
                "id": 1,
                "file_name": "video.mp4",
                "file_size": 4,
                "local_path": str(local),
                "remote_path": None,
                "upload_retries": 0,
            }
            service = self.service(task)

            class FakeRclone:
                def __init__(self) -> None:
                    self.removed: list[str] = []

                async def upload(self, *_: object, **__: object) -> None:
                    raise RuntimeError("simulated upload failure")

                async def remove(self, remote: str) -> None:
                    self.removed.append(remote)

            fake = FakeRclone()
            service.rclone = fake  # type: ignore[assignment]
            asyncio.run(service._upload_one(1))
            self.assertEqual(service.db.task["state"], "upload_failed_retained")
            self.assertEqual(fake.removed, [])
            self.assertTrue(local.exists())



if __name__ == "__main__":
    unittest.main()
