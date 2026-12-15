"""Regression tests for WebDAV transient tolerance, recovery backoff, and 5xx/timeout classification."""
from __future__ import annotations

import asyncio
import time
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

from tgcloud.app import TransferService
from tgcloud.domain.ports import DestinationProbe
from tgcloud.monitoring.observations import recent_events
from tgcloud.storage.rclone import RcloneClient, RcloneError
from tgcloud.transfer import destination


def _make_probe_service(remote_health_interval: float = 30.0) -> TransferService:
    service = TransferService.__new__(TransferService)
    service.settings = SimpleNamespace(
        storage_backend="clouddrive2",
        destination_label="CloudDrive2",
        remote_health_interval=remote_health_interval,
    )
    service.log = Mock()
    service._stop = asyncio.Event()
    service.destination_healthy = False
    service.destination_last_checked = 0.0
    service.destination_scope = "unknown"
    service.destination_error = "尚未检查"
    service.destination_failure_kind = ""
    service._destination_probe_lock = asyncio.Lock()
    service._destination_next_probe_at = 0.0
    service._destination_rate_limit_failures = 0
    service._destination_transient_failures = 0
    service._destination_recovery_attempts = 0
    service._destination_ever_checked = False
    return service


class DestinationTransientToleranceTests(unittest.IsolatedAsyncioTestCase):
    async def test_single_transient_failure_keeps_healthy_and_schedules_fast_recheck(self) -> None:
        for outcome in (
            DestinationProbe(False, "target", "CloudDrive2 WebDAV 服务端暂时异常（5xx）；稍后自动复检", "server"),
            DestinationProbe(False, "target", "目标目录访问失败（退出码 1）", ""),
            TimeoutError("timeout"),
        ):
            with self.subTest(outcome=type(outcome).__name__):
                service = _make_probe_service()
                service.rclone = SimpleNamespace(
                    probe=AsyncMock(return_value=DestinationProbe(True, "target", "目标目录可访问；只读探测不代表可写")),
                )
                await service._probe_destination_once()
                self.assertTrue(service.destination_healthy)
                baseline_checked = service.destination_last_checked

                service.rclone.probe = (
                    AsyncMock(side_effect=outcome) if isinstance(outcome, BaseException)
                    else AsyncMock(return_value=outcome)
                )
                await service._probe_destination_once()
                self.assertTrue(service.destination_healthy)
                self.assertEqual(service.destination_last_checked, baseline_checked)
                self.assertEqual(service._destination_transient_failures, 1)
                self.assertEqual(destination._next_probe_delay(service), 5.0)
                events = recent_events(service)
                if isinstance(outcome, DestinationProbe) and outcome.failure_kind == "server":
                    self.assertEqual(events["destination_server"]["count"], 1)
                else:
                    self.assertEqual(events["destination_network"]["count"], 1)

                service.rclone.probe = AsyncMock(
                    return_value=DestinationProbe(True, "target", "目标目录可访问；只读探测不代表可写"),
                )
                await service._probe_destination_once()
                self.assertTrue(service.destination_healthy)
                self.assertEqual(service._destination_transient_failures, 0)
                self.assertEqual(destination._next_probe_delay(service), 30.0)
                service.log.info.assert_called()

    async def test_two_consecutive_transient_failures_mark_unhealthy(self) -> None:
        service = _make_probe_service()
        service.rclone = SimpleNamespace(
            probe=AsyncMock(return_value=DestinationProbe(True, "root", "ok")),
        )
        await service._probe_destination_once()
        baseline_checked = service.destination_last_checked

        service.rclone.probe = AsyncMock(
            return_value=DestinationProbe(False, "root", "WebDAV 服务端暂时异常", "server"),
        )
        await service._probe_destination_once()
        self.assertTrue(service.destination_healthy)
        self.assertEqual(service.destination_last_checked, baseline_checked)

        await service._probe_destination_once()
        self.assertFalse(service.destination_healthy)
        self.assertGreaterEqual(service.destination_last_checked, baseline_checked)
        self.assertEqual(service.destination_error, "WebDAV 服务端暂时异常")
        self.assertEqual(service.destination_failure_kind, "server")
        self.assertEqual(service._destination_recovery_attempts, 1)
        self.assertEqual(recent_events(service)["destination_server"]["count"], 2)

    async def test_deterministic_failures_fail_immediately_and_preserve_cooldown(self) -> None:
        for kind, event_key, min_cooldown in (
            ("unauthorized", "destination_authentication", 55.0),
            ("permission", "destination_permission", 55.0),
            ("rate_limited", "destination_rate_limited", 55.0),
        ):
            with self.subTest(kind=kind):
                service = _make_probe_service()
                service.rclone = SimpleNamespace(
                    probe=AsyncMock(return_value=DestinationProbe(True, "root", "ok")),
                )
                await service._probe_destination_once()
                self.assertTrue(service.destination_healthy)

                service.rclone.probe = AsyncMock(
                    return_value=DestinationProbe(False, "root", f"err-{kind}", kind),
                )
                await service._probe_destination_once(respect_cooldown=True)
                self.assertFalse(service.destination_healthy)
                self.assertEqual(service.destination_failure_kind, kind)
                self.assertGreater(service._destination_next_probe_at, time.monotonic() + min_cooldown)
                self.assertGreater(destination._next_probe_delay(service), min_cooldown)
                self.assertEqual(recent_events(service)[event_key]["count"], 1)


class DestinationRecoveryBackoffTests(unittest.IsolatedAsyncioTestCase):
    async def test_cold_start_and_failure_recovery_backoff_sequence(self) -> None:
        service = _make_probe_service(remote_health_interval=30.0)
        service.rclone = SimpleNamespace(
            probe=AsyncMock(return_value=DestinationProbe(False, "unknown", "目录探测超时", "network")),
        )
        delays: list[float] = []
        for _ in range(5):
            await service._probe_destination_once(respect_cooldown=True)
            self.assertFalse(service.destination_healthy)
            delays.append(destination._next_probe_delay(service))
        self.assertEqual(delays, [5.0, 10.0, 20.0, 30.0, 30.0])

        capped = _make_probe_service(remote_health_interval=15.0)
        capped.rclone = SimpleNamespace(
            probe=AsyncMock(return_value=DestinationProbe(False, "unknown", "目录探测超时", "network")),
        )
        capped_delays: list[float] = []
        for _ in range(4):
            await capped._probe_destination_once(respect_cooldown=True)
            capped_delays.append(destination._next_probe_delay(capped))
        self.assertEqual(capped_delays, [5.0, 10.0, 15.0, 15.0])

    async def test_destination_loop_exits_promptly_on_stop_event(self) -> None:
        service = _make_probe_service(remote_health_interval=30.0)

        async def ok_probe() -> DestinationProbe:
            service._stop.set()
            return DestinationProbe(True, "root", "ok")

        service.rclone = SimpleNamespace(probe=ok_probe)
        await asyncio.wait_for(service._destination_loop(), timeout=1.0)
        self.assertTrue(service.destination_healthy)


class RcloneProbeClassificationTests(unittest.IsolatedAsyncioTestCase):
    @staticmethod
    def _client() -> RcloneClient:
        client = RcloneClient(
            SimpleNamespace(
                storage_backend="clouddrive2",
                cd2_target="",
                rclone_remote_name="cd2",
                destination_label="CloudDrive2",
            )
        )
        client.ensure_config = AsyncMock()
        return client

    async def test_probe_classifies_5xx_and_general_failure_as_server_without_leaks(self) -> None:
        for output in (
            "HTTP 500 Internal Server Error",
            "502 Bad Gateway",
            "503 Service Unavailable",
            "504 Gateway Timeout",
            "read_dir error GeneralFailure",
        ):
            with self.subTest(output=output):
                client = self._client()
                client._run = AsyncMock(return_value=(1, "", f"{output} https://secret-url/token"))
                probe = await client.probe()
                self.assertFalse(probe.accessible)
                self.assertEqual(probe.failure_kind, "server")
                self.assertNotIn("secret-url", probe.detail)
                client._run.assert_awaited_once_with(
                    "lsd", "cd2:", "--max-depth", "1", timeout=20, check=False,
                )

    async def test_root_fallback_classifies_5xx_as_server(self) -> None:
        client = self._client()
        client.settings.cd2_target = "target"
        client._run = AsyncMock(side_effect=[(4, "", "not found"), (1, "", "500 GeneralFailure")])
        probe = await client.probe()
        self.assertEqual((probe.scope, probe.failure_kind), ("root_fallback", "server"))

    async def test_probe_timeout_exception_reports_timeout_detail_and_warning(self) -> None:
        client = self._client()
        client.log = Mock()
        client._run = AsyncMock(side_effect=RcloneError("rclone 超时：lsd cd2:"))
        probe = await client.probe()
        self.assertFalse(probe.accessible)
        self.assertEqual(probe.failure_kind, "network")
        self.assertIn("超时", probe.detail)
        client.log.warning.assert_called_once()
        self.assertIn("超时", client.log.warning.call_args[0][0])
