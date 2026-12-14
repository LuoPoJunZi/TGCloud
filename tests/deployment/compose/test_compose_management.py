"""Host-only Compose maintenance, private copies and conservative rollback."""
from __future__ import annotations

import hashlib
import json
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from contextlib import closing, nullcontext
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from tests.deployment.proxy.test_external_proxy import entry as external_nginx_entry
from tests.fixtures import ROOT
from tests.fixtures.compose import write_candidate
from tests.fixtures.compose_https import ComposeHttpsFixture
from tgcloud.compose import access, https, lifecycle, maintenance, management, releases
from tgcloud.compose.webdav import ComposeWebDAV
from tgcloud.deployment.profiles import PRODUCTS
from tgcloud.deployment.proxy import external_entry
from tgcloud.deployment.proxy import manager as proxy_manager
from tgcloud.deployment.proxy.docker_nginx import DockerNginx
from tgcloud.deployment.proxy.state import ProxyEnvironment, ProxyReport
from tgcloud.persistence.control import handle


class ManagementTests(unittest.TestCase):
    def setUp(self):
        self.fixture = ComposeHttpsFixture()
        self.fixture.setUp()
        self.addCleanup(self.fixture.doCleanups)
        patch.object(management, "owned_file", side_effect=lambda path, **_: path.read_bytes()).start()

    def manager(self, edition="clouddrive2"):
        core, _ = self.fixture.candidate(edition)
        return management.ComposeManagement(core.root, core.session, self.fixture.log, Mock(), source=ROOT)

    def test_both_editions_discover_read_only_and_keep_container_identity(self):
        for edition in PRODUCTS:
            self.fixture.containers.clear()
            manager = self.manager(edition)
            found = manager.discover()
            self.assertEqual(found.deployment_mode, "compose")
            self.assertEqual(found.product.key, edition)
            self.assertEqual(found.container_ids, ("2" * 64, "1" * 64))
            self.assertEqual(manager.recheck(found).raw_config, found.raw_config)
        self.assertFalse(any(token in command for command in self.fixture.commands for token in (" stop ", " up ", "restart")))

    def test_replaced_container_and_foreign_mount_are_refused(self):
        manager = self.manager()
        found = manager.discover()
        self.fixture.containers[manager.product.bot_container]["id"] = "f" * 64
        with self.assertRaises(ValueError):
            manager.recheck(found)
        self.fixture.containers[manager.product.bot_container]["mounts"][0]["Source"] = str(self.fixture.directory / "unrelated")
        with self.assertRaises(ValueError):
            manager.discover()

    def test_script_labels_or_files_never_enter_compose_maintenance(self):
        for edition in PRODUCTS:
            self.fixture.containers.clear()
            manager = self.manager(edition)
            for container in self.fixture.containers.values():
                container["labels"].pop("com.tgcloud.install-mode")
            with self.assertRaises(ValueError):
                manager.discover()
            for container in self.fixture.containers.values():
                container["labels"]["com.tgcloud.install-mode"] = "compose"
            for name in ("app", "remote_install.sh", "tgcloud-release.json"):
                path = manager.root / name
                path.write_text("synthetic-script-owner")
                with self.assertRaisesRegex(ValueError, "一键脚本部署文件"):
                    manager.discover()
                self.assertEqual(path.read_text(), "synthetic-script-owner")
                path.unlink()

    def test_legacy_official_formats_are_rejected(self):
        manager = self.manager()
        path = manager.root / 'compose-bundle.json'
        original = json.loads(path.read_text())
        for number in (1, 2, 3):
            path.write_text(json.dumps(original | {'format': number}))
            with self.assertRaises(ValueError):
                manager.discover()

    def test_menu_reuses_shared_business_and_has_own_lifecycle(self):
        for name in ("logs", "verify", "readiness", "listening"):
            self.assertNotIn(name, management.ComposeManagement.__dict__)
        for name in ("upgrade", "remove", "backups", "external_webdav", "control"):
            self.assertIn(name, management.ComposeManagement.__dict__)
        manager = self.manager()
        manager.project = "test"
        command = manager.compose_command("up", "-d", manager.product.bot_service)
        self.assertIn("--project-name test", command)
        self.assertIn("--project-directory", command)
        self.assertNotIn(" down", command)
        self.fixture.containers[manager.product.bot_container]["status"] = "created"
        (manager.root / "data" / "existing-state").write_text("synthetic")
        with patch.object(lifecycle, "upgrade") as upgrade:
            instance = manager.discover()
            self.assertFalse(instance.bot_pending_start)
            manager.upgrade(instance)
        upgrade.assert_called_once_with(manager, instance)

    def test_control_pause_uses_authorized_endpoint_without_stopping_gateway(self):
        manager = self.manager()
        found = manager.discover()
        found.running = True
        manager.ui.ask.return_value = "7"
        manager.ui.confirm.return_value = True
        with patch.object(manager, "recheck", return_value=found), patch.object(
            management, "edition_lock", return_value=nullcontext()
        ), patch(
            "tgcloud.deployment.ops.feature_settings.request", return_value={"queue": {"paused": True, "active": 1}}
        ) as request:
            self.assertTrue(manager.control(found))
        self.assertEqual(request.call_args.args[2], "queue-pause")
        self.assertFalse(any("docker stop" in value for value in self.fixture.commands))

    def test_managed_first_setup_resumes_after_port_conflict_and_waits_to_start_bot(self):
        manager = self.manager()
        manager.discover()
        product = manager.product
        gateway = self.fixture.containers.pop(product.storage_container)
        bot = self.fixture.containers.pop(product.bot_container)
        proxy = manager.proxy()
        plan = {"format": 1, "owner": access.OWNER, "edition": product.key,
                "mode": "managed", "domain": "panel.example.com", "email": ""}
        blocked = ProxyEnvironment("OK", "OK", "FOREIGN", "FOREIGN",
                                   ("192.0.2.50",), (), ("192.0.2.50",))
        ready = ProxyReport(plan["domain"], "healthy", "HTTPS ready", ())
        not_configured = ProxyReport("", "not_configured", "", ())
        events = []

        def docker(command, **_):
            if command.endswith("up -d " + product.key):
                self.fixture.containers[product.storage_container] = gateway
                events.append("gateway")
            elif " create " in command and command.endswith(product.bot_service):
                bot["status"] = "created"
                self.fixture.containers[product.bot_container] = bot
                events.append("create_bot")
            elif command.endswith("up -d --no-build --pull never " + product.bot_service):
                bot.update(status="running", running=True)
                events.append("start_bot")
            else:
                self.fail(command)

        def confirm(prompt):
            if "现在启动 Bot" in prompt:
                self.assertFalse(bot["running"])
                self.assertIn("请打开 https://panel.example.com", "\n".join(self.fixture.messages))
                events.append("confirm_bot")
                return events.count("confirm_bot") == 2
            return True

        def issue(domain, email):
            self.assertEqual((domain, email), ("panel.example.com", ""))
            self.assertEqual(bot["status"], "created")
            events.append("issue_certificate")
            return ready

        manager.ui.confirm.side_effect = confirm
        manager.ui.ask.return_value = "0"
        saved_config = (manager.root / ".env").read_bytes()
        with (
            patch.object(management.preflight, "validate_host"),
            patch.object(management.architecture, "check_environment"),
            patch.object(releases, "verify_tools"),
            patch.object(management, "initialize", return_value=True),
            patch.object(management, "ComposeManagement", return_value=manager),
            patch.object(access, "read_access", return_value=plan),
            patch.object(lifecycle, "edition_lock", return_value=nullcontext()),
            patch.object(lifecycle.runtime, "operation_lock", return_value=nullcontext()),
            patch.object(manager, "checked_run", side_effect=docker),
            patch.object(manager, "proxy", return_value=proxy),
            patch.object(proxy, "inspect_status", side_effect=[not_configured, not_configured, ready]),
            patch.object(proxy, "probe", side_effect=[blocked, replace(blocked, port_80="FREE", port_443="FREE")]),
            patch.object(DockerNginx, "candidates", return_value=[]),
            patch.object(proxy, "configure", side_effect=issue) as certificate,
        ):
            self.assertEqual(management.main(["--root", str(manager.root)], session=manager.session,
                                             ui=manager.ui, log=manager.log), 0)
            self.assertEqual(events, ["gateway", "create_bot"])
            self.assertIn("端口 80/443 已被非 TGCloud 服务占用", "\n".join(self.fixture.messages))
            self.assertTrue(manager.discover().bot_pending_start)
            certificate.assert_not_called()
            self.assertIsNone(manager.dispatch_action("upgrade", manager.discover()))
            self.assertEqual(events[-3:], ["gateway", "issue_certificate", "confirm_bot"])
            self.assertFalse(bot["running"])
            self.assertIsNone(manager.dispatch_action("upgrade", manager.discover()))
        self.assertEqual(events[-3:], ["gateway", "confirm_bot", "start_bot"])
        certificate.assert_called_once_with("panel.example.com", "")
        self.assertEqual(events.count("create_bot"), 1)
        self.assertEqual((manager.root / ".env").read_bytes(), saved_config)
        self.assertTrue(manager.discover().running)

    def test_first_setup_reuses_existing_nginx_and_keeps_bot_stopped_until_https_passes(self):
        manager = self.manager()
        product = manager.product
        bot = self.fixture.containers[product.bot_container]
        bot.update(status="created", running=False)
        domain = "panel.example.com"
        plan = {"format": 1, "owner": access.OWNER, "edition": product.key,
                "mode": "managed", "domain": domain, "email": ""}
        state_file = self.fixture.proxy / "state/domains.json"
        cron = self.fixture.directory / "renewal-cron"
        sites = self.fixture.directory / "sites"
        sites.mkdir()
        old_site = sites / "existing.conf"
        old_site.write_text("server { server_name existing.example.com; }", encoding="utf-8")
        old_cert = self.fixture.directory / "existing.pem"
        old_cert.write_bytes(b"existing certificate")
        site = sites / "tgcloud-clouddrive2.conf"
        config_before = (manager.root / ".env").read_bytes()
        initialized = https.ComposeExternalEntry.__init__
        owner = {"name": "edge", "kind": "external_docker", "network": "host", "reason": ""}
        published = []
        events = []

        def adapter_at_fixture(adapter, *args):
            initialized(adapter, *args)
            adapter.directory = sites
            adapter.assets = sites / "tgcloud-assets"

        def probe(_proxy, command, **_):
            if command.startswith("test -f "):
                return int(not state_file.is_file()), ""
            return 0, "\n".join("TGCLOUD_PROXY_" + marker for marker in (
                "CORE=OK", "DOCKER=OK", "PORT_80=FOREIGN", "PORT_443=FOREIGN",
                "DNS_A=192.0.2.50", "LOCAL_IPS=192.0.2.50"))

        def commit(_proxy, state):
            state_file.write_text(json.dumps(state), encoding="utf-8")

        def reload(_):
            published.append(site.read_text(encoding="utf-8") if site.exists() else "")
            self.assertTrue(old_site.exists())
            self.assertEqual(old_cert.read_bytes(), b"existing certificate")

        route_ready = iter((False, False, False, True))
        webroot = Mock(side_effect=[None, ValueError("Webroot 尚未加载"), None])

        def route(_domain):
            if not next(route_ready, True):
                events.append("unhealthy")
                raise ValueError("TLS 自检失败")
            events.append("healthy")

        def docker(command, **_):
            if command.endswith("up -d --no-build --pull never " + product.bot_service):
                bot.update(status="running", running=True)
                events.append("start_bot")
            else:
                self.assertTrue(command.endswith("up -d " + product.key), command)

        def confirm(prompt):
            if "现在启动 Bot" in prompt:
                self.assertEqual(events[-1], "healthy")
                self.assertIn("请打开 https://" + domain, "\n".join(self.fixture.messages))
                events.append("confirm_bot")
            return True

        manager.ui.ask.return_value = "1"
        manager.ui.confirm.side_effect = confirm
        external_command = Mock(return_value="active")
        certbot = Mock()
        with (
            patch.object(access, "read_access", return_value=plan),
            patch.object(lifecycle, "edition_lock", return_value=nullcontext()),
            patch.object(lifecycle.runtime, "operation_lock", return_value=nullcontext()),
            patch.object(manager, "checked_run", side_effect=docker),
            patch.object(proxy_manager, "PROXY_ROOT", str(self.fixture.proxy)),
            patch.object(proxy_manager.DomainProxyManager, "_commit_state", commit),
            patch.object(https, "atomic_private", side_effect=lambda path, value: path.write_text(json.dumps(value))),
            patch.object(https.ComposeProxyManager, "_run", probe),
            patch.object(https.ComposeExternalEntry, "__init__", adapter_at_fixture),
            patch.object(external_entry, "CRON", cron),
            patch.object(external_entry.time, "sleep") as retry_wait,
            patch.multiple(external_entry.ExternalEntry, setup_assets=Mock(), verify_webroot=webroot,
                           obtain=Mock(), certbot=certbot, certificate_valid=Mock(return_value=True),
                           disk_fingerprint=Mock(return_value="a" * 64), check_route=Mock(side_effect=route)),
            patch.multiple(DockerNginx, candidates=Mock(return_value=[owner]),
                           plan=Mock(side_effect=lambda *_: external_nginx_entry()),
                           revalidate=Mock(side_effect=lambda *_a, **_kw: ({}, external_nginx_entry())),
                           check_ports=Mock(), config=Mock(return_value={}), syntax=Mock(), reload=Mock(side_effect=reload),
                           command=external_command),
        ):
            manager.dispatch_action("upgrade", manager.discover())
            self.assertEqual(events, ["unhealthy", "unhealthy"], "\n".join(self.fixture.messages))
            self.assertFalse(site.exists())
            self.assertFalse(cron.exists())
            self.assertFalse(bot["running"])
            manager.dispatch_action("upgrade", manager.discover())
            self.assertEqual(manager.proxy().inspect_status().state, "healthy")
            https.run_action("renew-external", manager.core, manager.proxy(), manager.ui)
            self.assertEqual(certbot.call_args.args[0][:3], ["renew", "--cert-name", domain])
        self.assertEqual(events[:7], ["unhealthy", "unhealthy", "unhealthy", "healthy", "healthy", "confirm_bot", "start_bot"])
        self.assertEqual(webroot.call_count, 3)
        self.assertEqual(retry_wait.call_count, 3)
        self.assertIn("server_name " + domain, site.read_text(encoding="utf-8"))
        self.assertEqual(published.count(""), 1)
        self.assertEqual(old_site.read_text(encoding="utf-8"), "server { server_name existing.example.com; }")
        self.assertEqual(old_cert.read_bytes(), b"existing certificate")
        self.assertIn("https.sh", cron.read_text(encoding="utf-8"))
        self.assertIn("renew-external", cron.read_text(encoding="utf-8"))
        self.assertEqual((manager.root / ".env").read_bytes(), config_before)
        self.assertTrue(all(call.args[0][0] == "systemctl" for call in external_command.call_args_list))

    def test_addon_checks_compose_owner_and_never_redeploys_business_services(self):
        manager = self.manager()
        found = manager.discover()
        service = ComposeWebDAV(manager)
        self.assertEqual(service.selected(manager.product, str(manager.root), manager.session, manager.log).directory, found.directory)
        with self.assertRaises(ValueError):
            service.selected(manager.product, str(manager.root / "foreign"), manager.session, manager.log)
        with self.assertRaises(ValueError):
            service.selected(SimpleNamespace(key="unsupported"), None, manager.session, manager.log)
        self.assertFalse(any(" restart " in value or " up " in value for value in self.fixture.commands))


class OfflineToolsTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        write_candidate(self.root / "bundle")
        self.root = self.root / "bundle"

    def test_tools_verify_and_help_work_without_bot_dependencies_from_other_cwd(self):
        releases.verify_tools(self.root)
        command = [sys.executable, "-I", "-S", "-B", "-c", ("import runpy,sys;sys.path.insert(0,sys.argv.pop(1));"
                   "runpy.run_module('tgcloud.compose.management',run_name='__main__')"), str(self.root / "https-tools/src"), "--help"]
        result = subprocess.run(command, cwd=self.root.parent, capture_output=True, text=True, check=False, timeout=30)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("uninstall", result.stdout)
        self.assertNotIn("ModuleNotFoundError", result.stderr)

    def test_changed_missing_extra_and_empty_directory_are_rejected(self):
        path = self.root / "https-tools/src/tgcloud/version.py"
        original = path.read_bytes()
        path.write_bytes(original + b"\n# edited\n")
        with self.assertRaises(ValueError):
            releases.verify_tools(self.root)
        path.write_bytes(original)
        path.unlink()
        with self.assertRaises(ValueError):
            releases.verify_tools(self.root)
        path.write_bytes(original)
        (self.root / "https-tools/unrecognized").mkdir()
        with self.assertRaises(ValueError):
            releases.verify_tools(self.root)

    def test_download_never_falls_back_to_main(self):
        with patch('urllib.request.urlopen', side_effect=AssertionError('offline only')), self.assertRaises(ValueError):
            releases.download('clouddrive2', self.root)

    def test_early_bundle_without_helpers_stops_before_docker_or_initialization(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder).resolve()
            (root / "compose-bundle.json").write_text('{"format":1}')
            logs, session, ui = [], Mock(), Mock()
            from tgcloud.deployment.host import SafeLog
            with patch.object(management.preflight, "validate_host"), patch.object(
                management.architecture, "check_environment"
            ), patch.object(management, "owned_file", side_effect=lambda path: path.read_bytes()), patch.object(
                management, "initialize"
            ) as initialize:
                result = management.main(["status", "--root", str(root)], session=session, ui=ui, log=SafeLog(logs.append))
            self.assertEqual(result, 1)
            self.assertIn("必要文件缺失或经过链接", "\n".join(logs))
            session.run.assert_not_called()
            ui.confirm.assert_not_called()
            initialize.assert_not_called()
            self.assertEqual({path.name for path in root.iterdir()}, {"compose-bundle.json"})

    def test_local_candidate_verifies_complete_copy_without_network(self):
        with tempfile.TemporaryDirectory() as folder:
            candidate = releases.candidate(self.root, Path(folder).resolve() / 'candidate')
            self.assertEqual(releases.verify_tools(candidate), releases.verify_tools(self.root))

    def test_bad_checksum_stops_before_copy_or_candidate_execution(self):
        code = self.root / 'build-context/app/tgcloud/version.py'
        code.write_bytes(b'raise AssertionError("must never execute candidate")\n')
        destination = self.root / 'rejected'
        with self.assertRaises(ValueError):
            releases.candidate(self.root, destination)
        self.assertFalse(destination.exists())

    def test_private_config_compare_and_swap_preserves_changed_input(self):
        path = self.root / "private-test"
        path.write_bytes(b"newer-user-config")
        with patch.object(maintenance, "owned_file", side_effect=lambda path, **_: path.read_bytes()), self.assertRaises(ValueError):
            maintenance.replace_private(path, b"candidate", expected=b"previous")
        self.assertEqual(path.read_bytes(), b"newer-user-config")


class LifecycleTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        self.instance = SimpleNamespace(version="0.0.1", running=True, container_ids=("b" * 64, "c" * 64))
        self.manager = SimpleNamespace(root=self.root, product=PRODUCTS["clouddrive2"], ui=Mock(), log=Mock(), session=Mock(),
            core=SimpleNamespace(info={"format": 4, "source_sha256": "a" * 64}, validate=Mock(return_value={
                PRODUCTS["clouddrive2"].bot_container: {"running": True}, PRODUCTS["clouddrive2"].storage_container: {"running": True}})),
            checked_run=Mock(), recheck=Mock(return_value=self.instance), compose_command=lambda *args, **kwargs: "compose " + " ".join(args))
        self.manager.ui.ask.return_value = ""
        self.manager.ui.confirm.return_value = True
        self.candidate = self.root / "candidate"
        self.candidate.mkdir()
        self.info = {"version": "0.0.1", "source_sha256": "b" * 64, "project": "tgcloud"}
        patch.object(lifecycle.runtime, "metadata", return_value=self.info).start()
        patch.object(https, "local_image_identity", return_value="sha256:" + "c" * 64).start()
        self.journals = []
        for name, value in (("edition_lock", nullcontext()), ("atomic_private", None), ("scheduler_state", (True, 0))):
            replacement = patch.object(lifecycle, name, return_value=value).start()
            if name == "atomic_private":
                replacement.side_effect = lambda path, record: self.journals.append(dict(record))
        patch.object(lifecycle.runtime, "operation_lock", return_value=nullcontext()).start()
        patch.object(lifecycle.releases, "candidate", return_value=self.candidate).start()
        patch.object(lifecycle.backup, "create", return_value=self.root / "backup.tar.gz").start()
        patch.object(lifecycle.backup, "container", side_effect=lambda session, name: {
            "id": "b" * 64 if name == self.manager.product.bot_container else "c" * 64, "running": True}).start()
        patch.object(lifecycle, "public_files", side_effect=lambda root: {"release-file": b"candidate" if root == self.candidate else b"old"}).start()
        self.switch = patch.object(lifecycle, "switch_public").start()
        self.addCleanup(patch.stopall)

    def test_failed_pull_restores_services_without_replacing_database(self):
        # Local builds now precede the transaction. Fail at the consistent
        # backup, after Bot stop, to keep exercising the real rollback path.
        lifecycle.backup.create.side_effect = RuntimeError("synthetic backup failure after Bot stop")
        with self.assertRaises(RuntimeError):
            lifecycle.upgrade(self.manager, self.instance)
        self.assertEqual(self.journals[-1]["phase"], "rolled-back")
        self.switch.assert_not_called()
        self.assertIn("docker stop -t 45 " + "b" * 64,
                      [call.args[0] for call in self.manager.checked_run.call_args_list])

    def test_changed_instance_is_not_started_during_rollback(self):
        # The first two checks precede/finish the candidate build. The third
        # is the rollback check, and must reject the changed container owner.
        self.manager.recheck.side_effect = [self.instance, self.instance, ValueError("synthetic changed owner")]
        lifecycle.backup.create.side_effect = RuntimeError("synthetic backup failure after Bot stop")
        with self.assertRaises(RuntimeError):
            lifecycle.upgrade(self.manager, self.instance)
        self.assertFalse(any("up -d" in call.args[0] for call in self.manager.checked_run.call_args_list))
        self.assertNotEqual(self.journals[-1]["phase"], "rolled-back")

    def test_failed_new_bot_keeps_new_database_stops_bot_and_records_review(self):
        with patch.object(lifecycle, "wait_for_bot", side_effect=RuntimeError("synthetic health failure")), self.assertRaises(RuntimeError):
            lifecycle.upgrade(self.manager, self.instance)
        self.assertEqual(self.journals[-1]["phase"], "needs-review")
        self.switch.assert_called_once()
        self.assertIn("stop " + self.manager.product.bot_service, self.manager.checked_run.call_args.args[0])
        self.assertFalse(any("restore" in call.args[0] for call in self.manager.checked_run.call_args_list))

    def test_success_retains_pause_and_checks_identity_before_build_after_build_and_after_backup(self):
        with patch.object(lifecycle, "wait_for_bot", return_value={"version": "1.5.7"}):
            lifecycle.upgrade(self.manager, self.instance)
        self.assertEqual(self.journals[-1]["phase"], "completed")
        # lifecycle.upgrade checks before building, after the candidate image
        # check, and after the consistent backup, before promoting files.
        self.assertEqual(self.manager.recheck.call_args_list,
                         [unittest.mock.call(self.instance)] * 3)
        self.assertFalse(any("queue-resume" in call.args[0] for call in self.manager.checked_run.call_args_list))

    def test_stopped_bot_recreated_without_start_and_restored_on_compose_failure(self):
        self.instance.running = False
        self.instance.raw_config = b"TEST=1"
        patch.object(lifecycle, "owned_file", return_value=self.instance.raw_config).start()
        product = self.manager.product
        containers = self.manager.core.validate.return_value
        containers[product.storage_container]["id"] = self.instance.container_ids[1]
        bot = containers[product.bot_container]
        lifecycle.backup.container.side_effect = lambda session, name: {
            "id": containers[name]["id"], "running": containers[name]["running"]}
        for fail in (False, True):
            bot.update(id=self.instance.container_ids[0], running=False, status="exited", image_id="old")

            def run(command, *, fail=fail, **kwargs):
                if not command.endswith(" " + product.bot_service):
                    return
                self.assertIn("--no-start", command)
                self.assertIn("--no-deps", command)
                restoring = bot["status"] == "created"
                bot.update(id=("e" if restoring else "d") * 64, status="created",
                           image_id="old" if restoring else "sha256:" + "c" * 64)
                if fail and not restoring:
                    raise RuntimeError("Compose failed after creation")

            self.manager.checked_run.side_effect = run
            with self.subTest(fail=fail), patch.object(lifecycle, "wait_for_bot") as wait:
                if fail:
                    with self.assertRaisesRegex(RuntimeError, "after creation"):
                        lifecycle.upgrade(self.manager, self.instance)
                else:
                    lifecycle.upgrade(self.manager, self.instance)
                wait.assert_not_called()
                self.assertEqual(self.journals[-1]["phase"], "rolled-back" if fail else "completed")
                self.assertEqual(bot["image_id"], "old" if fail else "sha256:" + "c" * 64)
                self.assertFalse(bot["running"])

    def test_stopped_bot_removed_before_compose_failure_restores_files_and_recreates_old_bot(self):
        self.instance.running = False
        self.instance.raw_config = b"TEST=1"
        patch.object(lifecycle, "owned_file", return_value=self.instance.raw_config).start()
        product = self.manager.product
        containers = self.manager.core.validate.return_value
        containers[product.storage_container]["id"] = self.instance.container_ids[1]
        bot = containers[product.bot_container]
        bot.update(id=self.instance.container_ids[0], running=False, status="exited", image_id="old")
        state_holder = {"bot_present": True}

        def container_lookup(session, name):
            if name == product.storage_container:
                return {"id": containers[name]["id"], "running": containers[name]["running"]}
            if not state_holder["bot_present"]:
                return None
            return {"id": bot["id"], "running": bot["running"]}

        lifecycle.backup.container.side_effect = container_lookup

        def validate(*, loopback=True, require_running=True, allow_missing=False):
            if not state_holder["bot_present"]:
                if not allow_missing:
                    raise RuntimeError("missing bot")
                return {product.storage_container: containers[product.storage_container]}
            return containers

        self.manager.core.validate.side_effect = validate

        def run(command, **kwargs):
            if not command.endswith(" " + product.bot_service):
                return
            self.assertIn("--no-start", command)
            self.assertIn("--no-deps", command)
            if state_holder["bot_present"]:
                state_holder["bot_present"] = False
                raise RuntimeError("Compose removed stopped container before failure")
            state_holder["bot_present"] = True
            bot.update(id="f" * 64, running=False, status="created", image_id="old")

        self.manager.checked_run.side_effect = run
        with self.assertRaisesRegex(RuntimeError, "removed stopped container"):
            lifecycle.upgrade(self.manager, self.instance)
        self.assertEqual(self.switch.call_count, 2)
        self.assertEqual(self.journals[-1]["phase"], "rolled-back")
        self.assertEqual(bot["image_id"], "old")
        self.assertFalse(bot["running"])

    def test_stopped_bot_failure_after_storage_recreation_still_rolls_back(self):
        self.instance.running = False
        self.instance.raw_config = b"TEST=1"
        patch.object(lifecycle, "owned_file", return_value=self.instance.raw_config).start()
        product = self.manager.product
        containers = self.manager.core.validate.return_value
        storage = containers[product.storage_container]
        storage["id"] = self.instance.container_ids[1]
        bot = containers[product.bot_container]
        bot.update(id=self.instance.container_ids[0], running=False, status="exited", image_id="old")
        lifecycle.backup.container.side_effect = lambda session, name: {
            "id": containers[name]["id"], "running": containers[name]["running"]}
        recreated_storage_id = "e" * 64

        def recheck(expected):
            return expected

        self.manager.recheck.side_effect = recheck

        def run(command, **kwargs):
            if command.endswith(" " + product.key):
                storage["id"] = self.instance.container_ids[1] if self.switch.call_count == 2 else recreated_storage_id
                return
            if command.endswith(" " + product.bot_service):
                restoring = bot["status"] == "created"
                bot.update(id=("f" if restoring else "d") * 64, status="created",
                           image_id="old" if restoring else "sha256:" + "c" * 64)
                if not restoring:
                    raise RuntimeError("Compose failed after storage recreation")

        self.manager.checked_run.side_effect = run
        with self.assertRaisesRegex(RuntimeError, "after storage recreation"):
            lifecycle.upgrade(self.manager, self.instance)
        self.assertEqual(self.switch.call_count, 2)
        self.assertEqual(self.journals[-1]["phase"], "rolled-back")
        self.assertEqual(bot["image_id"], "old")
        self.assertEqual(storage["id"], self.instance.container_ids[1])
        self.assertFalse(bot["running"])

    def test_stopped_bot_unknown_image_or_running_candidate_blocks_auto_rollback(self):
        self.instance.running = False
        self.instance.raw_config = b"TEST=1"
        patch.object(lifecycle, "owned_file", return_value=self.instance.raw_config).start()
        product = self.manager.product
        containers = self.manager.core.validate.return_value
        containers[product.storage_container]["id"] = self.instance.container_ids[1]
        bot = containers[product.bot_container]
        lifecycle.backup.container.side_effect = lambda session, name: {
            "id": containers[name]["id"], "running": containers[name]["running"]}
        for bad_state in (
            {"id": "d" * 64, "running": True, "status": "running", "image_id": "sha256:" + "c" * 64},
            {"id": "d" * 64, "running": False, "status": "created", "image_id": "sha256:" + "9" * 64},
        ):
            self.journals.clear()
            self.switch.reset_mock()
            bot.update(id=self.instance.container_ids[0], running=False, status="exited", image_id="old")

            def run(command, *, bad=bad_state, **kwargs):
                if command.endswith(" " + product.bot_service):
                    bot.update(bad)

            self.manager.checked_run.side_effect = run
            with self.subTest(bad_state=bad_state), self.assertRaisesRegex(ValueError, "未通过核验"):
                lifecycle.upgrade(self.manager, self.instance)
            self.assertNotEqual(self.journals[-1]["phase"], "rolled-back")
            self.switch.assert_called_once()

    def test_active_work_refuses_upgrade_before_backup_or_service_stop(self):
        with patch.object(lifecycle, "scheduler_state", return_value=(True, 1)), self.assertRaises(ValueError):
            lifecycle.upgrade(self.manager, self.instance)
        self.manager.checked_run.assert_not_called()
        self.switch.assert_not_called()

    def test_safe_cleanup_does_not_include_other_edition_or_exported_backup(self):
        # The real CD2 template binds /Config to clouddrive/config. A directory
        # named clouddrive2 is unknown data, not this gateway's managed scope.
        managed = {"data", "downloads", "logs", "config", "clouddrive"}
        for child in (*managed, "clouddrive/config", "unsupported/data", "clouddrive2/data", "backups"):
            path = self.root / child
            path.mkdir(parents=True, exist_ok=True)
            (path / "keep-test").write_text("synthetic")
        with patch.object(lifecycle.backup, "mountpoints", return_value=set()):
            trees, _files = lifecycle.cleanup_plan(self.manager)
        planned = {path.relative_to(self.root).as_posix() for tree in trees for path, *_ in tree}
        self.assertIn("clouddrive/config/keep-test", planned)
        self.assertEqual({Path(name).parts[0] for name in planned}, managed)
        self.assertTrue(planned.isdisjoint({"unsupported/data/keep-test", "clouddrive2/data/keep-test", "backups/keep-test"}))
        for tree in trees:
            lifecycle.remove_tree(tree)
        self.assertFalse((self.root / "clouddrive/config/keep-test").exists())
        self.assertTrue((self.root / "unsupported/data/keep-test").exists())
        self.assertTrue((self.root / "clouddrive2/data/keep-test").exists())
        self.assertTrue((self.root / "backups/keep-test").exists())

    def test_cleanup_mount_or_unsafe_late_scope_does_not_delete_earlier_data(self):
        path = self.root / "data"
        path.mkdir()
        (path / "kept").write_text("synthetic")
        # Exercise the actual protected FUSE mount path; no cloud mount exists
        # in this synthetic temporary directory.
        unsafe = self.root / "clouddrive/mounts"
        unsafe.mkdir(parents=True)
        with patch.object(lifecycle.backup, "mountpoints", return_value={unsafe}), self.assertRaises(ValueError):
            lifecycle.cleanup_plan(self.manager)
        self.assertTrue((path / "kept").exists())


class ResourceAndControlTests(unittest.TestCase):
    def test_resource_constraints_and_actual_inspection(self):
        for values in ({"TGCLOUD_BOT_MEMORY_LIMIT": "512M"}, {"TGCLOUD_BOT_PIDS_LIMIT": "0"}, {"TGCLOUD_BOT_CPUS": "nan"}):
            with self.subTest(values=values), self.assertRaises(ValueError):
                maintenance.validate_resources(values)
        values = {"TGCLOUD_BOT_MEMORY_LIMIT": "1G", "TGCLOUD_BOT_PIDS_LIMIT": "256", "TGCLOUD_BOT_CPUS": "0.5"}
        maintenance.validate_resources(values)
        manager = SimpleNamespace(product=PRODUCTS["clouddrive2"], checked_run=Mock(return_value="1073741824 500000000 256"))
        maintenance.verify_resource_limits(manager, values)
        self.assertNotIn("Config.Env", manager.checked_run.call_args.args[0])
        manager.checked_run.return_value = "0 0 0"
        with self.assertRaises(ValueError):
            maintenance.verify_resource_limits(manager, values)

    def test_queue_controls_are_admin_only_atomic_and_keep_tasks(self):
        with closing(sqlite3.connect(":memory:", isolation_level=None)) as connection:
            connection.executescript("CREATE TABLE service_meta(key TEXT PRIMARY KEY,value TEXT);CREATE TABLE tasks(state TEXT);")
            connection.executemany("INSERT INTO tasks VALUES(?)", [("queued",), ("uploading",), ("cleanup_pending",)])
            with self.assertRaises(ValueError):
                handle(connection, 123, {"admin_id": 456, "action": "queue-pause"})
            self.assertIsNone(connection.execute("SELECT value FROM service_meta").fetchone())
            for action, expected in (("queue-pause", True), ("queue-read", True), ("queue-resume", False)):
                result = handle(connection, 123, {"admin_id": 123, "action": action})
                self.assertEqual(result["queue"], {"paused": expected, "active": 2})
            self.assertEqual(connection.execute("SELECT COUNT(*) FROM tasks").fetchone()[0], 3)

    def test_encrypt_passphrase_is_only_stdin_and_plain_archive_is_kept(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder).resolve()
            source = root / "synthetic.tar.gz"
            source.write_bytes(b"private-test-archive")
            destination = root / "copy.gpg"
            calls = []
            def command(args, **kwargs):
                calls.append((args, kwargs))
                if "--symmetric" in args:
                    Path(args[args.index("--output") + 1]).write_bytes(b"synthetic-ciphertext")
                return SimpleNamespace(returncode=0)
            with patch.object(maintenance.shutil, "which", side_effect=lambda name: name), patch.object(
                maintenance.runtime, "private_config_file"
            ), patch.object(maintenance.subprocess, "run", side_effect=command):
                maintenance.encrypt_archive(source, destination, "SYNTHETIC-TEST-SECRET")
            self.assertEqual(destination.read_bytes(), b"synthetic-ciphertext")
            self.assertEqual(source.read_bytes(), b"private-test-archive")
            for args, kwargs in calls:
                self.assertNotIn("SYNTHETIC-TEST-SECRET", " ".join(args))
                self.assertNotIn("env", kwargs)
            self.assertEqual(calls[0][1]["input"], b"SYNTHETIC-TEST-SECRET\n")
            self.assertIn("--decrypt", calls[1][0])
            self.assertEqual(hashlib.sha256(source.read_bytes()).hexdigest(), hashlib.sha256(b"private-test-archive").hexdigest())

    def test_failed_encrypted_readback_does_not_publish_or_remove_plain_backup(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder).resolve()
            source, destination = root / "original.tar.gz", root / "copy.gpg"
            source.write_bytes(b"synthetic-archive")
            def command(args, **kwargs):
                if "--symmetric" in args:
                    Path(args[args.index("--output") + 1]).write_bytes(b"cipher")
                return SimpleNamespace(returncode=1 if "--decrypt" in args else 0)
            with patch.object(maintenance.shutil, "which", side_effect=lambda name: name), patch.object(
                maintenance.runtime, "private_config_file"
            ), patch.object(maintenance.subprocess, "run", side_effect=command), self.assertRaises(ValueError):
                maintenance.encrypt_archive(source, destination, "SYNTHETIC-PASSWORD")
            self.assertFalse(destination.exists())
            self.assertEqual(source.read_bytes(), b"synthetic-archive")


if __name__ == "__main__":
    unittest.main()
