"""Source-side adapter contracts; all inputs and outputs synthetic/offline."""

from __future__ import annotations

import copy
import io
import json
import unittest
from datetime import UTC, datetime
from pathlib import Path

from jsonschema import Draft202012Validator, FormatChecker

from app.schemas.events import IncomingEvent
from app.services import event_adapters as adapters

ROOT = Path(__file__).resolve().parents[2]
SCHEMA = ROOT / "docs/api/incoming-event.v1.schema.json"
PROJECT = "fixture-project"
INSTANCE = "fixture-instance"
PRIVATE_MARKER = "synthetic-never-copy-marker"
FP = "0123456789abcdef"
FP2 = "fedcba9876543210"


def am_alert(status="firing", fingerprint=FP):
    return {
        "status": status,
        "fingerprint": fingerprint,
        "labels": {
            "alertname": "FixtureHighCPU",
            "instance": "node-demo-01:9100",
            "severity": "warning",
            "project": "payload-cannot-authorize",
            "extra": PRIVATE_MARKER,
        },
        "annotations": {"summary": PRIVATE_MARKER, "description": PRIVATE_MARKER},
        "startsAt": "2026-12-01T11:00:00+01:00",
        "endsAt": "2026-12-01T10:10:00Z" if status == "resolved" else "0001-01-01T00:00:00Z",
        "generatorURL": "https://fixture.invalid/" + PRIVATE_MARKER,
    }


def am(*alerts):
    return {
        "version": "4",
        "truncatedAlerts": 0,
        "groupKey": PRIVATE_MARKER,
        "status": "firing",
        "alerts": list(alerts),
    }


def kuma(status=0, monitor_id=7):
    return {
        "heartbeat": {"status": status, "monitorID": monitor_id, "time": "2026-12-01 10:00"},
        "monitor": {"id": monitor_id, "name": PRIVATE_MARKER, "url": PRIVATE_MARKER},
        "msg": PRIVATE_MARKER,
    }


def zabbix(status="problem", incident=31):
    return {
        "format": "zabbix-event-v1",
        "host_id": "123",
        "trigger_id": 456,
        "problem_event_id": incident,
        "status": status,
        "severity": "critical",
        "occurred_at": "2026-12-01T10:00:00Z",
        "message": PRIVATE_MARKER,
    }


def cron(status="firing"):
    return {
        "format": "cron-event-v1",
        "host": "fixture-host",
        "check": "backup_age",
        "status": status,
        "severity": "warning",
        "summary": PRIVATE_MARKER,
        "runbook_url": PRIVATE_MARKER,
        "labels": {"private": PRIVATE_MARKER},
    }


def normalize(source, body, **kwargs):
    return adapters.normalize_payload(
        source, body, project=kwargs.pop("project", PROJECT),
        source_instance=kwargs.pop("source_instance", INSTANCE), **kwargs
    )


def cli(source, body, extra=()):
    output, errors = io.StringIO(), io.StringIO()
    raw = body if isinstance(body, bytes) else json.dumps(body).encode("utf-8")
    code = adapters.main(
        ["--source", source, "--project", PROJECT, "--source-instance", INSTANCE, *extra],
        input_stream=io.BytesIO(raw), output_stream=output, error_stream=errors,
    )
    return code, output.getvalue(), errors.getvalue()


class SourceAdapterTests(unittest.TestCase):
    def setUp(self):
        self.validator = Draft202012Validator(
            json.loads(SCHEMA.read_text(encoding="utf-8")),
            format_checker=FormatChecker(),
        )

    def check_event(self, event, source):
        self.assertIsInstance(event, IncomingEvent)
        data = event.model_dump(mode="json")
        self.validator.validate(data)
        self.assertEqual(IncomingEvent.model_validate(data), event)
        self.assertEqual(event.project, PROJECT)
        self.assertEqual(event.labels, {"source": source, "source_instance": INSTANCE})
        self.assertRegex(event.resolved_dedup_key, r"^adapter-v1:[0-9a-f]{64}$")
        self.assertIsNone(event.runbook_url)
        self.assertNotIn(PRIVATE_MARKER, json.dumps(data))
        self.assertNotIn("payload-cannot-authorize", json.dumps(data))

    def test_alertmanager_mixed_group_uses_per_alert_status(self):
        body = am(am_alert(), am_alert("resolved", FP2))
        before = copy.deepcopy(body)
        firing, resolved = normalize("alertmanager", body)
        self.assertEqual(body, before)
        self.assertEqual([firing.status.value, resolved.status.value], ["firing", "resolved"])
        self.assertEqual(firing.host, "node-demo-01:9100")
        self.assertEqual(firing.check, "FixtureHighCPU")
        self.assertEqual(firing.occurred_at, datetime(2026, 12, 1, 10, tzinfo=UTC))
        self.assertEqual(resolved.occurred_at, datetime(2026, 12, 1, 10, 10, tzinfo=UTC))
        self.assertNotEqual(firing.dedup_key, resolved.dedup_key)
        self.check_event(firing, "alertmanager")
        self.check_event(resolved, "alertmanager")

    def test_alertmanager_pair_stable_independent_group_and_case(self):
        first, = normalize("alertmanager", am(am_alert()))
        done = am(am_alert("resolved", FP.upper()))
        done["status"], done["groupKey"] = "resolved", "new-group"
        last, = normalize("alertmanager", done)
        self.assertEqual(first.dedup_key, last.dedup_key)
        self.assertEqual(last.status.value, "resolved")

    def test_alertmanager_fails_closed_bounded_and_ambiguous_groups(self):
        invalid = [
            {**am(am_alert()), "version": "5"},
            {**am(am_alert()), "truncatedAlerts": 1},
            {**am(am_alert()), "truncatedAlerts": False},
            am(),
            am(*(am_alert() for _ in range(adapters.MAX_EVENTS + 1))),
            am(am_alert(), am_alert("resolved", FP.upper())),
            am(am_alert(), am_alert("unknown", FP2)),
            am({**am_alert(), "fingerprint": "not-fingerprint"}),
            am({**am_alert(), "labels": {"severity": "warning"}}),
            am({**am_alert(), "labels": {**am_alert()["labels"], "severity": "info"}}),
        ]
        for body in invalid:
            with self.assertRaises(adapters.AdapterError):
                normalize("alertmanager", body)

    def test_project_source_namespace_separation(self):
        body = am(am_alert())
        a, = normalize("alertmanager", body)
        b, = normalize("alertmanager", body, project="other-project")
        c, = normalize("alertmanager", body, source_instance="other-instance")
        self.assertEqual(len({a.dedup_key, b.dedup_key, c.dedup_key}), 3)
        self.assertEqual(a.dedup_key, normalize("alertmanager", body)[0].dedup_key)
        self.assertEqual(b.project, "other-project")

    def test_kuma_pair_uses_fixed_operator_severity_and_stable_monitor_id(self):
        down, = normalize("uptime-kuma", kuma(0), kuma_severity="critical")
        up, = normalize("uptime-kuma", kuma(1, "7"), kuma_severity="critical")
        self.assertEqual(down.dedup_key, up.dedup_key)
        self.assertEqual([down.status.value, up.status.value], ["firing", "resolved"])
        self.assertEqual(down.host, "monitor-7")
        self.assertEqual(down.check, "availability")
        self.assertEqual(down.severity.value, "critical")
        self.assertIsNone(down.occurred_at)  # timezone-less source time not invented
        self.check_event(down, "uptime-kuma")
        self.check_event(up, "uptime-kuma")
        other, = normalize("uptime-kuma", kuma(0, 8), kuma_severity="critical")
        self.assertNotEqual(down.dedup_key, other.dedup_key)

    def test_kuma_ignores_no_status_test_certificate_or_maintenance(self):
        invalid = [
            {"heartbeat": None, "monitor": None, "msg": PRIVATE_MARKER},
            {"heartbeat": None, "monitor": {"id": 7}},
            kuma(2), kuma(3), kuma(4), kuma(True), kuma("1"),
            kuma(0, 0), kuma(0, "007"), kuma(0, True),
            {**kuma(), "heartbeat": {"status": 0, "monitorID": 8}},
        ]
        for body in invalid:
            with self.assertRaises(adapters.AdapterError):
                normalize("uptime-kuma", body, kuma_severity="warning")
        with self.assertRaises(adapters.AdapterError):
            normalize("uptime-kuma", kuma(0))

    def test_zabbix_explicit_problem_id_pair_and_new_incident(self):
        first, = normalize("zabbix", zabbix())
        last, = normalize("zabbix", zabbix("resolved", "31"))
        other, = normalize("zabbix", zabbix("problem", 32))
        self.assertEqual(first.dedup_key, last.dedup_key)
        self.assertNotEqual(first.dedup_key, other.dedup_key)
        self.assertEqual(first.host, "host-123")
        self.assertEqual(first.check, "trigger-456")
        self.assertEqual(last.status.value, "resolved")
        self.check_event(first, "zabbix")
        self.check_event(last, "zabbix")

    def test_zabbix_rejects_guessed_raw_and_invalid_problem_id(self):
        bad = [
            {"event_id": "1", "event_value": 0},
            {**zabbix(), "format": "raw"},
            {**zabbix(), "problem_event_id": None},
            {**zabbix(), "problem_event_id": True},
            {**zabbix(), "problem_event_id": adapters.MAX_ID + 1},
            {**zabbix(), "status": "update"},
            {**zabbix(), "severity": 4},
        ]
        for payload in bad:
            with self.assertRaises(adapters.AdapterError):
                normalize("zabbix", payload)

    def test_cron_pair_and_minimal_fields(self):
        first, = normalize("cron", cron())
        last, = normalize("cron", cron("resolved"))
        self.assertEqual(first.dedup_key, last.dedup_key)
        self.assertEqual(first.summary, "cron backup_age: firing")
        self.assertEqual(last.status.value, "resolved")
        self.check_event(first, "cron")
        self.check_event(last, "cron")

    def test_identifier_and_timestamp_rejection(self):
        for bad in ("", "a b", "a\x00b", "a\nb", "https://fixture.invalid", "x" * 201):
            with self.assertRaises(adapters.AdapterError):
                normalize("cron", {**cron(), "host": bad})
        for bad in ("2026-12-01T10:00:00", "not-time", "0001-01-01T00:00:00+23:59"):
            with self.assertRaises(adapters.AdapterError):
                normalize("cron", {**cron(), "occurred_at": bad})
        for bad in ("", "a b", "x" * 97):
            with self.assertRaises(adapters.AdapterError):
                normalize("cron", cron(), project=bad)
            with self.assertRaises(adapters.AdapterError):
                normalize("cron", cron(), source_instance=bad)

    def test_json_parse_bounds_duplicates_nonfinite_and_utf8(self):
        for raw in (
            b"", b"{" + b" " * adapters.MAX_INPUT_BYTES, b"\xff",
            b'{"a":1,"a":2}', b'{"a":{"b":1,"b":2}}',
            b'{"a":NaN}', b'{"a":Infinity}', b'{"a":1e999}',
            b"{", b"[" * 4000,
        ):
            with self.assertRaises(adapters.AdapterError):
                adapters.parse_payload(raw)
        self.assertEqual(adapters.parse_payload(b'{"a":1.25}'), {"a": 1.25})

    def test_cli_all_sources_pair_shape_matches_actual_schema(self):
        pairs = (
            ("alertmanager", am(am_alert()), am(am_alert("resolved")), ()),
            ("uptime-kuma", kuma(0), kuma(1), ("--kuma-severity", "warning")),
            ("zabbix", zabbix(), zabbix("resolved"), ()),
            ("cron", cron(), cron("resolved"), ()),
        )
        keys = []
        for source, first, last, extra in pairs:
            data = []
            for payload in (first, last):
                status, stdout, stderr = cli(source, payload, extra)
                self.assertEqual(status, 0)
                self.assertEqual(stderr, "")
                self.assertNotIn(PRIVATE_MARKER, stdout)
                item, = json.loads(stdout)
                self.validator.validate(item)
                data.append(item)
            self.assertEqual(data[0]["dedup_key"], data[1]["dedup_key"])
            self.assertEqual([x["status"] for x in data], ["firing", "resolved"])
            keys.append(data[0]["dedup_key"])
        self.assertEqual(len(set(keys)), 4)

    def test_cli_rejects_entire_batch_no_partial_stdout(self):
        invalid = am(am_alert(), am_alert("unrecognized", FP2))
        status, stdout, stderr = cli("alertmanager", invalid)
        self.assertEqual(status, 2)
        self.assertEqual(stdout, "")
        self.assertEqual(stderr, "adapter_error:unsupported_status\n")
        status, stdout, stderr = cli("cron", b'{"private":"' + PRIVATE_MARKER.encode())
        self.assertEqual(status, 2)
        self.assertEqual(stdout, "")
        self.assertEqual(stderr, "adapter_error:invalid_json\n")
        self.assertNotIn(PRIVATE_MARKER, stderr)

    def test_unknown_source_and_wrong_config_rejected(self):
        for source, payload, config in (
            ("unknown", {}, {}),
            ("cron", [], {}),
            ("cron", cron(), {"kuma_severity": "critical"}),
            ("cron", {**cron(), "status": "unknown"}, {}),
        ):
            with self.assertRaises(adapters.AdapterError):
                normalize(source, payload, **config)


if __name__ == "__main__":
    unittest.main()
