from __future__ import annotations

import ast
import hashlib
import io
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from tgcloud.addons.external_webdav import (
    cli,
    config,
    entry,
    releases,
)
from tgcloud.addons.external_webdav.service import Service
from tgcloud.deployment.host import SafeLog
from tgcloud.deployment.profiles import PRODUCTS

from ._feature_support import ROOT, SECRET


def _fixture_runtime_owners():
    # The runner owns the synthetic runtime. Keep the production mode checks.
    from tgcloud.addons.external_webdav import runtime_bundle

    check = runtime_bundle._check_ownership

    def fixture_owner(info, *, private=False):
        if os.name == "posix" and info.st_uid == os.getuid():
            info = SimpleNamespace(st_uid=0, st_mode=info.st_mode)
        return check(info, private=private)

    return patch.object(runtime_bundle, "_check_ownership", side_effect=fixture_owner)


class EntryAndReleaseTests(unittest.TestCase):
    def test_unified_management_hints_do_not_require_the_compatibility_command(self):
        messages = []
        service = SimpleNamespace(log=messages.append)
        for check in (False, True):
            with patch.dict(os.environ, {"TGCLOUD_MANAGER_MENU": "1"}):
                Service.management_hint(service, check=check)
            self.assertIn("\ntgcloud\n选择 2. 访问入口管理 → 3. 外部 WebDAV 管理", messages[-1])
            self.assertNotIn("tgcloud-webdav", messages[-1])
            if check:
                self.assertIn("3. 检查连接配置", messages[-1])
        with patch.dict(os.environ, {"TGCLOUD_MANAGER_MENU": ""}):
            Service.management_hint(service)
            self.assertIn("tgcloud-webdav", messages[-1])
            Service.management_hint(service, check=True)
            self.assertIn("tgcloud-webdav check", messages[-1])

    def test_main_manager_context_skips_edition_choice_and_returns_without_mutation(self):
        service, ui, messages = Mock(), Mock(), []
        service.product, service.ui, service.log = PRODUCTS["clouddrive2"], ui, messages.append
        service.record.return_value = None
        ui.ask.side_effect = lambda *args, **kwargs: kwargs["validate"]("0")
        with (patch.dict(os.environ, {"TGCLOUD_MANAGER_MENU": "1"}),
              patch("tgcloud.addons.external_webdav.discovery.host"),
              patch("tgcloud.addons.external_webdav.service.Service", return_value=service) as factory,
              patch.object(cli, "WebDAVTerminal", return_value=ui), patch.object(cli.signal, "signal"),
              patch("tgcloud.deployment.host.SafeLog", return_value=SafeLog(messages.append))):
            self.assertEqual(cli.main(["--edition", "clouddrive2", "--install-dir", "/srv/family-clouddrive2"]), 0)
        self.assertEqual(factory.call_args.args[0].key, "clouddrive2")
        self.assertEqual(ui.ask.call_count, 1)
        self.assertIn("0.  返回上级", "\n".join(messages))
        self.assertNotIn("请选择存储网关", "\n".join(messages))
        self.assertNotIn("TGCloud 外部 WebDAV v", "\n".join(messages))
        self.assertNotIn("当前网关：", "\n".join(messages))
        service.configure.assert_not_called()
        service.install_runtime.assert_not_called()
        service.maintain.assert_not_called()

    def test_enter_defaults_to_first_edition_and_install_or_status_without_mutation(self):
        for installed in (False, True):
            with self.subTest(installed=installed):
                service, ui, messages = Mock(), Mock(), []
                service.record.return_value = {"phase": "enabled"} if installed else None
                service.configure.return_value = False
                values = iter(("2" if installed else "1", "0", "0"))
                ui.ask.side_effect = lambda *args, values=values, **kwargs: kwargs["validate"](next(values))
                service.product, service.ui, service.log = PRODUCTS["clouddrive2"], ui, messages.append
                with (patch("tgcloud.addons.external_webdav.discovery.host"),
                      patch("tgcloud.addons.external_webdav.service.Service", return_value=service) as factory,
                      patch.object(cli, "WebDAVTerminal", return_value=ui), patch.object(cli.signal, "signal"),
                      patch("tgcloud.deployment.host.SafeLog", return_value=SafeLog(messages.append))):
                    self.assertEqual(cli.main([]), 0)
                self.assertEqual(factory.call_args.args[0].key, "clouddrive2")
                operation = ui.ask.call_args_list[0]
                self.assertFalse(any("网关" in c.args[0] for c in ui.ask.call_args_list))
                self.assertEqual(operation.kwargs["default"], "2" if installed else "1")
                if installed:
                    service.maintain.assert_called_once_with("status", sample_file="")
                    service.configure.assert_not_called()
                else:
                    service.configure.assert_called_once()
                    options = service.configure.call_args.kwargs
                    self.assertEqual({key: value for key, value in options.items() if key != "prepare_runtime"},
                                     {"install_dir": None, "install": True, "sample_file": ""})
                    self.assertTrue(callable(options["prepare_runtime"]))
                service.install_runtime.assert_not_called()
                menu = next(text for text in messages if "10. 管理外部账号" in text)
                self.assertTrue(menu.startswith("1.  安装外部服务\n"))
                self.assertTrue(menu.endswith("0.  退出"))

    def test_real_terminal_enter_uses_default_once_and_label_columns_are_aligned(self):
        ui = cli.WebDAVTerminal.__new__(cli.WebDAVTerminal)
        ui.tty, ui.output = Mock(), io.StringIO()
        ui.read_line = Mock(return_value="\n")
        modes = SimpleNamespace(ECHO=8, TCSANOW=0, tcgetattr=Mock(return_value=[0, 0, 0, 8]), tcsetattr=Mock())
        messages = []
        with patch.dict(sys.modules, {"termios": modes}):
            result = cli.choose(ui, messages.append, "操作", tuple(zip(cli.ACTIONS, cli.ACTION_LABELS)), default="1")
        self.assertEqual(result, "install")
        self.assertEqual(ui.output.getvalue(), "输入序号（回车默认为 1）: ")
        self.assertNotIn("[1]", ui.output.getvalue())
        menu = messages[1].splitlines()
        for line, label in zip(menu, (*cli.ACTION_LABELS, "退出")):
            self.assertFalse(line.startswith(" "))
            self.assertEqual(line.index(label), 4)

    def test_idempotent_or_declined_install_never_replaces_offline_code(self):
        service = Mock()
        service.configure.return_value = False
        service.record.return_value = {"phase": "enabled"}
        service.product = PRODUCTS["clouddrive2"]
        with (patch("tgcloud.addons.external_webdav.discovery.host"),
              patch("tgcloud.addons.external_webdav.service.Service", return_value=service),
              patch.object(cli, "WebDAVTerminal"), patch.object(cli.signal, "signal"),
              patch.object(cli, "source_identity", return_value={"source": "local-reviewed-source"}),
              patch("builtins.print")):
            self.assertEqual(cli.main(["install", "--edition", "clouddrive2"]), 0)
        service.install_runtime.assert_not_called()

    def test_numbered_wizard_dispatches_chinese_menu_and_preserves_cli_actions(self):
        for edition, number in (("clouddrive2", "1"),):
            for action, action_number in zip(cli.ACTIONS, map(str, range(1, 10))):
                with self.subTest(edition=edition, action=action):
                    service, ui = Mock(), Mock()
                    service.record.return_value = {"phase": "enabled", "instance_dir": PRODUCTS[edition].install_dir} if action == "upgrade" else None
                    service.configure.return_value = False
                    values = iter((action_number, "0", "0"))
                    ui.ask.side_effect = lambda *args, values=values, **kwargs: str(ROOT) if "本地源码" in args[0] else kwargs["validate"](next(values))
                    ui.confirm.return_value = False
                    messages = []
                    service.product, service.ui, service.log = PRODUCTS[edition], ui, messages.append
                    with (patch("tgcloud.addons.external_webdav.discovery.host"),
                          patch("tgcloud.addons.external_webdav.service.Service", return_value=service) as factory,
                          patch.object(cli, "WebDAVTerminal", return_value=ui), patch.object(cli.signal, "signal"),
                          patch("tgcloud.deployment.host.SafeLog", return_value=SafeLog(messages.append))):
                        self.assertEqual(cli.main([]), 0)
                    self.assertEqual(factory.call_args.args[0].key, edition)
                    text = "\n".join(messages)
                    for label in cli.ACTION_LABELS:
                        self.assertIn(label, text)
                    if action in {"install", "configure"}:
                        self.assertEqual(service.configure.call_args.kwargs["install"], action == "install")
                    elif action != "upgrade":
                        service.maintain.assert_called_once_with(action, sample_file="")
                    ui.close.assert_called_once()

    def test_menu_rejects_invalid_values_and_accepts_legacy_names(self):
        ui, messages = Mock(), []
        ui.ask.side_effect = lambda *args, **kwargs: kwargs["validate"]("not-an-action")
        with self.assertRaises(ValueError):
            cli.choose(ui, messages.append, "操作", tuple(zip(cli.ACTIONS, cli.ACTION_LABELS)))
        for value, result in (("1", "install"), ("print-config", "print-config"), ("0", "")):
            ui.ask.side_effect = lambda *args, value=value, **kwargs: kwargs["validate"](value)
            self.assertEqual(cli.choose(ui, messages.append, "操作", tuple(zip(cli.ACTIONS, cli.ACTION_LABELS))), result)

    def test_exit_menu_does_not_probe_instances_or_mutate(self):
        ui = Mock()
        ui.ask.side_effect = lambda *args, **kwargs: kwargs["validate"]("0")
        service = Mock(ui=ui, product=PRODUCTS["clouddrive2"])
        service.record.return_value = None
        with (patch("tgcloud.addons.external_webdav.discovery.host"),
              patch("tgcloud.addons.external_webdav.service.Service", return_value=service) as factory,
              patch.object(cli, "WebDAVTerminal", return_value=ui), patch.object(cli.signal, "signal"), patch("builtins.print")):
            self.assertEqual(cli.main([]), 0)
        factory.assert_called_once()
        service.preflight.assert_not_called()
        service.maintain.assert_not_called()
        ui.close.assert_called_once()

    def test_password_validation_explains_error_without_echoing_input(self):
        ui = cli.WebDAVTerminal.__new__(cli.WebDAVTerminal)
        ui.output = io.StringIO()
        with patch.object(cli.Terminal, "ask", side_effect=["sensitive bad input", "short"]) as ask:
            self.assertEqual(ui.ask("密码", secret=True, validate=config.password), "short")
        self.assertEqual(ask.call_count, 2)
        self.assertIn(config.INPUT_ERROR, ui.output.getvalue())
        self.assertNotIn("sensitive bad input", ui.output.getvalue())

    def test_password_display_is_private_terminal_only_not_logger_or_confirmation(self):
        ui = cli.WebDAVTerminal.__new__(cli.WebDAVTerminal)
        ui.output = io.StringIO()
        ui.confirm = Mock()
        with self.assertRaisesRegex(RuntimeError, "私有终端"):
            ui.show_password(SECRET)
        self.assertEqual(ui.output.getvalue(), "")
        ui.output.isatty = lambda: True
        with patch("builtins.print") as printed:
            ui.show_password(SECRET)
        self.assertEqual(ui.output.getvalue(), "密码：" + SECRET + "\n")
        ui.confirm.assert_not_called()
        printed.assert_not_called()

    def test_online_bootstrap_refuses_without_network_or_writing(self):
        with tempfile.TemporaryDirectory() as private, patch.object(releases.core, "ReleaseClient") as client:
            with self.assertRaisesRegex(ValueError, "完整 TGCloud 本地源码"):
                releases.download(Path(private))
            self.assertEqual(list(Path(private).iterdir()), [])
        client.assert_not_called()

    def test_help_without_site_packages_or_checkout_working_directory(self):
        with tempfile.TemporaryDirectory() as directory:
            result = subprocess.run([sys.executable, "-I", "-S", "-B", "-X", "utf8", str(ROOT / "scripts/run_source.py"), "webdav", "--help"],
                                    cwd=directory, capture_output=True, text=True, encoding="utf-8", timeout=20, check=False)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("--edition", result.stdout)
        self.assertIn("print-config", result.stdout)

    def test_main_installers_and_bot_do_not_opt_in(self):
        block = re.compile(r"<<'PY'[^\n]*\n(.*?)^PY\s*$", re.MULTILINE | re.DOTALL)
        source = (ROOT / "install.sh").read_text(encoding="utf-8")
        self.assertNotIn("external_webdav", block.sub("", source))
        self.assertNotIn("install-webdav.sh", source)
        self.assertNotIn("tgcloud-webdav", source)
        for embedded in block.findall(source):
            tree = ast.parse(embedded)
            for node in ast.walk(tree):
                if isinstance(node, ast.Assign) and any(isinstance(target, ast.Name) and target.id == "files" for target in node.targets):
                    # Downloading shared compatibility modules is not an
                    # activation. Exclude only the literal file allowlist,
                    # never executable statements or imports, from this guard.
                    self.assertTrue(all(isinstance(path, str) for path in ast.literal_eval(node.value)))
                    node.value = ast.Tuple(elts=[], ctx=ast.Load())
            self.assertNotIn("external_webdav", ast.unparse(tree))
        for name in ("src/tgcloud/cli/vps.py", "src/tgcloud/app.py"):
            self.assertNotIn("external_webdav", (ROOT / name).read_text(encoding="utf-8"))

    def test_main_dispatch_does_not_call_addon_installer(self):
        from tgcloud.cli import commands

        for command, target in (("install", "tgcloud.cli.vps.main"), ("lan", "tgcloud.deployment.lifecycle.lan.main")):
            with self.subTest(command=command), patch(target, return_value=0) as operation, patch.object(cli, "main") as addon, patch.object(commands.signal, "signal"):
                self.assertEqual(commands.main([command, "--help"]), 0)
                operation.assert_called_once_with(["--help"])
                addon.assert_not_called()

    def test_stable_contract_and_host_bundle_are_complete(self):
        releases.supported(ROOT)
        files = releases.host_files(ROOT)
        self.assertIn("src/tgcloud/addons/external_webdav/cli.py", files)
        self.assertIn("src/tgcloud/deployment/proxy/manager.py", files)
        self.assertNotIn("src/tgcloud/app.py", files)
        with tempfile.TemporaryDirectory() as directory, self.assertRaisesRegex(ValueError, "缺少受支持"):
            releases.supported(Path(directory))

    def test_unified_contract_requires_management_code_and_rejects_old_or_unknown_entry_layout(self):
        self.assertEqual(releases.contract(ROOT), releases.CONTRACT)
        files = releases.host_files(ROOT)
        self.assertIn("src/tgcloud/deployment/uninstall.py", files)
        self.assertIn("src/tgcloud/addons/external_webdav/entry.py", files)
        self.assertNotIn("install-webdav.sh", files)
        self.assertFalse((ROOT / "uninstall.sh").exists())
        self.assertFalse((ROOT / "install-webdav.sh").exists())
        with tempfile.TemporaryDirectory() as private:
            root = Path(private).resolve()
            marker = root / releases.FEATURE
            marker.parent.mkdir()
            for api in (True, 2.0, "2", 999):
                marker.write_text(json.dumps(dict(releases.CONTRACT, api=api)))
                with self.subTest(api=api), self.assertRaisesRegex(ValueError, "不受支持"):
                    releases.supported(root)
            marker.write_text(json.dumps(releases.CONTRACT))
            with self.assertRaisesRegex(ValueError, "tgcloud 管理菜单"):
                releases.supported(root)

    def test_offline_host_bundle_is_self_contained_and_detects_tampering(self):
        with tempfile.TemporaryDirectory() as directory, _fixture_runtime_owners():
            root = Path(directory).resolve() / "addon"
            service = Service(PRODUCTS["clouddrive2"], Mock(), Mock(), Mock(), root=root)
            launcher = root / "bin/tgcloud-webdav"
            service.install_runtime(ROOT, cli.source_identity(ROOT), launcher=launcher)
            runtime = next((root / "runtime").iterdir())
            self.assertNotIn("app.py", {path.name for path in (runtime / "src/tgcloud").iterdir()})
            code = ("import sys; sys.path.insert(0," + repr(str(runtime / "src")) + "); "
                    "import tgcloud.addons.external_webdav.service, tgcloud.addons.external_webdav.cli; "
                    "assert not any(n.split('.')[0] in {'telethon','cryptg','psutil','PySide6'} for n in sys.modules)")
            result = subprocess.run([sys.executable, "-I", "-S", "-B", "-c", code], cwd=root,
                                    capture_output=True, text=True, timeout=20, check=False)
            self.assertEqual(result.returncode, 0, result.stderr)
            before = launcher.read_bytes()
            service.install_runtime(ROOT, cli.source_identity(ROOT), launcher=launcher)
            self.assertEqual(launcher.read_bytes(), before)
            nested = runtime / "src/tgcloud/deployment/proxy/webdav_nginx.py"
            nested.write_bytes(nested.read_bytes() + b"\n# synthetic tamper\n")
            with self.assertRaisesRegex(ValueError, "运行代码与来源清单不一致"):
                service.install_runtime(ROOT, cli.source_identity(ROOT), launcher=launcher)
            self.assertEqual(launcher.read_bytes(), before)

    def test_local_origin_rejects_remote_or_unknown_project_identities(self):
        for value in ({"kind": "stable-release", "project": "tgcloud", "source_sha256": "a" * 64},
                      {"kind": "local-source", "project": "old-project", "source_sha256": "a" * 64},
                      {"kind": "local-source", "project": "tgcloud", "source_sha256": "invalid"}):
            with self.subTest(origin=value), self.assertRaises(ValueError):
                releases.origin(value)

    def test_hash_not_secret_is_passed_to_openssl_argv(self):
        fake = "$6$rounds=200000$" + "a" * 16 + "$" + "b" * 86
        with patch.object(config.subprocess, "run", return_value=SimpleNamespace(returncode=0, stdout=fake.encode())) as runner:
            config.password_hash(SECRET)
        self.assertNotIn(SECRET, repr(runner.call_args.args))
        self.assertEqual(runner.call_args.kwargs["input"], SECRET.encode() + b"\n")


class RuntimeInstallTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix="tgcloud-runtime-test-")
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        self.source = self.root / "source"
        from tests.fixtures.local_project import host_source
        host_source(self.source)
        self.service = Service(PRODUCTS["clouddrive2"], Mock(), Mock(), Mock(), root=self.root / "addon")
        self.launcher = self.root / "bin/tgcloud-webdav"
        self.launcher.parent.mkdir(mode=0o700)
        self.old_launcher = (entry.HEADER + '# previous reviewed runtime\n').encode()
        self.launcher.write_bytes(self.old_launcher)
        self.launcher.chmod(0o700)
        owners = _fixture_runtime_owners()
        owners.start()
        self.addCleanup(owners.stop)
        checksum = hashlib.sha256()
        for name in releases.host_files(self.source):
            checksum.update(name.encode() + b"\0" + (self.source / name).read_bytes())
        self.destination = self.service.root / "runtime" / checksum.hexdigest()

    def install(self):
        self.service.install_runtime(self.source, cli.source_identity(self.source), launcher=self.launcher)

    def assert_failure_preserved_runtime(self):
        self.assertEqual(self.launcher.read_bytes(), self.old_launcher)
        self.assertFalse(self.destination.exists())
        self.assertEqual(list(self.destination.parent.glob("stage-*")), [])

    def test_copy_failure_and_normal_interruption_clean_only_current_candidate_and_retry(self):
        for failure in (OSError, KeyboardInterrupt):
            with self.subTest(failure=failure.__name__):
                with patch.object(entry.shutil, "copyfile", side_effect=failure("synthetic copy failure")), self.assertRaises(failure):
                    self.install()
                self.assert_failure_preserved_runtime()
        self.install()
        self.assertTrue(self.destination.is_dir())
        self.assertNotEqual(self.launcher.read_bytes(), self.old_launcher)

    def test_manifest_failure_does_not_leave_candidate_or_replace_launcher(self):
        atomic = config.atomic

        def fail_manifest(path, *args, **kwargs):
            if path.name == "installation.json":
                raise OSError("synthetic manifest failure")
            return atomic(path, *args, **kwargs)

        with patch.object(config, "atomic", side_effect=fail_manifest), self.assertRaises(OSError):
            self.install()
        self.assert_failure_preserved_runtime()
        self.install()
        self.assertTrue(self.destination.is_dir())

    def test_corrupt_copy_is_rejected_before_promotion_and_can_retry(self):
        original = shutil.copyfile

        def corrupt_copy(source, target):
            result = original(source, target)
            if target.name == "entry.py":
                target.write_bytes(target.read_bytes() + b"# synthetic corruption\n")
            return result

        with patch.object(entry.shutil, "copyfile", side_effect=corrupt_copy), self.assertRaisesRegex(ValueError, "运行代码与来源清单不一致"):
            self.install()
        self.assert_failure_preserved_runtime()
        self.install()
        self.assertTrue(self.destination.is_dir())

    def test_failed_promotion_cleans_candidate_and_keeps_previous_launcher(self):
        original = os.replace

        def fail_promotion(source, target):
            if target == self.destination:
                raise OSError("synthetic promotion failure")
            return original(source, target)

        with patch.object(entry.os, "replace", side_effect=fail_promotion), self.assertRaises(OSError):
            self.install()
        self.assert_failure_preserved_runtime()
        self.install()
        self.assertTrue(self.destination.is_dir())

    def test_failed_launcher_write_keeps_old_command_and_retry_reuses_verified_bundle(self):
        atomic = config.atomic

        def fail_launcher(path, *args, **kwargs):
            if path == self.launcher:
                raise OSError("synthetic launcher failure")
            return atomic(path, *args, **kwargs)

        with patch.object(config, "atomic", side_effect=fail_launcher), self.assertRaises(OSError):
            self.install()
        self.assertTrue(self.destination.is_dir())
        self.assertEqual(self.launcher.read_bytes(), self.old_launcher)
        self.assertEqual(list(self.destination.parent.glob("stage-*")), [])
        with patch.object(entry.shutil, "copyfile") as copyfile:
            self.install()
        copyfile.assert_not_called()
        self.assertNotEqual(self.launcher.read_bytes(), self.old_launcher)

    def test_legacy_and_abandoned_candidates_are_preserved_without_blocking_new_install(self):
        self.destination.parent.mkdir(mode=0o700, parents=True)
        legacy = self.destination.with_name("stage-" + self.destination.name)
        abandoned = self.destination.with_name("stage-" + self.destination.name + "-abandoned")
        legacy.mkdir(mode=0o700)
        (legacy / "unknown-file").write_bytes(b"preserve unknown content")
        abandoned.write_bytes(b"preserve unknown file")
        self.install()
        self.assertEqual((legacy / "unknown-file").read_bytes(), b"preserve unknown content")
        self.assertEqual(abandoned.read_bytes(), b"preserve unknown file")
        self.assertTrue(self.destination.is_dir())
        self.assertEqual(set(self.destination.parent.glob("stage-*")), {legacy, abandoned})



if __name__ == "__main__":
    unittest.main()
