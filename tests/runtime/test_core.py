from __future__ import annotations

# The tests insert the CloudDrive2 payload path before importing the shared app.
import os
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from tgcloud import __version__
from tgcloud.app import TransferService, setup_logging
from tgcloud.config import Settings
from tgcloud.deployment.profiles import CLOUDDRIVE2_PRODUCT, RELEASE_VERSION
from tgcloud.deployment.resources import (
    GIB,
    PROBE_BEGIN,
    PROBE_END,
    assess_storage_choice,
    build_probe_command,
    parse_probe_output,
    recommend_storage,
)
from tgcloud.domain.naming import safe_file_name
from tgcloud.storage.clouddrive2 import CloudDrive2Commit
from tgcloud.storage.policies import policy_for
from tgcloud.telegram.views import state_label

from ._core_support import PAYLOAD, encoded, sample_vps_resources


class VpsResourceRecommendationTests(unittest.TestCase):
    @staticmethod
    def probe_output() -> str:
        return "\n".join(
            (
                "unrelated login banner",
                PROBE_BEGIN,
                "PROBE_VERSION=2",
                "ARCHITECTURE=x86_64",
                "CPU_CORES=2",
                "MEMORY_TOTAL_KIB=4194304",
                "MEMORY_AVAILABLE_KIB=3145728",
                "SWAP_TOTAL_KIB=1048576",
                "FILESYSTEM_TYPE=ext2/ext3",
                f"STORAGE_TOTAL_BYTES={50 * GIB}",
                f"STORAGE_AVAILABLE_BYTES={42 * GIB}",
                "INODES_TOTAL=1000000",
                "INODES_AVAILABLE=900000",
                "INSTALL_PRESENT=0",
                "INSTALL_USED_KIB=0",
                "DOWNLOADS_USED_KIB=0",
                "BACKUPS_USED_KIB=0",
                "DOCKER_SAME_FILESYSTEM=1",
                "DOCKER_ROOT_DETECTED=1",
                f"DOCKER_STORAGE_TOTAL_BYTES={50 * GIB}",
                f"DOCKER_STORAGE_AVAILABLE_BYTES={42 * GIB}",
                "DOCKER_INODES_TOTAL=1000000",
                "DOCKER_INODES_AVAILABLE=900000",
                "FUSE_AVAILABLE=1",
                PROBE_END,
            )
        )

    def test_probe_output_is_strictly_parsed_between_markers(self) -> None:
        resources = parse_probe_output(self.probe_output())
        self.assertEqual(resources.cpu_cores, 2)
        self.assertEqual(resources.memory_total_bytes, 4 * GIB)
        self.assertEqual(resources.storage_available_bytes, 42 * GIB)
        self.assertEqual(resources.filesystem_type, "ext2/ext3")
        self.assertTrue(resources.docker_same_filesystem)
        self.assertTrue(resources.docker_root_detected)
        self.assertEqual(resources.docker_storage_available_bytes, 42 * GIB)

    def test_probe_rejects_foreign_boundaries_and_reads_current_output(self):
        foreign = self.probe_output().replace(PROBE_BEGIN, "UNRELATED_BEGIN").replace(PROBE_END, "UNRELATED_END")
        with self.assertRaises(ValueError):
            parse_probe_output(foreign)
        current = self.probe_output().replace("CPU_CORES=2", "CPU_CORES=4")
        self.assertEqual(parse_probe_output(foreign + "\n" + current).cpu_cores, 4)


    def test_probe_rejects_missing_or_duplicate_fields(self) -> None:
        with self.assertRaisesRegex(ValueError, "完整边界"):
            parse_probe_output("CPU_CORES=2")
        duplicate = self.probe_output().replace(
            "CPU_CORES=2", "CPU_CORES=2\nCPU_CORES=4"
        )
        with self.assertRaisesRegex(ValueError, "字段重复"):
            parse_probe_output(duplicate)

    def test_probe_command_accepts_only_safe_install_path(self) -> None:
        command = build_probe_command(
            "/opt/tgcloud",
            "/opt/tgcloud-backups",
        )
        self.assertIn(PROBE_BEGIN, command)
        self.assertIn("df -PB1", command)
        self.assertIn("timeout 5s du", command)
        self.assertIn("timeout 5s docker info", command)
        self.assertIn("/opt/tgcloud", command)
        self.assertIn("/opt/tgcloud-backups", command)
        with self.assertRaisesRegex(ValueError, "安装目录"):
            build_probe_command(
                "/opt/tgcloud;touch /tmp/pwned",
                "/opt/tgcloud-backups",
            )

    def test_small_vps_prefers_balanced_with_lower_disk_reserve(self) -> None:
        advice = recommend_storage(
            sample_vps_resources(total_gb=39, available_gb=30, memory_gb=2.4),
            managed_clouddrive=True,
        )
        self.assertEqual(advice.performance_profile, "保守")
        self.assertEqual(advice.preferred_key, "balanced")
        self.assertEqual(
            (advice.stream_first.budget_gb, advice.stream_first.reserve_gb),
            (6, 3),
        )
        self.assertTrue(advice.stream_first.safe)

    def test_standard_and_large_vps_prefer_balanced_profile(self) -> None:
        standard = recommend_storage(
            sample_vps_resources(), managed_clouddrive=True
        )
        self.assertEqual(standard.preferred_key, "balanced")
        self.assertEqual(
            (standard.balanced.budget_gb, standard.balanced.reserve_gb),
            (36, 3),
        )
        large = recommend_storage(
            sample_vps_resources(
                total_gb=100, available_gb=90, memory_gb=8, cpu_cores=4
            ),
            managed_clouddrive=True,
        )
        self.assertEqual(large.performance_profile, "批量")
        self.assertEqual(large.preferred_key, "balanced")
        self.assertEqual(
            (large.balanced.budget_gb, large.balanced.reserve_gb),
            (84, 3),
        )

    def test_insufficient_disk_has_no_applicable_plan(self) -> None:
        advice = recommend_storage(
            sample_vps_resources(total_gb=20, available_gb=7),
            managed_clouddrive=True,
        )
        self.assertIsNone(advice.preferred)
        self.assertFalse(advice.balanced.safe)
        self.assertFalse(advice.stream_first.safe)

    def test_deploy_assessment_rejects_unsafe_defaults_and_accepts_advice(self) -> None:
        resources = sample_vps_resources(
            total_gb=39, available_gb=30, memory_gb=2.4
        )
        unsafe = assess_storage_choice(
            resources,
            budget_gb=20,
            reserve_gb=20,
            managed_clouddrive=True,
        )
        self.assertFalse(unsafe.safe)
        advice = recommend_storage(resources, managed_clouddrive=True)
        safe = assess_storage_choice(
            resources,
            budget_gb=advice.stream_first.budget_gb,
            reserve_gb=advice.stream_first.reserve_gb,
            managed_clouddrive=True,
        )
        self.assertTrue(safe.safe)

    def test_existing_downloads_are_not_counted_twice_during_upgrade(self) -> None:
        resources = sample_vps_resources(
            total_gb=40,
            available_gb=20,
            install_present=True,
            memory_gb=1,
            downloads_gb=15,
        )
        advice = recommend_storage(resources, managed_clouddrive=True)
        self.assertEqual(advice.balanced.budget_gb, 15)
        self.assertTrue(advice.balanced.safe)
        assessment = assess_storage_choice(
            resources,
            budget_gb=15,
            reserve_gb=8,
            managed_clouddrive=True,
        )
        self.assertTrue(assessment.safe)
        self.assertEqual(assessment.required_available_gb, 11)

    def test_managed_clouddrive_requires_memory_fuse_and_inodes(self) -> None:
        resources_without_fuse = sample_vps_resources(fuse_available=False)
        advice = recommend_storage(
            resources_without_fuse, managed_clouddrive=True
        )
        self.assertIsNone(advice.preferred)
        self.assertFalse(advice.balanced.safe)
        self.assertIn("/dev/fuse", advice.balanced.reason)
        no_fuse = assess_storage_choice(
            resources_without_fuse,
            budget_gb=15,
            reserve_gb=10,
            managed_clouddrive=True,
        )
        self.assertFalse(no_fuse.safe)
        self.assertIn("/dev/fuse", no_fuse.reason)
        low_memory = assess_storage_choice(
            sample_vps_resources(memory_gb=0.8),
            budget_gb=4,
            reserve_gb=8,
            managed_clouddrive=False,
        )
        self.assertFalse(low_memory.safe)
        low_inodes = assess_storage_choice(
            sample_vps_resources(inodes_available=100),
            budget_gb=15,
            reserve_gb=10,
            managed_clouddrive=True,
        )
        self.assertFalse(low_inodes.safe)
        self.assertIn("inode", low_inodes.reason)

    def test_deploy_assessment_keeps_remote_installer_eight_gb_floor(self) -> None:
        assessment = assess_storage_choice(
            sample_vps_resources(
                total_gb=20,
                available_gb=7,
                install_present=True,
            ),
            budget_gb=1,
            reserve_gb=1,
            managed_clouddrive=False,
        )
        self.assertFalse(assessment.safe)
        self.assertEqual(assessment.required_available_gb, 8)

    def test_separate_docker_filesystem_is_checked_independently(self) -> None:
        resources = sample_vps_resources(
            docker_same_filesystem=False,
            docker_available_gb=5,
        )
        advice = recommend_storage(resources, managed_clouddrive=True)
        self.assertIsNone(advice.preferred)
        self.assertIn("Docker 数据文件系统至少需要 6GB", advice.balanced.reason)
        assessment = assess_storage_choice(
            resources,
            budget_gb=15,
            reserve_gb=10,
            managed_clouddrive=True,
        )
        self.assertFalse(assessment.safe)
        healthy = sample_vps_resources(
            docker_same_filesystem=False,
            docker_available_gb=8,
        )
        self.assertTrue(
            assess_storage_choice(
                healthy,
                budget_gb=15,
                reserve_gb=10,
                managed_clouddrive=True,
            ).safe
        )

    def test_separate_docker_filesystem_inode_pressure_blocks_plan(self) -> None:
        resources = sample_vps_resources(
            docker_same_filesystem=False,
            docker_available_gb=8,
            docker_inodes_available=100,
        )
        advice = recommend_storage(resources, managed_clouddrive=True)
        self.assertIsNone(advice.preferred)
        self.assertIn("Docker 数据文件系统可用 inode", advice.balanced.reason)


class FileNameSafetyTests(unittest.TestCase):
    def test_long_utf8_name_stays_below_filesystem_byte_limit(self) -> None:
        result = safe_file_name("测试视频" * 80 + ".mp4", "fallback.bin")
        self.assertLessEqual(len(result.encode("utf-8")), 180)
        self.assertTrue(result.endswith(".mp4"))
        self.assertFalse(result.encode("utf-8").endswith(b"\xef\xbf\xbd"))


class StatusTextTests(unittest.TestCase):
    def test_queue_and_completed_states_are_user_facing_chinese(self) -> None:
        self.assertEqual(state_label("queued"), "在排队")
        self.assertEqual(
            state_label("completed"),
            "Bot 传输已完成（CloudDrive2 已接收）",
        )
        self.assertEqual(
            state_label("confirmed"),
            "Bot 传输已完成（CloudDrive2 已接收）",
        )
        self.assertNotIn("正在上传", state_label("completed"))
        self.assertNotIn("后台处理中", state_label("completed"))


class SettingsTests(unittest.TestCase):
    @staticmethod
    def environment() -> dict[str, str]:
        return {
            "TELEGRAM_API_ID": "12345",
            "TELEGRAM_API_HASH_B64": encoded("a" * 32),
            "BOT_TOKEN_B64": encoded("12345:abcdefghijklmnopqrstuvwxyz"),
            "ALLOWED_USER_ID": "987654321",
            "CD2_WEBDAV_URL_B64": encoded("http://clouddrive2:19798/dav"),
            "CD2_WEBDAV_USERNAME_B64": encoded("synthetic-user"),
            "CD2_WEBDAV_PASSWORD_B64": encoded("synthetic-password"),
            "CD2_TARGET_PATH_B64": encoded("legacy-target"),
        }

    def test_only_cloud_drive_backend_and_remote_are_accepted(self) -> None:
        for key in ("TGCLOUD_STORAGE_BACKEND",):
            for value in ("unsupported", "cd2", "CloudDrive2", "", "unknown", "clouddrive2;bad"):
                with self.subTest(key=key, backend=value), \
                        patch.dict(os.environ, self.environment() | {key: value}, clear=True), \
                        self.assertRaisesRegex(RuntimeError, "clouddrive2"):
                    Settings.from_env(create_directories=False)
        for key in ("TGCLOUD_RCLONE_REMOTE_NAME",):
            for value in ("unsupported", "", "cd2;bad"):
                with self.subTest(key=key, remote=value), \
                        patch.dict(os.environ, self.environment() | {key: value}, clear=True), \
                        self.assertRaisesRegex(RuntimeError, "存储后端不匹配"):
                    Settings.from_env(create_directories=False)

    def test_backend_defaults_and_explicit_tgcloud_namespace(self):
        for extra in ({}, {"TGCLOUD_STORAGE_BACKEND": "clouddrive2", "TGCLOUD_RCLONE_REMOTE_NAME": "cd2"},
                      {"UNRELATED_STORAGE_BACKEND": "other", "UNRELATED_REMOTE_NAME": "other"}):
            with self.subTest(keys=tuple(extra)), patch.dict(os.environ, self.environment() | extra, clear=True):
                settings = Settings.from_env(create_directories=False)
            self.assertEqual(settings.storage_backend, "clouddrive2")
            self.assertEqual(settings.destination_label, "CloudDrive2")
            self.assertEqual(settings.rclone_remote_name, "cd2")
        with patch.dict(os.environ, self.environment() | {"TGCLOUD_STORAGE_BACKEND": "other"}, clear=True), self.assertRaises(RuntimeError):
            Settings.from_env(create_directories=False)

    def test_neutral_webdav_keys_prefer_current_nonempty_values_then_legacy(self) -> None:
        env = self.environment() | {
            "WEBDAV_URL_B64": encoded("http://127.0.0.1:19798/dav/"),
            "WEBDAV_USERNAME_B64": encoded("current-user"),
            "WEBDAV_PASSWORD_B64": encoded("current-password"),
            "WEBDAV_TARGET_PATH_B64": encoded("current-target"),
        }
        with patch.dict(os.environ, env, clear=True):
            settings = Settings.from_env(create_directories=False)
        self.assertEqual((settings.cd2_url, settings.cd2_user, settings.cd2_password, settings.cd2_target),
                         ("http://127.0.0.1:19798/dav/", "current-user", "current-password", "current-target"))
        with patch.dict(os.environ, env | dict.fromkeys((
                "WEBDAV_URL_B64", "WEBDAV_USERNAME_B64", "WEBDAV_PASSWORD_B64", "WEBDAV_TARGET_PATH_B64"), ""), clear=True):
            legacy = Settings.from_env(create_directories=False)
        self.assertEqual((legacy.cd2_user, legacy.cd2_password, legacy.cd2_target),
                         ("synthetic-user", "synthetic-password", "legacy-target"))
        with patch.dict(os.environ, env | {"WEBDAV_PASSWORD_B64": "not-base64"}, clear=True), \
                self.assertRaisesRegex(RuntimeError, "WEBDAV_PASSWORD_B64"):
            Settings.from_env(create_directories=False)

    def test_policy_only_accepts_cloud_drive_or_missing_legacy_attribute(self) -> None:
        self.assertIsInstance(policy_for(SimpleNamespace()), CloudDrive2Commit)
        self.assertIsInstance(policy_for(SimpleNamespace(storage_backend="clouddrive2")), CloudDrive2Commit)
        for backend in ("unsupported", "unknown", "cd2", "", None, False):
            with self.subTest(backend=backend), self.assertRaises(ValueError):
                policy_for(SimpleNamespace(storage_backend=backend))

    def test_settings_decode_and_create_directories(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            env = {
                "TELEGRAM_API_ID": "12345",
                "TELEGRAM_API_HASH_B64": encoded("a" * 32),
                "BOT_TOKEN_B64": encoded("12345:abcdefghijklmnopqrstuvwxyz"),
                "ALLOWED_USER_ID": "987654321",
                "CD2_WEBDAV_URL_B64": encoded("http://clouddrive2:19798/dav"),
                "CD2_WEBDAV_USERNAME_B64": encoded("user@example.com"),
                "CD2_WEBDAV_PASSWORD_B64": encoded("secret"),
                "CD2_TARGET_PATH_B64": encoded("115/Telegram"),
                "DATA_DIR": str(root / "data"),
                "DOWNLOAD_DIR": str(root / "downloads"),
                "LOG_DIR": str(root / "logs"),
                "RCLONE_CONFIG_PATH": str(root / "config" / "rclone.conf"),
            }
            with patch.dict(os.environ, env, clear=True):
                settings = Settings.from_env()
            self.assertEqual(settings.api_hash, "a" * 32)
            self.assertEqual(settings.cd2_target, "115/Telegram")
            self.assertEqual(settings.local_budget_bytes, 20 * 1024**3)
            self.assertEqual(settings.min_free_disk_bytes, 8 * 1024**3)
            with patch.dict(
                os.environ,
                env | {"LOCAL_TEMP_BUDGET_GB": "12", "MIN_FREE_DISK_GB": "9"},
                clear=True,
            ):
                custom = Settings.from_env(create_directories=False)
            self.assertEqual(custom.local_budget_bytes, 12 * 1024**3)
            self.assertEqual(custom.min_free_disk_bytes, 9 * 1024**3)
            self.assertTrue(settings.download_dir.is_dir())
            self.assertTrue(settings.rclone_config_path.parent.is_dir())

    def test_blank_target_means_webdav_root(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            env = {
                "TELEGRAM_API_ID": "12345",
                "TELEGRAM_API_HASH_B64": encoded("a" * 32),
                "BOT_TOKEN_B64": encoded("12345:abcdefghijklmnopqrstuvwxyz"),
                "ALLOWED_USER_ID": "987654321",
                "CD2_WEBDAV_URL_B64": encoded(CLOUDDRIVE2_PRODUCT.webdav_url),
                "CD2_WEBDAV_USERNAME_B64": encoded("user"),
                "CD2_WEBDAV_PASSWORD_B64": encoded("secret"),
                "CD2_TARGET_PATH_B64": "",
                "DATA_DIR": str(root / "data"),
                "DOWNLOAD_DIR": str(root / "downloads"),
                "LOG_DIR": str(root / "logs"),
                "RCLONE_CONFIG_PATH": str(root / "config" / "rclone.conf"),
            }
            with patch.dict(os.environ, env, clear=True):
                settings = Settings.from_env()
            self.assertEqual(settings.cd2_target, "")

    def test_non_finite_budget_is_rejected_even_if_env_is_edited_manually(
        self,
    ) -> None:
        env = {
            "TELEGRAM_API_ID": "12345",
            "TELEGRAM_API_HASH_B64": encoded("a" * 32),
            "BOT_TOKEN_B64": encoded("12345:abcdefghijklmnopqrstuvwxyz"),
            "ALLOWED_USER_ID": "987654321",
            "CD2_WEBDAV_URL_B64": encoded("http://clouddrive2:19798/dav"),
            "CD2_WEBDAV_USERNAME_B64": encoded("user"),
            "CD2_WEBDAV_PASSWORD_B64": encoded("secret"),
            "CD2_TARGET_PATH_B64": encoded("115/Telegram"),
            "LOCAL_TEMP_BUDGET_GB": "nan",
        }
        with (
            patch.dict(os.environ, env, clear=True),
            self.assertRaisesRegex(RuntimeError, "有限数字"),
        ):
            Settings.from_env()


class PayloadTests(unittest.TestCase):
    def test_active_container_namespace_and_code_read_permissions(self) -> None:
        dockerfile = (PAYLOAD / "Dockerfile").read_text(encoding="utf-8")
        self.assertIn("PYTHONPATH=/opt/tgcloud", dockerfile)
        self.assertIn("WORKDIR /opt/tgcloud", dockerfile)
        self.assertIn("groupadd --system --gid 10001 tgcloud", dockerfile)
        self.assertIn("--shell /usr/sbin/nologin tgcloud", dockerfile)
        self.assertNotIn("unrelated", dockerfile)
        self.assertLess(dockerfile.index("COPY app ./app"), dockerfile.index("RUN chmod -R a+rX app"))
        self.assertLess(dockerfile.index("RUN chmod -R a+rX app"), dockerfile.index("USER 10001:10001"))
        self.assertNotIn("chmod -R 777", dockerfile)

    def test_runtime_logger_is_tgcloud_and_persistent_paths_are_unchanged(self) -> None:
        settings = SimpleNamespace(allowed_user_id=123,
            log_dir=Mock(), data_dir=Path("/data"), download_dir=Path("/downloads"),
            rclone_config_path=Path("/config/rclone/rclone.conf"),
            api_id=123456, api_hash="FAKE_LOCAL_TEST_API_HASH",
        )
        with patch("tgcloud.app.setup_logging"), patch("tgcloud.transfer.service.logging.getLogger") as get_logger, \
                patch("tgcloud.app.TaskDB") as database, patch("tgcloud.telegram.client.TelegramClient") as telegram, \
                patch("tgcloud.telegram.client.private_sqlite"), \
                patch("tgcloud.app.RcloneClient"), patch("tgcloud.app.ResourceMonitor"), \
                patch("tgcloud.transfer.service.AdaptiveWindow"), patch.object(TransferService, "_register_handlers"):
            TransferService(settings)
        get_logger.assert_called_once_with("tgcloud")
        database.assert_called_once_with(Path("/data/tgcloud.db").absolute())
        self.assertEqual(telegram.call_args.args[0], str(Path("/data/bot")))

    def test_new_log_name_does_not_rename_or_delete_old_logs(self) -> None:
        with tempfile.TemporaryDirectory() as private:
            directory = Path(private)
            legacy = directory / "unrelated.log"
            legacy.write_text("retained old log", encoding="utf-8")
            with patch("tgcloud.transfer.service.logging.getLogger"), patch("tgcloud.logging_setup.RotatingFileHandler") as handler:
                setup_logging(SimpleNamespace(log_dir=directory))
            self.assertEqual(handler.call_args.args[0], directory / "tgcloud.log")
            self.assertEqual(legacy.read_text(encoding="utf-8"), "retained old log")

    def test_script_and_server_versions_match(self) -> None:
        self.assertRegex(RELEASE_VERSION, r"^[0-9]+\.[0-9]+\.[0-9]+$")
        self.assertEqual(__version__, RELEASE_VERSION)

    def test_required_payload_files_exist(self) -> None:
        for relative in (
            "Dockerfile",
            ".dockerignore",
            "LICENSE",
            "docker-compose.yml",
            "remote_install.sh",
            "repair_clouddrive_network.sh",
            "manage.sh",
            "backup_retention.sh",
            "app/main.py",
            "app/tgcloud/telegram/commands.py",
            "app/tgcloud/domain/ports.py",
            "app/tgcloud/domain/states.py",
            "app/deployment_check.py",
            "app/backup_database.py",
            "app/tgcloud/persistence/sqlite.py",
            "app/tgcloud/domain/naming.py",
            "app/tgcloud/monitoring/resources.py",
            "app/tgcloud/storage/rclone.py",
            "app/verify_destination.py",
        ):
            self.assertTrue((PAYLOAD / relative).is_file(), relative)


    def test_container_images_are_pinned_and_redeploy_does_not_pull_latest(self) -> None:
        compose = (PAYLOAD / "docker-compose.yml").read_text(encoding="utf-8")
        dockerfile = (PAYLOAD / "Dockerfile").read_text(encoding="utf-8")
        remote_install = (PAYLOAD / "remote_install.sh").read_text(encoding="utf-8")
        manage = (PAYLOAD / "manage.sh").read_text(encoding="utf-8")
        self.assertRegex(
            compose,
            r"cloudnas/clouddrive2@sha256:[0-9a-f]{64}",
        )
        self.assertNotIn("cloudnas/clouddrive2:latest", compose)
        self.assertRegex(
            dockerfile.splitlines()[0],
            r"^FROM python:3\.12-slim-trixie@sha256:[0-9a-f]{64}$",
        )
        self.assertNotIn("build --pull", remote_install)
        self.assertNotIn("build --pull", manage)
        self.assertNotIn("get.docker.com", remote_install)
        self.assertIn("https://download.docker.com/linux/", remote_install)

    def test_managed_clouddrive_reuse_keeps_network_and_destination_checks(self):
        remote = (PAYLOAD / "remote_install.sh").read_text(encoding="utf-8")
        repair = (PAYLOAD / "repair_clouddrive_network.sh").read_text(encoding="utf-8")
        self.assertIn("com.docker.compose.project.working_dir", remote)
        self.assertIn("com.docker.compose.project.working_dir", repair)
        self.assertLess(repair.index("com.docker.compose.project.working_dir"), repair.index('docker network create'))
        self.assertNotIn("mapfile -t CD2_MATCHES", remote + repair)
        for value in ('{{.HostConfig.NetworkMode}}', 'CD2_ENDPOINT_HOST="127.0.0.1"',
                      'docker network connect --alias "$CD2_MANAGED_CONTAINER"',
                      'socket.create_connection((h,19798),5)', 'python -m app.verify_destination', 'TGCLOUD_REPAIR=SUCCESS'):
            self.assertIn(value, repair)
        self.assertIn("remove_program_files", remote)

    def test_bot_container_is_non_root_and_restricted(self) -> None:
        compose = (PAYLOAD / "docker-compose.yml").read_text(encoding="utf-8")
        dockerfile = (PAYLOAD / "Dockerfile").read_text(encoding="utf-8")
        remote_install = (PAYLOAD / "remote_install.sh").read_text(encoding="utf-8")
        self.assertIn('user: "10001:10001"', compose)
        self.assertIn("cap_drop:", compose)
        self.assertIn("no-new-privileges:true", compose)
        self.assertIn("read_only: true", compose)
        self.assertIn("USER 10001:10001", dockerfile)
        self.assertIn("chown -R 10001:10001", remote_install)
        self.assertIn("umask 077", remote_install)
        self.assertIn('BACKUP_DIR="/opt/tgcloud-backups"', remote_install)
        self.assertIn('install -d -m 700 "$BACKUP_DIR"', remote_install)

    def test_gateway_hooks_target_current_names_and_reject_foreign_ownership(self):
        remote = (PAYLOAD / "remote_install.sh").read_text(encoding="utf-8")
        repair = (PAYLOAD / "repair_clouddrive_network.sh").read_text(encoding="utf-8")
        for script in (remote, repair):
            self.assertIn("com.docker.compose.project.working_dir", script)
            self.assertIn("tgcloud-clouddrive2", script)
            self.assertIn("固定端口 19798 被其他容器占用", script)
        self.assertNotIn("mapfile -t CD2_MATCHES", remote + repair)


    def test_docker_build_context_excludes_secrets_and_runtime_data(self) -> None:
        dockerignore = (PAYLOAD / ".dockerignore").read_text(encoding="utf-8")
        self.assertEqual(
            dockerignore.splitlines(),
            ["*", "!Dockerfile", "!requirements.txt", "!LICENSE", "!app/", "!app/**"],
        )
        self.assertNotIn("!.env", dockerignore)
        self.assertNotIn("!downloads", dockerignore)
        self.assertNotIn("!clouddrive", dockerignore)

    def test_remote_installer_defends_install_path_even_without_gui(self) -> None:
        remote_install = (PAYLOAD / "remote_install.sh").read_text(encoding="utf-8")
        self.assertIn(
            "^/opt/[A-Za-z0-9._-]+(/[A-Za-z0-9._-]+)*$",
            remote_install,
        )
        self.assertIn("安装目录不能包含 . 或 .. 路径段", remote_install)
        self.assertIn('df -Pk -- "$INSTALL_PROBE_PATH"', remote_install)



if __name__ == "__main__":
    unittest.main()
