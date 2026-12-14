"""Offline LAN boundaries. Never contacts a NAS, VPS, Docker or cloud account."""

from __future__ import annotations

import ast
import io
import json
import os
import shlex
import shutil
import subprocess
import sys
import tempfile
import unittest
from contextlib import ExitStack, nullcontext, redirect_stdout
from dataclasses import replace
from pathlib import Path
from unittest.mock import Mock, patch

import tgcloud.deployment.instances as tgdep_instances
import tgcloud.deployment.lifecycle.install as tgdep_install
import tgcloud.deployment.preflight as tgdep_preflight
import tgcloud.deployment.releases as tgdep_releases
import tgcloud.deployment.ui.terminal as tgdep_terminal
from tests.fixtures import ROOT
from tests.fixtures.shell import BASH, bash_path
from tgcloud.cli import commands, management
from tgcloud.deployment import local_source, runtime, runtime_installer
from tgcloud.deployment.host import SafeLog
from tgcloud.deployment.lifecycle import lan as lan_installer
from tgcloud.deployment.profiles import PRODUCTS
from tgcloud.deployment.proxy import lan
from tgcloud.deployment.resources import GIB, VpsResources
from tgcloud.deployment.ui.presentation import terminal_text
from tgcloud.version import VERSION

from ._lan_installer_support import IP, RELEASE, inspected, instance


class FreshLanInstallFlowTests(unittest.TestCase):
    def run_installation(self, directory):
        product = replace(PRODUCTS["clouddrive2"], install_dir=str(directory))
        fresh = instance(product, present=False)
        deployed = fresh
        lan_state = None
        containers = set()
        events = []
        output = io.StringIO()
        token = "123456789:FAKE_LAN_INSTALL_TEST_TOKEN_123"
        password = "FAKE_LAN_INSTALL_PASSWORD"
        answers = iter(("y", IP, "", "12345678", "a" * 32, token, "123456789", "", password,
                        "Telegram/Downloads", "y", "y", "2", "1", "0", "0", "0"))
        ui = Mock(spec=tgdep_terminal.Terminal)
        resources = VpsResources(
            "amd64", 1, 924 * 1024**2, 410 * 1024**2, 0, "ext4", 12 * GIB, 10 * GIB, 100000, 90000,
            False, 0, 0, 0, True, False, 12 * GIB, 10 * GIB, 100000, 90000, True,
        )

        def ask(prompt, *, default="", secret=False, validate=str):
            value = next(answers)
            if prompt.startswith("确认上述内网 HTTP 计划？"):
                events.append("confirmed")
            if default and not secret and "回车默认" not in prompt:
                prompt += f"（回车默认 {default}）"
            print(terminal_text(prompt) + ": " + ("〔输入不回显〕" if secret else value or "〔回车〕"))
            return validate(value or default)

        def save_state(selected, address):
            nonlocal lan_state
            self.assertEqual(events, ["confirmed"])
            lan_state = lan.state_for(selected, address)

        def run(command, *, timeout, stream=None, shutdown_grace=150):
            nonlocal deployed
            if command.startswith("INSTALL_DIR="):
                self.assertEqual(events, ["confirmed"])
                self.assertEqual(lan_state["bind_ip"], IP)
                target, launch, interpreter, hook, bundle, candidate = shlex.split(command)
                bundle = Path(bundle)
                self.assertEqual((target, launch, interpreter, Path(hook), timeout, shutdown_grace),
                                 ("INSTALL_DIR=" + str(directory), "exec", "bash", bundle / "remote_install.sh", 2400, 600))
                self.assertEqual(Path(hook).read_bytes(),
                                 (ROOT / "packaging/hooks/clouddrive2/remote_install.sh").read_bytes())
                self.assertEqual((bundle / "docker-compose.yml").read_bytes(),
                                 (ROOT / "packaging/compose/docker-compose.clouddrive2.yml").read_bytes())
                marker = local_source.verify_installed(bundle, expected_version=product.app_version, allow_pending=True)
                raw = Path(candidate).read_bytes()
                config = tgdep_install.configuration.parse_config(raw)
                self.assertEqual(config["BOT_TOKEN_B64"], tgdep_install.configuration.encoded(token))
                self.assertEqual(config["LOCAL_TEMP_BUDGET_GB"], "4")
                self.assertEqual(config["MIN_FREE_DISK_GB"], "3")
                self.assertEqual(config["MEMORY_SOFT_MIN_MB"], "384")
                self.assertEqual(config["MEMORY_HARD_MIN_MB"], "192")
                shutil.copytree(bundle, directory)
                (directory / ".env").write_bytes(raw)
                containers.update((product.bot_container, product.storage_container))
                deployed = replace(fresh, present=True, running=True, version=product.app_version,
                                   config=config, raw_config=raw, source_digest=marker["source_sha256"])
                events.append("base")
                result = ("TGCLOUD_STAGE=GATEWAY\nTGCLOUD_STAGE=BOT\nTGCLOUD_STAGE=HEALTH\n"
                          "TGCLOUD_CODE=OK\nTGCLOUD_BOT_HEALTH=healthy\nTGCLOUD_RESULT=SUCCESS\n"
                          f"TGCLOUD_VERSION={product.app_version}\n")
                stream(result)
                return 0, result
            if command == "command -v docker >/dev/null 2>&1":
                return (0 if containers else 1), ""
            if command.endswith(" bash ./manage.sh ready"):
                self.assertIn(product.bot_container, containers)
                events.append("ready")
                return 0, ""
            if command.endswith(" bash ./manage.sh verify"):
                self.assertIn(lan.container_name(product), containers)
                events.append("webdav")
                stream("TGCLOUD_DESTINATION=OK")
                return 0, "TGCLOUD_DESTINATION=OK\n"
            if "PortBindings" in command:
                return 0, '{"19798/tcp":[{"HostIp":"127.0.0.1","HostPort":"19798"}]}'
            if command.startswith("docker container inspect "):
                name = shlex.split(command)[-1]
                if "LogConfig" in command and name not in containers:
                    return 1, ""
                self.assertIn(name, containers)
                if "LogConfig" in command:
                    service = {product.bot_container: product.bot_service, product.storage_container: product.key}[name]
                    return 0, json.dumps({"driver": "json-file", "size": "10m", "files": "3",
                                          "directory": str(directory), "service": service})
                if "ReadonlyRootfs" in command:
                    return 0, json.dumps(inspected(product))
                return 0, json.dumps({"image": "sha256:" + "b" * 64, "running": True, "health": "healthy"})
            if command.startswith("docker inspect ") and ".State.Status" in command:
                self.assertIn(shlex.split(command)[-1], containers)
                return 0, "running healthy"
            if command == "docker exec " + product.bot_container + " python -B -m tgcloud.monitoring.readiness":
                self.assertIn(product.bot_container, containers)
                return 0, json.dumps({"schema": 1, "version": deployed.version, "ready": True,
                                      "checks": dict.fromkeys(tgdep_install.readiness.LABELS, "ok")})
            for arguments in ("config --quiet", "pull lan", "run --rm --no-deps lan -t", "up -d lan"):
                if command == lan.compose_command(product, arguments):
                    events.append(arguments)
                    if arguments == "up -d lan":
                        containers.add(lan.container_name(product))
                    return 0, ""
            raise AssertionError("unexpected install command: " + command)

        session = Mock(run=Mock(side_effect=run))
        ui.ask.side_effect = ask
        confirm = tgdep_terminal.Terminal.confirm
        ui.confirm.side_effect = lambda prompt: confirm(ui, prompt)
        ui.private.side_effect = lambda label, value: print(label + "：" + ("〔已遮盖〕" if value == password else value))

        def request_status(selected, address, path, _method):
            self.assertEqual((selected, address), (product, IP))
            self.assertIn(lan.container_name(product), containers)
            return (200 if path == "/" else 403), product.key

        host = tgdep_install.architecture.NativeHost("amd64", "x86_64", "Ubuntu 24.04 LTS")

        def describe(_session, *, log=None):
            if log is not None:
                host.describe(log)

        with ExitStack() as stack:
            stack.enter_context(redirect_stdout(output))
            stack.enter_context(patch.dict(PRODUCTS, {product.key: product}))
            for target, names in (
                (management.preflight, ("validate_host",)),
                (management.uninstall, ("validate_environment",)),
                (tgdep_install.architecture, ("check_docker", "check_image", "ensure_image")),
                (tgdep_instances, ("check_foreign_gateway",)),
                (lan, ("check_port",)),
                (runtime, ("check_destination",)),
                (commands.signal, ("signal",)),
            ):
                for name in names:
                    stack.enter_context(patch.object(target, name))
            for target, values in (
                (management, {"LocalSession": session}),
                (tgdep_terminal, {"Terminal": ui}),
                (tgdep_preflight, {"probe_resources": resources}),
                (runtime, {"lifecycle_lock": nullcontext()}),
                (runtime_installer, {"install_release": {
                    "version": product.app_version, "matches": True, "state": "ok",
                }}),
                (lan_installer, {"LocalSession": session, "edition_lock": nullcontext()}),
                (lan, {"validate_local_ip": IP}),
            ):
                for name, value in values.items():
                    stack.enter_context(patch.object(target, name, return_value=value))
            for target, name, effect in (
                (tgdep_instances, "discover", lambda *_args, **_kwargs: deployed),
                (tgdep_instances, "docker_inventory", lambda _session: set(containers)),
                (lan, "load_state", lambda _product: lan_state),
                (lan, "save_state", save_state),
                (lan_installer, "validate_environment", describe),
                (lan, "request_status", request_status),
            ):
                stack.enter_context(patch.object(target, name, side_effect=effect))
            stack.enter_context(patch.object(lan, "HTTPS_STATE", directory.parent / "unused-https.json"))
            with patch("tgcloud.deployment.proxy.external_entry.apply_payload_network") as external_network:
                self.assertEqual(commands.main(["lan"]), 0, output.getvalue())
                external_network.assert_not_called()
            self.assertEqual(commands.main([]), 0, output.getvalue())

        self.assertEqual(events, ["confirmed", "base", "ready", "config --quiet", "pull lan",
                                  "run --rm --no-deps lan -t", "up -d lan", "webdav"])
        self.assertEqual(local_source.verify_installed(directory)["state"], "ready")
        return output.getvalue()

    def test_confirmed_fresh_lan_install_reaches_healthy_bot_and_management_menu(self):
        with tempfile.TemporaryDirectory() as temporary:
            text = self.run_installation(Path(temporary).resolve() / "tgcloud")
        for expected in (
            "Bot  系统状态：未安装",
            "构建并启动 TGCloud Bot",
            "Bot 基础健康：通过",
            "TGCloud 内网管理页：http://" + IP + ":19798",
            "本机内网入口：通过",
            "WebDAV 写入与大小复验：通过",
            f"TGCloud版本：v{VERSION}\nBot  系统状态：运行中",
            "3. 业务功能设置",
            "Bot 健康：通过（容器检查）",
            "入口检查：本机通过",
        ):
            self.assertIn(expected, text)
        self.assertNotIn("本次操作未完成", text)
        self.assertNotIn("FAKE_LAN_INSTALL_", text)


class MainBootstrapTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.release = replace(RELEASE, digest=local_source.digest(local_source.content(ROOT)))

    def setUp(self):
        self.stack = ExitStack()
        self.addCleanup(self.stack.close)
        self.product = PRODUCTS["clouddrive2"]
        self.instance = instance(self.product)
        self.stack.enter_context(patch.object(local_source, "snapshot", side_effect=lambda path, **_: nullcontext(self.release)))
        self.plan = lan_installer.Plan(self.instance, "current", IP, lan.state_for(self.product, IP), dict(self.instance.config), True, True)
        self.messages = []
        self.log = SafeLog(self.messages.append)
        self.ui = Mock(confirm=Mock(return_value=False))
        self.stack.enter_context(patch.object(lan_installer, "validate_environment"))
        self.stack.enter_context(patch.object(tgdep_instances, "docker_inventory", return_value=set()))
        self.stack.enter_context(patch.object(tgdep_instances, "discover", return_value=self.instance))
        self.stack.enter_context(patch.object(lan, "load_state", return_value=self.plan.saved))
        self.stack.enter_context(patch.object(lan_installer, "SafeLog", return_value=self.log))
        client = Mock(resolve=Mock(return_value=RELEASE), download=Mock(return_value=ROOT))
        self.client = self.stack.enter_context(patch.object(tgdep_releases, "ReleaseClient", return_value=client))
        self.terminal = self.stack.enter_context(patch.object(tgdep_terminal, "Terminal", return_value=self.ui))
        self.stack.enter_context(patch.object(lan_installer, "make_plan", return_value=self.plan))
        self.execute = self.stack.enter_context(patch.object(lan_installer, "execute"))

    def test_check_does_not_open_terminal_write_config_or_apply(self):
        self.assertEqual(lan_installer.main(["--edition", "clouddrive2", "--check"]), 0)
        self.terminal.assert_not_called()
        self.execute.assert_not_called()
        self.assertIn("TGCLOUD_LAN_CHECK=OK", "\n".join(self.messages))

    def test_check_fails_if_existing_entry_is_unhealthy_instead_of_claiming_pass(self):
        self.plan.entry_healthy = False
        self.assertEqual(lan_installer.main(["--edition", "clouddrive2", "--check"]), 1)
        self.execute.assert_not_called()
        self.assertNotIn("TGCLOUD_LAN_CHECK=OK", "\n".join(self.messages))

    def test_check_rejects_verify_or_credentials_before_environment(self):
        for extra in ("--verify", "--show-credentials"):
            with self.subTest(extra=extra):
                self.assertEqual(lan_installer.main(["--edition", "clouddrive2", "--check", extra]), 1)
        self.execute.assert_not_called()
        self.client.assert_not_called()
        self.terminal.assert_not_called()

    def test_current_and_newer_do_not_install_or_restart(self):
        for action in ("current", "newer"):
            self.plan.action = action
            with self.subTest(action=action):
                self.assertEqual(lan_installer.main(["--edition", "clouddrive2"]), 0)
        self.execute.assert_not_called()
        self.ui.confirm.assert_not_called()

    def test_default_confirmation_declines_and_closes_terminal(self):
        self.plan.action = "upgrade"
        self.assertEqual(lan_installer.main(["--edition", "clouddrive2"]), 0)
        self.execute.assert_not_called()
        self.ui.confirm.assert_called_once()
        self.ui.close.assert_called_once()
        self.assertIn("CANCELLED", "\n".join(self.messages))

    def test_confirmation_yes_runs_only_the_selected_edition(self):
        self.plan.action = "upgrade"
        self.ui.confirm.return_value = True
        self.assertEqual(lan_installer.main(["--edition", "clouddrive2"]), 0)
        self.execute.assert_called_once()
        self.assertEqual(self.execute.call_args.args[0].instance.product.key, "clouddrive2")

    def test_credentials_view_never_resolves_release_or_installs(self):
        with patch.object(lan, "reject_https_route"), patch.object(tgdep_terminal, "show_credentials") as show:
            self.assertEqual(lan_installer.main(["--edition", "clouddrive2", "--show-credentials"]), 0)
        show.assert_called_once()
        self.client.assert_not_called()
        self.execute.assert_not_called()

    def test_errors_redact_registered_credentials_and_interrupt_does_not_claim_rollback(self):
        self.log.register(self.instance.config)
        self.plan.action = "upgrade"
        self.ui.confirm.return_value = True
        self.execute.side_effect = RuntimeError("FAKE_OFFLINE_SECRET")
        self.assertEqual(lan_installer.main(["--edition", "clouddrive2"]), 1)
        self.assertNotIn("FAKE_OFFLINE_SECRET", "\n".join(self.messages))
        self.execute.side_effect = KeyboardInterrupt
        self.assertEqual(lan_installer.main(["--edition", "clouddrive2"]), 130)
        self.assertIn("不假定已恢复", "\n".join(self.messages))

    def test_local_lan_entry_is_stdlib_only_and_has_no_download_fallback(self):
        text = (ROOT / "install.sh").read_text(encoding="utf-8").partition("# TGCloud online bootstrap.")[0]
        self.assertIn('exec python3 -B "$script_root/scripts/run_source.py" lan "$@"', text)
        self.assertNotIn("installer_commit", text)
        self.assertNotIn("curl", text)
        ast.parse((ROOT / "scripts/run_source.py").read_text(encoding="utf-8"))

    def test_lan_uses_complete_public_source_snapshot_without_online_resolution(self):
        from tgcloud.deployment import local_source
        with patch.object(tgdep_releases, "ReleaseClient") as online, local_source.snapshot(ROOT) as source:
            names = set(local_source.content(source.root))
            self.assertIn("src/tgcloud/deployment/proxy/lan.py", names)
            self.assertIn("src/tgcloud/deployment/lifecycle/lan.py", names)
            self.assertNotIn(".env", names)
            self.assertFalse(any("unsupported" in name for name in names))
        online.assert_not_called()

    def test_local_entry_rejects_incomplete_source_without_online_fallback(self):
        from tests.fixtures.local_project import check_shell_entry
        content = (ROOT / "install.sh").read_text(encoding="utf-8").partition("# TGCloud online bootstrap.")[0]
        self.assertNotRegex(content, r"https?://|curl|wget|installer_commit")
        check_shell_entry(self, BASH, "lan", ["--check"])

    def test_local_lan_entry_preserves_terminal_input_arguments_and_exit(self):
        from tests.fixtures.local_project import check_shell_entry
        check_shell_entry(self, BASH, "lan", ["--lan-ip", IP, "--check"])

    @unittest.skipUnless(BASH, "Bash unavailable")
    def test_local_lan_entry_from_another_working_directory_forwards_arguments_and_exit(self):
        for code in (0, 7):
            with self.subTest(code=code), tempfile.TemporaryDirectory(prefix="tgcloud lan shell ") as private:
                directory = Path(private).resolve()
                tools = directory / "bin"
                tools.mkdir()
                python = tools / "python3"
                python.write_text('#!/usr/bin/env bash\nfor arg in "$@"; do if [[ "$arg" == -c ]]; then exit 0; fi; done\nprintf "%s\\n" "$@" > "$FIXTURE_ARGS"\nexit "$FIXTURE_EXIT"\n',
                                  encoding="utf-8", newline="\n")
                python.chmod(0o700)
                arguments = ["--edition", "clouddrive2", "--lan-ip", IP, "--check"]
                command = "PATH=" + shlex.quote(bash_path(tools)) + ':"$PATH" bash ' + shlex.quote(bash_path(ROOT / "install.sh"))
                command += " --lan " + " ".join(map(shlex.quote, arguments))
                output = directory / "arguments"
                result = subprocess.run([BASH, "-c", command], cwd=directory,
                                        env={**os.environ, "FIXTURE_ARGS": bash_path(output), "FIXTURE_EXIT": str(code)},
                                        capture_output=True, text=True, timeout=15, check=False)
                self.assertEqual(result.returncode, code, result.stderr)
                self.assertEqual(output.read_text(encoding="utf-8").splitlines(),
                                 ["-B", bash_path(ROOT / "scripts/run_source.py"), "lan", *arguments])

    def test_lan_entry_imports_only_public_linux_helpers(self):
        tree = ast.parse((ROOT / "src/tgcloud/deployment/proxy/lan.py").read_text(encoding="utf-8"))
        gateway_imports = {node.module or "" for node in tree.body if isinstance(node, ast.ImportFrom)}
        installer_tree = ast.parse((ROOT / "src/tgcloud/deployment/lifecycle/lan.py").read_text(encoding="utf-8"))
        installer_imports = {node.module or "" for node in ast.walk(installer_tree) if isinstance(node, ast.ImportFrom)}
        self.assertIn("tgcloud.deployment.profiles", gateway_imports)
        self.assertIn("tgcloud.deployment.proxy.rendering", gateway_imports)
        self.assertNotIn("tgcloud.deployment.lifecycle", gateway_imports)
        self.assertIn("tgcloud.deployment.proxy", installer_imports)
        self.assertNotIn("tgcloud.cli.vps", gateway_imports | installer_imports)
        self.assertFalse(any(name.startswith(("legacy", "PySide6", "paramiko"))
                             for name in gateway_imports | installer_imports))

    def test_help_and_shell_syntax_do_not_require_qt_root_or_docker(self):
        result = subprocess.run([sys.executable, "-B", str(ROOT / "scripts/run_source.py"), "lan", "--help"], cwd=ROOT,
                                env={**os.environ, "PYTHONIOENCODING": "utf-8"}, capture_output=True, text=True, encoding="utf-8", timeout=15, check=False)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("--lan-ip", result.stdout)
        bash = shutil.which("bash")
        if not bash and os.name == "nt":
            git = shutil.which("git")
            bash = str(Path(git).parents[1] / "bin/bash.exe") if git else None
        if bash:
            result = subprocess.run([bash, "-n", str(ROOT / "install.sh")], capture_output=True, text=True, timeout=15, check=False)
            self.assertEqual(result.returncode, 0, result.stderr)



if __name__ == "__main__":
    unittest.main()
