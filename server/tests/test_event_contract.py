"""Offline contract checks for task 1.6 — never send an alert."""

import io
import json
import re
import unittest
from collections import defaultdict
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path

from jsonschema import Draft202012Validator, FormatChecker
from jsonschema.exceptions import ValidationError as SchemaValidationError
from pydantic import ValidationError

from app.schemas.event_contract import SCHEMA_DIALECT, SCHEMA_ID, main, schema_matches, schema_text
from app.schemas.events import IncomingEvent

DOCS = Path(__file__).resolve().parents[2] / "docs" / "api"
SCHEMA = DOCS / "incoming-event.v1.schema.json"
EXAMPLES = DOCS / "events.examples.v1.json"
GUIDE = DOCS / "events.md"


class EventContractTests(unittest.TestCase):
    def setUp(self) -> None:
        self.schema_text = SCHEMA.read_text(encoding="utf-8")
        self.schema = json.loads(self.schema_text)
        self.fixtures = json.loads(EXAMPLES.read_text(encoding="utf-8"))
        self.validator = Draft202012Validator(self.schema, format_checker=FormatChecker())

    def test_versioned_schema_is_valid_and_exact_generated_artifact(self) -> None:
        self.assertEqual(self.schema["$schema"], SCHEMA_DIALECT)
        self.assertEqual(self.schema["$id"], SCHEMA_ID)
        Draft202012Validator.check_schema(self.schema)
        self.assertEqual(self.schema_text, schema_text())
        self.assertTrue(schema_matches(self.schema_text))
        self.assertFalse(schema_matches(self.schema_text + "\n"))
        self.assertEqual(
            set(self.schema["required"]), {"project", "host", "check", "severity", "summary"}
        )
        self.assertEqual(self.schema["properties"]["status"]["default"], "firing")
        self.assertEqual(self.schema["properties"]["summary"]["maxLength"], 500)
        self.assertEqual(set(self.schema["$defs"]["Severity"]["enum"]), {"warning", "critical"})

    def test_all_sources_and_paired_lifecycle_examples(self) -> None:
        self.assertEqual(self.fixtures["version"], "v1")
        self.assertEqual(self.fixtures["schema_id"], SCHEMA_ID)
        grouped: dict[str, list[tuple[str, str]]] = defaultdict(list)
        names = set()
        for example in self.fixtures["examples"]:
            with self.subTest(name=example["name"]):
                self.assertNotIn(example["name"], names)
                names.add(example["name"])
                payload = example["event"]
                self.validator.validate(payload)
                model = IncomingEvent.model_validate(payload)
                self.assertEqual(model.status.value, example["expected_status"])
                self.assertEqual(model.resolved_dedup_key, example["expected_dedup_key"])
                # Model serialized output is still structurally valid.
                self.validator.validate(model.model_dump(mode="json"))
                self.assertLessEqual(len(model.resolved_dedup_key), 255)
                grouped[example["source"]].append(
                    (model.status.value, model.resolved_dedup_key)
                )
        self.assertEqual(len(names), 10)
        self.assertEqual(
            set(grouped), {"alertmanager", "uptime-kuma", "zabbix", "cron", "desktop-agent"}
        )
        for source, pair in grouped.items():
            with self.subTest(source=source):
                self.assertEqual(len(pair), 2)
                self.assertEqual({status for status, _ in pair}, {"firing", "resolved"})
                self.assertEqual(len({key for _, key in pair}), 1)
        self.assertEqual(len({pair[0][1] for pair in grouped.values()}), 5)

    def test_markdown_examples_match_canonical_fixture_firing_payloads(self) -> None:
        guide = GUIDE.read_text(encoding="utf-8")
        blocks = re.findall(r"```json\n(.*?)\n```", guide, flags=re.DOTALL)
        expected = [
            case["event"] for case in self.fixtures["examples"]
            if case["expected_status"] == "firing"
        ]
        self.assertEqual([json.loads(block) for block in blocks], expected)

    def test_shared_structural_rejections(self) -> None:
        base = self.fixtures["examples"][0]["event"]
        bad = [
            {key: val for key, val in base.items() if key != "project"},
            {**base, "severity": "unknown"},
            {**base, "status": "ack"},
            {**base, "summary": "x" * 501},
            {**base, "host": ["not", "a", "host"]},
            {**base, "labels": {"source": {"not": "a string"}}},
        ]
        for payload in bad:
            with self.subTest(payload=payload):
                with self.assertRaises(SchemaValidationError):
                    self.validator.validate(payload)
                with self.assertRaises(ValidationError):
                    IncomingEvent.model_validate(payload)

    def test_runtime_validation_is_not_falsely_equated_to_json_schema(self) -> None:
        base = self.fixtures["examples"][0]["event"]
        # The generated structural schema cannot express every Python validator.
        blank = {**base, "summary": "   "}
        self.validator.validate(blank)
        with self.assertRaises(ValidationError):
            IncomingEvent.model_validate(blank)
        self.assertEqual(
            IncomingEvent.model_validate({**base, "summary": "  note  "}).summary, "note"
        )

    def test_optional_defaults_and_dedup_fallback_remain_unchanged(self) -> None:
        payload = {
            "project": "fixture",
            "host": "demo",
            "check": "health",
            "severity": "warning",
            "summary": "Synthetic event",
        }
        self.validator.validate(payload)
        for explicit in ({}, {"dedup_key": None}, {"dedup_key": ""}):
            event = IncomingEvent.model_validate({**payload, **explicit})
            self.assertEqual(event.status.value, "firing")
            self.assertEqual(event.labels, {})
            self.assertEqual(event.resolved_dedup_key, "fixture:health:demo")
            self.assertIsNone(event.runbook_url)
        self.assertEqual(
            IncomingEvent.model_validate(
                {**payload, "dedup_key": "fixture:explicit"}
            ).resolved_dedup_key,
            "fixture:explicit",
        )

    def test_cli_stdout_and_check_read_only(self) -> None:
        out = io.StringIO()
        with redirect_stdout(out):
            self.assertEqual(main([]), 0)
        self.assertEqual(out.getvalue(), self.schema_text)
        self.assertEqual(main(["--check", str(SCHEMA)]), 0)
        # Use the existing examples as a different document, no writes.
        with redirect_stderr(io.StringIO()):
            self.assertEqual(main(["--check", str(EXAMPLES)]), 1)
