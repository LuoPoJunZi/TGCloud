from __future__ import annotations

import importlib.util
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from tests.fixtures import ROOT as SOURCE
from tests.fixtures.payload import payload
from tests.fixtures.shell import BASH, bash_path


@unittest.skipUnless(BASH, "需要 Bash；Linux CI 必须运行脚本故障测试")
class DeploymentShellTests(unittest.TestCase):
    def test_install_resources_shell_fallback_uses_observed_memory_floor(self):
        script = (SOURCE / "packaging/hooks/clouddrive2/remote_install.sh").read_text(encoding="utf-8")
        start = script.index("install_disk_floor_gib() {")
        end = script.index("if CONFIG_MODE=", start)
        harness = (
            'native_check() { return 3; }\n'
            'install_probe_path() { printf /; }\n'
            'getconf() { printf 1; }\n'
            'df() { printf "header\\nfs 20971520 8388608 12582912\\n"; }\n'
            'awk() { if [[ "${2:-}" == /proc/meminfo ]]; then '
            'printf "MemTotal: %s kB\\n" "$mem" | command awk "$1"; else command awk "$@"; fi; }\n'
            'log() { printf "%s\\n" "$*"; }\n'
            'fail() { printf "%s\\n" "$*" >&2; exit 1; }\n'
            'mem="$1"\n'
        )
        for mem, expected in ((924 * 1024, 0), (864 * 1024, 0), (864 * 1024 - 1, 1)):
            with self.subTest(memory_kib=mem):
                result = subprocess.run([BASH, "-c", harness + script[start:end], "fixture", str(mem)],
                                        capture_output=True, encoding="utf-8", timeout=10, check=False)
                self.assertEqual(result.returncode, expected, result.stderr)
                if expected:
                    self.assertIn("内存不足 864 MiB", result.stderr)

    def test_small_disk_shell_fallback_rechecks_remaining_space_after_docker(self):
        script = (SOURCE / "packaging/hooks/clouddrive2/remote_install.sh").read_text(encoding="utf-8")
        start = script.index('  INSTALL_PROBE_PATH="$(install_probe_path)"\n  INSTALL_FREE_KB=')
        end = script.index('  if [[ "$(stat -c %d', start)
        policy = script[script.index("install_disk_floor_gib() {"):script.index("if native_check check-install-resources")]
        harness = policy + (
            'CONFIG_FILE="$1"; DEPENDENCY_MODE="$2"; free="$3"\n'
            'install_probe_path() { printf /; }\n'
            'df() { printf "header\\nfs 20971520 8388608 %s\\n" "$free"; }\n'
            'fail() { printf "%s\\n" "$*" >&2; exit 1; }\n'
        )
        with tempfile.TemporaryDirectory() as temporary:
            config = Path(temporary) / "candidate.env"
            balanced = Path(temporary) / "balanced.env"
            balanced.write_bytes(b"LOCAL_TEMP_BUDGET_GB=4\nMIN_FREE_DISK_GB=3\n")
            decimal = Path(temporary) / "decimal.env"
            scientific = Path(temporary) / "scientific.env"
            sci_alt = Path(temporary) / "sci_alt.env"
            decimal.write_bytes(b"LOCAL_TEMP_BUDGET_GB=2.0\nMIN_FREE_DISK_GB=3.0\n")
            scientific.write_bytes(b"LOCAL_TEMP_BUDGET_GB=2e0\nMIN_FREE_DISK_GB=3e0\n")
            sci_alt.write_bytes(b"LOCAL_TEMP_BUDGET_GB=+20e-1\nMIN_FREE_DISK_GB=.3e1\n")
            config.write_bytes(b"LOCAL_TEMP_BUDGET_GB=2\nMIN_FREE_DISK_GB=3\n")
            for cfg, mode, free, error in (
                (balanced, "install", 7 * 1024**2, ""),
                (balanced, "install", 7 * 1024**2 - 1, "不足 7 GiB"),
                (config, "install", 5 * 1024**2, ""),
                (config, "install", 5 * 1024**2 - 1, "不足 5 GiB"),
                (decimal, "install", 5 * 1024**2, ""),
                (scientific, "install", 5 * 1024**2, ""),
                (sci_alt, "install", 5 * 1024**2, ""),
                (config, "upgrade", 5 * 1024**2, ""),
                (decimal, "upgrade", 5 * 1024**2, ""),
                (scientific, "upgrade", 5 * 1024**2, ""),
                (sci_alt, "upgrade", 5 * 1024**2, ""),
                (config, "upgrade", 5 * 1024**2 - 1, "不足 5 GiB"),
            ):
                with self.subTest(config=cfg.name, mode=mode, free_kib=free):
                    result = subprocess.run(
                        [BASH, "-c", harness + script[start:end], "fixture", bash_path(cfg), mode, str(free)],
                        capture_output=True, encoding="utf-8", timeout=10, check=False,
                    )
                    self.assertEqual(result.returncode, int(bool(error)), result.stderr)
                    if error:
                        self.assertIn(error, result.stderr)
            standard = Path(temporary) / "standard.env"
            standard.write_bytes(b"LOCAL_TEMP_BUDGET_GB=8\nMIN_FREE_DISK_GB=8\n")
            result = subprocess.run(
                [BASH, "-c", harness + script[start:end], "fixture", bash_path(standard), "upgrade", str(5 * 1024**2)],
                capture_output=True, encoding="utf-8", timeout=10, check=False,
            )
            self.assertEqual(result.returncode, 1)
            self.assertIn("不足 8GB", result.stderr)

    def test_small_disk_upgrade_precheck_shell_fallback_uses_five_gib_plus_db(self):
        script = (SOURCE / "packaging/hooks/clouddrive2/remote_install.sh").read_text(encoding="utf-8")
        start = script.index("install_disk_floor_gib() {")
        end = script.index("if CONFIG_MODE=", start)
        with tempfile.TemporaryDirectory() as temporary:
            install_dir = Path(temporary) / "inst"
            backup_dir = Path(temporary) / "backups"
            install_dir.mkdir()
            backup_dir.mkdir()
            (install_dir / "docker-compose.yml").write_text("services: {}\n", encoding="utf-8")
            (install_dir / ".env").write_bytes(b"LOCAL_TEMP_BUDGET_GB=2.0\nMIN_FREE_DISK_GB=3.0\n")
            harness = (
                'INSTALL_DIR="$1"; BACKUP_DIR="$2"; free="$3"\n'
                'native_check() { return 3; }\n'
                'install_probe_path() { printf "%s" "$INSTALL_DIR"; }\n'
                'getconf() { printf 1; }\n'
                'df() { printf "header\\nfs 20971520 8388608 %s\\n" "$free"; }\n'
                'awk() { if [[ "${2:-}" == /proc/meminfo ]]; then '
                'printf "MemTotal: 1048576 kB\\n" | command awk "$1"; else command awk "$@"; fi; }\n'
                'log() { printf "%s\\n" "$*"; }\n'
                'fail() { printf "%s\\n" "$*" >&2; exit 1; }\n'
            )
            for free, expected in ((5 * 1024**2, 0), (5 * 1024**2 - 1, 1)):
                with self.subTest(db=False, free_kib=free):
                    result = subprocess.run(
                        [BASH, "-c", harness + script[start:end], "fixture", bash_path(install_dir), bash_path(backup_dir), str(free)],
                        capture_output=True, encoding="utf-8", timeout=10, check=False,
                    )
                    self.assertEqual(result.returncode, expected, result.stderr)
                    if expected:
                        self.assertIn("不足 5 GiB", result.stderr)
            (install_dir / "data").mkdir()
            (install_dir / "data/tgcloud.db").write_bytes(b"x" * (1024 * 1024))  # 1 MiB -> +66 MiB same-fs backup buffer
            extra_kib = (2 * 1024 * 1024 + 67108864 + 1023) // 1024
            for free, expected in ((5 * 1024**2, 1), (5 * 1024**2 + extra_kib, 0)):
                with self.subTest(db=True, free_kib=free):
                    result = subprocess.run(
                        [BASH, "-c", harness + script[start:end], "fixture", bash_path(install_dir), bash_path(backup_dir), str(free)],
                        capture_output=True, encoding="utf-8", timeout=10, check=False,
                    )
                    self.assertEqual(result.returncode, expected, result.stderr)
                    if expected:
                        self.assertIn("升级备份预留", result.stderr)

    def test_small_disk_shell_scientific_and_separate_data_and_prestop_guards(self):
        script = (SOURCE / "packaging/hooks/clouddrive2/remote_install.sh").read_text(encoding="utf-8")
        policy_start = script.index("install_disk_floor_gib() {")
        policy = script[policy_start:script.index("if native_check check-install-resources")]
        precheck = script[policy_start:script.index("if CONFIG_MODE=")]
        recheck = policy + script[
            script.index('  INSTALL_PROBE_PATH="$(install_probe_path)"\n  INSTALL_FREE_KB='):
            script.index('  if [[ "$(stat -c %d', script.index('  INSTALL_FREE_KB='))
        ]
        prestop_start = script.index('if [[ -f "$INSTALL_DIR/docker-compose.yml" ]]; then\n  check_upgrade_space_before_stop')
        prestop_end = script.index('log "提交已预检的程序和配置"', prestop_start)
        prestop = policy + script[prestop_start:prestop_end]

        stat_df_mock = (
            'stat() {\n'
            '  if [[ "${1:-}" == "-c" && "${2:-}" == "%d" ]]; then\n'
            '    local p="${@: -1}"\n'
            '    if [[ "$p" == *"/data" ]]; then printf "%s\\n" "$DATA_DEV"; return; fi\n'
            '    if [[ "$p" == "$BACKUP_DIR" || "$p" == "$BACKUP_DIR"/* ]]; then printf "%s\\n" "$BACKUP_DEV"; return; fi\n'
            '    printf "%s\\n" "$INSTALL_DEV"; return\n'
            '  fi\n'
            '  command stat "$@"\n'
            '}\n'
            'df() {\n'
            '  local p="${@: -1}"\n'
            '  if [[ "$p" == *"/data" ]]; then printf "header\\nfs 20971520 8388608 %s\\n" "$DATA_FREE_KB"; return; fi\n'
            '  if [[ "$p" == "$BACKUP_DIR" || "$p" == "$BACKUP_DIR"/* ]]; then printf "header\\nfs 20971520 8388608 %s\\n" "$BACKUP_FREE_KB"; return; fi\n'
            '  printf "header\\nfs 20971520 8388608 %s\\n" "$INSTALL_FREE_KB"\n'
            '}\n'
        )
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            install_dir = root / "inst"
            backup_dir = root / "backups"
            cfg_file = root / "candidate.env"
            (install_dir / "data").mkdir(parents=True)
            backup_dir.mkdir()
            (install_dir / "docker-compose.yml").write_text("services: {}\n", encoding="utf-8")
            (install_dir / ".env").write_bytes(b"LOCAL_TEMP_BUDGET_GB=2e0\nMIN_FREE_DISK_GB=3e0\n")
            cfg_file.write_bytes(b"LOCAL_TEMP_BUDGET_GB=20e-1\nMIN_FREE_DISK_GB=30e-1\n")
            (install_dir / "data/tgcloud.db").write_bytes(b"x" * (96 * 1024))  # 96 KiB

            common = (
                'INSTALL_DIR="$1"; BACKUP_DIR="$2"; CONFIG_FILE="$3"\n'
                'INSTALL_DEV="$4"; DATA_DEV="$5"; BACKUP_DEV="$6"\n'
                'INSTALL_FREE_KB="$7"; DATA_FREE_KB="$8"; BACKUP_FREE_KB="$9"\n'
                'DEPENDENCY_MODE=upgrade; APPLY_UPGRADE_CONFIG=false; BOT_CONTAINER=tgcloud-clouddrive2-bot; RELEASE_STAGE=/tmp\n'
                'native_check() { printf "NATIVE:%s\\n" "$1" >&2; return 3; }\n'
                'install_probe_path() { printf "%s" "$INSTALL_DIR"; }\n'
                'getconf() { printf 1; }\n'
                'awk() { if [[ "${2:-}" == /proc/meminfo ]]; then '
                'printf "MemTotal: 1048576 kB\\n" | command awk "$1"; else command awk "$@"; fi; }\n'
                'log() { printf "%s\\n" "$*"; }\n'
                'fail() { printf "%s\\n" "$*" >&2; exit 1; }\n'
            ) + stat_df_mock

            # 1) Separate data mount: 32 KiB < 96 KiB fails in precheck & recheck even with 10 GiB root.
            for label, body, expect_err in (
                ("precheck-sci-ok", precheck, ""),
                ("recheck-sci-ok", recheck, ""),
            ):
                with self.subTest(label=label):
                    res = subprocess.run(
                        [
                            BASH, "-c", common + body, "fixture",
                            bash_path(install_dir), bash_path(backup_dir), bash_path(cfg_file),
                            "1", "2", "1",
                            str(5 * 1024**2 + (96 * 1024 + 67108864 + 1023) // 1024),
                            "128", str(10 * 1024**2),
                        ],
                        capture_output=True, encoding="utf-8", timeout=10, check=False,
                    )
                    self.assertEqual(res.returncode, 0, res.stderr)

            for label, body in (("precheck-data-low", precheck), ("recheck-data-low", recheck)):
                with self.subTest(label=label):
                    res = subprocess.run(
                        [
                            BASH, "-c", common + body, "fixture",
                            bash_path(install_dir), bash_path(backup_dir), bash_path(cfg_file),
                            "1", "2", "1",
                            str(10 * 1024**2), "32", str(10 * 1024**2),
                        ],
                        capture_output=True, encoding="utf-8", timeout=10, check=False,
                    )
                    self.assertEqual(res.returncode, 1, res.stderr)
                    self.assertIn("数据文件系统可用空间不足", res.stderr)

            # 2) Pre-stop check runs BEFORE mktemp/backup/stop when build-candidate consumes disk to 5 GiB or data FS is full.
            prestop_mocks = (
                'mktemp() { printf "MKTEMP_CALLED\\n" >&2; return 1; }\n'
                'docker() { printf "DOCKER:%s\\n" "$*" >&2; return 0; }\n'
            )
            for label, idev, ddev, bdev, ifree, dfree, bfree, want_msg in (
                ("prestop-dropped-to-5gib", "1", "1", "1", str(5 * 1024**2), "0", "0", "尚未停止原 Bot"),
                ("prestop-separate-data-low", "1", "2", "1", str(10 * 1024**2), "32", str(10 * 1024**2), "数据文件系统"),
                ("prestop-separate-backup-low", "1", "2", "3", str(10 * 1024**2), "128", "64", "备份文件系统"),
            ):
                with self.subTest(label=label):
                    res = subprocess.run(
                        [
                            BASH, "-s", "--",
                            bash_path(install_dir), bash_path(backup_dir), bash_path(cfg_file),
                            idev, ddev, bdev, ifree, dfree, bfree,
                        ],
                        input=common + prestop_mocks + prestop,
                        capture_output=True, encoding="utf-8", timeout=10, check=False,
                    )
                    self.assertEqual(res.returncode, 1, res.stderr)
                    self.assertIn(want_msg, res.stderr)
                    self.assertIn("尚未停止原 Bot", res.stderr)
                    self.assertNotIn("MKTEMP_CALLED", res.stderr)
                    self.assertNotIn("NATIVE:quiesce-upgrade", res.stderr)
                    self.assertNotIn("DOCKER:stop", res.stderr)
            res_ok = subprocess.run(
                [
                    BASH, "-s", "--",
                    bash_path(install_dir), bash_path(backup_dir), bash_path(cfg_file),
                    "1", "2", "1",
                    str(5 * 1024**2 + (96 * 1024 + 67108864 + 1023) // 1024),
                    "128", str(10 * 1024**2),
                ],
                input=common + prestop_mocks + prestop,
                capture_output=True, encoding="utf-8", timeout=10, check=False,
            )
            self.assertIn("MKTEMP_CALLED", res_ok.stderr)
            self.assertNotIn("尚未停止原 Bot", res_ok.stderr)

            # At the ordinary floor, the same disk still needs space for both SQLite copies.
            for budget, reserve, free, expected in (
                ("3", "2", 8_000_000, "8GB 及升级备份"),
                ("0", "3", 6 * 1024**2, "不足 8GB"),
                ("2", "3.0000000015", 6 * 1024**2, "不足 8GB"),
                ("2.0000000005", "2.9999999995", 6 * 1024**2, ""),
            ):
                config = f"LOCAL_TEMP_BUDGET_GB={budget}\nMIN_FREE_DISK_GB={reserve}\n"
                (install_dir / ".env").write_bytes(config.encode())
                cfg_file.write_bytes(config.encode())
                for label, body in (("before Docker", precheck), ("after Docker", recheck)):
                    with self.subTest(budget=budget, reserve=reserve, phase=label):
                        res = subprocess.run(
                            [BASH, "-c", common + body, "fixture",
                             bash_path(install_dir), bash_path(backup_dir), bash_path(cfg_file),
                             "1", "1", "1", str(free), "0", "0"],
                            capture_output=True, encoding="utf-8", timeout=10, check=False,
                        )
                        self.assertEqual(res.returncode, int(bool(expected)), res.stderr)
                        self.assertIn(expected, res.stderr)

            # The archive write changes the actual free space before quiesce-upgrade.
            (install_dir / ".env").write_bytes(b"LOCAL_TEMP_BUDGET_GB=2e0\nMIN_FREE_DISK_GB=3e0\n")
            archive_and_stop = (
                'native_check() {\n'
                '  case "$1" in\n'
                '    commit-upgrade-backup) BACKUP_FREE_KB="$POST_ARCHIVE_FREE_KB"; return 0 ;;\n'
                '    quiesce-upgrade) printf "NATIVE:quiesce-upgrade\\n" >&2; return 1 ;;\n'
                '  esac\n'
                '}\n'
            )
            stop_boundary = script.index('  DATABASE_NAME=', prestop_start)
            upgrade_until_stop = policy + script[prestop_start:stop_boundary] + "fi\n"
            for free, can_stop in ((95, False), (96, True)):
                with self.subTest(backup_kib_after_archive=free):
                    res = subprocess.run(
                        [BASH, "-s", "--", bash_path(install_dir), bash_path(backup_dir), bash_path(cfg_file),
                         "1", "2", "3", str(10 * 1024**2), "128", str(70 * 1024)],
                        input=common + f"POST_ARCHIVE_FREE_KB={free}\n" + archive_and_stop + upgrade_until_stop,
                        capture_output=True, encoding="utf-8", timeout=10, check=False,
                    )
                    self.assertEqual(res.returncode, 1, res.stderr)
                    if can_stop:
                        self.assertIn("NATIVE:quiesce-upgrade", res.stderr)
                    else:
                        self.assertIn("备份文件系统可用空间不足", res.stderr)
                        self.assertIn("尚未停止原 Bot", res.stderr)
                        self.assertNotIn("NATIVE:quiesce-upgrade", res.stderr)

    def test_gateway_discovery_queries_only_the_managed_container(self):
        script = (SOURCE / "packaging/hooks/clouddrive2/remote_install.sh").read_text(encoding="utf-8")
        discovery = 'EXISTING_CD2=""\n' + script.split('EXISTING_CD2=""\n', 1)[1].split('PORT_19798_CONTAINER=', 1)[0]
        for running in ("true", "false"):
            harness = 'running="$1"; docker() { [[ "${@: -1}" == tgcloud-clouddrive2 ]] || exit 9; printf "%s\\n" "$running"; }; ' + discovery + '\nprintf "%s" "$EXISTING_CD2"'
            result = subprocess.run([BASH, "-c", harness, "fixture", running], capture_output=True, text=True, timeout=10, check=False)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(result.stdout, "tgcloud-clouddrive2" if running == "true" else "")

    def test_clouddrive_diagnostic_logs_redact_secrets(self) -> None:
        script = (SOURCE / "packaging/hooks/clouddrive2/manage.sh").read_text(
            encoding="utf-8"
        )
        function = "redact_runtime_logs() {" + script.split(
            "redact_runtime_logs() {", 1
        )[1].split("\n}\n", 1)[0] + "\n}\n"
        secret_log = (
            "BOT_TOKEN=123456:abcdefghijklmnopqrstuvwxyzABCDE\n"
            "WEBDAV_PASSWORD=plain-secret\n"
            "endpoint=https://alice:private@example.invalid/dav\n"
        )
        result = subprocess.run(
            [BASH, "-c", function + "redact_runtime_logs"],
            input=secret_log.encode(),
            capture_output=True,
            timeout=20,
            check=False,
            **(
                {"creationflags": subprocess.CREATE_NO_WINDOW}
                if os.name == "nt"
                else {}
            ),
        )
        self.assertEqual(result.returncode, 0, result.stderr.decode())
        self.assertNotIn(b"plain-secret", result.stdout)
        self.assertNotIn(b"abcdefghijklmnopqrstuvwxyzABCDE", result.stdout)
        self.assertNotIn(b"alice:private", result.stdout)
        self.assertIn(b"[REDACTED]", result.stdout)


    def test_redeploy_keeps_existing_config_unless_explicitly_replaced(self) -> None:
        secrets = (
            "BOT_TOKEN_B64=old-token\nALLOWED_USER_ID=123\n"
            "WEBDAV_USERNAME_B64=old-user\nWEBDAV_PASSWORD_B64=old-password\n"
            "WEBDAV_TARGET_PATH_B64=custom/target\n"
            "LOCAL_TEMP_BUDGET_GB=34\nMIN_FREE_DISK_GB=11\n"
            "UNRELATED_ADMIN_PASSWORD=old-admin\n"
        )
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            existing = root / "existing.env"
            candidate = root / "candidate.env"
            existing.write_text(secrets, encoding="utf-8")
            helper = bash_path(
                SOURCE / "packaging/hooks/clouddrive2/preserve_runtime_config.sh"
            )
            for apply_config, expected in (
                (False, secrets),
                (True, "NEW=true\nTGCLOUD_REDEPLOY_APPLY_CONFIG=true\n"),
            ):
                with self.subTest(apply_config=apply_config):
                    candidate.write_text(
                        "NEW=true\nTGCLOUD_REDEPLOY_APPLY_CONFIG="
                        + ("true" if apply_config else "false")
                        + "\n",
                        encoding="utf-8",
                    )
                    result = subprocess.run(
                        [
                            BASH,
                            "-c",
                            'source "$1"; tgcloud_prepare_redeploy_config "$2" "$3"',
                            "--",
                            helper,
                            bash_path(candidate),
                            bash_path(existing),
                        ],
                        capture_output=True,
                        timeout=20,
                        check=False,
                        **(
                            {"creationflags": subprocess.CREATE_NO_WINDOW}
                            if os.name == "nt"
                            else {}
                        ),
                    )
                    self.assertEqual(result.returncode, 0, result.stderr.decode())
                    self.assertEqual(candidate.read_text(encoding="utf-8"), expected)
                    self.assertEqual(existing.read_text(encoding="utf-8"), secrets)
                    self.assertNotIn(b"old-token", result.stdout + result.stderr)
                    self.assertNotIn(b"old-password", result.stdout + result.stderr)
            candidate.write_text(
                "TGCLOUD_REDEPLOY_APPLY_CONFIG=false\n", encoding="utf-8"
            )
            missing = root / "missing.env"
            result = subprocess.run(
                [
                    BASH,
                    "-c",
                    'source "$1"; tgcloud_prepare_redeploy_config "$2" "$3"',
                    "--",
                    helper,
                    bash_path(candidate),
                    bash_path(missing),
                ],
                capture_output=True,
                timeout=20,
                check=False,
                **(
                    {"creationflags": subprocess.CREATE_NO_WINDOW}
                    if os.name == "nt"
                    else {}
                ),
            )
            self.assertNotEqual(result.returncode, 0)

    def test_foreign_container_ownership_is_refused_before_host_mutation(self):
        script = (SOURCE / "packaging/hooks/clouddrive2/remote_install.sh").read_text(encoding="utf-8")
        preflight = "for target_container in " + script.split("for target_container in ", 1)[1].split("PORT_19798_OWNER=", 1)[0]
        harness = 'INSTALL_DIR=/opt/tgcloud; BOT_CONTAINER=tgcloud-clouddrive2-bot; fail() { printf "%s\\n" "$*" >&2; exit 3; }; docker() { if [[ "$1 $2" == "container inspect" ]]; then return 0; fi; if [[ "$1" == inspect ]]; then printf "%s\\n" /opt/unrelated-service; return 0; fi; printf UNEXPECTED_MUTATION; exit 9; }; ' + preflight
        result = subprocess.run([BASH, "-c", harness], capture_output=True, text=True, timeout=10, check=False)
        self.assertEqual(result.returncode, 3, result.stderr)
        self.assertIn("目标容器名", result.stderr)
        self.assertNotIn("UNEXPECTED_MUTATION", result.stdout)

    def test_runtime_port_preflight_keeps_stopped_legacy_and_blocks_conflicts(self) -> None:
        for edition, port, legacy in (
            ("clouddrive2", 19798, "unrelated-clouddrive2"),
        ):
            script = (SOURCE / f"packaging/hooks/{edition}/remote_install.sh").read_text(
                encoding="utf-8"
            )
            preflight = "for target_container in " + script.split(
                "for target_container in ", 1
            )[1].split("DOCKER_ROOT_DIR=", 1)[0]
            harness = (
                'INSTALL_DIR="/opt/tgcloud-' + edition + '"; '
                'BOT_CONTAINER="tgcloud-' + edition + '-bot"; '
                'UNRELATED_CONTAINER="tgcloud-unsupported"; '
                'log() { :; }; fail() { printf "%s\\n" "$*" >&2; exit 3; }; '
                'ss() { :; }; '
                'docker() { '
                'if [[ "$1 $2" == "container inspect" ]]; then '
                '[[ "${TGCLOUD_TEST_TARGET_COLLISION:-}" == "$3" ]]; return; fi; '
                'if [[ "$1" == inspect ]]; then printf "%s\\n" /opt/other; return; fi; '
                'if [[ "$1" == ps ]]; then printf "%s\\n" "${TGCLOUD_TEST_PORT_OWNER:-}"; return; fi; '
                'return 1; }; '
                + preflight
            )
            cases = (
                ("stopped", "", "", True),
                ("running_no_port", f"{legacy}|", "", True),
                ("running_port", f"{legacy}|127.0.0.1:{port}->{port}/tcp", "", False),
                ("foreign_port", f"other|127.0.0.1:{port}->{port}/tcp", "", False),
                ("target_collision", "", f"tgcloud-{edition}-bot", False),
            )
            for scenario, port_owner, collision, allowed in cases:
                with self.subTest(edition=edition, scenario=scenario):
                    result = subprocess.run(
                        [BASH, "-c", harness],
                        env=os.environ
                        | {
                            "TGCLOUD_TEST_PORT_OWNER": port_owner,
                            "TGCLOUD_TEST_TARGET_COLLISION": collision,
                        },
                        capture_output=True,
                        timeout=20,
                        check=False,
                        **(
                            {"creationflags": subprocess.CREATE_NO_WINDOW}
                            if os.name == "nt"
                            else {}
                        ),
                    )
                    self.assertEqual(result.returncode == 0, allowed, result.stderr)

    def test_cd2_port_discovery_does_not_confuse_bot_with_gateway(self) -> None:
        script = (SOURCE / "packaging/hooks/clouddrive2/remote_install.sh").read_text(
            encoding="utf-8"
        )
        preflight = "PORT_19798_OWNER=" + script.split("PORT_19798_OWNER=", 1)[1].split(
            "DOCKER_ROOT_DIR=", 1
        )[0]
        harness = (
            'UNRELATED_CONTAINER="tgcloud-clouddrive2"\n'
            'docker() { if [[ "$1" == ps ]]; then printf "%s\\n" "$TGCLOUD_TEST_PS"; else printf "fake-bot:1\\n"; fi; }\n'
            'ss() { :; }\n'
            'fail() { printf "%s\\n" "$*" >&2; exit 3; }\n'
            + preflight
        )
        cases = (
            ("gateway_and_bot", "tgcloud-clouddrive2|127.0.0.1:19798->19798/tcp\ntgcloud-clouddrive2-bot|", True),
            ("bot_without_port", "tgcloud-clouddrive2-bot|", True),
            ("bot_owns_port", "tgcloud-clouddrive2-bot|127.0.0.1:19798->19798/tcp", False),
            ("other_owns_port", "other|127.0.0.1:19798->19798/tcp", False),
        )
        for scenario, containers, allowed in cases:
            with self.subTest(scenario=scenario):
                result = subprocess.run(
                    [BASH, "-c", harness],
                    env=os.environ | {"TGCLOUD_TEST_PS": containers},
                    capture_output=True,
                    timeout=20,
                    check=False,
                    **(
                        {"creationflags": subprocess.CREATE_NO_WINDOW}
                        if os.name == "nt"
                        else {}
                    ),
                )
                self.assertEqual(result.returncode == 0, allowed, result.stderr)

    def run_unsupported_admin_reset(
        self, command_output: str
    ) -> subprocess.CompletedProcess[bytes]:
        command = (
            'realpath() { printf "%s\\n" /opt/tgcloud-unsupported; }; '
            'cd() { :; }; '
            'docker() { printf "%s\\n" "$TGCLOUD_TEST_ADMIN_OUTPUT"; }; '
            'export INSTALL_DIR=/opt/tgcloud-unsupported; '
            'source "$1" reset-random I_UNDERSTAND_THIS_RESETS_THE_ADMIN_PASSWORD'
        )
        return subprocess.run(
            [
                BASH,
                "-c",
                command,
                "--",
                bash_path(SOURCE / "packaging/hooks/unsupported/unsupported_admin.sh"),
            ],
            env=os.environ | {"TGCLOUD_TEST_ADMIN_OUTPUT": command_output},
            capture_output=True,
            timeout=20,
            check=False,
            **(
                {"creationflags": subprocess.CREATE_NO_WINDOW}
                if os.name == "nt"
                else {}
            ),
        )

    def test_retired_admin_entry_is_absent_and_rejected_before_credentials(self):
        from unittest.mock import patch

        from tgcloud.cli import vps
        self.assertFalse((SOURCE / "packaging/hooks/unsupported/unsupported_admin.sh").exists())
        with patch.object(vps.terminal, "Terminal") as terminal, self.assertRaises(SystemExit):
            vps.main(["--edition", "unsupported", "--show-credentials"])
        terminal.assert_not_called()

    def test_cd2_redeploy_preserves_config_without_logging_secrets(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            candidate = root / "candidate.env"
            existing = root / "existing.env"
            candidate.write_text(
                "WEBDAV_URL_B64=new-url\n"
                "CD2_WEBDAV_URL_B64=new-url\n"
                "WEBDAV_USERNAME_B64=new-user\n"
                "CD2_WEBDAV_USERNAME_B64=new-user\n"
                "WEBDAV_PASSWORD_B64=new-password\n"
                "CD2_WEBDAV_PASSWORD_B64=new-password\n"
                "WEBDAV_TARGET_PATH_B64=new-target\n"
                "CD2_TARGET_PATH_B64=new-target\n"
                "UNRELATED_ADMIN_PASSWORD=new-admin\n"
                "UNRELATED_PRESERVE_WEBDAV=true\n",
                encoding="utf-8",
            )
            existing.write_text(
                "CD2_WEBDAV_URL_B64=old-url\n"
                "CD2_WEBDAV_USERNAME_B64=old-user\n"
                "CD2_WEBDAV_PASSWORD_B64=old-password\n"
                "CD2_TARGET_PATH_B64=old-target\n"
                "UNRELATED_ADMIN_PASSWORD=old-admin\n",
                encoding="utf-8",
            )
            result = subprocess.run(
                [
                    BASH,
                    "-c",
                    'source "$1"; tgcloud_prepare_redeploy_config "$2" "$3"',
                    "--",
                    bash_path(SOURCE / "packaging/hooks/clouddrive2/preserve_runtime_config.sh"),
                    bash_path(candidate),
                    bash_path(existing),
                ],
                capture_output=True,
                timeout=20,
                check=False,
                **(
                    {"creationflags": subprocess.CREATE_NO_WINDOW}
                    if os.name == "nt"
                    else {}
                ),
            )
            merged = candidate.read_text(encoding="utf-8")
            self.assertEqual(candidate.read_bytes(), existing.read_bytes())

        self.assertEqual(result.returncode, 0, result.stderr.decode())
        self.assertEqual(result.stdout, b"TGCLOUD_CONFIG=PRESERVED\n")
        self.assertNotIn(b"old-password", result.stdout + result.stderr)
        self.assertIn("CD2_WEBDAV_PASSWORD_B64=old-password", merged)
        self.assertIn("UNRELATED_ADMIN_PASSWORD=old-admin", merged)
        self.assertNotIn("new-password", merged)

    def run_backup_action(
        self, root: Path, action: str, keep: str = "2"
    ) -> subprocess.CompletedProcess[bytes]:
        command = (
            'source "$1"; '
            'backup_dir="$(cd "$2" && pwd -P)" || exit 1; '
            'if [[ "$3" == inventory ]]; then '
            'tgcloud_backup_inventory "$backup_dir"; '
            'else tgcloud_prune_backups "$backup_dir" "$4"; fi'
        )
        return subprocess.run(
            [
                BASH,
                "-c",
                command,
                "--",
                bash_path(SOURCE / "packaging/hooks/clouddrive2/backup_retention.sh"),
                bash_path(root),
                action,
                keep,
            ],
            capture_output=True,
            timeout=20,
            check=False,
            **(
                {"creationflags": subprocess.CREATE_NO_WINDOW}
                if os.name == "nt"
                else {}
            ),
        )

    def run_apply(self, mode: str) -> tuple[int, str, str]:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            (root / ".env").write_text("old", encoding="utf-8")
            candidate = root / "candidate.env"
            candidate.write_text("new", encoding="utf-8")
            shutil.copytree(payload("clouddrive2") / "app", root / "app")
            shutil.copyfile(
                SOURCE / "packaging/hooks/clouddrive2/backup_retention.sh",
                root / "backup_retention.sh",
            )
            env = os.environ | {
                "TGCLOUD_TEST_DIR": bash_path(root), "TGCLOUD_TEST_MODE": mode,
                "TGCLOUD_TEST_PYTHON": bash_path(Path(sys.executable)),
                "TGCLOUD_TEST_SCRIPT": bash_path(
                    SOURCE / "packaging/hooks/clouddrive2/manage.sh"
                ),
                "TGCLOUD_TEST_CANDIDATE": bash_path(candidate),
            }
            result = subprocess.run(
                [BASH, (SOURCE / "tests/fixtures/manage_harness.sh").as_posix()],
                env=env, capture_output=True, timeout=20, check=False,
                **({"creationflags": subprocess.CREATE_NO_WINDOW} if os.name == "nt" else {}),
            )
            calls = (root / "calls").read_text(encoding="utf-8")
            return result.returncode, (root / ".env").read_text(encoding="utf-8"), calls

    def test_manage_update_keeps_config_and_data_and_requires_success(self) -> None:
        for edition in ("clouddrive2",):
            with self.subTest(edition=edition), tempfile.TemporaryDirectory() as temp:
                root = Path(temp)
                old_config = (
                    "BOT_TOKEN_B64=token-value\nALLOWED_USER_ID=123\n"
                    "WEBDAV_PASSWORD_B64=password-value\nWEBDAV_TARGET_PATH_B64=custom\n"
                    "LOCAL_TEMP_BUDGET_GB=37\nMIN_FREE_DISK_GB=12\n"
                )
                (root / ".env").write_text(old_config, encoding="utf-8")
                shutil.copytree(payload(edition) / "app", root / "app")
                (root / "data").mkdir()
                (root / "data/tgcloud.db").write_bytes(b"database-stays")
                (root / "config/rclone").mkdir(parents=True)
                (root / "config/rclone/rclone.conf").write_bytes(b"rclone-stays")
                shutil.copyfile(
                    SOURCE / "packaging/hooks/clouddrive2/backup_retention.sh",
                    root / "backup_retention.sh",
                )
                for mode in ("ok", "invalid"):
                    with self.subTest(mode=mode):
                        calls_file = root / "calls"
                        if calls_file.exists():
                            calls_file.unlink()
                        result = subprocess.run(
                            [BASH, (SOURCE / "tests/fixtures/manage_harness.sh").as_posix()],
                            env=os.environ
                            | {
                                "TGCLOUD_TEST_DIR": bash_path(root),
                                "TGCLOUD_TEST_PYTHON": bash_path(Path(sys.executable)),
                                "TGCLOUD_TEST_MODE": mode,
                                "TGCLOUD_TEST_ACTION": "update",
                                "TGCLOUD_TEST_SCRIPT": bash_path(
                                    SOURCE / "packaging/hooks" / edition / "manage.sh"
                                ),
                                "TGCLOUD_TEST_CANDIDATE": bash_path(root / ".env"),
                            },
                            capture_output=True,
                            timeout=20,
                            check=False,
                            **(
                                {"creationflags": subprocess.CREATE_NO_WINDOW}
                                if os.name == "nt"
                                else {}
                            ),
                        )
                        calls = calls_file.read_text(encoding="utf-8")
                        self.assertEqual(result.returncode == 0, mode == "ok", result.stderr)
                        self.assertEqual(
                            b"TGCLOUD_UPDATE=OK" in result.stdout, mode == "ok"
                        )
                        self.assertEqual((root / ".env").read_text(encoding="utf-8"), old_config)
                        self.assertEqual((root / "data/tgcloud.db").read_bytes(), b"database-stays")
                        self.assertEqual(
                            (root / "config/rclone/rclone.conf").read_bytes(),
                            b"rclone-stays",
                        )
                        self.assertIn(f"tgcloud-{edition}-bot", calls)
                        if mode == "ok":
                            self.assertIn("--expected-code tgcloud-code-v2:sha256:", calls)
                        self.assertNotIn("unrelated-", calls)
                        self.assertNotIn("compose down", calls)


    def test_invalid_config_restores_old_file_without_restarting(self) -> None:
        code, config, calls = self.run_apply("invalid")
        self.assertNotEqual(code, 0)
        self.assertEqual(config, "old")
        self.assertNotIn("compose up", calls)

    def test_unhealthy_new_container_restores_previous_configuration(self) -> None:
        code, config, calls = self.run_apply("unhealthy")
        self.assertNotEqual(code, 0)
        self.assertEqual(config, "old")
        self.assertEqual(
            calls.count("compose up -d --no-deps tgcloud-clouddrive2-bot"),
            2,
        )

    def test_interrupt_restores_previous_configuration(self) -> None:
        code, config, calls = self.run_apply("interrupt")
        self.assertNotEqual(code, 0)
        self.assertEqual(config, "old")
        self.assertNotIn("compose up", calls)

    def test_valid_config_is_applied_without_restarting_clouddrive(self) -> None:
        code, config, calls = self.run_apply("ok")
        self.assertEqual(code, 0)
        self.assertEqual(config, "new")
        self.assertNotIn("compose up -d clouddrive2", calls)
        self.assertIn("--expected-code tgcloud-code-v2:sha256:", calls)

    def test_unsafe_install_path_is_rejected_before_commands(self) -> None:
        result = subprocess.run(
            [
                BASH,
                (SOURCE / "packaging/hooks/clouddrive2/manage.sh").as_posix(),
                "status",
            ],
            env=os.environ | {"INSTALL_DIR": "/opt/tgcloud;false"},
            capture_output=True, timeout=10, check=False,
        )
        self.assertEqual(result.returncode, 2)

    def test_backup_inventory_and_retention_keep_newest_per_type(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            expected: set[str] = {"notes.txt"}
            (root / "notes.txt").write_text("unrelated", encoding="utf-8")
            for prefix, suffix in (
                ("config", ".tar.gz"),
                ("database", ".db"),
                ("env", ".env"),
            ):
                for index in range(4):
                    path = root / f"{prefix}-{index:02d}{suffix}"
                    path.write_bytes(bytes([index + 1]) * (index + 1))
                    os.utime(path, (1_700_000_000 + index, 1_700_000_000 + index))
                    if index >= 2:
                        expected.add(path.name)
            inventory = self.run_backup_action(root, "inventory")
            self.assertEqual(inventory.returncode, 0, inventory.stderr.decode())
            self.assertIn(b"TOTAL_COUNT=12", inventory.stdout)
            pruned = self.run_backup_action(root, "prune", "2")
            self.assertEqual(pruned.returncode, 0, pruned.stderr.decode())
            self.assertIn(b"DELETED_TOTAL=6", pruned.stdout)
            self.assertEqual({path.name for path in root.iterdir()}, expected)

    def test_backup_retention_rejects_invalid_keep_without_deleting(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            backup = root / "database-00.db"
            backup.write_bytes(b"database")
            result = self.run_backup_action(root, "prune", "0")
            self.assertEqual(result.returncode, 2)
            self.assertTrue(backup.is_file())
            self.assertIn("1 到 50", result.stderr.decode("utf-8"))


class DeploymentStructureTests(unittest.TestCase):
    def test_linux_ci_runs_runtime_tests_without_desktop_dependencies(self) -> None:
        workflow = (SOURCE / ".github" / "workflows" / "tests.yml").read_text(
            encoding="utf-8"
        )
        linux_job = workflow.split("  linux-products:", 1)[1]
        self.assertIn(".github/scripts/linux_validation.py test", linux_job)
        spec = importlib.util.spec_from_file_location("deployment_linux_validation", SOURCE / ".github/scripts/linux_validation.py")
        shared = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(shared)
        self.assertEqual(shared.commands("test"), [[sys.executable, "-B", ".github/scripts/check_python.py", "test"]])
        self.assertNotIn("requirements-build.txt", linux_job)


    def test_backup_failure_is_fatal_before_program_replacement(self) -> None:
        script = (SOURCE / "packaging/hooks/clouddrive2/remote_install.sh").read_text(
            encoding="utf-8"
        )
        self.assertLess(
            script.index('publish_upgrade_backup "$CONFIG_BACKUP_PENDING"'),
            script.index('log "提交已预检的程序和配置"'),
        )
        self.assertIn('. || fail "配置备份失败', script)

    def test_upgrade_is_preflighted_and_has_database_rollback(self) -> None:
        script = (SOURCE / "packaging/hooks/clouddrive2/remote_install.sh").read_text(
            encoding="utf-8"
        )
        commit = script.index('log "提交已预检的程序和配置"')
        self.assertLess(script.index("native_check build-candidate"), commit)
        self.assertIn("-m app.backup_database", script)
        self.assertIn('install -m 600 "$DATABASE_BACKUP" "$ROLLBACK_DATABASE"', script)
        self.assertIn('validate_database_backup "$ROLLBACK_DATABASE"', script)
        self.assertIn('mv -f -- "$ROLLBACK_DATABASE" "$INSTALL_DIR/data/$DATABASE_NAME"', script)
        self.assertIn("docker tag \"$OLD_IMAGE_ID\" \"$OLD_IMAGE_TAG\"", script)
        self.assertIn("已自动恢复升级前版本", script)
        self.assertIn("INT TERM HUP", script)
        self.assertIn('tgcloud_backup_inventory "$BACKUP_DIR"', script)
        self.assertNotIn('tgcloud_prune_backups "$BACKUP_DIR"', script)

    def test_docker_filesystem_is_rechecked_after_docker_start(self) -> None:
        script = (SOURCE / "packaging/hooks/clouddrive2/remote_install.sh").read_text(
            encoding="utf-8"
        )
        docker_ready = script.index("docker compose version >/dev/null 2>&1 || fail")
        storage_check = script.index("DOCKER_ROOT_DIR=", docker_ready)
        candidate_build = script.index("native_check build-candidate")
        self.assertLess(docker_ready, storage_check)
        self.assertLess(storage_check, candidate_build)
        self.assertIn("Docker 数据文件系统空间不足", script)

    def test_configuration_is_not_executed_as_shell(self) -> None:
        for name in ("remote_install.sh", "repair_clouddrive_network.sh"):
            self.assertNotIn(
                'source "$INSTALL_DIR/.env"',
                (SOURCE / "packaging/hooks/clouddrive2" / name).read_text(
                    encoding="utf-8"
                ),
            )


if __name__ == "__main__":
    unittest.main()
