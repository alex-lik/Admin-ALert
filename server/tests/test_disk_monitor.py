"""4.11: exact canonical event, local probe, transition and opt-in transport."""
from __future__ import annotations

import io
import json
import tempfile
import unittest
import urllib.request
from dataclasses import asdict, replace
from datetime import UTC, datetime
from email.message import Message
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from app.schemas.events import IncomingEvent
from app.services.disk_monitor import (
    DiskConfig, DiskMonitorError, DiskSample, DiskState, HttpsSubmitter,
    StateFile, build_event, decode_state, desired_phase, main, probe, run_cycle,
    validate_endpoint, validate_receipt,
)

AT = datetime(2026, 12, 31, 10, 0, tzinfo=UTC)
URL = "https://alerts.example.invalid/api/v1/events"
CONFIG = DiskConfig("fixture-project", "fixture-host", "fixture-instance",
                    "fixture-volume", str(Path.cwd().anchor or "/"), 10, 15, "warning")
SCOPE = CONFIG.scope(URL)


def sample(free: int, total: int = 100) -> DiskSample:
    return DiskSample(total, free, AT)


def receipt(event: IncomingEvent, **overrides: object) -> bytes:
    body = {"alert_id": "alt_fixture", "dedup_key": event.resolved_dedup_key,
            "status": event.status.value, "occurrences": 1, "duplicate": False}
    body.update(overrides)
    return json.dumps(body).encode()


class Response:
    def __init__(self, body: bytes, status: int = 202, content_type: str = "application/json"):
        self.body, self.status = body, status
        self.headers = Message()
        self.headers["Content-Type"] = content_type

    def __enter__(self) -> Response:
        return self

    def __exit__(self, *_args: object) -> None:
        pass

    def read(self, n: int) -> bytes:
        return self.body[:n]


class DiskMonitorTests(unittest.TestCase):
    def test_exact_hysteresis_zero_and_invalid_sample(self) -> None:
        self.assertEqual(desired_phase(CONFIG, sample(0), "healthy"), "active")
        self.assertEqual(desired_phase(CONFIG, sample(10), "healthy"), "active")
        self.assertEqual(desired_phase(CONFIG, sample(11), "healthy"), "healthy")
        self.assertEqual(desired_phase(CONFIG, sample(14), "active"), "active")
        self.assertEqual(desired_phase(CONFIG, sample(15), "active"), "healthy")
        self.assertEqual(desired_phase(CONFIG, sample(101, 1000), "healthy"), "healthy")
        for args in ((0, 0, AT), (100, -1, AT), (100, 101, AT), (100, True, AT),
                     (100, 1, AT.replace(tzinfo=None))):
            with self.assertRaises(DiskMonitorError):
                DiskSample(*args)

    def test_policy_scope_and_opaque_check_identity(self) -> None:
        for kwargs in ({"project": "bad token"}, {"path": "relative"},
                       {"path": "//network/share"}, {"low_percent": 15},
                       {"recovery_percent": 101}, {"severity": "urgent"}):
            with self.assertRaises(DiskMonitorError):
                replace(CONFIG, **kwargs)
        for changed in (replace(CONFIG, host="other-host"), replace(CONFIG, volume="other-volume"),
                        replace(CONFIG, source_instance="other-instance")):
            self.assertNotEqual(CONFIG.check, changed.check)
        self.assertNotEqual(CONFIG.scope(URL), replace(CONFIG, severity="critical").scope(URL))
        self.assertNotEqual(CONFIG.scope(URL), CONFIG.scope("https://other.invalid/api/v1/events"))

    def test_probe_mount_missing_no_fallback_and_valid_zero(self) -> None:
        usage = Mock(return_value=SimpleNamespace(total=100, free=0))
        with self.assertRaisesRegex(DiskMonitorError, "expected_mount_unavailable"):
            probe(CONFIG, usage=usage, directory=lambda _: True, is_mount=lambda _: False)
        usage.assert_not_called()
        with self.assertRaisesRegex(DiskMonitorError, "disk_unavailable"):
            probe(CONFIG, usage=usage, directory=lambda _: False)
        usage.assert_not_called()
        observed = probe(CONFIG, usage=usage, directory=lambda _: True,
                         is_mount=lambda _: True, now=lambda: AT)
        self.assertEqual(observed, sample(0))
        usage.side_effect = OSError("private-path-marker")
        with self.assertRaisesRegex(DiskMonitorError, "^disk_unavailable$"):
            probe(CONFIG, usage=usage, directory=lambda _: True, is_mount=lambda _: True)

    def test_canonical_pair_no_paths_and_project_host_volume_scope(self) -> None:
        fire = build_event(CONFIG, sample(5), "active")
        clear = build_event(CONFIG, sample(20), "healthy")
        self.assertEqual(fire.status.value, "firing")
        self.assertEqual(clear.status.value, "resolved")
        self.assertEqual(fire.resolved_dedup_key, clear.resolved_dedup_key)
        self.assertIn("5.0% free", fire.summary)
        self.assertEqual(fire.severity.value, "warning")
        self.assertEqual(fire.labels["volume"], CONFIG.volume)
        self.assertNotIn("path", fire.model_dump())
        self.assertNotIn("private-path-marker", build_event(
            replace(CONFIG, path=CONFIG.path + "private-path-marker"), sample(5), "active"
        ).model_dump_json())
        for cfg in (replace(CONFIG, project="other-project"), replace(CONFIG, host="other-host"),
                    replace(CONFIG, volume="other-volume")):
            self.assertNotEqual(fire.resolved_dedup_key, build_event(cfg, sample(5), "active").resolved_dedup_key)
        self.assertEqual(IncomingEvent.model_validate_json(fire.model_dump_json()), fire)

    def test_initial_healthy_and_repeat_do_not_send(self) -> None:
        saved: list[DiskState] = []
        send = Mock()
        result = run_cycle(CONFIG, sample(20), SCOPE, None, saved.append, send)
        self.assertEqual(result.outcome, "no_event")
        self.assertEqual(saved, [DiskState(SCOPE, "healthy")])
        run_cycle(CONFIG, sample(6), SCOPE, DiskState(SCOPE, "active"), saved.append, send)
        send.assert_not_called()

    def test_transition_pending_before_send_and_recovery(self) -> None:
        saved: list[DiskState] = []
        statuses = []

        def send(event: IncomingEvent) -> None:
            self.assertEqual(saved[-1].phase, "pending")
            statuses.append(event.status.value)

        result = run_cycle(CONFIG, sample(4), SCOPE, None, saved.append, send)
        self.assertEqual(result.outcome, "accepted")
        self.assertEqual(saved, [DiskState(SCOPE, "pending", "active"), DiskState(SCOPE, "active")])
        result = run_cycle(CONFIG, sample(16), SCOPE, saved[-1], saved.append, send)
        self.assertEqual(result.phase, "healthy")
        self.assertEqual(saved[-2:], [DiskState(SCOPE, "pending", "healthy"), DiskState(SCOPE, "healthy")])
        self.assertEqual(statuses, ["firing", "resolved"])

    def test_timeout_restart_pending_and_write_failure_no_replay(self) -> None:
        saved: list[DiskState] = []
        sender = Mock(side_effect=TimeoutError("fake-secret"))
        with self.assertRaisesRegex(DiskMonitorError, "^submission_unconfirmed_reconcile$"):
            run_cycle(CONFIG, sample(5), SCOPE, None, saved.append, sender)
        self.assertEqual(saved[-1], DiskState(SCOPE, "pending", "active"))
        with self.assertRaisesRegex(DiskMonitorError, "pending_reconciliation_required"):
            run_cycle(CONFIG, sample(20), SCOPE, saved[-1], saved.append, sender)
        self.assertEqual(sender.call_count, 1)
        sender.reset_mock()
        with self.assertRaisesRegex(DiskMonitorError, "state_write_failed"):
            run_cycle(CONFIG, sample(1), SCOPE, None,
                      Mock(side_effect=DiskMonitorError("state_write_failed")), sender)
        sender.assert_not_called()

    def test_accepted_but_final_state_write_failed_leaves_pending(self) -> None:
        saved: list[DiskState] = []

        def save(state: DiskState) -> None:
            if state.phase != "pending":
                raise DiskMonitorError("state_write_failed")
            saved.append(state)

        sender = Mock()
        with self.assertRaisesRegex(DiskMonitorError, "state_write_failed"):
            run_cycle(CONFIG, sample(1), SCOPE, None, save, sender)
        sender.assert_called_once()
        self.assertEqual(saved, [DiskState(SCOPE, "pending", "active")])

    def test_state_strict_bounded_corruption_scope_and_pending(self) -> None:
        pending = DiskState(SCOPE, "pending", "active")
        self.assertEqual(decode_state(json.dumps(asdict(pending)).encode(), SCOPE), pending)
        for raw in (b"{}", b"x" * 4097, b"\xff", b'{"version":1,"version":1}',
                    json.dumps({**asdict(pending), "phase": "active"}).encode(),
                    json.dumps({**asdict(pending), "version": True}).encode()):
            with self.assertRaises(DiskMonitorError):
                decode_state(raw, SCOPE)
        with self.assertRaisesRegex(DiskMonitorError, "state_scope_mismatch"):
            decode_state(json.dumps(asdict(pending)).encode(), "0" * 64)

    def test_exact_https_endpoint_and_key_validation(self) -> None:
        self.assertEqual(validate_endpoint(URL), URL)
        for url in ("http://alerts.example.invalid/api/v1/events", URL + "?token=x", URL + "#x",
                    URL + "?", URL + "#", URL + "/", URL.replace("alerts.", "user:pass@alerts."),
                    "https://alerts.example.invalid:99999/api/v1/events", URL.replace("events", "other")):
            with self.assertRaises(DiskMonitorError):
                validate_endpoint(url)
        with self.assertRaises(DiskMonitorError):
            HttpsSubmitter(URL, "")

    def test_matching_http_receipt_no_redirect_no_token_in_url(self) -> None:
        event = build_event(CONFIG, sample(3), "active")
        opener = Mock()
        opener.open.return_value = Response(receipt(event))
        HttpsSubmitter(URL, "synthetic-key", opener=opener)(event)
        request, = opener.open.call_args.args
        self.assertEqual(request.full_url, URL)
        self.assertEqual(request.method, "POST")
        self.assertEqual(request.get_header("X-api-key"), "synthetic-key")
        self.assertNotIn("synthetic-key", request.data.decode())
        self.assertEqual(IncomingEvent.model_validate_json(request.data), event)
        self.assertEqual(opener.open.call_args.kwargs["timeout"], 8.0)
        for body, status, media in (
            (receipt(event, status="resolved"), 202, "application/json"),
            (receipt(event, dedup_key="foreign"), 202, "application/json"),
            (receipt(event, occurrences=True), 202, "application/json"),
            (receipt(event, duplicate="false"), 202, "application/json"),
            (receipt(event), 200, "application/json"),
            (receipt(event), 202, "text/html"),
            (b"\xff", 202, "application/json"),
            (b" " * 16385, 202, "application/json"),
            (b'{"status":"firing","status":"firing"}', 202, "application/json"),
        ):
            opener.reset_mock()
            opener.open.return_value = Response(body, status, media)
            with self.assertRaises(DiskMonitorError):
                HttpsSubmitter(URL, "synthetic-key", opener=opener)(event)
            opener.open.assert_called_once()
        validate_receipt(receipt(event, duplicate=True, occurrences=2), event)

    def test_strict_file_path_and_default_tls_no_proxy_or_redirect(self) -> None:
        for path in (Path("relative"), Path(CONFIG.path), Path(CONFIG.path) / "bad\nname"):
            with self.assertRaises(DiskMonitorError):
                StateFile(path, SCOPE)
        with patch("app.services.disk_monitor.ssl.create_default_context",
                   side_effect=OSError("private-cert-path")):
            with self.assertRaisesRegex(DiskMonitorError, "^https_transport_unavailable$"):
                HttpsSubmitter(URL, "synthetic-key")
        submitter = HttpsSubmitter(URL, "synthetic-key")
        self.assertTrue(any(isinstance(h, urllib.request.HTTPSHandler)
                            for h in submitter._opener.handlers))
        self.assertFalse(any(isinstance(h, urllib.request.ProxyHandler) and h.proxies
                             for h in submitter._opener.handlers))
        redirect = next(h for h in submitter._opener.handlers
                        if isinstance(h, urllib.request.HTTPRedirectHandler))
        self.assertIsNone(redirect.redirect_request(None, None, 302, "redirect", {},
                                                    "https://other.invalid/"))

    def test_cli_default_preview_never_state_or_send(self) -> None:
        args = ["--project", CONFIG.project, "--host", CONFIG.host,
                "--source-instance", CONFIG.source_instance, "--volume", CONFIG.volume,
                "--path", CONFIG.path, "--low-percent", "10", "--recovery-percent", "15",
                "--severity", "warning", "--state", CONFIG.path + "unused-state"]
        with patch("app.services.disk_monitor.probe", return_value=sample(0)), \
             patch("app.services.disk_monitor.HttpsSubmitter") as send, \
             patch("app.services.disk_monitor.StateFile") as state, \
             patch("sys.stdout", new_callable=io.StringIO) as out:
            self.assertEqual(main(args, env={}), 0)
            result = json.loads(out.getvalue())
            self.assertEqual(result["mode"], "preview")
            self.assertEqual(result["phase"], "active")
            self.assertEqual(result["event"]["status"], "firing")
            send.assert_not_called()
            state.assert_not_called()


class StateFilesystemTests(unittest.TestCase):
    """Actual file/lock, atomic replace and recovery gates; requires private writable tempdir."""

    def test_atomic_state_lock_scope_and_confirmed_reconciliation(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "disk.json"
            f = StateFile(path, SCOPE)
            with f.locked():
                self.assertIsNone(f.load())
                f.save(DiskState(SCOPE, "pending", "active"))
                with self.assertRaisesRegex(DiskMonitorError, "state_locked_reconcile"):
                    with StateFile(path, SCOPE).locked():
                        self.fail("second lock must not enter")
                self.assertEqual(f.load(), DiskState(SCOPE, "pending", "active"))
            with f.locked():
                f.reconcile_confirmed("active")
                self.assertEqual(f.load(), DiskState(SCOPE, "active"))
                with self.assertRaisesRegex(DiskMonitorError, "no_pending_state"):
                    f.reconcile_confirmed("healthy")
            self.assertFalse(f.lock_path.exists())

    def test_corrupt_state_not_assumed_healthy(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "disk.json"
            f = StateFile(path, SCOPE)
            with f.locked():
                f.save(DiskState(SCOPE, "healthy"))
                path.write_bytes(b"broken-state")
                with self.assertRaisesRegex(DiskMonitorError, "invalid_state"):
                    f.load()


if __name__ == "__main__":
    unittest.main()
