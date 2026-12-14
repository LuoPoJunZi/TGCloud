"""Offline boundary tests: no VPS, Docker daemon, Telegram or cloud requests."""

from __future__ import annotations

import base64
import io
import json
import os
import shutil
import subprocess
import sys
import tarfile
import tempfile
import time
import unittest
from contextlib import ExitStack
from pathlib import Path
from types import SimpleNamespace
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
from tgcloud.deployment import architecture
from tgcloud.deployment.host import SafeLog
from tgcloud.deployment.profiles import PRODUCTS
from tgcloud.version import VERSION

from ._vps_installer_support import API_RELEASE, RELEASE, VALUES, NonSeekableTty


class TerminalTests(unittest.TestCase):
    def setUp(self):
        self.contexts = ExitStack()
        self.addCleanup(self.contexts.close)
        self.contexts.enter_context(patch.object(architecture, "check_docker"))

    def fixture(self, text="", *, terminal=True):
        source, output = io.BytesIO(text.encode()), io.BytesIO()
        streams = []

        def open_tty(path, mode, *, encoding, buffering):
            self.assertEqual(path, "/dev/tty")
            self.assertEqual(encoding, "utf-8")
            self.assertEqual(buffering, 1)
            raw = NonSeekableTty(mode, source, output, terminal=terminal)
            self.assertFalse(raw.seekable())
            # The old r+ implementation raises UnsupportedOperation here, just
            # as open('/dev/tty', 'r+') does on Linux. No permissive Mock stream.
            if "+" in mode:
                buffer = io.BufferedRandom(raw)
            elif mode == "r":
                buffer = io.BufferedReader(raw)
            else:
                self.assertEqual(mode, "w")
                buffer = io.BufferedWriter(raw)
            stream = io.TextIOWrapper(buffer, encoding=encoding, line_buffering=True)
            streams.append(stream)
            return stream

        self.addCleanup(lambda: [stream.close() for stream in streams])
        termios = SimpleNamespace(ECHO=8, TCSANOW=0, tcgetattr=Mock(return_value=[0, 0, 0, 8]), tcsetattr=Mock())
        self.contexts.enter_context(patch.dict("sys.modules", {"termios": termios}))
        opened = self.contexts.enter_context(patch.object(tgdep_terminal, "open", side_effect=open_tty, create=True))
        return opened, streams, output, termios

    def test_nonseekable_terminal_confirmation_defaults_to_cancel_and_accepts_y(self):
        opened, streams, output, _ = self.fixture("\ny\n")
        ui = tgdep_terminal.Terminal()
        self.assertFalse(ui.confirm("CONFIRM"))
        self.assertTrue(ui.confirm("CONFIRM"))
        self.assertEqual([call.args[1] for call in opened.call_args_list], ["r", "w"])
        self.assertIn(b"CONFIRM [y/N] [n]: ", output.getvalue())
        ui.close()
        self.assertTrue(all(stream.closed for stream in streams))

    def test_saved_credentials_require_each_confirmation_and_never_use_log(self):
        for answer in ("\n", "y\n"):
            with self.subTest(confirmed=answer == "y\n"):
                _, _, output, _ = self.fixture(answer * 3)
                ui = tgdep_terminal.Terminal()
                logs = []
                config = tgdep_configuration.new_config(PRODUCTS["clouddrive2"], VALUES)
                tgdep_terminal.show_credentials(ui, PRODUCTS["clouddrive2"], config, SafeLog(logs.append))
                ui.close()
                terminal = output.getvalue().decode("utf-8")
                for secret in (VALUES["webdav_password"],):
                    self.assertEqual(secret in terminal, answer == "y\n")
                    self.assertNotIn(secret, "\n".join(logs))
                self.assertNotIn(VALUES["bot_token"], terminal)
                self.assertNotIn(VALUES["api_hash"], terminal)
                self.assertNotIn(VALUES["admin_password"], terminal)
                self.assertIn("默认不显示", "\n".join(logs))

    def test_malformed_saved_credentials_are_not_echoed_or_reset(self):
        ui = Mock()
        logs = []
        config = {
            "WEBDAV_USERNAME_B64": "!invalid-private-fixture!",
            "WEBDAV_PASSWORD_B64": tgdep_configuration.encoded("secret\x1b[31m"),
            "UNRELATED_ADMIN_PASSWORD": "secret\nunsafe",
        }
        tgdep_terminal.show_credentials(ui, PRODUCTS["clouddrive2"], config, SafeLog(logs.append))
        ui.reveal.assert_not_called()
        for value in config.values():
            self.assertNotIn(value, "\n".join(logs))

    def test_clouddrive_legacy_saved_keys_do_not_reveal_unsupported_password(self):
        ui = Mock()
        config = {
            "CD2_WEBDAV_USERNAME_B64": tgdep_configuration.encoded("tgcloud"),
            "CD2_WEBDAV_PASSWORD_B64": tgdep_configuration.encoded(VALUES["webdav_password"]),
            "UNRELATED_ADMIN_PASSWORD": VALUES["admin_password"],
        }
        tgdep_terminal.show_credentials(ui, PRODUCTS["clouddrive2"], config, SafeLog(lambda _line: None))
        self.assertEqual(ui.reveal.call_count, 2)
        self.assertEqual(ui.reveal.call_args.args, ("WebDAV 密码", VALUES["webdav_password"]))

    def test_prompt_is_flushed_before_read_and_does_not_use_stdin(self):
        _, _, output, _ = self.fixture("answer\n")
        ui = tgdep_terminal.Terminal()
        reader = ui.read_line

        def read_after_prompt():
            self.assertIn(b"PROMPT: ", output.getvalue())
            return reader()

        with patch.object(ui, "read_line", side_effect=read_after_prompt), patch("sys.stdin", Mock(readline=Mock(side_effect=AssertionError("must not read stdin")))):
            self.assertEqual(ui.ask("PROMPT"), "answer")
        ui.close()

    def test_parent_menu_leaves_pasted_child_answers_and_empty_email_in_tty(self):
        _, _, _, _ = self.fixture("15\ndav.example.test\n\n")
        parent = tgdep_terminal.Terminal()
        child = tgdep_terminal.Terminal()
        self.assertEqual(parent.ask("MENU"), "15")
        self.assertEqual(child.ask("DOMAIN"), "dav.example.test")
        self.assertEqual(child.ask("EMAIL", validate=lambda value: value), "")
        child.close()
        parent.close()

    def test_normal_input_recovers_echo_off_and_restores_callers_flags(self):
        _, _, _, termios = self.fixture("visible\n")
        termios.tcgetattr.return_value = [0, 0, 0, 0]
        ui = tgdep_terminal.Terminal()
        self.assertEqual(ui.ask("DOMAIN"), "visible")
        self.assertEqual(termios.tcsetattr.call_args_list[0].args[2][3] & termios.ECHO, termios.ECHO)
        self.assertEqual(termios.tcsetattr.call_args_list[-1].args[2][3], 0)
        ui.close()

    def test_complete_bracketed_paste_envelope_and_unicode_are_read_as_one_field(self):
        self.fixture("\x1b[200~dav.example.test\x1b[201~\n资料/电影\n")
        ui = tgdep_terminal.Terminal()
        self.assertEqual(ui.ask("DOMAIN"), "dav.example.test")
        self.assertEqual(ui.ask("PATH"), "资料/电影")
        ui.close()

    def test_secret_input_never_written_and_echo_restored(self):
        _, streams, output, termios = self.fixture("FAKE_SECRET\n")
        ui = tgdep_terminal.Terminal()
        write = streams[1].write

        def inspect_prompt(text):
            if text.startswith("PASSWORD"):
                self.assertEqual(termios.tcsetattr.call_args.args[2][3] & termios.ECHO, 0)
            return write(text)

        with patch.object(streams[1], "write", side_effect=inspect_prompt):
            self.assertEqual(ui.ask("PASSWORD", secret=True, default="FAKE_DEFAULT_SECRET"), "FAKE_SECRET")
        self.assertNotIn(b"FAKE_SECRET", output.getvalue())
        self.assertNotIn(b"FAKE_DEFAULT_SECRET", output.getvalue())
        self.assertEqual(termios.tcsetattr.call_args_list[0].args[2][3] & termios.ECHO, 0)
        self.assertEqual(termios.tcsetattr.call_args_list[-1].args[2][3] & termios.ECHO, termios.ECHO)
        ui.close()

    def test_interrupted_secret_input_restores_echo(self):
        _, _, output, termios = self.fixture()
        ui = tgdep_terminal.Terminal()
        with patch.object(ui, "read_line", side_effect=KeyboardInterrupt), self.assertRaises(KeyboardInterrupt):
            ui.ask("PASSWORD", secret=True)
        self.assertEqual(termios.tcsetattr.call_args_list[-1].args[2][3] & termios.ECHO, termios.ECHO)
        self.assertIn(b"PASSWORD: \n", output.getvalue().replace(b"\r\n", b"\n"))
        ui.close()

    def test_eof_and_invalid_input_do_not_echo_values(self):
        _, _, output, _ = self.fixture("DO_NOT_LOG_INVALID_VALUE\ny\n")
        ui = tgdep_terminal.Terminal()

        def only_y(value):
            if value != "y":
                raise ValueError("invalid")
            return value

        self.assertEqual(ui.ask("VALIDATE", validate=only_y), "y")
        self.assertNotIn(b"DO_NOT_LOG_INVALID_VALUE", output.getvalue())
        with self.assertRaises(EOFError):
            ui.confirm("CONFIRM")
        ui.close()

    def test_non_terminal_and_partial_open_close_streams(self):
        opened, streams, _, _ = self.fixture(terminal=False)
        with self.assertRaisesRegex(RuntimeError, "交互终端"):
            tgdep_terminal.Terminal()
        self.assertTrue(all(stream.closed for stream in streams))
        reader = io.StringIO()
        opened.side_effect = [reader, OSError("fixture: output unavailable")]
        with self.assertRaises(OSError):
            tgdep_terminal.Terminal()
        self.assertTrue(reader.closed)

    def test_main_requires_actual_terminal_confirmation_for_both_editions(self):
        for product in PRODUCTS.values():
            for check, answer in ((True, ""), (False, "\n"), (False, "y\n"), (False, "")):
                with self.subTest(edition=product.key, check=check, answer=answer):
                    opened, streams, _, _ = self.fixture(answer)
                    instance = tgdep_instances.Instance(product, ROOT, True, version=product.app_version)
                    plan = tgdep_install.Plan(instance, "upgrade", Mock())
                    client = Mock()
                    client.resolve.side_effect = [RELEASE, tgdep_releases.Release("v" + instance.version, "b" * 40)]
                    client.download.return_value = ROOT
                    messages = []
                    args = ["--edition", product.key] + (["--check"] if check else [])
                    with patch.object(tgdep_preflight, "validate_host"), patch.object(tgdep_instances, "docker_inventory", return_value=set()), patch.object(tgdep_instances, "discover", return_value=instance), patch.object(tgdep_releases, "ReleaseClient", return_value=client), patch.object(tgdep_install, "make_plan", return_value=plan), patch.object(tgdep_install, "execute_plan") as execute, patch.object(cli, "SafeLog", return_value=SafeLog(messages.append)):
                        self.assertEqual(tgdep_vps.main(args), 1 if not check and not answer else 0)
                    if check:
                        opened.assert_not_called()
                        self.assertIn("TGCLOUD_CLI_CHECK=OK", "".join(messages))
                    elif answer == "\n":
                        self.assertIn("TGCLOUD_CLI_RESULT=CANCELLED", "".join(messages))
                    if answer == "y\n":
                        execute.assert_called_once()
                    else:
                        execute.assert_not_called()
                    self.assertTrue(all(stream.closed for stream in streams))

    @unittest.skipUnless(sys.platform.startswith("linux"), "Real Linux controlling PTY; no VPS or Docker calls")
    def test_real_linux_tty_confirmation_secret_and_interrupt(self):
        import pty
        import select

        code = r'''
import fcntl, os, termios, subprocess, sys
os.setsid()
fcntl.ioctl(0, termios.TIOCSCTTY, 0)
from tgcloud.deployment.ui.terminal import Terminal
ui = Terminal()
try:
    assert not ui.confirm("CONFIRM_DEFAULT")
    assert ui.confirm("CONFIRM_YES")
    assert ui.ask("HANDOFF") == "15"
    child = r"""
from tgcloud.addons.external_webdav.cli import WebDAVTerminal
from tgcloud.deployment.proxy.state import validate_domain, validate_email
ui = WebDAVTerminal()
try:
    assert ui.ask("CHILD_DOMAIN", validate=validate_domain) == "dav.example.test"
    assert ui.ask("CHILD_EMAIL", validate=validate_email) == ""
    print("CHILD_OK", flush=True)
finally:
    ui.close()
"""
    subprocess.run([sys.executable, "-B", "-c", child], check=True)
    before = termios.tcgetattr(0)
    assert ui.ask("PASSWORD", secret=True) == "FAKE_PTY_SECRET"
    assert termios.tcgetattr(0) == before
    print("SECRET_OK", flush=True)
    try:
        ui.ask("INTERRUPT", secret=True)
    except KeyboardInterrupt:
        pass
    else:
        raise AssertionError("Ctrl-C must interrupt the prompt")
    assert termios.tcgetattr(0) == before
    print("PTY_OK", flush=True)
finally:
    ui.close()
'''
        master, slave = pty.openpty()
        process = None
        transcript = bytearray()
        try:
            process = subprocess.Popen([sys.executable, "-B", "-c", code], stdin=slave, stdout=slave, stderr=slave, cwd=ROOT)

            def read_until(marker):
                deadline = time.monotonic() + 10
                while marker not in transcript:
                    remaining = deadline - time.monotonic()
                    self.assertGreater(remaining, 0, "PTY prompt timed out: " + repr(bytes(transcript)))
                    ready, _, _ = select.select([master], [], [], remaining)
                    self.assertTrue(ready, "PTY prompt timed out: " + repr(bytes(transcript)))
                    transcript.extend(os.read(master, 4096))

            read_until(b"CONFIRM_DEFAULT [y/N] [n]: ")
            os.write(master, b"\n")
            read_until(b"CONFIRM_YES [y/N] [n]: ")
            os.write(master, b"y\n")
            read_until(b"HANDOFF: ")
            os.write(master, b"15\ndav.example.test\n\n")
            read_until(b"CHILD_OK")
            read_until(b"PASSWORD: ")
            os.write(master, b"FAKE_PTY_SECRET\n")
            read_until(b"INTERRUPT: ")
            os.write(master, b"\x03")
            read_until(b"PTY_OK")
            self.assertEqual(process.wait(timeout=10), 0, bytes(transcript))
            self.assertNotIn(b"FAKE_PTY_SECRET", transcript)
        finally:
            if process is not None and process.poll() is None:
                process.kill()
                process.wait(timeout=10)
            os.close(master)
            os.close(slave)


class StandaloneBootstrapTests(unittest.TestCase):
    """Complete local sources replace the retired downloaded bootstrap."""

    def test_wizard_pin_is_independent_of_stable_payload_commit_and_version(self):
        from tgcloud.deployment import local_source
        with local_source.snapshot(ROOT) as source:
            self.assertEqual(source.version, VERSION)
            self.assertEqual(source.kind, "local-source")
            self.assertEqual(len(source.digest), 64)
            self.assertFalse((source.root / ".git").exists())
            self.assertFalse((source.root / ".env").exists())

    def test_rc_draft_bad_tag_and_commit_stop_before_helpers(self):
        for edition in ("unsupported", "both", "all", "clouddrive2;id"):
            with self.subTest(edition=edition), patch.object(tgdep_terminal, "Terminal") as terminal, self.assertRaises(SystemExit):
                tgdep_vps.parser().parse_args(["--edition", edition])
            terminal.assert_not_called()

    def test_helper_download_or_version_failure_does_not_create_marker(self):
        from tgcloud.deployment import local_source
        with tempfile.TemporaryDirectory() as private:
            root = Path(private).resolve()
            sentinel = root / "keep.txt"
            sentinel.write_bytes(b"preserve")
            with patch.object(tgdep_releases, "ReleaseClient") as online, self.assertRaises((ValueError, OSError)), local_source.snapshot(root):
                self.fail("partial sources were accepted")
            online.assert_not_called()
            self.assertEqual(list(root.iterdir()), [sentinel])
            self.assertEqual(sentinel.read_bytes(), b"preserve")

    def test_version_validation_does_not_execute_downloaded_python(self):
        from tgcloud.deployment import local_source
        with tempfile.TemporaryDirectory() as private:
            root = Path(private)
            path = root / "src/tgcloud/version.py"
            path.parent.mkdir(parents=True)
            path.write_bytes(b'VERSION = "0.0.1"\nraise RuntimeError("never execute")\n')
            self.assertEqual(local_source.source_version(root), "0.0.1")
            path.write_bytes(b'VERSION = dynamic_version()\n')
            with self.assertRaises(ValueError):
                local_source.source_version(root)

    def test_payload_tag_changed_after_bootstrap_stops_before_download_or_apply(self):
        from tgcloud.deployment import local_source
        with local_source.snapshot(ROOT) as working:
            path = working.root / "src/tgcloud/version.py"
            original = path.read_bytes()
            with local_source.snapshot(working.root) as frozen:
                path.write_bytes(b'VERSION = "9.9.9"\n')
                self.assertEqual((frozen.root / "src/tgcloud/version.py").read_bytes(), original)
                self.assertEqual(local_source.digest(local_source.content(frozen.root)), frozen.digest)
                self.assertEqual(frozen.version, VERSION)


class ApiTests(unittest.TestCase):
    def client(self, *, tag=API_RELEASE.tag, draft=False, prerelease=False):
        client = tgdep_releases.ReleaseClient()
        client.json = Mock(side_effect=[
            {"tag_name": tag, "draft": draft, "prerelease": prerelease},
            {"object": {"type": "commit", "sha": API_RELEASE.commit}},
        ])
        return client

    def test_latest_pins_commit_not_main(self):
        client = self.client()
        self.assertEqual(client.resolve(), API_RELEASE)
        self.assertEqual(client.json.call_args_list[0].args[0], tgdep_releases.API + "/releases/latest")
        self.assertEqual(client.json.call_args_list[1].args[0], tgdep_releases.API + "/git/ref/tags/" + API_RELEASE.tag)

    def test_reject_rc_draft_and_nonsemver(self):
        for kwargs in ({"tag": API_RELEASE.tag + "-rc.1"}, {"draft": True}, {"prerelease": True}, {"tag": "main"}):
            with self.subTest(kwargs=kwargs), self.assertRaises(ValueError):
                self.client(**kwargs).resolve()

    def test_specific_tag_cannot_select_prerelease(self):
        with self.assertRaises(ValueError):
            self.client().resolve(API_RELEASE.tag + "-rc.1")

    def test_tag_mismatch_and_invalid_sha(self):
        with self.assertRaises(ValueError):
            self.client().resolve("v1.1.2")
        client = self.client()
        client.json.side_effect = [
            {"tag_name": API_RELEASE.tag, "draft": False, "prerelease": False},
            {"object": {"type": "commit", "sha": "main"}},
        ]
        with self.assertRaises(ValueError):
            client.resolve()

    def test_annotated_tag_is_peeled(self):
        client = self.client()
        client.json.side_effect = [
            {"tag_name": API_RELEASE.tag, "draft": False, "prerelease": False},
            {"object": {"type": "tag", "sha": "b" * 40}},
            {"object": {"type": "commit", "sha": API_RELEASE.commit}},
        ]
        self.assertEqual(client.resolve(), API_RELEASE)

    def test_download_checks_source_version_without_execution(self):
        with tempfile.TemporaryDirectory() as private:
            data = io.BytesIO()
            with tarfile.open(fileobj=data, mode="w:gz") as archive:
                info = tarfile.TarInfo("repo/app/version.py")
                content = b'VERSION="9.9.9"\n'
                info.name = "repo/src/tgcloud/version.py"
                info.size = len(content)
                archive.addfile(info, io.BytesIO(content))
            with patch.object(tgdep_releases, "open_public", return_value=io.BytesIO(data.getvalue())), self.assertRaisesRegex(ValueError, "Tag"):
                tgdep_releases.ReleaseClient().download(API_RELEASE, Path(private))

    def test_only_public_https_urls_including_redirects(self):
        tgdep_releases.validate_public_url(tgdep_releases.API + "/releases/latest")
        for url in ("file:///etc/passwd", "http://api.github.com/x", "https://api.github.com.evil/x", "https://user:secret@api.github.com/x", "https://api.github.com:8443/x"):
            with self.subTest(url=url), self.assertRaises(ValueError):
                tgdep_releases.validate_public_url(url)
        with self.assertRaises(ValueError):
            tgdep_releases.PublicRedirect().redirect_request(None, None, 302, "", {}, "http://api.github.com/x")


class ArchiveTests(unittest.TestCase):
    def extract(self, members):
        with tempfile.TemporaryDirectory() as private:
            archive = Path(private) / "source.tar.gz"
            with tarfile.open(archive, "w:gz") as writer:
                for name, kind in members:
                    info = tarfile.TarInfo(name)
                    info.type = kind
                    info.linkname = "/etc/passwd"
                    content = b"test"
                    info.size = len(content) if kind == tarfile.REGTYPE else 0
                    writer.addfile(info, io.BytesIO(content) if info.size else None)
            tgdep_releases.extract_source(archive, Path(private) / "source")

    def test_normal_source(self):
        self.extract([("repo/app/version.py", tarfile.REGTYPE)])

    def test_unsafe_paths_and_types(self):
        for name, kind in (("repo/../../escape", tarfile.REGTYPE), ("/tmp/escape", tarfile.REGTYPE),
                           ("repo/link", tarfile.SYMTYPE), ("repo/hard", tarfile.LNKTYPE),
                           ("repo/device", tarfile.CHRTYPE), ("repo\\escape", tarfile.REGTYPE)):
            with self.subTest(name=name), self.assertRaises(ValueError):
                self.extract([(name, kind)])

    def test_duplicate_and_two_roots(self):
        for names in (("repo/a", "repo/a"), ("repo/a", "other/b")):
            with self.subTest(names=names), self.assertRaises(ValueError):
                self.extract([(name, tarfile.REGTYPE) for name in names])


class VersionSourceTests(unittest.TestCase):
    def read_version(self, deployed, current=None):
        with tempfile.TemporaryDirectory() as private:
            root = Path(private).resolve()
            fallback = root / "app/tgcloud/version.py"
            fallback.parent.mkdir(parents=True)
            fallback.write_text(deployed, encoding="utf-8")
            if current is not None:
                selected = root / "src/tgcloud/version.py"
                selected.parent.mkdir(parents=True)
                selected.write_text(current, encoding="utf-8")
            return tgdep_releases.source_version(root)

    def test_deployed_tgcloud_literal_without_execution(self):
        self.assertEqual(self.read_version('VERSION = "0.0.1"\nraise RuntimeError("not executed")'), "0.0.1")

    def test_complete_source_version_takes_precedence_over_runtime_copy(self):
        self.assertEqual(self.read_version('VERSION = "0.0.1"', 'VERSION = "0.0.2"'), "0.0.2")

    def test_invalid_new_source_never_falls_back(self):
        for current in ('', 'VERSION = "bad"', 'VERSION = "1.1.2"\nVERSION = "1.1.3"', 'VERSION = "1.1.2-rc.1"'):
            with self.subTest(current=current), self.assertRaises(ValueError):
                self.read_version('VERSION = "0.0.1"', current)

    def test_deployed_dynamic_duplicate_or_nonstable_version_rejected(self):
        for legacy in ('VERSION = get_version()', 'VERSION = "0.0.1"\nVERSION = "0.0.2"',
                       'VERSION = "0.0.1-rc.1"', '__version__ = "0.0.1"'):
            with self.subTest(legacy=legacy), self.assertRaises(ValueError):
                self.read_version(legacy)

    def test_instance_without_source_record_cannot_be_adopted_even_with_matching_version(self):
        with tempfile.TemporaryDirectory() as private:
            directory = Path(private).resolve()
            (directory / ".env").write_bytes(b"SYNTHETIC=keep-exactly\r\n")
            old = tgdep_instances.Instance(PRODUCTS["clouddrive2"], directory, True, VERSION)
            with self.assertRaisesRegex(ValueError, "有效来源记录"):
                tgdep_upgrade.assert_unmodified(old, ROOT)
            self.assertEqual((directory / ".env").read_bytes(), b"SYNTHETIC=keep-exactly\r\n")


class ConfigPayloadTests(unittest.TestCase):
    def test_payloads_are_assembled_from_existing_manifest(self):
        for product in PRODUCTS.values():
            with self.subTest(edition=product.key), tempfile.TemporaryDirectory() as private:
                dest = Path(private) / "payload"
                tgdep_payload.build_payload(ROOT, product, dest)
                for name, source in tgdep_payload.payload_sources(ROOT, product).items():
                    self.assertEqual((dest / name).read_bytes(), source.read_bytes())
                self.assertTrue((dest / "LICENSE").is_file())
                self.assertFalse((dest / "tgcloud-release.json").exists())
                self.assertEqual(tgdep_releases.source_version(dest), product.app_version)

    def test_public_payload_modes_do_not_touch_parent_or_candidate_secrets(self):
        for product in PRODUCTS.values():
            with self.subTest(edition=product.key), tempfile.TemporaryDirectory() as private:
                dest = Path(private) / "payload"
                candidate = Path(private) / "config.env"
                candidate.write_text("FAKE_CANDIDATE_SECRET", encoding="utf-8")
                candidate.chmod(0o600)
                with patch.object(Path, "chmod", autospec=True) as chmod:
                    tgdep_payload.build_payload(ROOT, product, dest)
                expected_files = {dest / name for name in tgdep_payload.payload_sources(ROOT, product)}
                expected_files.update(dest / name for name in ("LICENSE", "NOTICE", "README.md") if (ROOT / name).is_file())
                changed_files = {call.args[0] for call in chmod.call_args_list if call.args[1] == 0o644}
                self.assertEqual(changed_files, expected_files)
                for call in chmod.call_args_list:
                    path, mode = call.args
                    self.assertTrue(path.is_relative_to(dest))
                    self.assertNotEqual(path, dest)
                    self.assertIn(mode, (0o644, 0o755))
                self.assertEqual(candidate.read_text(encoding="utf-8"), "FAKE_CANDIDATE_SECRET")
                self.assertFalse((dest / "config.env").exists())
                self.assertFalse((dest / ".env").exists())

    @unittest.skipUnless(os.name == "posix", "POSIX permission bits require Linux")
    def test_private_archive_source_becomes_readable_public_context_only(self):
        for product in PRODUCTS.values():
            with self.subTest(edition=product.key), tempfile.TemporaryDirectory() as private:
                source = Path(private) / "source"
                source.mkdir(mode=0o700)
                for original in (ROOT / "src/tgcloud").rglob("*.py"):
                    path = source / original.relative_to(ROOT)
                    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
                    shutil.copyfile(original, path)
                    path.chmod(0o600)
                for relative in product.required_payload:
                    path = source / relative
                    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
                    shutil.copyfile(ROOT / relative, path)
                    path.chmod(0o600)
                (source / ".env").write_text("FAKE_SECRET_NOT_PUBLIC", encoding="utf-8")
                (source / ".env").chmod(0o600)
                candidate = Path(private) / "config.env"
                candidate.write_text("FAKE_CANDIDATE_SECRET", encoding="utf-8")
                candidate.chmod(0o600)
                dest = Path(private) / "payload"
                previous_umask = os.umask(0o077)
                try:
                    tgdep_payload.build_payload(source, product, dest)
                finally:
                    os.umask(previous_umask)
                for path in dest.rglob("*"):
                    self.assertEqual(path.stat().st_mode & 0o777, 0o755 if path.is_dir() else 0o644, str(path))
                self.assertEqual(dest.stat().st_mode & 0o777, 0o700)
                self.assertEqual(Path(private).stat().st_mode & 0o777, 0o700)
                self.assertEqual(candidate.stat().st_mode & 0o777, 0o600)
                self.assertEqual((source / ".env").stat().st_mode & 0o777, 0o600)
                self.assertFalse((dest / ".env").exists())
                for name, path in tgdep_payload.payload_sources(source, product).items():
                    self.assertEqual((dest / name).read_bytes(), path.read_bytes())
                    self.assertEqual(path.stat().st_mode & 0o777, 0o600)

    def test_missing_resource_stops(self):
        with tempfile.TemporaryDirectory() as private, self.assertRaises(ValueError):
            tgdep_payload.payload_sources(Path(private), PRODUCTS["clouddrive2"])

    def test_config_matches_saved_environment_contract_without_desktop(self):
        fixture = json.loads((ROOT / "tests/fixtures/deployment-config.json").read_text(encoding="utf-8"))
        self.assertEqual(VALUES, fixture["values"])
        for product in PRODUCTS.values():
            with self.subTest(edition=product.key):
                # Retain the historical fixture. Only obsolete output aliases
                # are intentionally omitted from newly generated v1.5.3 configs.
                expected = {key: value for key, value in fixture["expected"][product.key].items()
                            if not key.startswith("UNRELATED_")}
                self.assertEqual(tgdep_configuration.new_config(product, VALUES), expected)

    def test_shell_characters_in_password_stay_encoded(self):
        config = tgdep_configuration.new_config(PRODUCTS["clouddrive2"], VALUES)
        self.assertEqual(base64.b64decode(config["WEBDAV_PASSWORD_B64"]).decode(), VALUES["webdav_password"])
        self.assertNotIn(VALUES["webdav_password"], "\n".join(config.values()))

    def test_duplicate_config_and_invalid_cover_flag_rejected(self):
        for raw in (b"A=1\nA=2\n", b"export A=1", b"TGCLOUD_REDEPLOY_APPLY_CONFIG=maybe"):
            with self.subTest(raw=raw), self.assertRaises(ValueError):
                tgdep_configuration.parse_config(raw)
        self.assertEqual(tgdep_configuration.parse_config(b"A=$(touch /tmp/not-executed)\r\n"), {"A": "$(touch /tmp/not-executed)"})

    def test_logging_redacts_plain_encoded_and_unregistered_tokens(self):
        log = SafeLog()
        # Legacy configuration secrets must still be redacted when explicitly
        # registered, even though CD2 no longer generates this gateway field.
        log.register(dict(tgdep_configuration.new_config(PRODUCTS["clouddrive2"], VALUES),
                          UNRELATED_ADMIN_PASSWORD=VALUES["admin_password"]))
        text = "\n".join(VALUES[key] for key in ("api_hash", "bot_token", "webdav_password", "admin_password"))
        text += "\n" + tgdep_configuration.encoded(VALUES["webdav_password"]) + "\nhttps://user:UNKNOWN@host/\nPassword=UNKNOWN\nCookie: UNKNOWN"
        text += '\n{"access_token":"UNKNOWN","cookie":"UNKNOWN"}'
        result = log.clean(text)
        self.assertNotIn("UNKNOWN", result)
        for key in ("api_hash", "bot_token", "webdav_password", "admin_password"):
            self.assertNotIn(VALUES[key], result)

    def test_numeric_and_control_validators(self):
        for value in ("0", "-1", "$(id)"):
            with self.subTest(value=value), self.assertRaises(ValueError):
                tgdep_configuration.positive(value)
        for value in ("nan", "inf", "-1", "0"):
            with self.subTest(value=value), self.assertRaises(ValueError):
                tgdep_configuration.size_gb(value)
        with self.assertRaises(ValueError):
            tgdep_configuration.plain("password\nINJECTION=true")

    def test_install_paths_cannot_overlap_another_component(self):
        product = PRODUCTS["clouddrive2"]
        tgdep_configuration.check_product_directory(product, Path(product.install_dir))
        for path in ("/opt/tgcloud-proxy", "/opt/tgcloud-proxy/child", "/opt/tgcloud-webdav", "/opt/tgcloud-backups", "/opt/tgcloud-cli"):
            with self.subTest(path=path), self.assertRaises(ValueError):
                tgdep_configuration.check_product_directory(product, Path(path))

    def test_foreign_cd2_repair_candidates_cannot_be_adopted(self):
        product = PRODUCTS["clouddrive2"]
        session = Mock()
        for listing in ("my-clouddrive2 unrelated/image:latest", "other vendor/clouddrive2@sha256:abc"):
            session.run.return_value = (0, listing)
            with self.subTest(listing=listing), self.assertRaisesRegex(ValueError, "其他 CloudDrive2"):
                tgdep_instances.check_foreign_gateway(product, session)
        session.run.return_value = (0, product.bot_container + " bot-image\n" + product.storage_container + " cloudnas/clouddrive2@sha256:abc")
        tgdep_instances.check_foreign_gateway(product, session)



if __name__ == "__main__":
    unittest.main()
