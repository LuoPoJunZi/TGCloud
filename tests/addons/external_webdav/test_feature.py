from __future__ import annotations

import base64
import copy
import json
import re
import shutil
import tempfile
import unittest
from contextlib import nullcontext
from pathlib import Path, PurePosixPath
from types import SimpleNamespace
from unittest.mock import Mock, patch

from tgcloud.addons.external_webdav import (
    cli,
    config,
    scope,
)
from tgcloud.addons.external_webdav.service import Service
from tgcloud.deployment.host import SafeLog
from tgcloud.deployment.lifecycle import uninstall
from tgcloud.deployment.profiles import PRODUCTS
from tgcloud.deployment.proxy import maintenance
from tgcloud.deployment.proxy import webdav_nginx as nginx
from tgcloud.deployment.proxy import webdav_probe as verification
from tgcloud.deployment.proxy.manager import (
    DomainProxyManager,
    render_compose,
    render_config_set,
)
from tgcloud.deployment.proxy.state import (
    certificate_domains,
    empty_state,
    has_routes,
    normalize_state,
    state_with_route,
    state_without_route,
)

from ._feature_support import (  # noqa: F401 - re-exported for test_docker/test_http/test_users
    ROOT,
    SECRET,
    XML,
    env,
    route,
    shared,
)


class ConfigTests(unittest.TestCase):
    def test_logical_root_and_relative_are_distinct(self):
        self.assertEqual(config.logical_path("/网盘/视频 目录/"), "/网盘/视频 目录")
        self.assertEqual(config.logical_path("/", allow_root=True), "/")
        for value in ("/", "relative", "/a/../b", "/a//b", "/a\\b", "/a\nb"):
            with self.subTest(path=value), self.assertRaises(ValueError):
                config.logical_path(value)

    def test_bot_binding_tracks_directory_not_password(self):
        original = env()
        self.assertNotEqual(config.binding(original), config.binding(env("New")))
        self.assertNotEqual(config.binding(original), config.binding(env(user="other")))
        self.assertEqual(config.binding(original), config.binding(dict(original, WEBDAV_PASSWORD_B64="irrelevant")))

    def test_legacy_and_blank_primary_keys_follow_actual_bot_precedence(self):
        legacy = {"CD2_TARGET_PATH_B64": base64.b64encode(b"Old/Telegram").decode(), "WEBDAV_TARGET_PATH_B64": ""}
        self.assertEqual(config.decode(legacy, "TARGET_PATH"), "Old/Telegram")
        legacy["WEBDAV_TARGET_PATH_B64"] = base64.b64encode(b"New").decode()
        self.assertEqual(config.decode(legacy, "TARGET_PATH"), "New")
        self.assertEqual(config.decode({"WEBDAV_USERNAME_B64": "", "CD2_WEBDAV_USERNAME_B64": base64.b64encode(b"bot-user").decode()}, "USERNAME"), "bot-user")

    def test_accounts_never_reuse_bot_or_admin(self):
        for user in ("admin", "root", "administrator", "guest", "bot-reader", "a:b", "new\nuser", "bad user", "--flag"):
            with self.subTest(user=user), self.assertRaises(ValueError):
                config.username(user, "bot-reader")
        self.assertEqual(config.username("phone-reader", "bot-reader"), "phone-reader")

    def test_password_generation_and_rejection(self):
        for value in (SECRET, "x", "short", "PASSWORD123456789", "symbols!@#$%^&*()[]{}:;=+?", "x" * 128):
            self.assertEqual(config.password(value), value)
        for value in ("", " " + SECRET, SECRET + "\n", SECRET + "\r", "a\tb", "x\x00y", "x\x7fy", "重复" * 20, "x" * 129):
            with self.subTest(value=value), self.assertRaises(ValueError):
                config.password(value)
        for _ in range(20):
            generated = config.new_password()
            self.assertEqual(len(generated), 9)
            self.assertRegex(generated, r"^[A-Za-z0-9]{9}$")
            for pattern in (r"[a-z]", r"[A-Z]", r"[0-9]"):
                self.assertRegex(generated, pattern)
            self.assertEqual(config.password(generated), generated)

    def test_real_openssl_salted_slow_hash_and_rotation(self):
        executable = shutil.which("openssl")
        if executable is None and Path("F:/Program Files/Git/usr/bin/openssl.exe").is_file():
            executable = "F:/Program Files/Git/usr/bin/openssl.exe"
        self.assertIsNotNone(executable, "OpenSSL is a prerequisite of this feature test")
        first = config.password_hash(SECRET, executable=executable)
        self.assertRegex(first, config.HASH)
        self.assertNotEqual(first, config.password_hash(SECRET, executable=executable))
        self.assertEqual(first, config.password_hash(SECRET, existing=first, executable=executable))
        with self.assertRaisesRegex(ValueError, "不一致"):
            config.password_hash(SECRET + "-changed", existing=first, executable=executable)
        self.assertNotIn(SECRET, first)
        for value in ("x", config.new_password()):
            hashed = config.password_hash(value, executable=executable)
            self.assertEqual(hashed, config.password_hash(value, existing=hashed, executable=executable))

    def test_atomic_hash_replacement_is_seen_by_directory_reader(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory).resolve() / "auth" / "clouddrive2.htpasswd"
            config.atomic(path, b"old-hash", mode=0o640)
            old_inode = path.stat().st_ino
            config.atomic(path, b"new-hash", mode=0o640)
            self.assertEqual(path.read_bytes(), b"new-hash")
            self.assertNotEqual(path.stat().st_ino, old_inode)

    def test_safe_log_redacts_secrets_and_headers(self):
        messages = []
        log = SafeLog(messages.append)
        log.register({"EXTERNAL_PASSWORD": SECRET})
        log("failed: " + SECRET)
        log("Authorization: Basic testfixture")
        self.assertNotIn(SECRET, "\n".join(messages))
        self.assertNotIn("testfixture", "\n".join(messages))


class SharedStateTests(unittest.TestCase):
    def test_v1_unchanged_and_v2_no_downgrade(self):
        self.assertEqual(normalize_state(json.dumps(empty_state())), empty_state())
        self.assertEqual(normalize_state(json.dumps(shared())), shared())
        for data in ({"version": 99, "domains": {}}, {"version": True, "domains": {}}, dict(shared(), future={}), dict(shared(), version=1)):
            with self.assertRaises(ValueError):
                normalize_state(json.dumps(data))

    def test_unknown_owner_auth_scope_or_type_is_rejected(self):
        for field, value in (("owner", "unknown"), ("kind", "management"), ("enabled", "yes"),
                             ("auth_file", "../../passwd"), ("instance_dir", "/opt/../private"), ("backend_port", 80)):
            state = shared()
            state["external_webdav"]["clouddrive2"][field] = value
            with self.subTest(field=field), self.assertRaises(ValueError):
                normalize_state(json.dumps(state))

    def test_management_reconfigure_and_remove_preserve_addon_and_cert(self):
        state = shared()
        updated = state_with_route(state, PRODUCTS["clouddrive2"], "new-admin.example.test")
        removed = state_without_route(updated, "clouddrive2")
        self.assertEqual(removed["external_webdav"], state["external_webdav"])
        self.assertTrue(has_routes(removed))
        self.assertEqual(certificate_domains(removed), ("clouddrive2-files.example.test",))
        removed["external_webdav"]["clouddrive2"]["enabled"] = False
        self.assertEqual(certificate_domains(removed), ("clouddrive2-files.example.test",))

    def test_management_domain_collision(self):
        with self.assertRaisesRegex(ValueError, "WebDAV"):
            state_with_route(shared(), PRODUCTS["clouddrive2"], route()["domain"])

    def test_generated_config_has_independent_gate_and_preserves_management_block(self):
        files = render_config_set(shared())
        management = files["conf.d/20-clouddrive2.conf"]
        public = files["conf.d/30-external-webdav-clouddrive2.conf"]
        self.assertIn("location = /dav", management)
        self.assertIn("return 403", management)
        for expected in ("auth_basic_user_file /etc/nginx/external-auth/clouddrive2.htpasswd", "proxy_set_header Authorization $http_authorization",
                         "GET|HEAD|OPTIONS|PROPFIND", "return 405", "proxy_buffering off", "proxy_set_header Range $http_range",
                         "location = /dav", "location ^~ /dav/", "location / { return 404", "proxy_hide_header Location",
                         "limit_conn", "rate=2r/s", "client_max_body_size 16k", "access_log off", "proxy_max_temp_file_size 0"):
            self.assertIn(expected, public)
        self.assertNotIn(SECRET, public)
        self.assertIn("./external-auth:/etc/nginx/external-auth:ro", render_compose(certificate_domains(shared()), external_auth=True))
        self.assertNotIn("external-auth", render_compose())

    def test_disabled_route_stays_tls_but_has_no_proxy(self):
        text = nginx.render_route(route(enabled=False))
        self.assertNotIn("proxy_pass", text)
        self.assertIn("return 403", text)
        self.assertIn("listen 443 ssl", text)

    def test_method_guard_runs_before_limit_except_location_selection(self):
        for edition in ("clouddrive2",):
            with self.subTest(edition=edition):
                text = nginx.render_route(route(edition))
                tls_server = text.split("listen 443 ssl;", 1)[1]
                server_policy, locations = tls_server.split("location / {", 1)
                self.assertIn("if ($request_method !~ ^(GET|HEAD|OPTIONS|PROPFIND)$) { return 405; }", server_policy)
                self.assertNotIn("if ($request_method", locations)
                self.assertEqual(locations.count("limit_except GET HEAD OPTIONS PROPFIND { deny all; }"), 2)

    def test_uri_guard_rejects_backslashes_without_breaking_regex_alternation(self):
        text = nginx.render_route(route())
        pattern = re.search(r'if \(\$request_uri ~\* "([^"]+)"\)', text).group(1)
        self.assertIn(r"\x5c", pattern)
        for path in (r"/dav/a\b", "/dav/a%5cb", "/dav/a%255Cb", "/dav/a%25255cb", "/dav/a%2fb",
                     "/dav/a%252fb", "/dav/%252e%252e/x", "/dav/a%00b"):
            with self.subTest(path=path):
                self.assertIsNotNone(re.search(pattern, path, re.IGNORECASE))
        for path in ("/dav/中文 video.mp4", "/dav/%E4%B8%AD%E6%96%87%20video.mp4", "/dav/file%25name.mp4"):
            with self.subTest(path=path):
                self.assertIsNone(re.search(pattern, path, re.IGNORECASE))

    def test_last_management_removal_keeps_proxy_alive(self):
        manager = DomainProxyManager(Mock(), PRODUCTS["clouddrive2"], {}, Mock())
        # This isolated proxy has no Compose registry; keep the real ownership probe.
        manager.session.run.return_value = (0, "")
        manager.read_state = Mock(return_value=shared())
        manager._activate = Mock()
        manager._compose = Mock(return_value=(0, ""))
        manager._verify_remaining_routes = Mock()
        manager._commit_state = Mock()
        manager._remove_locked()
        self.assertEqual(manager._activate.call_args.args[0]["domains"], {})
        self.assertTrue(manager._activate.call_args.args[0]["external_webdav"])
        self.assertFalse(any("stop" in call.args[0] for call in manager._compose.call_args_list))

    def test_activation_failure_preserves_other_edition_and_disables_selected(self):
        state = shared()
        state["external_webdav"]["clouddrive2"] = route("clouddrive2")
        manager = DomainProxyManager(Mock(), PRODUCTS["clouddrive2"], {}, Mock())
        manager.read_state = Mock(return_value=state)
        manager._ensure_state_file = Mock()
        manager._activate = Mock(side_effect=[RuntimeError("candidate fails"), None])
        manager._compose = Mock(return_value=(0, ""))
        manager._commit_state = Mock()
        with self.assertRaises(RuntimeError):
            manager.apply_shared_state_locked(state)
        fallback = manager._commit_state.call_args.args[0]
        self.assertFalse(fallback["external_webdav"]["clouddrive2"]["enabled"])
        self.assertEqual(fallback["domains"], state["domains"])

    def test_core_uninstall_refuses_dependent_gateway(self):
        with patch.object(uninstall, "docker_snapshot", return_value=({}, {})), patch.object(uninstall, "read_state", return_value=shared()), self.assertRaisesRegex(uninstall.UninstallError, "WebDAV"):
            uninstall.build_plan(("clouddrive2",), Mock())

    def test_core_uninstall_guides_to_selected_addon_menu(self):
        with (patch.object(uninstall, "docker_snapshot", return_value=({}, {})),
              patch.object(uninstall, "read_state", return_value=shared()),
              self.assertRaisesRegex(uninstall.UninstallError, "2. 访问入口管理 → 3. 外部 WebDAV 管理 → 7. 卸载外部服务") as caught):
            uninstall.build_plan(("clouddrive2",), Mock())
        self.assertNotIn("tgcloud-webdav uninstall", str(caught.exception))

    def test_schema2_backup_requires_authentication_resources(self):
        with self.assertRaisesRegex(ValueError, "authentication"):
            maintenance.validate_auth_records(shared(), {})
        maintenance.validate_auth_records(shared(), {"proxy/external-auth/clouddrive2.htpasswd": {"kind": "file"}})


class VerificationTests(unittest.TestCase):
    def test_xml_encoding_and_untrusted_href(self):
        self.assertEqual(verification.propfind(XML, route()["domain"]), ("/dav/",))
        for href in ("/dav/%E4%B8%AD%E6%96%87%20file.mp4", "https://clouddrive2-files.example.test/dav/a.mp4"):
            self.assertTrue(verification.propfind(XML.replace(b"/dav/", href.encode()), route()["domain"]))
        for href in ("/davevil/", "/dav/../admin", "/dav/%252e%252e/foo", "http://127.0.0.1/dav/", "https://evil.test/dav/", "/dav/a?token=secret", "/dav/\\foo"):
            with self.subTest(href=href), self.assertRaises(ValueError):
                verification.propfind(XML.replace(b"/dav/", href.encode()), route()["domain"])
        with self.assertRaises(ValueError):
            verification.propfind(b'<!DOCTYPE x [<!ENTITY e "test">]>' + XML, route()["domain"])

    def test_authentication_directory_and_anonymous_denial(self):
        target = dict(route(), username="phone-reader")
        with patch.object(verification, "request", side_effect=[(207, XML, {}), (401, b"", {})]) as request:
            verification.check_backend(target, SECRET)
            self.assertEqual(request.call_args_list[0].kwargs["credentials"], ("phone-reader", SECRET))
        for status in (401, 403, 429, 500, 502):
            with patch.object(verification, "request", return_value=(status, b"", {})), self.assertRaisesRegex(ValueError, str(status)):
                verification.check_backend(target, SECRET)

    def test_real_probe_never_uses_destructive_methods(self):
        for method in ("DELETE", "PUT", "MOVE", "COPY", "LOCK", "PROPPATCH"):
            with self.assertRaises(ValueError):
                verification.request("example.test", 1, method, "/dav/")

    def test_range_sample_is_bounded_and_read_only(self):
        responses = [(200, b"", {"Content-Length": "42"}), (204, b"", {}), (206, b"x", {"Content-Range": "bytes 0-0/42"})]
        with patch.object(verification, "request", side_effect=responses) as request:
            verification.check_media(dict(route(), username="phone-reader"), SECRET, "中文 视频.mp4")
            self.assertEqual([call.args[2] for call in request.call_args_list], ["HEAD", "OPTIONS", "GET"])
            self.assertEqual(request.call_args.kwargs["headers"], {"Range": "bytes=0-0"})
            self.assertIn("%20", request.call_args.args[3])
        for path in ("/absolute", "../file", "a//b", "file?token=x", "file%2fsecret"):
            with self.assertRaises(ValueError):
                verification.check_media({}, SECRET, path)


class LifecycleTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.ui, self.session = Mock(), Mock()
        self.messages = []
        self.service = Service(PRODUCTS["clouddrive2"], self.session, SafeLog(self.messages.append), self.ui,
                               root=Path(self.temp.name).resolve())
        self.service.launcher = Path(self.temp.name).resolve() / "bin/tgcloud-webdav"
        self.item = {"schema": 1, "owner": config.OWNER, "edition": "clouddrive2", "instance_dir": "/opt/tgcloud",
                     "domain": route()["domain"], "username": "phone-reader", "bot_root": "/网盘", "target_dir": "/网盘/Telegram",
                     "binding": config.binding(env()), "phase": "enabled", "scope_verification": "manual-native-readonly",
                     "backend_image": "pinned-test-image", "revision": "a" * 32}
        self.service.record = Mock(return_value=copy.deepcopy(self.item))
        self.service.locked = lambda: nullcontext()
        self.service.preflight = Mock(return_value=(SimpleNamespace(directory=PurePosixPath(self.item["instance_dir"]), config=env(), gateway_image="pinned-test-image"), shared()))
        self.service.manager = Mock()
        self.service.backup = Mock()
        self.service.revoke = Mock()
        self.service.save = Mock()
        self.ui.confirm.return_value = True
        self.ui.ask.return_value = SECRET
        self.real_scope_resolve = scope.resolve
        resolver = patch.object(scope, "resolve", return_value=scope.Root(reason="需首次补充目录"))
        self.scope_resolve = resolver.start()
        self.addCleanup(resolver.stop)
        address = patch.object(scope, "management_address", return_value="https://manage.example.test")
        address.start()
        self.addCleanup(address.stop)

    def test_default_compose_root_in_record_and_shared_route(self):
        root = "/root/TGCloud-Compose"
        item = dict(self.item, instance_dir=root)
        state = shared()
        route_item = state["external_webdav"]["clouddrive2"]
        route_item["instance_dir"] = root
        with patch.object(config, "canonical") as guard:
            self.assertEqual(config.validate_record(item)["instance_dir"], root)
            guard.assert_called_once_with(Path(root))
        self.assertEqual(normalize_state(json.dumps(state)), state)
        for path in ("/root/other", root + "/../other"):
            with self.subTest(path=path), self.assertRaises(ValueError):
                config.validate_record(dict(item, instance_dir=path))
            route_item["instance_dir"] = path
            with self.subTest(path=path), self.assertRaises(ValueError):
                normalize_state(json.dumps(state))

    def test_status_does_not_download_probe_or_ask(self):
        self.service.maintain("status")
        self.service.preflight.assert_not_called()
        self.ui.ask.assert_not_called()
        self.assertNotIn(SECRET, "\n".join(self.messages))

    def test_install_is_idempotent(self):
        prepare = Mock()
        self.service.configure(install_dir=None, install=True, prepare_runtime=prepare)
        prepare.assert_not_called()
        self.service.preflight.assert_not_called()
        self.service.manager.apply_shared_state_locked.assert_not_called()

    def test_disable_revokes_before_shared_activation_and_preserves_other_routes(self):
        events = []
        self.service.revoke.side_effect = lambda: events.append("revoke")
        self.service.manager.apply_shared_state_locked.side_effect = lambda state, **kwargs: events.append("apply")
        self.service.maintain("disable")
        self.assertEqual(events, ["revoke", "apply"])
        state = self.service.manager.apply_shared_state_locked.call_args.args[0]
        self.assertEqual(state["domains"], shared()["domains"])
        self.assertFalse(state["external_webdav"]["clouddrive2"]["enabled"])
        self.session.run.assert_not_called()

    def test_concurrent_revision_change_prevents_mutation(self):
        self.service.record.return_value["revision"] = "b" * 32
        with self.assertRaisesRegex(ValueError, "另一操作"):
            self.service.assert_record(self.item)
        self.service.revoke.assert_not_called()

    def test_directory_drift_cannot_enable_or_expand_scope(self):
        self.service.preflight.return_value[0].config = env("Expanded")
        with self.assertRaisesRegex(ValueError, "范围不自动扩大"):
            self.service.maintain("enable")
        self.service.manager.apply_shared_state_locked.assert_not_called()

    def test_failed_enable_revokes_and_records_repair_not_old_credentials(self):
        self.service.manager.apply_shared_state_locked.side_effect = RuntimeError("activation failed")
        self.service.auth_write = Mock()
        with patch.object(verification, "check_backend"), patch.object(config, "password_hash", return_value="test-hash"), self.assertRaises(RuntimeError):
            self.service.maintain("enable")
        self.assertEqual(self.service.revoke.call_count, 2)
        self.assertEqual(self.service.save.call_args.args[0]["phase"], "needs_repair")

    def configure_fixture(self):
        current = {"value": None}
        self.service.record.side_effect = lambda: copy.deepcopy(current["value"])
        self.service.save.side_effect = lambda item: current.update(value=copy.deepcopy(item))
        self.service.preflight.return_value = (self.service.preflight.return_value[0], empty_state())
        self.ui.ask.side_effect = [route()["domain"], "", "/网盘", "phone-reader", SECRET]
        self.service.auth_write = Mock()
        self.service.verify_mounted_hash = Mock()
        return current

    def test_confirmed_manual_native_account_install_does_not_touch_bot(self):
        current = self.configure_fixture()
        with patch.object(verification, "check_backend") as verify, patch.object(config, "password_hash", return_value="synthetic-hash"):
            self.service.configure(install_dir=None, install=True)
        self.assertEqual(current["value"]["phase"], "enabled")
        self.assertEqual(current["value"]["target_dir"], "/网盘/Telegram")
        self.assertEqual(current["value"]["scope_verification"], "manual-native-readonly")
        self.assertNotIn(SECRET, json.dumps(current["value"]))
        verify.assert_called_once()
        self.assertEqual(self.service.auth_write.call_args.args[0], b"phone-reader:synthetic-hash\n")
        self.session.run.assert_not_called()
        self.assertEqual([call.args for call in self.ui.show_password.call_args_list], [(SECRET,), (SECRET,)])
        self.ui.reveal.assert_not_called()
        self.assertNotIn(SECRET, "\n".join(self.messages))
        self.assertNotIn("EXTERNAL_WEBDAV=OK", "\n".join(self.messages))
        self.assertIn("安装完成，外部 WebDAV 已启用。", self.messages)
        self.assertIn("状态：已启用", self.messages)

    def test_cli_prepares_runtime_before_authentication_or_route_changes(self):
        current = self.configure_fixture()
        events = []
        self.service.revoke.side_effect = lambda: events.append("revoke")
        self.service.auth_write.side_effect = lambda content: events.append("auth")
        self.service.manager.apply_shared_state_locked.side_effect = lambda *args, **kwargs: events.append("route")
        args = SimpleNamespace(action="install", install_dir=None, sample_file="")
        with (patch.object(self.service, "install_runtime", side_effect=lambda *args: events.append("runtime")) as prepare,
              patch.object(cli, "source_identity", return_value={"source": "review-fixture"}),
              patch.object(verification, "check_backend"),
              patch.object(config, "password_hash", return_value="synthetic-hash")):
            cli.perform(self.service, args)
        self.assertEqual(events, ["runtime", "revoke", "auth", "route"])
        self.assertEqual(current["value"]["phase"], "enabled")
        prepare.assert_called_once_with(cli.source_root(), {"source": "review-fixture"})
        self.assertIn("安装完成，外部 WebDAV 已启用。", self.messages)

    def test_runtime_failure_or_interruption_preserves_previous_access_and_can_retry(self):
        for action in ("install", "configure"):
            for failure in (OSError, KeyboardInterrupt):
                with self.subTest(action=action, failure=failure.__name__):
                    current = self.configure_fixture()
                    if action == "configure":
                        current["value"] = copy.deepcopy(self.item)
                    previous = copy.deepcopy(current["value"])
                    self.messages.clear()
                    for mock in (self.service.save, self.service.revoke, self.service.auth_write,
                                 self.service.manager, self.ui.show_password):
                        mock.reset_mock()
                    args = SimpleNamespace(action=action, install_dir=None, sample_file="")
                    with (patch.object(self.service, "install_runtime", side_effect=failure("synthetic interruption")),
                          patch.object(cli, "source_identity", return_value={"source": "review-fixture"}),
                          self.assertRaises(failure)):
                        cli.perform(self.service, args)
                    self.assertEqual(current["value"], previous)
                    self.service.save.assert_not_called()
                    self.service.revoke.assert_not_called()
                    self.service.auth_write.assert_not_called()
                    self.service.manager.apply_shared_state_locked.assert_not_called()
                    self.ui.show_password.assert_not_called()
                    self.assertFalse(any("完成，外部 WebDAV 已启用" in message for message in self.messages))
                    # No pending record was written: the same install/configure
                    # operation can proceed after the code-write error is fixed.
                    self.ui.ask.side_effect = [route()["domain"], "", "/网盘", "phone-reader", SECRET]
                    with (patch.object(self.service, "install_runtime") as prepare,
                          patch.object(cli, "source_identity", return_value={"source": "review-fixture"}),
                          patch.object(verification, "check_backend"),
                          patch.object(config, "password_hash", return_value="synthetic-hash")):
                        cli.perform(self.service, args)
                    prepare.assert_called_once()
                    self.assertEqual(current["value"]["phase"], "enabled")

    def test_backend_failure_after_runtime_preparation_keeps_entry_closed(self):
        current = self.configure_fixture()
        args = SimpleNamespace(action="install", install_dir=None, sample_file="")
        with (patch.object(self.service, "install_runtime") as prepare,
              patch.object(cli, "source_identity", return_value={"source": "review-fixture"}),
              patch.object(verification, "check_backend", side_effect=ValueError("synthetic authentication failure")),
              self.assertRaisesRegex(ValueError, "synthetic authentication failure")):
            cli.perform(self.service, args)
        prepare.assert_called_once()
        self.assertEqual(current["value"]["phase"], "needs_repair")
        self.service.auth_write.assert_not_called()
        self.service.manager.apply_shared_state_locked.assert_not_called()
        self.assertNotIn("安装完成，外部 WebDAV 已启用。", self.messages)

    def test_declining_plan_performs_no_write(self):
        self.configure_fixture()
        self.ui.confirm.return_value = False
        prepare = Mock()
        self.service.configure(install_dir=None, install=True, prepare_runtime=prepare)
        prepare.assert_not_called()
        self.service.save.assert_not_called()
        self.service.revoke.assert_not_called()
        self.service.manager.apply_shared_state_locked.assert_not_called()
        self.ui.show_password.assert_not_called()

    def test_interrupted_manual_account_setup_remains_closed_and_repairable(self):
        current = self.configure_fixture()
        self.ui.show_password.side_effect = KeyboardInterrupt
        with self.assertRaises(KeyboardInterrupt):
            self.service.configure(install_dir=None, install=True)
        self.assertEqual(current["value"]["phase"], "needs_repair")
        self.service.auth_write.assert_not_called()

    def test_actual_scope_and_username_are_used_for_both_editions(self):
        for edition, relative, bot_root, target in (
                ("clouddrive2", "", "/资料/归档", "/资料/归档"),
                ("clouddrive2", "视频/周末", "/媒体 A", "/媒体 A/视频/周末"),
                ("clouddrive2", "Movies", "/", "/Movies")):
            with self.subTest(edition=edition):
                current = self.configure_fixture()
                self.messages.clear()
                self.service.product = PRODUCTS[edition]
                instance = self.service.preflight.return_value[0]
                instance.config = env(relative)
                user = "new-reader-" + edition
                self.ui.ask.side_effect = [route(edition)["domain"], "", bot_root, user, SECRET]
                with patch.object(verification, "check_backend"), patch.object(config, "password_hash", return_value="synthetic-hash"):
                    self.service.configure(install_dir=None, install=True)
                self.assertEqual(current["value"]["bot_root"], bot_root)
                self.assertEqual(current["value"]["target_dir"], target)
                self.assertEqual(current["value"]["username"], user)
                self.assertIn("Bot 保存目录：" + target, self.messages)
                self.assertIn("管理页：https://manage.example.test", self.messages)
                self.assertIn("根目录：" + target, self.messages)
                self.assertIn("目标目录：" + target, self.messages)
                self.assertIn("用户名：" + user, self.messages)
                self.assertNotIn("/115open/Telegram", "\n".join(self.messages))

    def test_enter_uses_default_external_username_but_preserves_existing_account_both_editions(self):
        for edition in PRODUCTS:
            for existing in (False, True):
                with self.subTest(edition=edition, existing=existing):
                    current = self.configure_fixture()
                    self.service.product = PRODUCTS[edition]
                    instance = self.service.preflight.return_value[0]
                    instance.directory = PurePosixPath(PRODUCTS[edition].install_dir)
                    if existing:
                        saved = copy.deepcopy(self.item)
                        saved.update(edition=edition, instance_dir=str(instance.directory), username="saved-reader")
                        current["value"] = saved
                    self.ui.ask.reset_mock()
                    answers = iter((route(edition)["domain"], "", "/网盘", "", SECRET))
                    self.ui.ask.side_effect = lambda *args, answers=answers, **kwargs: kwargs["validate"](next(answers) or kwargs.get("default", ""))
                    with patch.object(verification, "check_backend"), patch.object(config, "password_hash", return_value="synthetic-hash"):
                        self.service.configure(install_dir=None, install=not existing)
                    expected = "saved-reader" if existing else "tgcloud-webdav"
                    self.assertEqual(current["value"]["username"], expected)
                    username_prompt = self.ui.ask.call_args_list[3]
                    self.assertEqual(username_prompt.kwargs["default"], expected)
                    self.assertEqual("回车默认 tgcloud-webdav" in username_prompt.args[0], not existing)
                    self.assertEqual(current["value"]["target_dir"], "/网盘/Telegram")
                    self.session.run.assert_not_called()
                    self.assertNotIn(SECRET, "\n".join(self.messages))
        self.assertEqual(config.username("tgcloud-webdav", "bot-reader"), "tgcloud-webdav")
        with self.assertRaises(ValueError):
            config.username("tgcloud-webdav", "tgcloud-webdav")

    def test_blank_password_generates_nine_characters_and_short_manual_input_is_kept(self):
        for entered in ("", "short"):
            with self.subTest(generated=not entered):
                current = self.configure_fixture()
                answers = iter((route()["domain"], "", "/网盘", "phone-reader", entered))

                def answer(*args, answers=answers, **kwargs):
                    value = next(answers) or kwargs.get("default", "")
                    return kwargs["validate"](value)

                self.ui.ask.side_effect = answer
                self.ui.show_password.reset_mock()
                with patch.object(verification, "check_backend") as verify, patch.object(config, "password_hash", return_value="synthetic-hash"):
                    self.service.configure(install_dir=None, install=True)
                used = verify.call_args.args[1]
                if entered:
                    self.assertEqual(used, entered)
                else:
                    self.assertRegex(used, r"^[A-Za-z0-9]{9}$")
                self.assertEqual([call.args[0] for call in self.ui.show_password.call_args_list], [used, used])
                self.assertNotIn(used, json.dumps(current["value"]))

    def test_confirmed_root_is_only_reused_for_unchanged_instance_binding(self):
        self.scope_resolve.side_effect = self.real_scope_resolve
        for changed in ("none", "directory", "username", "backend", "instance"):
            with self.subTest(changed=changed):
                instance = SimpleNamespace(directory=PurePosixPath(self.item["instance_dir"]), config=env(), gateway_image="pinned-test-image")
                if changed == "directory":
                    instance.config = env("Other")
                elif changed == "username":
                    instance.config = env(user="other-bot")
                elif changed == "backend":
                    instance.gateway_image = "changed-test-image"
                elif changed == "instance":
                    instance.directory = PurePosixPath("/opt/custom")
                self.service.record.side_effect = None
                self.service.record.return_value = copy.deepcopy(self.item)
                self.service.preflight.return_value = (instance, shared())
                self.ui.ask.reset_mock()
                self.ui.ask.side_effect = ([route()["domain"], "", "phone-reader", SECRET] if changed == "none"
                                           else [route()["domain"], "", "/confirmed", "phone-reader", SECRET])
                self.ui.confirm.return_value = False
                with patch.object(scope, "clouddrive2_root", side_effect=ValueError("unsupported")):
                    self.service.configure(install_dir=None)
                prompts = [call.args[0] for call in self.ui.ask.call_args_list]
                self.assertEqual(any("仅首次补充" in prompt for prompt in prompts), changed != "none")
                self.assertFalse(any("完整路径以确认" in prompt for prompt in prompts))
                self.service.save.assert_not_called()

    def test_automatically_resolved_root_needs_no_path_input_and_is_confirmed_in_plan(self):
        current = self.configure_fixture()
        self.scope_resolve.return_value = scope.Root("/媒体/家庭", "网关账号配置")
        self.ui.ask.side_effect = [route()["domain"], "", "phone-reader", SECRET]
        with patch.object(verification, "check_backend"), patch.object(config, "password_hash", return_value="synthetic-hash"):
            self.service.configure(install_dir=None, install=True)
        self.assertEqual(self.ui.ask.call_count, 4)
        self.assertEqual(current["value"]["target_dir"], "/媒体/家庭/Telegram")
        self.assertIn("Bot 保存目录：/媒体/家庭/Telegram", self.messages)
        self.assertIn("根目录：/媒体/家庭/Telegram", self.messages)
        prompts = [call.args[0] for call in self.ui.confirm.call_args_list]
        self.assertIn("确认继续？", prompts)
        self.assertIn("已完成以上账号和权限设置？", prompts)

    def test_unsafe_bot_subdirectory_is_rejected_before_write_or_secret_display(self):
        for relative in ("../outside", "a//b", "a\\b", "a\nb"):
            with self.subTest(relative=relative):
                self.configure_fixture()
                self.service.preflight.return_value[0].config = env(relative)
                self.ui.ask.side_effect = [route()["domain"], ""]
                with self.assertRaises(ValueError):
                    self.service.configure(install_dir=None, install=True)
                self.service.save.assert_not_called()
                self.ui.show_password.assert_not_called()

    def test_phone_config_later_never_recovers_or_displays_a_password(self):
        self.service.maintain("print-config")
        self.ui.show_password.assert_not_called()
        self.assertNotIn(SECRET, "\n".join(self.messages))
        self.assertIn("密码（未保存明文）：使用你设置的外部专用密码", self.messages)

    def test_secret_in_backend_error_is_still_redacted_and_entry_stays_closed(self):
        current = self.configure_fixture()
        with (patch.object(verification, "check_backend", side_effect=ValueError("failed " + SECRET)),
              self.assertRaises(ValueError) as error):
            self.service.configure(install_dir=None, install=True)
        self.service.log(str(error.exception))
        self.assertNotIn(SECRET, "\n".join(self.messages))
        self.assertEqual(current["value"]["phase"], "needs_repair")
        self.service.auth_write.assert_not_called()
        self.service.manager.apply_shared_state_locked.assert_not_called()

    def test_declining_native_scope_confirmation_never_publishes(self):
        current = self.configure_fixture()
        self.ui.confirm.side_effect = [True, False]
        with patch.object(verification, "check_backend") as verify, self.assertRaisesRegex(ValueError, "未完成"):
            self.service.configure(install_dir=None, install=True)
        verify.assert_not_called()
        self.assertEqual(current["value"]["phase"], "needs_repair")
        self.service.auth_write.assert_not_called()

    def test_independent_uninstall_removes_only_owned_route(self):
        self.service.auth = Path(self.temp.name) / "owned.htpasswd"
        self.service.auth.write_bytes(b"synthetic-hash")
        self.service.directory.mkdir()
        self.service.record_path.write_text("synthetic-record")
        self.service.maintain("uninstall")
        updated = self.service.manager.apply_shared_state_locked.call_args.args[0]
        self.assertEqual(updated["domains"], shared()["domains"])
        self.assertEqual(updated["external_webdav"], {})
        self.assertFalse(self.service.auth.exists())
        self.assertFalse(self.service.record_path.exists())
        self.session.run.assert_not_called()



if __name__ == "__main__":
    unittest.main()
