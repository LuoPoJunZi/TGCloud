"""Installation feedback never substitutes log wording for execution evidence."""
from __future__ import annotations

import json
import shlex
import sqlite3
import stat
import tempfile
import unittest
from contextlib import ExitStack, closing, nullcontext
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from tests.fixtures import ROOT
from tests.fixtures.local_project import source
from tgcloud.cli import vps
from tgcloud.deployment import configuration, instances, releases
from tgcloud.deployment.host import SafeLog
from tgcloud.deployment.lifecycle import install, lan
from tgcloud.deployment.ops import readiness
from tgcloud.deployment.profiles import PRODUCTS
from tgcloud.deployment.ui.presentation import (
    InstallerLog,
    OperationReport,
    classify_install_line,
)
from tgcloud.version import VERSION

RELEASE = source()
PIP_WARNING = "#12 1.3 WARNING: Running pip as the 'root' user can result in broken permissions"
SUCCESS = "\n".join(("TGCLOUD_DATABASE_BACKUP=OK", "TGCLOUD_CODE=OK", "TGCLOUD_VERSION=" + VERSION,
                     "TGCLOUD_BOT_HEALTH=healthy", "TGCLOUD_RESULT=SUCCESS")) + "\n"


def feedback(**values):
    return OperationReport(**{"edition": "clouddrive2", "label": "TGCloud", "previous": "1.4.2",
                              "target": VERSION, "action": "upgrade", "mode": "https", **values})


class LogClassificationTests(unittest.TestCase):
    def test_known_warnings_require_managed_base_and_build_context(self):
        lines = (PIP_WARNING,
                 "#8 0.5 rehash: warning: skipping ca-certificates.crt,it does not contain exactly one certificate or CRL",
                 "#9 1.2 useradd warning: app's uid 10001 is greater than SYS_UID_MAX 999")
        for line, key in zip(lines, ("pip", "ca", "uid")):
            with self.subTest(key=key):
                self.assertEqual(classify_install_line(line, base=True)[:2], ("提醒", key))
                self.assertEqual(classify_install_line(line, base=False)[0], "待核对")
                self.assertEqual(classify_install_line(line.split(" ", 2)[2], base=True)[0], "待核对")
        for capacity in (20, 50):
            line = f"[TGCloud] 警告：安装文件系统总容量低于推荐的 {capacity}GB"
            self.assertEqual(classify_install_line(line, base=True)[:2], ("提醒", "capacity"))
        self.assertEqual(classify_install_line("WARNING: unknown certificate problem", base=True)[0], "待核对")

    def test_actual_errors_take_precedence_and_do_not_make_ordinary_error_words_fatal(self):
        for line in ("[TGCloud][ERROR] 构建失败", "E: Repository has no Release file", "Err:2 repository unavailable",
                     "ERROR: build failed after WARNING", "Permission denied", "No space left on device"):
            with self.subTest(line=line):
                self.assertEqual(classify_install_line(line, base=True)[0], "错误")
        self.assertEqual(classify_install_line("[TGCloud] 安装基础软件")[0], "信息")
        self.assertEqual(classify_install_line('configuration contains "error": false')[0], "")

    def test_ansi_and_repeated_warnings_do_not_create_unbounded_or_duplicate_summary(self):
        report = feedback()
        report.stage = "基础安装与升级"
        for _ in range(200):
            report.observe_line("\x1b[33m" + PIP_WARNING + "\x1b[0m")
        report.observe_base(0, PIP_WARNING + "\n" + SUCCESS)
        self.assertEqual(report.alerts, {"pip"})
        for index in range(1000):
            report.observe_line("WARNING: FAKE_PRIVATE_" + str(index))
        self.assertEqual(report.alerts, {"pip", "unknown"})
        self.assertNotIn("FAKE_PRIVATE", repr(report))

    def test_raw_protocol_markers_remain_exact_in_nonfriendly_mode(self):
        messages = []
        log = InstallerLog(SafeLog(messages.append), friendly=False)
        log.operation = feedback()
        for line in SUCCESS.splitlines():
            log(line)
        self.assertEqual("\n".join(messages) + "\n", SUCCESS)
        log.operation.stage = "基础安装与升级"
        log(PIP_WARNING)
        self.assertTrue(messages[-1].startswith("[提醒]"))

    def test_sensitive_output_is_redacted_before_display_and_never_stored_in_report(self):
        messages = []
        safe = SafeLog(messages.append)
        safe.register({"PASSWORD": "FAKE_PRIVATE_PASSWORD"})
        log = InstallerLog(safe)
        report = feedback()
        report.stage = "基础安装与升级"
        log.operation = report
        log("WARNING: password=FAKE_PRIVATE_PASSWORD")
        log("TGCLOUD_CLI_RESULT=FAILED：FAKE_PRIVATE_PASSWORD")
        self.assertNotIn("FAKE_PRIVATE_PASSWORD", "\n".join(messages))
        self.assertNotIn("FAKE_PRIVATE_PASSWORD", repr(report))
        self.assertTrue(messages[-1].startswith("[错误]"))

    def test_wrapped_repeated_logs_keep_every_warning_word_but_only_explain_once(self):
        messages = []
        log = InstallerLog(SafeLog(messages.append))
        log.operation = feedback()
        log.operation.stage = "基础安装与升级"
        for _ in range(10):
            log(PIP_WARNING)
        # Display wrapping may add whitespace; every original warning word remains.
        normalized = " ".join("\n".join(messages).split())
        self.assertEqual(normalized.count(PIP_WARNING), 10)
        self.assertEqual("\n".join(messages).count("不代表 Bot 的运行身份"), 1)


class EvidenceTests(unittest.TestCase):
    def test_nonzero_missing_conflicting_or_wrong_version_markers_never_confirm_code(self):
        for code, output in ((1, SUCCESS), (0, "TGCLOUD_RESULT=SUCCESS\n"),
                             (0, SUCCESS + "TGCLOUD_CODE=MISMATCH\n"),
                             (0, SUCCESS + "TGCLOUD_VERSION=0.0.0\n")):
            with self.subTest(code=code, output=output[-40:]):
                report = feedback()
                report.observe_base(code, output)
                self.assertNotEqual(report.checks.get("code"), "ok")
        report = feedback()
        report.observe_base(0, SUCCESS)
        self.assertEqual(report.checks, {"backup": "ok", "code": "ok", "health": "ok"})
        report.observe_base(1, "TGCLOUD_DATABASE_BACKUP=FAILED\n")
        self.assertEqual(report.checks["backup"], "failed")

    def test_bot_and_cli_evidence_are_reported_independently(self):
        report = feedback()
        report.observe_base(0, SUCCESS)
        report.cli = {"version": "0.0.0", "matches": False, "state": "failed"}
        messages = []
        report.render(messages.append)
        text = "\n".join(messages)
        self.assertIn("Bot 实际版本：v" + VERSION, text)
        self.assertIn("本地管理工具：v0.0.0（与目标不一致）", text)
        self.assertIn("管理工具命令：未通过", text)
        report.cli = {"version": VERSION, "matches": True, "state": "ok"}
        messages.clear()
        report.render(messages.append)
        self.assertIn("本地管理工具：v" + VERSION + "（与目标一致）", messages[-1])
        self.assertIn("管理工具命令：版本查询、监听入口通过", messages[-1])

    def test_render_separates_skipped_unknown_failed_and_manual_checks(self):
        report = feedback()
        report.completed = True
        report.checks.update(base="ok", config="ok", entry="ok", webdav="not_run")
        report.readiness = dict.fromkeys(readiness.LABELS, "ok")
        messages = []
        report.render(messages.append)
        text = "\n".join(messages)
        for expected in ("基础安装与升级：通过", "升级前数据库备份：未核实", "WebDAV 写入与大小复验：未执行",
                         "实际 Telegram 转存：待人工验收", "公网访问：待外部网络验收", "不等于哈希校验"):
            self.assertIn(expected, text)
        self.assertNotIn("全部验收通过", text)
        report.mode = "lan"
        report.render(messages.append)
        self.assertIn("公网 HTTPS：不适用（内网模式）", messages[-1])
        self.assertIn("局域网客户端访问：待其他设备验收", messages[-1])
        self.assertNotIn("公网访问：待外部网络验收", messages[-1])

    def test_known_warning_is_not_called_nonfatal_until_base_is_confirmed(self):
        report = feedback()
        report.alerts = {"pip", "unknown"}
        messages = []
        report.render(messages.append)
        self.assertIn("基础步骤未确认通过，不能判作本次无害", messages[-1])
        self.assertIn("有未识别的 WARNING", messages[-1])
        report.checks["base"] = "ok"
        report.render(messages.append)
        self.assertIn("本次未阻断基础步骤", messages[-1])


class ExecutionSummaryTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        self.product = PRODUCTS["clouddrive2"]
        self.instance = instances.Instance(self.product, self.root, True, "1.4.2", True, "image", {}, b"KEEP=1\n")
        (self.root / ".env").write_bytes(self.instance.raw_config)
        self.messages = []
        self.log = InstallerLog(SafeLog(self.messages.append))
        self.ui, self.session = Mock(), Mock()
        self.ui.confirm.return_value = False
        self.session.run.return_value = (0, json.dumps({"schema": 1, "version": VERSION, "edition": self.product.key,
            "checks": dict.fromkeys(readiness.LABELS, "ok"), "ready": True}))

    def plan(self, action="upgrade"):
        manager = Mock()
        manager.status.return_value = Mock(state="healthy", domain="manage.example.test", message="local entry OK")
        return install.Plan(self.instance, action, manager)

    def run_plan(self, plan, **options):
        with ExitStack() as stack:
            stack.enter_context(patch.object(install, "edition_lock", return_value=nullcontext()))
            stack.enter_context(patch.object(instances, "docker_inventory", return_value=set()))
            stack.enter_context(patch.object(instances, "discover", return_value=self.instance))
            stack.enter_context(patch.object(instances, "check_foreign_gateway"))
            stack.enter_context(patch.object(install.upgrade, "assert_unmodified"))
            stack.enter_context(patch.object(install.preflight, "resource_check"))
            stack.enter_context(patch.object(install, "apply_base"))
            install.execute_plan(plan, RELEASE, ROOT, ROOT, self.session, self.log, self.ui, **options)

    def test_upgrade_reads_readiness_once_with_new_version_but_never_writes_webdav(self):
        for product in PRODUCTS.values():
            with self.subTest(edition=product.key):
                self.session.reset_mock()
                self.instance = replace(self.instance, product=product)
                self.session.run.return_value = (0, json.dumps({"schema": 1, "version": VERSION, "edition": product.key,
                    "checks": dict.fromkeys(readiness.LABELS, "ok"), "ready": True}))
                plan = self.plan()
                self.run_plan(plan)
                self.assertEqual(plan.feedback.readiness, dict.fromkeys(readiness.LABELS, "ok"))
                calls = self.session.run.call_args_list
                self.assertEqual(len(calls), 5)
                self.assertEqual(calls[0].args, ("docker exec " + product.bot_container + " python -B -m tgcloud.monitoring.readiness",))
                self.assertEqual(calls[0].kwargs, {"timeout": 20})
                self.assertEqual({shlex.split(call.args[0])[-1] for call in calls[1:]},
                                 {product.bot_container, product.storage_container,
                                  "tgcloud-proxy-nginx", "tgcloud-proxy-certbot"})
                for call in calls[1:]:
                    self.assertTrue(call.args[0].startswith("docker container inspect --format "))
                    self.assertEqual(call.kwargs, {"timeout": 10})
                    self.assertNotIn(".Config.Env", call.args[0])
                self.ui.confirm.assert_not_called()
                self.ui.reveal.assert_not_called()
                self.assertEqual(plan.feedback.checks["webdav"], "not_run")
                self.assertIsNone(self.log.operation)

    def test_entry_failure_retains_base_success_and_does_not_attempt_later_checks(self):
        plan = self.plan()
        plan.manager.status.return_value.state = "failed"
        with self.assertRaisesRegex(RuntimeError, "HTTPS"):
            self.run_plan(plan, verify=True)
        self.assertEqual(plan.feedback.checks["base"], "ok")
        self.assertEqual(plan.feedback.checks["entry"], "failed")
        self.session.run.assert_not_called()
        self.ui.confirm.assert_not_called()
        self.assertIn("停止阶段：管理入口检查", "\n".join(self.messages))
        self.assertNotIn("本次执行完成", "\n".join(self.messages))

    def test_credentials_failure_does_not_erase_already_verified_entry(self):
        plan = self.plan(action="current")
        plan.configure_https = True
        with patch.object(install.terminal, "show_credentials", side_effect=ValueError("invalid saved value")), self.assertRaises(ValueError):
            self.run_plan(plan)
        self.assertEqual(plan.feedback.checks["entry"], "ok")
        self.assertEqual(plan.feedback.failure_stage, "后台账号设置")
        self.assertIn("本机 HTTPS：通过", self.messages[-1])
        self.assertNotIn("本次执行完成", self.messages[-1])

    def test_addon_sync_failure_reports_separately_without_failing_base_or_skipping_entry(self):
        cli_ok = {"version": VERSION, "matches": True, "state": "ok", "commands": {"version": "ok", "listen": "ok"}}
        # 1. Public HTTPS upgrade continues through entry check and reports add-on sync warning separately.
        plan = self.plan()
        with (
            patch.object(install.runtime_installer, "install_release", return_value=cli_ok),
            patch.object(install.runtime, "sync_installed_addons", side_effect=ValueError("外部 WebDAV 离线目录含未知资源")),
        ):
            self.run_plan(plan, install_manager=True)
        self.assertTrue(plan.feedback.completed)
        self.assertEqual(plan.feedback.checks["base"], "ok")
        self.assertEqual(plan.feedback.checks["entry"], "ok")
        self.assertEqual(plan.feedback.addon_sync_error, "外部 WebDAV 离线目录含未知资源")
        text = "\n".join(self.messages)
        self.assertIn("基础安装与升级：通过", text)
        self.assertIn("本机 HTTPS：通过", text)
        self.assertIn("外部 WebDAV 维护工具：同步未完成（外部 WebDAV 离线目录含未知资源", text)

        # 2. LAN upgrade also continues through LAN entry check and reports add-on sync warning separately.
        self.messages.clear()
        lan_plan = lan.Plan(self.instance, "upgrade", "192.168.1.10", saved={"install_dir": str(self.root)}, entry_healthy=True)
        with (
            patch.object(lan, "edition_lock", return_value=nullcontext()),
            patch.object(install.upgrade, "recheck_plan", return_value=self.instance),
            patch.object(lan, "native_entry", side_effect=[{"saved": {"install_dir": str(self.root)}, "running": True}, True, True]),
            patch.object(lan.preflight, "resource_check"),
            patch.object(lan.runtime_installer, "install_release", return_value=cli_ok),
            patch.object(install, "apply_base"),
            patch.object(install.runtime, "sync_installed_addons", side_effect=ValueError("外部 WebDAV 离线目录含未知资源")),
            patch.object(lan, "validate_environment"),
            patch.object(lan.instances, "discover_for_install", return_value=self.instance),
        ):
            lan.execute(lan_plan, RELEASE, ROOT, ROOT, self.session, self.log, self.ui, install_manager=True)
        self.assertTrue(lan_plan.feedback.completed)
        self.assertEqual(lan_plan.feedback.checks["base"], "ok")
        self.assertEqual(lan_plan.feedback.checks["entry"], "ok")
        self.assertEqual(lan_plan.feedback.addon_sync_error, "外部 WebDAV 离线目录含未知资源")
        lan_text = "\n".join(self.messages)
        self.assertIn("基础安装与升级：通过", lan_text)
        self.assertIn("本机内网入口：通过", lan_text)
        self.assertIn("外部 WebDAV 维护工具：同步未完成（外部 WebDAV 离线目录含未知资源", lan_text)

        # 3. Ctrl+C / EOFError during add-on sync preserves "附加工具同步" as the interrupted stage while keeping base="ok".
        self.messages.clear()
        interrupted_plan = self.plan()
        with (
            patch.object(install.runtime_installer, "install_release", return_value=cli_ok),
            patch.object(install.runtime, "sync_installed_addons", side_effect=KeyboardInterrupt),
            self.assertRaises(KeyboardInterrupt),
        ):
            self.run_plan(interrupted_plan, install_manager=True)
        self.assertTrue(interrupted_plan.feedback.interrupted)
        self.assertEqual(interrupted_plan.feedback.checks["base"], "ok")
        self.assertEqual(interrupted_plan.feedback.failure_stage, "附加工具同步")
        interrupted_text = "\n".join(self.messages)
        self.assertIn("停止阶段：附加工具同步", interrupted_text)
        self.assertIn("基础安装与升级：通过", interrupted_text)

    def test_readiness_timeout_stale_or_unknown_protocol_does_not_fail_base_or_claim_readiness(self):
        for output in ("PRIVATE_TRACEBACK", json.dumps({"schema": 99}), json.dumps({
            "schema": 1, "version": "0.0.0", "ready": True, "checks": dict.fromkeys(readiness.LABELS, "ok")})):
            with self.subTest(output=output):
                self.session.run.return_value = (0, output)
                plan = self.plan()
                self.run_plan(plan)
                self.assertTrue(plan.feedback.completed)
                self.assertIsNone(plan.feedback.readiness)
        self.session.run.side_effect = TimeoutError("PRIVATE_TIMEOUT")
        plan = self.plan()
        self.run_plan(plan)
        self.assertTrue(plan.feedback.completed)
        self.assertIsNone(plan.feedback.readiness)
        self.assertNotIn("PRIVATE_", "\n".join(self.messages))

    def test_paused_partial_and_cooldown_observations_are_not_presented_as_success(self):
        for key, state in (("queue", "paused"), ("destination", "cooldown"), ("destination", "partial"), ("capacity", "failed")):
            with self.subTest(key=key, state=state):
                checks = dict.fromkeys(readiness.LABELS, "ok")
                checks[key] = state
                self.session.run.return_value = (0, json.dumps({"schema": 1, "version": VERSION, "ready": False, "checks": checks}))
                plan = self.plan()
                self.run_plan(plan)
                self.assertIn(readiness.STATES[state], self.messages[-1])
                self.assertIn("尚未全部确认", self.messages[-1])
                self.assertTrue(plan.feedback.completed)

    def test_verified_skipped_and_failed_webdav_keep_existing_confirmation_and_errors(self):
        for confirmed, result in ((False, (0, "unused")), (True, (0, "TGCLOUD_DESTINATION=OK\n")),
                                  (True, (1, "TGCLOUD_DESTINATION=OK\n")), (True, (0, "incomplete"))):
            with self.subTest(confirmed=confirmed, result=result):
                self.ui.confirm.reset_mock()
                self.ui.confirm.return_value = confirmed
                self.session.run.side_effect = lambda command, _result=result, **_: _result if "manage.sh verify" in command else (
                    0, json.dumps({"schema": 1, "version": VERSION, "ready": True, "checks": dict.fromkeys(readiness.LABELS, "ok")}))
                plan = self.plan()
                failed = confirmed and (result[0] or "TGCLOUD_DESTINATION=OK" not in result[1])
                if failed:
                    with self.assertRaisesRegex(RuntimeError, "WebDAV"):
                        self.run_plan(plan, verify=True)
                else:
                    self.run_plan(plan, verify=True)
                self.ui.confirm.assert_called_once()
                self.assertEqual(plan.feedback.checks["webdav"], "failed" if failed else "ok" if confirmed else "not_run")
                self.assertEqual(plan.feedback.checks["base"], "ok")

    def test_native_acceptance_keeps_execution_and_observation_distinct(self):
        database = self.root / "tasks.db"
        with closing(sqlite3.connect(database)) as connection, connection:
            connection.execute("CREATE TABLE tasks (state TEXT)")
            connection.execute("INSERT INTO tasks VALUES ('queued')")
        original_db = database.read_bytes()
        original_instance = self.instance
        for mode, action, write in (("https", "install", "ok"), ("lan", "upgrade", "not_run"), ("lan", "upgrade", "failed")):
            with self.subTest(mode=mode, action=action, write=write), ExitStack() as stack:
                self.instance = replace(original_instance, present=action == "upgrade")
                plan = (self.plan(action) if mode == "https"
                        else lan.Plan(self.instance, action, "192.168.26.5", saved=None, entry_healthy=True))
                self.session.reset_mock()
                self.ui.confirm.reset_mock()
                self.ui.confirm.return_value = True
                self.session.run.return_value = ((1, "TGCLOUD_DESTINATION=FAILED\n") if write == "failed"
                                                 else (0, "TGCLOUD_DESTINATION=OK\n"))
                shown = []

                def summary(_command, operation, _directory, *, input_text, executable, captured=shown):
                    self.assertEqual((operation, executable), ("summary", ROOT / "tgcloud-host"))
                    evidence = json.loads(input_text)
                    captured.append(evidence)
                    return json.dumps({"schema": 1, "outcome": "failed" if evidence["failed"] else "completed",
                        "checks": evidence["checks"], "actual_version": VERSION,
                        "readiness": {**dict.fromkeys(readiness.LABELS, "ok"), "destination": "partial"},
                        "log_rotation": None})

                stack.enter_context(patch.object(install.host_cli, "deployment_tool", return_value=ROOT / "tgcloud-host"))
                stack.enter_context(patch.object(install.host_cli, "checked_output", side_effect=summary))
                stack.enter_context(patch.object(install.terminal, "show_setup_credentials"))
                if mode == "https":
                    self.run_plan(plan)
                else:
                    for module, name, value in (
                        (lan, "edition_lock", nullcontext()),
                        (lan, "validate_environment", None),
                        (install.upgrade, "recheck_plan", self.instance),
                        (install.preflight, "resource_check", None),
                        (install, "apply_base", None),
                        (instances, "discover_for_install", self.instance),
                    ):
                        stack.enter_context(patch.object(module, name, return_value=value))
                    stack.enter_context(patch.object(lan, "native_entry", side_effect=[{"saved": None, "running": True}, {}, {}]))
                    scope = self.assertRaisesRegex(RuntimeError, "WebDAV") if write == "failed" else nullcontext()
                    with scope:
                        lan.execute(plan, RELEASE, ROOT, ROOT, self.session, self.log, self.ui, verify=write == "failed")
                self.assertEqual(len(shown), 1)
                self.assertEqual(shown[0]["mode"], mode)
                self.assertEqual(shown[0]["checks"]["webdav"], write)
                self.assertEqual(shown[0]["failed"], write == "failed")
                self.assertEqual(plan.feedback.checks["base"], "ok")
                self.assertEqual(plan.feedback.checks["entry"], "ok")
                self.assertIn("尚未全部确认（最近观察）", self.messages[-1])
                self.assertEqual(self.ui.confirm.call_count, int(write != "not_run"))
                commands = self.session.run.call_args_list
                self.assertEqual(len(commands), int(write != "not_run"))
                if commands:
                    command = shlex.split(commands[0].args[0])
                    self.assertEqual(command[2:4], ["install-acceptance", "webdav"])
                    self.assertEqual(command[-1], "--yes")
                self.assertEqual((self.root / ".env").read_bytes(), original_instance.raw_config)
                self.assertEqual(database.read_bytes(), original_db)

    def test_interruption_does_not_probe_or_claim_rollback_and_original_exception_survives(self):
        plan = self.plan()
        with patch.object(install.readiness, "inspect") as inspect, self.assertRaises(KeyboardInterrupt), install.execution_feedback(
            plan, RELEASE, self.session, self.log, mode="https"
        ) as report:
            report.stage = "WebDAV 写入验收"
            report.checks.update(base="ok", entry="ok")
            raise KeyboardInterrupt
        inspect.assert_not_called()
        self.assertIsNone(self.log.operation)
        self.assertIn("操作中断", self.messages[-1])
        self.assertIn("不假定已回退", self.messages[-1])

    def test_interruption_during_readiness_and_closed_terminal_do_not_erase_state(self):
        plan = self.plan()
        with patch.object(install.readiness, "inspect", side_effect=KeyboardInterrupt), self.assertRaises(KeyboardInterrupt), install.execution_feedback(
            plan, RELEASE, self.session, self.log, mode="https"
        ) as report:
            report.checks["entry"] = "ok"
        self.assertTrue(plan.feedback.interrupted)
        self.assertIsNone(self.log.operation)
        with self.assertRaisesRegex(RuntimeError, "original failure"), install.execution_feedback(
            plan, RELEASE, self.session, Mock(side_effect=OSError("closed")), mode="https"
        ):
            raise RuntimeError("original failure")

    def test_base_requires_original_success_exit_markers_and_preserved_env(self):
        for result in ((1, PIP_WARNING + "\nE: broken repository\n" + SUCCESS),
                       (0, "TGCLOUD_BOT_HEALTH=healthy\n"), (0, "TGCLOUD_RESULT=SUCCESS\n")):
            with self.subTest(result=result):
                plan = self.plan()
                plan.feedback = feedback()
                self.session.run.return_value = result
                with patch.object(install.architecture, "check_docker"), nullcontext(), patch(
                    "tgcloud.deployment.proxy.external_entry.apply_payload_network"
                ), patch.object(install.upgrade, "record_release") as record, self.assertRaises(RuntimeError):
                    install.apply_base(plan, RELEASE, ROOT, self.session, self.log)
                record.assert_not_called()
        plan = self.plan()
        plan.feedback = feedback()
        self.session.run.return_value = (0, SUCCESS)
        with patch.object(install.architecture, "check_docker"), patch.object(install.architecture, "check_container"), nullcontext(), patch("tgcloud.deployment.proxy.external_entry.apply_payload_network"), patch.object(
            configuration, "regular_private", side_effect=lambda path: path.read_bytes()
        ), patch.object(install.upgrade, "record_release") as record:
            # This test owns a runner-user fixture, not a root-owned installation.
            # Exercise the real owner/mode policy separately below; keep real bytes here.
            install.apply_base(plan, RELEASE, ROOT, self.session, self.log)
            self.assertEqual(plan.feedback.checks["config"], "ok")
            record.assert_called_once()
            record.reset_mock()
            with patch.object(configuration, "regular_private", return_value=b"CHANGED"), self.assertRaisesRegex(RuntimeError, ".env"):
                install.apply_base(plan, RELEASE, ROOT, self.session, self.log)
            self.assertEqual(plan.feedback.checks["config"], "failed")
            record.assert_not_called()

    def test_private_config_still_requires_root_and_restrictive_permissions(self):
        path = self.root / ".env"
        # Only POSIX metadata is simulated, so the unchanged production guard
        # runs on non-root Linux runners and Windows without sudo or a skip.
        for uid, mode in ((1001, 0o600), (0, 0o640), (0, 0o604), (0, 0o644)):
            info = SimpleNamespace(st_uid=uid, st_mode=stat.S_IFREG | mode, st_size=len(self.instance.raw_config))
            with self.subTest(uid=uid, mode=oct(mode)), patch.object(
                configuration, "os", SimpleNamespace(name="posix")
            ), patch.object(Path, "stat", autospec=True, return_value=info), self.assertRaisesRegex(ValueError, "root"):
                configuration.regular_private(path)
        info = SimpleNamespace(st_uid=0, st_mode=stat.S_IFREG | 0o600, st_size=len(self.instance.raw_config))
        with patch.object(configuration, "os", SimpleNamespace(name="posix")), patch.object(
            Path, "stat", autospec=True, return_value=info
        ):
            self.assertEqual(configuration.regular_private(path), self.instance.raw_config)

    def test_cli_exit_codes_distinguish_skipped_passed_and_failed_webdav(self):
        for verify, confirmation, verify_result, expected in (
            (False, None, (0, ""), 0), (True, False, (0, ""), 0),
            (True, True, (0, "TGCLOUD_DESTINATION=OK\n"), 0),
            (True, True, (1, "TGCLOUD_DESTINATION=OK\n"), 1),
        ):
            with self.subTest(verify=verify, confirmation=confirmation), ExitStack() as stack:
                instance = replace(self.instance, version=VERSION)
                plan = install.Plan(instance, "upgrade", self.plan().manager)
                session, ui, client = Mock(), Mock(), Mock()
                ui.confirm.side_effect = [True] + ([confirmation] if verify else [])
                session.run.side_effect = lambda command, _result=verify_result, **_: _result if "manage.sh verify" in command else (0, "unknown")
                client.resolve.return_value, client.download.return_value = RELEASE, ROOT
                for target, name, value in (
                    (vps.preflight, "validate_host", None), (vps.preflight.architecture, "check_docker", None),
                    (instances, "docker_inventory", set()), (instances, "discover", instance),
                    (instances, "check_foreign_gateway", None), (install.preflight, "resource_check", None),
                    (install.upgrade, "assert_unmodified", None), (install, "apply_base", None),
                    (install, "make_plan", plan), (vps, "LocalSession", session),
                    (releases, "ReleaseClient", client), (vps.terminal, "Terminal", ui),
                    (vps, "SafeLog", SafeLog(self.messages.append)), (install, "edition_lock", nullcontext()),
                    (vps.runtime, "check_destination", None), (vps.runtime_installer, "install_release", None),
                    (vps.runtime, "lifecycle_lock", nullcontext()),
                ):
                    stack.enter_context(patch.object(target, name, return_value=value))
                arguments = ["--edition", self.product.key, "--source-dir", str(ROOT)] + (["--verify"] if verify else [])
                self.assertEqual(vps.main(arguments), expected)
                self.assertEqual(ui.confirm.call_count, 2 if verify else 1)
                writes = [call for call in session.run.call_args_list if "manage.sh verify" in call.args[0]]
                self.assertEqual(len(writes), int(verify and confirmation is True))

    def test_friendly_marker_recognizes_https_ok_marker(self):
        from tgcloud.deployment.ui.presentation import friendly_marker
        self.assertEqual(friendly_marker("TGCLOUD_HTTPS=OK"), "HTTPS 入口配置：通过")
        self.assertNotIn("未识别", friendly_marker("TGCLOUD_HTTPS=OK"))


if __name__ == "__main__":
    unittest.main()
