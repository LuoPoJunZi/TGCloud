"""Offline first-install advice and pre-write disk guard regressions."""
from __future__ import annotations

import shlex
import subprocess
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path
from unittest.mock import Mock, patch

import tgcloud.deployment.instances as tgdep_instances
import tgcloud.deployment.preflight as tgdep_preflight
import tgcloud.deployment.ui.terminal as tgdep_terminal
from tests.fixtures.shell import BASH, bash_path
from tgcloud.deployment.host import SafeLog
from tgcloud.deployment.profiles import PRODUCTS
from tgcloud.deployment.resources import (
    DEFAULT_MEMORY_LIMITS_MB,
    GIB,
    LOW_MEMORY_LIMITS_MB,
    UPGRADE_CONFIG_BACKUP_BUFFER_BYTES,
    VpsResources,
    assess_storage_choice,
    build_probe_command,
    is_small_disk_config,
    parse_probe_output,
    recommend_storage,
    recommended_memory_limits_mb,
)


def resources(**changes):
    return replace(VpsResources(
        architecture="x86_64", cpu_cores=2,
        memory_total_bytes=4 * GIB, memory_available_bytes=3 * GIB,
        swap_total_bytes=GIB, filesystem_type="ext4",
        storage_total_bytes=39 * GIB, storage_available_bytes=36 * GIB,
        inodes_total=100000, inodes_available=90000,
        install_present=False, install_used_bytes=0, downloads_used_bytes=0,
        backups_used_bytes=0, docker_same_filesystem=True, docker_root_detected=True,
        docker_storage_total_bytes=39 * GIB, docker_storage_available_bytes=36 * GIB,
        docker_inodes_total=100000, docker_inodes_available=90000,
        fuse_available=True,
    ), **changes)


class StorageWizardTests(unittest.TestCase):
    def setUp(self):
        self.product = PRODUCTS["clouddrive2"]
        self.instance = tgdep_instances.Instance(self.product, Path(self.product.install_dir), False)
        self.messages = []
        self.log = SafeLog(self.messages.append)
        self.ui = Mock()
        self.ui.ask.side_effect = lambda prompt, **kwargs: kwargs["default"]

    def choose(self, sample):
        with patch.object(tgdep_preflight, "probe_resources", return_value=sample):
            return tgdep_preflight.choose_storage(self.instance, Mock(), self.log, self.ui)

    def test_low_resource_default_budget_scales_with_free_space(self):
        for free, budget, option in ((8, 2, "1"), (10, 4, "2"), (15, 9, "2"), (18, 12, "2")):
            with self.subTest(free=free):
                sample = resources(
                    cpu_cores=1, memory_total_bytes=GIB, memory_available_bytes=GIB // 2,
                    storage_total_bytes=20 * GIB, storage_available_bytes=free * GIB,
                    docker_storage_total_bytes=20 * GIB, docker_storage_available_bytes=free * GIB,
                )
                self.assertEqual(self.choose(sample), (str(budget), "3"))
                self.assertEqual(self.ui.ask.call_args.kwargs["default"], option)

    def test_default_stream_first_accepts_eight_gib_and_rejects_less(self):
        sample = resources(cpu_cores=1, memory_total_bytes=GIB, memory_available_bytes=GIB // 2,
                           storage_total_bytes=20 * GIB, storage_available_bytes=8 * GIB,
                           docker_storage_total_bytes=20 * GIB, docker_storage_available_bytes=8 * GIB)
        self.assertEqual(self.choose(sample), ("2", "3"))
        self.assertEqual(self.ui.ask.call_args.kwargs["default"], "1")

        self.ui.ask.side_effect = ["1"]
        self.ui.confirm.return_value = False
        with self.assertRaisesRegex(ValueError, "未写入配置"):
            self.choose(replace(sample, storage_available_bytes=8 * GIB - 1024**2))
        self.assertTrue(any("当前配置至少需要 8.0GB" in message for message in self.messages))

    def test_large_disk_prefers_balanced(self):
        self.assertEqual(self.choose(resources(storage_total_bytes=200 * GIB, storage_available_bytes=180 * GIB)), ("174", "3"))
        self.assertEqual(self.ui.ask.call_args.kwargs["default"], "2")

    def test_recommendations_scale_with_measured_capacity_and_free_space(self):
        cases = ((12, 10, 2, 4, 3), (40, 35, 7, 29, 3),
                 (100, 90, 21, 84, 3), (200, 180, 43, 174, 3), (500, 450, 111, 444, 3))
        for total, free, stream, balanced, reserve in cases:
            with self.subTest(total=total, free=free):
                advice = recommend_storage(resources(storage_total_bytes=total * GIB,
                    storage_available_bytes=free * GIB), **tgdep_preflight.storage_options(self.product))
                self.assertEqual((advice.stream_first.budget_gb, advice.balanced.budget_gb,
                                  advice.balanced.reserve_gb), (stream, balanced, reserve))
                self.assertTrue(advice.stream_first.safe)
                self.assertTrue(advice.balanced.safe)
        less_free = recommend_storage(resources(storage_total_bytes=200 * GIB,
            storage_available_bytes=90 * GIB), **tgdep_preflight.storage_options(self.product))
        self.assertEqual((less_free.stream_first.budget_gb, less_free.balanced.budget_gb), (21, 84))

    def test_cpu_or_live_memory_pressure_keeps_balanced_default(self):
        large = resources(storage_total_bytes=200 * GIB, storage_available_bytes=180 * GIB)
        self.assertEqual(self.choose(large), ("174", "3"))
        for sample in (replace(large, cpu_cores=1), replace(large, memory_available_bytes=GIB // 2)):
            with self.subTest(sample=sample):
                self.assertEqual(self.choose(sample), ("174", "3"))
                self.assertEqual(self.ui.ask.call_args.kwargs["default"], "2")

    def test_manual_entry_defaults_use_actual_recommendation(self):
        self.ui.ask.side_effect = lambda prompt, **kwargs: "3" if prompt == "存储方案" else kwargs["default"]
        self.assertEqual(self.choose(resources(storage_total_bytes=200 * GIB,
                                              storage_available_bytes=180 * GIB)), ("174", "3"))
        self.assertEqual([call.kwargs["default"] for call in self.ui.ask.call_args_list], ["2", "174", "3"])

    def test_manual_valid_values_preserve_decimals(self):
        self.ui.ask.side_effect = ["3", "6.5", "8.5"]
        self.assertEqual(self.choose(resources()), ("6.5", "8.5"))

    def test_unsafe_manual_budget_or_reserve_can_cancel_without_config(self):
        for budget, reserve in (("100", "8"), ("8", "2.9")):
            with self.subTest(budget=budget, reserve=reserve):
                self.ui.ask.side_effect = ["3", budget, reserve]
                self.ui.confirm.return_value = False
                with patch.object(tgdep_terminal, "collect_config") as collect, self.assertRaisesRegex(ValueError, "未写入配置"):
                    self.choose(resources())
                collect.assert_not_called()

    def test_invalid_manual_values_can_be_reselected(self):
        self.ui.ask.side_effect = ["3", "100", "8", "1"]
        self.ui.confirm.return_value = True
        self.assertEqual(self.choose(resources()), ("7", "3"))

    def test_independent_docker_full_disk_blocks_otherwise_safe_choice(self):
        self.ui.ask.side_effect = ["1"]
        self.ui.confirm.return_value = False
        with self.assertRaisesRegex(ValueError, "未写入配置"):
            self.choose(resources(docker_same_filesystem=False, docker_storage_available_bytes=GIB))
        self.assertIn("分别校验", "\n".join(self.messages))

    def test_clouddrive_still_requires_fuse(self):
        self.ui.ask.side_effect = ["1"]
        self.ui.confirm.return_value = False
        with self.assertRaises(ValueError):
            self.choose(resources(fuse_available=False))
        self.assertEqual(set(PRODUCTS), {"clouddrive2"})

    def test_vps_with_point_nine_gib_defaults_to_balanced_and_insufficient_memory_exits(self):
        sample = resources(
            cpu_cores=1, memory_total_bytes=924 * 1024**2, memory_available_bytes=410 * 1024**2,
            storage_total_bytes=int(18.1 * GIB), storage_available_bytes=int(13.5 * GIB),
        )
        with patch.object(tgdep_preflight.host_cli, "invoke", return_value=(1, "")) as old_go, \
                patch.object(tgdep_preflight, "native_preflight") as native:
            self.assertEqual(self.choose(sample), ("7", "3"))
        self.assertEqual(self.ui.ask.call_args.kwargs["default"], "2")
        self.assertIn("内存 924 MiB；可用 410 MiB", "\n".join(self.messages))
        self.assertTrue(all(call.args == ("--capability", "install-resource-policy") for call in old_go.call_args_list))
        native.assert_not_called()

        self.ui.reset_mock()
        low = replace(sample, memory_total_bytes=864 * 1024**2 - 1024)
        with self.assertRaisesRegex(ValueError, "内存不足 864 MiB.*当前 863 MiB"):
            self.choose(low)
        self.ui.ask.assert_not_called()

    def test_existing_instance_cannot_be_reconfigured_by_recommendation(self):
        self.instance.present = True
        self.instance.config = {"LOCAL_TEMP_BUDGET_GB": "13", "MIN_FREE_DISK_GB": "9"}
        with patch.object(tgdep_preflight, "probe_resources") as probe, self.assertRaisesRegex(ValueError, "保留磁盘配置"):
            tgdep_preflight.choose_storage(self.instance, Mock(), self.log, self.ui)
        probe.assert_not_called()
        self.ui.ask.assert_not_called()
        self.assertEqual(self.instance.config, {"LOCAL_TEMP_BUDGET_GB": "13", "MIN_FREE_DISK_GB": "9"})

    def test_existing_small_disk_instance_upgrades_at_five_gib_and_low_memory_limits(self):
        installed = resources(
            cpu_cores=1,
            memory_total_bytes=GIB,
            memory_available_bytes=GIB // 2,
            storage_total_bytes=20 * GIB,
            storage_available_bytes=5 * GIB,
            docker_storage_total_bytes=20 * GIB,
            docker_storage_available_bytes=5 * GIB,
            install_present=True,
        )
        ok = assess_storage_choice(installed, budget_gb=2, reserve_gb=3, managed_clouddrive=True)
        self.assertTrue(ok.safe)
        self.assertEqual(ok.required_available_gb, 5.0)
        low = assess_storage_choice(
            replace(installed, storage_available_bytes=5 * GIB - 1024**2),
            budget_gb=2, reserve_gb=3, managed_clouddrive=True,
        )
        self.assertFalse(low.safe)
        self.assertEqual(low.required_available_gb, 5.0)
        occupied = assess_storage_choice(
            replace(installed, downloads_used_bytes=2 * GIB),
            budget_gb=2, reserve_gb=3, managed_clouddrive=True,
        )
        self.assertTrue(occupied.safe)
        self.assertEqual(occupied.required_available_gb, 5.0)
        self.assertEqual(recommended_memory_limits_mb(GIB), LOW_MEMORY_LIMITS_MB)
        self.assertEqual(recommended_memory_limits_mb(2 * GIB), DEFAULT_MEMORY_LIMITS_MB)
        self.assertEqual(recommended_memory_limits_mb(4 * GIB), DEFAULT_MEMORY_LIMITS_MB)
        self.assertTrue(is_small_disk_config({"LOCAL_TEMP_BUDGET_GB": "2.0", "MIN_FREE_DISK_GB": "3.0"}))
        self.assertTrue(is_small_disk_config({"LOCAL_TEMP_BUDGET_GB": "2e0", "MIN_FREE_DISK_GB": "3e0"}))
        self.assertTrue(is_small_disk_config({"LOCAL_TEMP_BUDGET_GB": "+20e-1", "MIN_FREE_DISK_GB": ".3e1"}))
        self.assertFalse(is_small_disk_config({"LOCAL_TEMP_BUDGET_GB": "2_0", "MIN_FREE_DISK_GB": "3"}))
        self.assertTrue(is_small_disk_config({"LOCAL_TEMP_BUDGET_GB": "4", "MIN_FREE_DISK_GB": "3.0"}))
        for budget, reserve, compact in (
            ("2.0000000005", "2.9999999995", True),
            ("0", "3", False),
            ("2", "3.0000000015", False),
        ):
            with self.subTest(budget=budget, reserve=reserve):
                self.assertEqual(is_small_disk_config({
                    "LOCAL_TEMP_BUDGET_GB": budget, "MIN_FREE_DISK_GB": reserve,
                }), compact)
        with_db = replace(installed, storage_available_bytes=6 * GIB, upgrade_backup_bytes=GIB)
        self.assertTrue(assess_storage_choice(with_db, budget_gb=2.0, reserve_gb=3.0, managed_clouddrive=True).safe)
        self.assertFalse(assess_storage_choice(replace(with_db, storage_available_bytes=5 * GIB), budget_gb=2.0, reserve_gb=3.0, managed_clouddrive=True).safe)
        low_data = assess_storage_choice(
            replace(installed, storage_available_bytes=10 * GIB, upgrade_data_need_bytes=96 * 1024, upgrade_data_available_bytes=32 * 1024),
            budget_gb=2, reserve_gb=3, managed_clouddrive=True,
        )
        self.assertFalse(low_data.safe)
        self.assertIn("数据文件系统", low_data.reason)
        low_backup = assess_storage_choice(
            replace(installed, storage_available_bytes=10 * GIB, upgrade_backup_fs_need_bytes=128 * 1024, upgrade_backup_fs_available_bytes=64 * 1024),
            budget_gb=2, reserve_gb=3, managed_clouddrive=True,
        )
        self.assertFalse(low_backup.safe)
        self.assertIn("备份文件系统", low_backup.reason)
        with patch.object(tgdep_preflight.host_cli, "supports_capability", return_value=False), \
                patch.object(tgdep_preflight, "native_preflight") as native:
            assessment = tgdep_preflight.storage_assessment(installed, self.product, 2.0, 3.0)
            standard = replace(installed, storage_available_bytes=9 * GIB, upgrade_backup_bytes=2 * GIB)
            low_standard = tgdep_preflight.storage_assessment(standard, self.product, 3, 2)
            enough_standard = tgdep_preflight.storage_assessment(
                replace(standard, storage_available_bytes=10 * GIB), self.product, 3, 2,
            )
        self.assertTrue(assessment.safe)
        self.assertFalse(low_standard.safe)
        self.assertEqual(low_standard.required_available_gb, 10)
        self.assertTrue(enough_standard.safe)
        native.assert_not_called()

    def test_failed_or_incomplete_probe_does_not_guess(self):
        for result in ((1, ""), (0, "partial probe")):
            session = Mock()
            session.run.return_value = result
            with self.subTest(result=result), self.assertRaises(ValueError):
                tgdep_preflight.choose_storage(self.instance, session, self.log, self.ui)
        self.ui.ask.assert_not_called()

    def test_resource_probe_falls_back_if_go_observation_is_incomplete(self):
        session = Mock()
        session.run.return_value = (0, "python observation")
        with patch.object(tgdep_preflight.host_cli, "invoke", return_value=(0, "partial Go observation")) as go, \
                patch.object(tgdep_preflight, "build_probe_command", return_value="python probe"), \
                patch.object(tgdep_preflight, "parse_probe_output",
                             side_effect=[ValueError("missing field"), resources(install_present=True)]) as parse:
            self.assertEqual(tgdep_preflight.probe_resources(self.instance, session), resources())
        go.assert_called_once_with("resources", str(self.instance.directory), self.product.backup_dir)
        session.run.assert_called_once_with("python probe", timeout=45)
        self.assertEqual([call.args[0] for call in parse.call_args_list], ["partial Go observation", "python observation"])

        self.instance.present = True
        session.run.reset_mock()
        legacy_go = (
            "TGCLOUD_VPS_PROBE_BEGIN\nPROBE_VERSION=2\nARCHITECTURE=x86_64\nCPU_CORES=1\n"
            "MEMORY_TOTAL_KIB=1048576\nMEMORY_AVAILABLE_KIB=524288\nSWAP_TOTAL_KIB=0\nFILESYSTEM_TYPE=ext4\n"
            f"STORAGE_TOTAL_BYTES={20 * GIB}\nSTORAGE_AVAILABLE_BYTES={5 * GIB}\n"
            "INODES_TOTAL=100000\nINODES_AVAILABLE=90000\nINSTALL_PRESENT=1\n"
            "INSTALL_USED_KIB=1024\nDOWNLOADS_USED_KIB=0\nBACKUPS_USED_KIB=0\n"
            "DOCKER_SAME_FILESYSTEM=1\nDOCKER_ROOT_DETECTED=1\n"
            f"DOCKER_STORAGE_TOTAL_BYTES={20 * GIB}\nDOCKER_STORAGE_AVAILABLE_BYTES={5 * GIB}\n"
            "DOCKER_INODES_TOTAL=100000\nDOCKER_INODES_AVAILABLE=90000\nFUSE_AVAILABLE=1\n"
            "TGCLOUD_VPS_PROBE_END\n"
        )
        session.run.return_value = (
            0,
            legacy_go.replace("TGCLOUD_VPS_PROBE_END", f"UPGRADE_BACKUP_BYTES={GIB}\nTGCLOUD_VPS_PROBE_END"),
        )
        with (
            patch.object(tgdep_preflight.host_cli, "invoke", return_value=(0, legacy_go)),
            patch.object(tgdep_preflight, "build_probe_command", return_value="python probe"),
        ):
            probed = tgdep_preflight.probe_resources(self.instance, session)
        session.run.assert_called_once()
        self.assertEqual(probed.upgrade_backup_bytes, GIB)

        # Partial Go probe with UPGRADE_BACKUP_BYTES= only (missing mount fields) also falls back.
        session.run.reset_mock()
        partial_go = legacy_go.replace("TGCLOUD_VPS_PROBE_END", "UPGRADE_BACKUP_BYTES=0\nTGCLOUD_VPS_PROBE_END")
        full_python = legacy_go.replace(
            "TGCLOUD_VPS_PROBE_END",
            "UPGRADE_BACKUP_BYTES=0\nUPGRADE_DATA_NEED_BYTES=98304\n"
            "UPGRADE_DATA_AVAILABLE_BYTES=32768\nUPGRADE_BACKUP_FS_NEED_BYTES=0\n"
            "UPGRADE_BACKUP_FS_AVAILABLE_BYTES=0\nTGCLOUD_VPS_PROBE_END",
        )
        session.run.return_value = (0, full_python)
        with (
            patch.object(tgdep_preflight.host_cli, "invoke", return_value=(0, partial_go)),
            patch.object(tgdep_preflight, "build_probe_command", return_value="python probe"),
        ):
            probed_partial = tgdep_preflight.probe_resources(self.instance, session)
        session.run.assert_called_once()
        self.assertEqual(probed_partial.upgrade_data_need_bytes, 98304)
        self.assertEqual(probed_partial.upgrade_data_available_bytes, 32768)

    @unittest.skipUnless(BASH, "需要 Bash；Linux CI 必须运行探测脚本测试")
    def test_python_probe_command_accounts_separate_data_and_backup_mounts(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            install_dir = root / "inst"
            backup_dir = root / "backups"
            (install_dir / "data").mkdir(parents=True)
            backup_dir.mkdir()
            (install_dir / "data/tgcloud.db").write_bytes(b"x" * (96 * 1024))
            cmd = build_probe_command("/opt/tgcloud", "/opt/tgcloud-backups")
            relocated = cmd.rsplit(" -- ", 1)[0] + f" -- {shlex.quote(bash_path(install_dir))} {shlex.quote(bash_path(backup_dir))}"
            mocks = (
                'export INSTALL_DIR=' + shlex.quote(bash_path(install_dir)) + ' BACKUP_DIR=' + shlex.quote(bash_path(backup_dir)) + '\n'
                'uname() { printf "x86_64\\n"; }\n'
                'getconf() { printf "1\\n"; }\n'
                'docker() { printf "/var/lib/docker\\n"; }\n'
                'timeout() { shift; "$@"; }\n'
                'du() { printf "128\\t%s\\n" "${@: -1}"; }\n'
                'awk() {\n'
                '  if [[ "${2:-}" == /proc/meminfo ]]; then\n'
                '    printf "MemTotal: 1048576 kB\\nMemAvailable: 524288 kB\\nSwapTotal: 0 kB\\n" | command awk "$1"\n'
                '  else command awk "$@"; fi\n'
                '}\n'
                'stat() {\n'
                '  if [[ "${1:-}" == "-f" ]]; then printf "ext4\\n"; return; fi\n'
                '  if [[ "${1:-}" == "-c" && "${2:-}" == "%d" ]]; then\n'
                '    local p="${@: -1}"\n'
                '    if [[ "$p" == "$INSTALL_DIR/data" ]]; then printf "2\\n"; return; fi\n'
                '    printf "1\\n"; return\n'
                '  fi\n'
                '  command stat "$@"\n'
                '}\n'
                'df() {\n'
                '  local p="${@: -1}"\n'
                '  if [[ "$1" == "-Pi" ]]; then printf "Filesystem Inodes IUsed IFree\\nfs 100000 10000 90000\\n"; return; fi\n'
                '  if [[ "$p" == "$INSTALL_DIR/data" ]]; then printf "Filesystem 1B-blocks Used Available\\nfs 104857600 104824832 32768\\n"; return; fi\n'
                '  printf "Filesystem 1B-blocks Used Available\\nfs 21474836480 10737418240 10737418240\\n"\n'
                '}\n'
                'export -f uname getconf docker timeout du awk stat df\n'
                'bash() { shift; command bash -c "$@"; }\n'
            )
            result = subprocess.run(
                [BASH, "-c", mocks + relocated],
                capture_output=True, encoding="utf-8", timeout=15, check=False,
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            parsed = parse_probe_output(result.stdout)
            self.assertEqual(parsed.upgrade_data_need_bytes, 96 * 1024)
            self.assertEqual(parsed.upgrade_data_available_bytes, 32 * 1024)
            self.assertEqual(parsed.upgrade_backup_bytes, 96 * 1024 + UPGRADE_CONFIG_BACKUP_BUFFER_BYTES)
            self.assertEqual(parsed.upgrade_backup_fs_need_bytes, 0)


if __name__ == "__main__":
    unittest.main()
