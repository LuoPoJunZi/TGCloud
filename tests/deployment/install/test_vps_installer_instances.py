"""Offline boundary tests: no VPS, Docker daemon, Telegram or cloud requests."""

from __future__ import annotations

import ast
import json
import os
import shlex
import shutil
import sqlite3
import subprocess
import tempfile
import unittest
from contextlib import closing, nullcontext
from pathlib import Path
from unittest.mock import Mock, patch

import tgcloud.cli.vps as tgdep_vps
import tgcloud.deployment.configuration as tgdep_configuration
import tgcloud.deployment.instances as tgdep_instances
import tgcloud.deployment.lifecycle.install as tgdep_install
import tgcloud.deployment.lifecycle.upgrade as tgdep_upgrade
import tgcloud.deployment.payload as tgdep_payload
import tgcloud.deployment.preflight as tgdep_preflight
import tgcloud.deployment.releases as tgdep_releases
import tgcloud.deployment.ui.terminal as tgdep_terminal
from tests.fixtures import ROOT
from tgcloud.cli import vps as cli
from tgcloud.deployment import architecture, local_source
from tgcloud.deployment.host import LocalFiles, LocalSession, SafeLog, edition_lock
from tgcloud.deployment.profiles import PRODUCTS
from tgcloud.deployment.proxy.manager import (
    DomainProxyManager,
    ProxyEnvironment,
    empty_state,
)
from tgcloud.deployment.resources import GIB, StorageAssessment, VpsResources

from ._vps_installer_support import RELEASE, VALUES, report


class InstanceTests(unittest.TestCase):
    def setUp(self):
        # Orchestration fixtures have no daemon. Native platform refusal and
        # actual image inspection are exercised in test_architecture.py.
        for name in ("check_docker", "check_container"):
            boundary = patch.object(architecture, name)
            boundary.start()
            self.addCleanup(boundary.stop)
        self.private = tempfile.TemporaryDirectory()
        self.addCleanup(self.private.cleanup)
        # Windows hosted runners may expose TEMP through an 8.3 alias or a
        # junction. Canonicalize fixtures, not the production fail-closed checks.
        self.directory = Path(self.private.name).resolve() / "install"
        self.product = PRODUCTS["clouddrive2"]
        tgdep_payload.build_payload(ROOT, self.product, self.directory)
        identity = local_source.LocalSource(ROOT, self.product.app_version, "a" * 64)
        local_source.write_marker(self.directory, local_source.marker_for(self.directory, identity, state="ready"))
        for name in ("data", "config", "downloads", "logs", "clouddrive/config", "clouddrive/mounts"):
            (self.directory / name).mkdir(parents=True)
        self.raw = ("# retained comment\n" + "\n".join(k + "=" + v for k, v in tgdep_configuration.new_config(self.product, VALUES).items()) + "\n").encode()
        (self.directory / ".env").write_bytes(self.raw)
        (self.directory / ".env").chmod(0o600)
        self.instance = tgdep_instances.Instance(self.product, self.directory, True, self.product.app_version,
                                     False, tgdep_payload.gateway_image(ROOT, self.product), tgdep_configuration.parse_config(self.raw), self.raw, "a" * 64)
        self.log = SafeLog(lambda _text: None)
        # Instance and terminal scenarios remain entirely synthetic; dedicated
        # architecture/source tests exercise the real probe boundaries.
        for target, name in ((architecture, "check_docker"), (tgdep_instances, "check_foreign_gateway")):
            context = patch.object(target, name)
            context.start()
            self.addCleanup(context.stop)
        context = patch.object(local_source, "snapshot", side_effect=lambda path, **_: nullcontext(
            local_source.LocalSource(ROOT, self.product.app_version, "a" * 64)))
        context.start()
        self.addCleanup(context.stop)

    def test_current_newer_upgrade_and_major_boundaries(self):
        self.assertEqual(tgdep_upgrade.action_for(self.instance, RELEASE), "upgrade")
        self.assertEqual(tgdep_upgrade.action_for(self.instance, local_source.LocalSource(ROOT, self.instance.version, self.instance.source_digest)), "current")
        self.assertEqual(tgdep_upgrade.action_for(self.instance, local_source.LocalSource(ROOT, "0.0.0", "b" * 64)), "newer")
        with self.assertRaises(ValueError):
            tgdep_upgrade.action_for(self.instance, tgdep_releases.Release("v2.0.0", "b" * 40))

    def test_official_payload_with_crlf_is_not_a_local_edit(self):
        tgdep_upgrade.assert_unmodified(self.instance, ROOT)
        path = self.directory / "manage.sh"
        path.write_bytes(path.read_bytes().replace(b"\r\n", b"\n").replace(b"\n", b"\r\n"))
        # Local manifests protect exact bytes. Legacy newline normalization no
        # longer permits changing an already recorded standalone installation.
        with self.assertRaises(ValueError):
            tgdep_upgrade.assert_unmodified(self.instance, ROOT)
        path.write_bytes(path.read_bytes() + b"# LOCAL EDIT\n")
        with self.assertRaisesRegex(ValueError, "不一致"):
            tgdep_upgrade.assert_unmodified(self.instance, ROOT)

    def test_extra_app_source_is_not_overwritten(self):
        (self.directory / "app/custom.py").write_text("# private extension", encoding="utf-8")
        with self.assertRaises(ValueError):
            tgdep_upgrade.assert_unmodified(self.instance, ROOT)

    def test_partial_container_and_orphan_directory_stop(self):
        with patch.object(tgdep_configuration, "checked_directory", return_value=self.directory):
            for inventory in (set(), {self.product.bot_container}, {self.product.storage_container}):
                with self.subTest(inventory=inventory), self.assertRaises(ValueError):
                    tgdep_instances.discover(self.product, inventory, Mock(), self.log)

    def test_docker_daemon_failure_is_not_fresh_install(self):
        session = Mock()
        session.run.side_effect = [(0, ""), (1, "")]
        with self.assertRaises(RuntimeError):
            tgdep_instances.docker_inventory(session)

    def containers(self):
        labels = {"com.docker.compose.project.working_dir": str(self.directory),
                  "com.docker.compose.project": "tgcloud-clouddrive2", "com.docker.compose.service": self.product.bot_service}
        bot = {"labels": labels, "image": "bot", "image_id": "sha256:" + "a" * 64, "running": False, "mounts": [
            {"Type": "bind", "Destination": "/" + name, "Source": str(self.directory / name)}
            for name in ("data", "config", "downloads", "logs")
        ]}
        gateway = {"labels": {**labels, "com.docker.compose.service": "clouddrive2"}, "image": self.instance.gateway_image, "image_id": "sha256:" + "b" * 64,
                   "mounts": [{"Type": "bind", "Destination": "/Config", "Source": str(self.directory / "clouddrive/config")}, {"Type": "bind", "Destination": "/CloudNAS", "Source": str(self.directory / "clouddrive/mounts")}]}
        return bot, gateway

    def discover(self, bot, gateway, actual=None):
        session = Mock()
        services = {self.product.bot_service: {"container_name": self.product.bot_container}, "clouddrive2": {"container_name": self.product.storage_container}}
        def query(command, **_kwargs):
            if command.startswith("docker image inspect "):
                self.assertTrue(command.endswith((bot["image_id"], gateway["image_id"])))
                return 0, json.dumps({"os": "linux", "arch": architecture.normalize_architecture(architecture.platform.machine())})
            return 0, json.dumps(actual if command.startswith("docker exec ") else {"services": services})
        session.run.side_effect = query
        with patch.object(tgdep_configuration, "checked_directory", return_value=self.directory), patch.object(tgdep_instances, "inspect_container", side_effect=[bot, gateway]), patch.object(tgdep_configuration, "regular_private", side_effect=lambda path: path.read_bytes()):
            return tgdep_instances.discover(self.product, {self.product.bot_container, self.product.storage_container}, session, self.log)

    def test_complete_instance_retains_raw_config(self):
        result = self.discover(*self.containers())
        self.assertEqual(result.raw_config, self.raw)
        self.assertNotIn(VALUES["admin_password"], repr(result))
        # CD2's installer normalizes env line endings: refuse before writing.
        self.product = PRODUCTS["clouddrive2"]
        bot, gateway = self.containers()
        gateway["labels"]["com.docker.compose.service"] = "clouddrive2"
        gateway["mounts"] = []
        for destination, relative in (("/Config", "clouddrive/config"), ("/CloudNAS", "clouddrive/mounts")):
            (self.directory / relative).mkdir(parents=True, exist_ok=True)
            gateway["mounts"].append({"Type": "bind", "Destination": destination, "Source": str(self.directory / relative)})
        (self.directory / ".env").write_bytes(self.raw.replace(b"\n", b"\r\n"))
        with self.assertRaisesRegex(ValueError, "CRLF"):
            self.discover(bot, gateway)

    def test_compose_bot_or_gateway_is_rejected_before_config_or_commands(self):
        for product in PRODUCTS.values():
            for side in (0, 1):
                with self.subTest(edition=product.key, side=side):
                    containers = self.containers()
                    containers[side]["labels"]["com.tgcloud.install-mode"] = "compose"
                    session = Mock()
                    with patch.object(tgdep_configuration, "checked_directory", return_value=self.directory), patch.object(
                        tgdep_instances, "inspect_container", side_effect=containers
                    ), patch.object(tgdep_configuration, "regular_private") as config, self.assertRaisesRegex(ValueError, "独立 Docker Compose"):
                        tgdep_instances.discover(product, {product.bot_container, product.storage_container}, session, self.log)
                    session.run.assert_not_called()
                    config.assert_not_called()

    def test_script_instance_does_not_adopt_compose_markers(self):
        for name in ("compose-bundle.json", "tgcloud-compose.json"):
            with self.subTest(marker=name):
                path = self.directory / name
                path.write_text("{}")
                with self.assertRaisesRegex(ValueError, "归属标记"):
                    self.discover(*self.containers())
                self.assertEqual(path.read_text(), "{}")
                path.unlink()  # Only this test's synthetic marker.

    def test_running_code_fingerprint_is_required(self):
        bot, gateway = self.containers()
        bot["running"] = True
        from tgcloud.deployment.fingerprints import deployed_fingerprint
        actual = {"version": self.instance.version, "fingerprint": deployed_fingerprint(self.directory / "app")}
        self.assertTrue(self.discover(bot, gateway, actual).running)
        actual["fingerprint"] = "0" * 64
        with self.assertRaisesRegex(ValueError, "运行代码"):
            self.discover(bot, gateway, actual)

    def test_foreign_labels_and_gateway_mounts_stop(self):
        bot, gateway = self.containers()
        gateway["mounts"][0]["Source"] = "/opt/other/unsupported/data"
        with self.assertRaises(ValueError):
            self.discover(bot, gateway)
        bot, gateway = self.containers()
        gateway["labels"]["com.docker.compose.project"] = "foreign"
        with self.assertRaises(ValueError):
            self.discover(bot, gateway)

    def test_upgrade_does_not_collect_credentials_or_configure_healthy_https(self):
        manager = Mock()
        manager.read_state.return_value = {"domains": {"clouddrive2": {"domain": "files.example.test"}}}
        manager.status.return_value = report()
        ui, session = Mock(), Mock()
        session.run.return_value = (0, "")
        with patch.object(tgdep_install, "DomainProxyManager", return_value=manager), patch.object(tgdep_preflight, "resource_check"):
            plan = tgdep_install.make_plan(self.instance, RELEASE, ROOT, ROOT, session, self.log, ui)
        ui.ask.assert_not_called()
        manager.configure.assert_not_called()
        self.assertFalse(plan.configure_https)
        self.assertEqual(plan.config, self.instance.config)

    def test_gateway_image_change_is_not_automatic_database_migration(self):
        self.instance.gateway_image = "unsupportedteam/unsupported@sha256:" + "0" * 64
        with self.assertRaisesRegex(ValueError, "网关镜像"), patch.object(tgdep_install, "DomainProxyManager") as manager:
            tgdep_install.make_plan(self.instance, RELEASE, ROOT, ROOT, Mock(), self.log, Mock())
        manager.assert_not_called()

    def test_upgrade_candidate_contains_only_preserve_flag(self):
        session = Mock()
        seen = []

        def install(command, **kwargs):
            # No credential can be in argv; read only the private candidate path.
            import shlex
            candidate = Path(shlex.split(command)[-1])
            seen.append(candidate.read_text(encoding="utf-8"))
            self.assertNotIn(VALUES["admin_password"], command)
            return 0, "TGCLOUD_RESULT=SUCCESS\nTGCLOUD_BOT_HEALTH=healthy\n"

        session.run.side_effect = install
        manager = Mock(external_plan=None)
        manager.read_state.return_value = {"version": 1, "domains": {}}
        plan = tgdep_install.Plan(self.instance, "upgrade", manager, self.instance.config)
        with patch.object(tgdep_configuration, "regular_private", side_effect=lambda path: path.read_bytes()):
            tgdep_install.apply_base(plan, local_source.LocalSource(ROOT, self.product.app_version, "a" * 64), ROOT, session, self.log)
        self.assertEqual(seen, ["TGCLOUD_REDEPLOY_APPLY_CONFIG=false\n"])
        self.assertEqual((self.directory / ".env").read_bytes(), self.raw)
        self.assertEqual(local_source.verify_installed(self.directory)["source_sha256"], "a" * 64)
        self.assertFalse((self.directory / "tgcloud-release.json").exists())

    def test_failed_install_does_not_record_new_version(self):
        previous = (self.directory / local_source.MARKER).read_bytes()
        session = Mock()
        session.run.return_value = (1, "TGCLOUD_RESULT=FAILED\n")
        manager = Mock(external_plan=None)
        manager.read_state.return_value = {"version": 1, "domains": {}}
        with self.assertRaises(RuntimeError):
            tgdep_install.apply_base(tgdep_install.Plan(self.instance, "upgrade", manager), RELEASE, ROOT, session, self.log)
        self.assertEqual((self.directory / local_source.MARKER).read_bytes(), previous)

    def test_verified_marker_requires_exit_success_and_explicit_confirmation(self):
        ui, session = Mock(), Mock()
        plan = tgdep_install.Plan(self.instance, "current", Mock())
        ui.confirm.return_value = False
        self.assertFalse(tgdep_install.verify_destination(plan, session, self.log, ui))
        session.run.assert_not_called()
        ui.confirm.return_value = True
        session.run.return_value = (1, "TGCLOUD_DESTINATION=OK\n")
        with self.assertRaises(RuntimeError):
            tgdep_install.verify_destination(plan, session, self.log, ui)
        session.run.return_value = (0, "TGCLOUD_DESTINATION=OK\n")
        self.assertTrue(tgdep_install.verify_destination(plan, session, self.log, ui))

    def test_execute_rechecks_env_before_write(self):
        changed = tgdep_instances.Instance(self.product, self.directory, True, self.instance.version, raw_config=b"CHANGED=1\n")
        with patch.object(tgdep_install, "edition_lock", return_value=nullcontext()), patch.object(tgdep_instances, "docker_inventory", return_value=set()), patch.object(tgdep_instances, "discover", return_value=changed), patch.object(tgdep_install, "apply_base") as apply, self.assertRaisesRegex(ValueError, "已变更"):
            tgdep_install.execute_plan(tgdep_install.Plan(self.instance, "upgrade", Mock()), RELEASE, ROOT, ROOT, Mock(), self.log, Mock())
        apply.assert_not_called()

    def test_https_failure_does_not_report_acceptance(self):
        manager = Mock()
        manager.status.return_value = report("running_error")
        with patch.object(tgdep_install, "edition_lock", return_value=nullcontext()), patch.object(tgdep_instances, "docker_inventory", return_value=set()), patch.object(tgdep_instances, "discover", return_value=self.instance), patch.object(tgdep_preflight, "resource_check"), patch.object(tgdep_install, "apply_base"), patch.object(tgdep_install, "verify_destination") as verify, self.assertRaisesRegex(RuntimeError, "HTTPS"):
            tgdep_install.execute_plan(tgdep_install.Plan(self.instance, "upgrade", manager), RELEASE, ROOT, ROOT, Mock(), self.log, Mock(), verify=True)
        verify.assert_not_called()

    def test_https_resume_offers_saved_credentials_without_reinstall(self):
        manager, ui, session = Mock(), Mock(), Mock()
        manager.status.return_value = report()
        plan = tgdep_install.Plan(self.instance, "current", manager, self.instance.config,
                        "files.example.test", configure_https=True)
        with patch.object(tgdep_install, "edition_lock", return_value=nullcontext()), patch.object(tgdep_instances, "docker_inventory", return_value=set()), patch.object(tgdep_instances, "discover", return_value=self.instance), patch.object(tgdep_install, "verify_destination") as verify:
            tgdep_install.execute_plan(plan, RELEASE, ROOT, ROOT, session, self.log, ui)
        manager.configure.assert_called_once_with("files.example.test", "")
        calls = session.run.call_args_list
        self.assertEqual(len(calls), 5)
        self.assertEqual(calls[0].args, ("docker exec " + self.product.bot_container + " python -B -m tgcloud.monitoring.readiness",))
        self.assertEqual(calls[0].kwargs, {"timeout": 20})
        expected = (self.product.bot_container, self.product.storage_container,
                    "tgcloud-proxy-nginx", "tgcloud-proxy-certbot")
        for call, name in zip(calls[1:], expected):
            args = shlex.split(call.args[0])
            self.assertEqual(args[:4], ["docker", "container", "inspect", "--format"])
            self.assertEqual(len(args), 6)
            self.assertEqual(args[-1], name)
            self.assertEqual(call.kwargs, {"timeout": 10})
            self.assertNotIn(".Config.Env", args[4])
            self.assertNotIn(".Config.Cmd", args[4])
        verify.assert_not_called()
        self.assertEqual(ui.reveal.call_count, 2)
        self.assertEqual(ui.reveal.call_args_list[1].args, ("WebDAV 密码", VALUES["webdav_password"]))
        self.assertNotIn(VALUES["admin_password"], str(ui.reveal.call_args_list))
        self.assertEqual((self.directory / ".env").read_bytes(), self.raw)

    def test_native_https_repair_can_retry_without_installing_base(self):
        domain = "files.example.test"
        database = self.directory / "data/tasks.db"
        with closing(sqlite3.connect(database)) as connection, connection:
            connection.execute("CREATE TABLE tasks (state TEXT)")
            connection.execute("INSERT INTO tasks VALUES ('queued')")
        original_db = database.read_bytes()
        commands = []

        def run(command, **_options):
            commands.append(command)
            if command.startswith("exec "):
                return next(results)
            return 0, ""

        results = iter(((1, ""), (0, "TGCLOUD_HTTPS=OK\n")))
        session = Mock(run=run)
        manager = DomainProxyManager(session, self.product, {"vps_host": "127.0.0.1"}, self.log)
        manager.installer_source = ROOT
        manager._entry_state = empty_state()
        environment = ProxyEnvironment("OK", "OK", "FREE", "FREE", ("8.8.8.8",), (), ("8.8.8.8",))
        plan = tgdep_install.Plan(self.instance, "current", manager, self.instance.config,
                                  domain, configure_https=True)
        with (
            patch.object(tgdep_install, "edition_lock", return_value=nullcontext()),
            patch.object(tgdep_instances, "docker_inventory", return_value=set()),
            patch.object(tgdep_instances, "discover", return_value=self.instance),
            patch.object(manager, "_native_tool", return_value=ROOT / "tgcloud-host"),
            patch.object(manager, "read_state", return_value=manager._entry_state),
            patch.object(manager, "probe", return_value=environment),
            patch.object(manager, "status", return_value=report()),
        ):
            with self.assertRaisesRegex(RuntimeError, "--configure-https"):
                tgdep_install.execute_plan(plan, RELEASE, ROOT, ROOT, session, self.log, Mock())
            tgdep_install.execute_plan(plan, RELEASE, ROOT, ROOT, session, self.log, Mock())
        installer_commands = [shlex.split(command) for command in commands if command.startswith("exec ")]
        self.assertEqual([command[2:4] for command in installer_commands], [["https-entry", "configure"]] * 2)
        session.hold_lock.assert_not_called()
        self.assertEqual((self.directory / ".env").read_bytes(), self.raw)
        self.assertEqual(database.read_bytes(), original_db)

    def test_failed_https_resume_never_prompts_for_credentials(self):
        manager, ui = Mock(), Mock()
        manager.configure.side_effect = RuntimeError("fixture HTTPS failure")
        plan = tgdep_install.Plan(self.instance, "current", manager, self.instance.config,
                        "files.example.test", configure_https=True)
        with patch.object(tgdep_install, "edition_lock", return_value=nullcontext()), patch.object(tgdep_instances, "docker_inventory", return_value=set()), patch.object(tgdep_instances, "discover", return_value=self.instance), self.assertRaisesRegex(RuntimeError, "HTTPS failure"):
            tgdep_install.execute_plan(plan, RELEASE, ROOT, ROOT, Mock(), self.log, ui)
        ui.reveal.assert_not_called()

    def test_explicit_credential_view_never_resolves_release_or_executes_plan(self):
        ui = Mock()
        with patch.object(tgdep_preflight, "validate_host"), patch.object(tgdep_instances, "docker_inventory", return_value=set()), patch.object(tgdep_instances, "discover", return_value=self.instance), patch.object(tgdep_terminal, "Terminal", return_value=ui), patch.object(tgdep_releases, "ReleaseClient") as release, patch.object(tgdep_install, "execute_plan") as execute, patch.object(cli, "SafeLog", return_value=self.log):
            self.assertEqual(tgdep_vps.main(["--edition", "clouddrive2", "--show-credentials"]), 0)
        release.assert_not_called()
        execute.assert_not_called()
        self.assertEqual(ui.reveal.call_count, 2)
        self.assertEqual((self.directory / ".env").read_bytes(), self.raw)

    def test_credential_view_rejects_check_and_mutating_flags(self):
        for option in ("--check", "--configure-https", "--verify"):
            with self.subTest(option=option), patch.object(tgdep_preflight, "validate_host") as validate, patch.object(tgdep_terminal, "Terminal") as terminal, patch.object(cli, "SafeLog", return_value=self.log):
                self.assertEqual(tgdep_vps.main(["--edition", "clouddrive2", "--show-credentials", option]), 1)
            validate.assert_not_called()
            terminal.assert_not_called()

    def test_credential_view_rejects_retired_edition_before_reading_secrets(self):
        with patch.object(tgdep_preflight, "validate_host") as validate, patch.object(tgdep_terminal, "Terminal") as terminal, patch.object(cli, "SafeLog", return_value=self.log), self.assertRaises(SystemExit):
            tgdep_vps.main(["--edition", "unsupported", "--show-credentials"])
        validate.assert_not_called()
        terminal.assert_not_called()

    def test_ordinary_upgrade_does_not_offer_or_reset_credentials(self):
        manager, ui = Mock(), Mock()
        manager.status.return_value = report()
        plan = tgdep_install.Plan(self.instance, "upgrade", manager, self.instance.config)
        with patch.object(tgdep_install, "edition_lock", return_value=nullcontext()), patch.object(tgdep_instances, "docker_inventory", return_value=set()), patch.object(tgdep_instances, "discover", return_value=self.instance), patch.object(tgdep_preflight, "resource_check"), patch.object(tgdep_install, "apply_base"), patch.object(tgdep_install, "verify_destination") as verify:
            tgdep_install.execute_plan(plan, RELEASE, ROOT, ROOT, Mock(), self.log, ui)
        ui.reveal.assert_not_called()
        manager.configure.assert_not_called()
        verify.assert_not_called()

    def test_final_resource_recheck_stops_before_base_or_https_changes(self):
        manager = Mock()
        plan = tgdep_install.Plan(self.instance, "upgrade", manager, self.instance.config)
        with patch.object(tgdep_install, "edition_lock", return_value=nullcontext()), patch.object(tgdep_instances, "docker_inventory", return_value=set()), patch.object(tgdep_instances, "discover", return_value=self.instance), patch.object(tgdep_preflight, "resource_check", side_effect=ValueError("资源不足")), patch.object(tgdep_install, "apply_base") as apply, self.assertRaisesRegex(ValueError, "资源不足"):
            tgdep_install.execute_plan(plan, RELEASE, ROOT, ROOT, Mock(), self.log, Mock())
        apply.assert_not_called()
        manager.configure.assert_not_called()

    def test_credential_view_does_not_install_when_instance_absent(self):
        absent = tgdep_instances.Instance(self.product, self.directory, False)
        with patch.object(tgdep_preflight, "validate_host"), patch.object(tgdep_instances, "docker_inventory", return_value=set()), patch.object(tgdep_instances, "discover", return_value=absent), patch.object(tgdep_terminal, "Terminal") as terminal, patch.object(tgdep_releases, "ReleaseClient") as release, patch.object(cli, "SafeLog", return_value=self.log):
            self.assertEqual(tgdep_vps.main(["--edition", "clouddrive2", "--show-credentials"]), 1)
        terminal.assert_not_called()
        release.assert_not_called()

    def test_fresh_plan_missing_host_tools_stops_before_collecting_secrets(self):
        absent = tgdep_instances.Instance(self.product, self.directory, False)
        manager, ui = Mock(), Mock()
        manager.read_state.return_value = {"domains": {}}
        manager.status.return_value = report("not_configured", "")
        manager.probe.side_effect = RuntimeError("VPS 缺少宿主依赖：ss, ip；安装 iproute2")
        ui.ask.side_effect = ["files.example.test", ""]
        with patch.object(tgdep_instances, "docker_inventory", return_value=set()), patch.object(tgdep_install, "DomainProxyManager", return_value=manager), patch.object(tgdep_terminal, "collect_config") as collect, patch.object(tgdep_preflight, "resource_check") as resources, self.assertRaisesRegex(RuntimeError, "iproute2"):
            tgdep_install.make_plan(absent, RELEASE, ROOT, None, Mock(), self.log, ui)
        collect.assert_not_called()
        resources.assert_not_called()

    def test_main_cancelled_and_readonly_never_mutate(self):
        plan = tgdep_install.Plan(self.instance, "upgrade", Mock())
        for args in (["--edition", "clouddrive2"], ["--edition", "clouddrive2", "--check"]):
            ui = Mock()
            ui.confirm.return_value = False
            client = Mock()
            client.resolve.side_effect = [RELEASE, tgdep_releases.Release("v" + self.instance.version, "b" * 40)]
            client.download.return_value = ROOT
            with self.subTest(args=args), patch.object(tgdep_preflight, "validate_host"), patch.object(tgdep_instances, "docker_inventory", return_value=set()), patch.object(tgdep_instances, "discover", return_value=self.instance), patch.object(tgdep_releases, "ReleaseClient", return_value=client), patch.object(tgdep_terminal, "Terminal", return_value=ui), patch.object(tgdep_install, "make_plan", return_value=plan), patch.object(tgdep_install, "execute_plan") as execute, patch.object(cli, "SafeLog", return_value=self.log):
                self.assertEqual(tgdep_vps.main(args), 0)
            execute.assert_not_called()

    def test_wizard_defaults_to_single_detected_edition_not_a_new_install(self):
        ui = Mock()
        ui.ask.return_value = "2"
        ui.confirm.return_value = False
        client = Mock()
        client.resolve.side_effect = [RELEASE, tgdep_releases.Release("v" + self.instance.version, "b" * 40)]
        client.download.return_value = ROOT
        # New interactive preflight checks ownership of the offline command;
        # the test must not inspect or write a real host command directory.
        check_patch = patch.object(cli.runtime, "check_destination")
        check_patch.start()
        self.addCleanup(check_patch.stop)
        install_patch = patch.object(cli.runtime_installer, "install")
        runtime_install = install_patch.start()
        self.addCleanup(install_patch.stop)
        with patch.object(tgdep_preflight, "validate_host"), patch.object(tgdep_instances, "docker_inventory", return_value={self.product.bot_container, self.product.storage_container}), patch.object(tgdep_instances, "discover", return_value=self.instance) as discover, patch.object(tgdep_releases, "ReleaseClient", return_value=client), patch.object(tgdep_terminal, "Terminal", return_value=ui), patch.object(tgdep_install, "make_plan", return_value=tgdep_install.Plan(self.instance, "upgrade", Mock())), patch.object(tgdep_install, "execute_plan") as execute, patch.object(cli, "SafeLog", return_value=self.log):
            self.assertEqual(tgdep_vps.main([]), 0)
        ui.ask.assert_not_called()  # The only product no longer has a chooser.
        self.assertEqual(discover.call_args.args[0].key, "clouddrive2")
        execute.assert_not_called()
        runtime_install.assert_not_called()

    def test_resource_gate_uses_existing_assessment(self):
        session = Mock()
        session.run.return_value = (0, "probe fixture")
        with patch.object(tgdep_preflight, "build_probe_command", return_value="probe"), patch.object(tgdep_preflight, "parse_probe_output", return_value=Mock()), patch.object(tgdep_preflight, "storage_assessment", return_value=StorageAssessment(False, 100, "insufficient")), self.assertRaisesRegex(ValueError, "资源不足"):
            tgdep_preflight.resource_check(self.instance, self.instance.config, session, self.log)

    def test_fresh_unresolved_domain_is_reentered_before_proxy_authorization(self):
        fresh = tgdep_instances.Instance(self.product, self.directory, False)
        manager, ui = Mock(), Mock()
        manager.read_state.return_value = {"domains": {}}
        manager.status.return_value = report("not_configured", "")
        wrong_domain = "files.example.testfiles.example.test"
        correct_domain = "files.example.test"
        missing = ProxyEnvironment("FAILED", "OK", "FOREIGN", "FOREIGN", (), (), ("203.0.113.10",))
        found = ProxyEnvironment("FAILED", "OK", "FOREIGN", "FOREIGN", ("203.0.113.10",), (), ("203.0.113.10",))
        authorized = ProxyEnvironment("FAILED", "OK", "OWN", "OWN", ("203.0.113.10",), (), ("203.0.113.10",))
        manager.probe.side_effect = [missing, found, authorized]
        ui.ask.side_effect = [wrong_domain, correct_domain, ""]
        ui.confirm.return_value = True
        with (
            patch.object(tgdep_install, "DomainProxyManager", return_value=manager),
            patch.object(tgdep_instances, "docker_inventory", return_value=set()),
            patch("tgcloud.deployment.proxy.selection.select_entry") as select_entry,
            patch.object(tgdep_preflight, "choose_storage", return_value=("2", "3")),
            patch.object(tgdep_preflight, "resource_check"),
            patch.object(tgdep_terminal, "collect_config", return_value={}),
        ):
            plan = tgdep_install.make_plan(fresh, RELEASE, ROOT, None, Mock(), self.log, ui)
        self.assertEqual(plan.domain, correct_domain)
        self.assertEqual([call.args for call in manager.probe.call_args_list],
                         [(wrong_domain,), (correct_domain,), (correct_domain,)])
        ui.confirm.assert_called_once_with("重新填写管理页域名？")
        select_entry.assert_called_once_with(manager, ui, correct_domain, None, environment=found)

    def test_fresh_unresolved_domain_can_cancel_without_proxy_authorization(self):
        fresh = tgdep_instances.Instance(self.product, self.directory, False)
        manager, ui = Mock(), Mock()
        manager.read_state.return_value = {"domains": {}}
        manager.status.return_value = report("not_configured", "")
        manager.probe.return_value = ProxyEnvironment("FAILED", "OK", "FOREIGN", "FOREIGN")
        ui.ask.return_value = "files.example.test"
        ui.confirm.return_value = False
        with (
            patch.object(tgdep_install, "DomainProxyManager", return_value=manager),
            patch.object(tgdep_instances, "docker_inventory", return_value=set()),
            patch("tgcloud.deployment.proxy.selection.select_entry") as select_entry,
            self.assertRaisesRegex(ValueError, "VPS 当前没有解析到该域名"),
        ):
            tgdep_install.make_plan(fresh, RELEASE, ROOT, None, Mock(), self.log, ui)
        select_entry.assert_not_called()
        manager.configure.assert_not_called()

    def test_fresh_config_requires_safe_dns_ports(self):
        fresh = tgdep_instances.Instance(self.product, self.directory, False)
        manager = Mock(external_plan=None)
        manager.read_state.return_value = {"domains": {}}
        manager.status.return_value = report("not_configured", "")
        manager.probe.return_value = ProxyEnvironment("FAILED", "FAILED", "FREE", "FREE", ("203.0.113.10",), (), ("203.0.113.20",))
        ui = Mock()
        ui.ask.side_effect = ["files.example.test", ""]
        session = Mock()
        session.run.return_value = (0, "")
        with patch.object(tgdep_install, "DomainProxyManager", return_value=manager), patch.object(tgdep_instances, "docker_inventory", return_value=set()), self.assertRaisesRegex(ValueError, "DNS"):
            tgdep_install.make_plan(fresh, RELEASE, ROOT, None, session, self.log, ui)
        manager.configure.assert_not_called()

    def test_fresh_collects_but_never_installs_before_confirmation(self):
        fresh = tgdep_instances.Instance(self.product, self.directory, False)
        manager = Mock(external_plan=None)
        manager.read_state.return_value = {"domains": {}}
        manager.status.return_value = report("not_configured", "")
        manager.probe.return_value = ProxyEnvironment("FAILED", "FAILED", "FREE", "FREE", ("203.0.113.10",), (), ("203.0.113.10",))
        ui = Mock()
        ui.ask.side_effect = [
            "files.example.test", "", "2", VALUES["api_id"], VALUES["api_hash"], VALUES["bot_token"],
            VALUES["user_id"], VALUES["webdav_user"], VALUES["webdav_password"], VALUES["target"],
        ]
        session = Mock()
        session.run.return_value = (1, "")  # Docker missing on a fresh VPS
        sample = VpsResources(
            "amd64", 1, 924 * 1024**2, 410 * 1024**2, 0, "ext4", 12 * GIB, 10 * GIB, 100000, 90000,
            False, 0, 0, 0, True, False, 12 * GIB, 10 * GIB, 100000, 90000, True,
        )
        with (
            patch.object(tgdep_install, "DomainProxyManager", return_value=manager),
            patch.object(tgdep_instances, "docker_inventory", return_value=set()),
            patch.object(tgdep_preflight, "probe_resources", return_value=sample),
            patch.object(tgdep_install, "apply_base") as apply,
        ):
            plan = tgdep_install.make_plan(fresh, RELEASE, ROOT, None, session, self.log, ui)
        self.assertEqual(plan.config["LOCAL_TEMP_BUDGET_GB"], "4")
        self.assertEqual(plan.config["MIN_FREE_DISK_GB"], "3")
        self.assertEqual(plan.config["MEMORY_SOFT_MIN_MB"], "384")
        self.assertEqual(plan.config["MEMORY_HARD_MIN_MB"], "192")
        self.assertTrue(plan.configure_https)
        self.assertEqual(plan.domain, "files.example.test")
        apply.assert_not_called()
        manager.configure.assert_not_called()

    def test_explicit_https_resume_reuses_domain(self):
        manager = Mock()
        manager.read_state.return_value = {"domains": {"clouddrive2": {"domain": "original.example.test"}}}
        manager.status.return_value = report("running_error", "original.example.test")
        manager.detect.return_value = report("detected", "original.example.test")
        ui = Mock()
        ui.ask.return_value = ""
        current = local_source.LocalSource(ROOT, self.instance.version, self.instance.source_digest)
        with patch.object(tgdep_install, "DomainProxyManager", return_value=manager):
            plan = tgdep_install.make_plan(self.instance, current, ROOT, ROOT, Mock(), self.log, ui, configure_https=True)
        self.assertEqual(plan.domain, "original.example.test")
        self.assertTrue(plan.configure_https)
        self.assertEqual(ui.ask.call_count, 1)  # optional email only, never a domain switch
        manager.configure.assert_not_called()

    def test_unhealthy_https_blocks_implicit_upgrade(self):
        manager = Mock(external_plan=None)
        manager.read_state.return_value = {"domains": {}}
        manager.status.return_value = report("not_configured", "")
        session = Mock()
        session.run.return_value = (0, "")
        with patch.object(tgdep_install, "DomainProxyManager", return_value=manager), self.assertRaisesRegex(ValueError, "HTTPS"):
            tgdep_install.make_plan(self.instance, RELEASE, ROOT, ROOT, session, self.log, Mock())

    def test_same_version_and_newer_never_call_base_installer(self):
        for action in ("current", "newer"):
            with self.subTest(action=action):
                session = Mock()
                tgdep_install.apply_base(tgdep_install.Plan(self.instance, action, Mock()), RELEASE, ROOT, session, self.log)
                session.run.assert_not_called()

    def test_linux_permissions_are_checked_before_loading_secrets(self):
        if os.name != "posix":
            self.skipTest("POSIX owner and mode checks")
        path = self.directory / ".env"
        path.chmod(0o644)
        with self.assertRaisesRegex(ValueError, "root"):
            tgdep_configuration.regular_private(path)

    def test_regular_upgrade_skips_legacy_go_transaction_helper(self):
        self.instance.config["LOCAL_TEMP_BUDGET_GB"] = "3"
        self.instance.config["MIN_FREE_DISK_GB"] = "2"
        manager = Mock(external_plan=None)
        manager.read_state.return_value = {"domains": {}}
        plan = tgdep_install.Plan(self.instance, "upgrade", manager, config=dict(self.instance.config))
        session = Mock()
        session.run.return_value = (1, "stopped")
        with (
            patch.object(tgdep_preflight, "check_install_docker"),
            patch.object(tgdep_install.local_source, "build_install_payload", return_value=False),
            patch.object(tgdep_install.local_source, "marker_for", return_value={"ok": True}),
            patch.object(tgdep_install.local_source, "write_marker"),
            patch.object(tgdep_install.host_cli, "deployment_tool", return_value=Path("/opt/tgcloud-cli/bin/tgcloud-host")),
            patch.object(tgdep_install.host_cli, "supports_capability", return_value=False) as cap,
            self.assertRaisesRegex(RuntimeError, "基础安装/升级失败"),
        ):
            tgdep_install.apply_base(plan, RELEASE, ROOT, session, self.log)
        cap.assert_called_once_with("install-resource-policy", executable=Path("/opt/tgcloud-cli/bin/tgcloud-host"))
        command = session.run.call_args.args[0]
        self.assertIn("remote_install.sh", command)
        self.assertNotIn("install-transaction", command)


class LocalRuntimeTests(unittest.TestCase):
    def test_local_adapter_rejects_arbitrary_sftp_targets(self):
        for path in ("/etc/passwd", "/tmp/unknown/file", "/tmp/tgcloud-proxy-" + "a" * 32 + "/../escape"):
            with self.subTest(path=path), self.assertRaises(ValueError):
                LocalFiles.validate(path)

    @unittest.skipUnless(os.name == "posix", "Linux flock integration; Windows is not a target VPS")
    def test_edition_lock_is_exclusive_and_released(self):
        with tempfile.TemporaryDirectory() as private:
            path = Path(private) / "locks" / "unsupported.lock"
            with edition_lock(path), self.assertRaises(RuntimeError), edition_lock(path):
                pass
            with edition_lock(path):
                pass

    def bash(self):
        result = shutil.which("bash")
        if not result and os.name == "nt":
            git = shutil.which("git")
            result = str(Path(git).parents[1] / "bin/bash.exe") if git else None
        if not result:
            self.skipTest("Bash unavailable")
        return result

    def test_stream_redaction_and_exit(self):
        messages = []
        log = SafeLog(messages.append)
        log.register({"BOT_TOKEN_B64": tgdep_configuration.encoded(VALUES["bot_token"])})
        session = LocalSession(log, bash=self.bash())
        code, output = session.run("printf '%s\\n' '" + VALUES["bot_token"] + "'; exit 7", stream=log, timeout=10)
        self.assertEqual(code, 7)
        self.assertIn(VALUES["bot_token"], output)  # private parser output only
        self.assertNotIn(VALUES["bot_token"], "".join(messages))

    @unittest.skipUnless(os.name == "posix", "Linux process-group cancellation")
    def test_timeout_kills_only_own_command(self):
        session = LocalSession(SafeLog(lambda _text: None), bash=self.bash())
        with self.assertRaises(TimeoutError):
            session.run("sleep 30", timeout=0.1)

    def test_entry_bash_syntax(self):
        result = subprocess.run([self.bash(), "-n", str(ROOT / "install.sh")], capture_output=True, text=True, timeout=15, check=False)
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_process_substitution_forwards_args_exit_and_cleans_bootstrap(self):
        from tests.fixtures.local_project import check_shell_entry
        check_shell_entry(self, self.bash(), "install", ["--source-dir", "a directory with spaces", "--check"])

    def test_help_without_root_or_qt(self):
        import sys
        result = subprocess.run([sys.executable, "-B", str(ROOT / "scripts/run_source.py"), "install", "--help"], cwd=ROOT, env={**os.environ, "PYTHONIOENCODING": "utf-8"}, capture_output=True, text=True, encoding="utf-8", timeout=15, check=False)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("--configure-https", result.stdout)

    def test_cli_does_not_import_desktop_dependencies(self):
        source = (ROOT / "src/tgcloud/cli/vps.py").read_text(encoding="utf-8")
        for module in ("legacy", "PySide6", "paramiko"):
            self.assertNotIn(module, [node.name for node in ast.walk(ast.parse(source))
                                     if isinstance(node, ast.alias)])

    def test_local_source_launcher_is_syntactically_valid(self):
        ast.parse((ROOT / "scripts/run_source.py").read_text(encoding="utf-8"))
        text = (ROOT / "install.sh").read_text(encoding="utf-8")
        self.assertIn('exec python3 -B "$script_root/scripts/run_source.py" install "$@"', text)
        self.assertNotIn("curl", text.partition("# TGCloud online bootstrap.")[0])



if __name__ == "__main__":
    unittest.main()
