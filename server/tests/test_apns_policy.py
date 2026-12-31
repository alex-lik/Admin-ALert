"""No provider or database needed: exact fail-closed policy contract."""
from dataclasses import replace
from datetime import UTC, datetime, timedelta
import unittest

from app.services.apns_policy import CriticalContext, CriticalGrant, CriticalPolicy, ios_banner, ios_data


class ApnsPolicyTests(unittest.TestCase):
    def setUp(self):
        self.moment = datetime(2026, 12, 31, tzinfo=UTC)
        self.context = CriticalContext("ios", "alert", "critical", "notifying", "alt_fixture",
                                       "prj_fixture", "chk_fixture", "adm_fixture", "dev_fixture")
        self.policy = CriticalPolicy("approved-fixture-rev", frozenset({("prj_fixture", "chk_fixture")}))
        self.grant = CriticalGrant(
            self.context, self.policy.revision, self.moment - timedelta(seconds=10),
            self.moment + timedelta(seconds=10), True, False, True, True, True,
        )

    def test_exact_fresh_positive_grant(self):
        self.assertTrue(self.policy.permits(self.context, self.grant, self.moment))
        self.assertFalse(self.policy.permits(self.context, None, self.moment))

    def test_every_state_event_platform_and_severity_gate(self):
        mutations = [
            {"platform": "android"}, {"event_type": "resolved"}, {"event_type": "test"},
            {"event_type": "unknown"}, {"severity": "warning"}, {"severity": "other"},
            {"state": "acked"}, {"state": "resolved"}, {"state": "expired"}, {"state": "unknown"},
        ]
        for patch in mutations:
            context = replace(self.context, **patch)
            with self.subTest(patch=patch):
                self.assertFalse(self.policy.candidate(context))
                self.assertFalse(self.policy.permits(context, replace(self.grant, context=context), self.moment))

    def test_allowlist_and_revision_required(self):
        for policy in [
            CriticalPolicy("", self.policy.approved_checks),
            CriticalPolicy(self.policy.revision, frozenset()),
            CriticalPolicy("other", self.policy.approved_checks),
            CriticalPolicy(self.policy.revision, frozenset({("other", "chk_fixture")})),
        ]:
            self.assertFalse(policy.permits(self.context, self.grant, self.moment))

    def test_context_bindings_prevent_replay(self):
        for field in ("device_id", "admin_id", "alert_id", "project_id", "check_id", "state"):
            with self.subTest(field=field):
                wrong = replace(self.context, **{field: "different"})
                self.assertFalse(self.policy.permits(self.context, replace(self.grant, context=wrong), self.moment))
        self.assertFalse(self.policy.permits(replace(self.context, device_id=""), self.grant, self.moment))
        # State can change between steps; earlier grant is not valid at a new state.
        self.assertFalse(self.policy.permits(replace(self.context, state="triggered"), self.grant, self.moment))

    def test_explicit_evidence_bools_fail_closed(self):
        for field in ("incident_approved", "recipient_verified", "entitlement_verified", "device_consent_verified"):
            for value in (False, None, 1):
                with self.subTest(field=field, value=value):
                    self.assertFalse(self.policy.permits(self.context, replace(self.grant, **{field: value}), self.moment))
        for value in (True, None, 0):
            self.assertFalse(self.policy.permits(self.context, replace(self.grant, is_test=value), self.moment))

    def test_stale_future_naive_or_excessive_grants(self):
        invalid = [
            {"valid_until": self.moment},
            {"valid_until": self.moment - timedelta(seconds=1)},
            {"checked_at": self.moment + timedelta(seconds=1)},
            {"checked_at": self.moment.replace(tzinfo=None)},
            {"valid_until": self.moment.replace(tzinfo=None)},
            {"valid_until": self.moment + timedelta(minutes=10)},
        ]
        for patch in invalid:
            self.assertFalse(self.policy.permits(self.context, replace(self.grant, **patch), self.moment))
        self.assertFalse(self.policy.permits(self.context, self.grant, self.moment.replace(tzinfo=None)))

    def test_banner_active_resolved_and_uncertain_are_distinct(self):
        self.assertEqual(ios_banner("alert", "triggered")["title"], "Активный инцидент")
        self.assertEqual(ios_banner("resolved", "resolved")["title"], "Проблема устранена")
        for event, state in (("alert", "resolved"), ("resolved", "notifying"), ("test", "triggered"), ("alert", "acked")):
            self.assertEqual(ios_banner(event, state)["title"], "Обновление алерта")

    def test_minimal_ios_payload_omits_raw_names_free_text_and_dedup(self):
        source = {"type": "alert", "alert_id": "alt_fixture", "channel": "critical",
                  "summary": "private fixture details", "project": "private project",
                  "host": "private host", "check": "private check", "dedup_key": "private dedup",
                  "token": "not a token", "detail": "private detail", "state": "triggered",
                  "severity": "critical", "occurrences": "1", "sent_at": self.moment.isoformat()}
        banner = ios_banner("alert", "triggered")
        data = ios_data(source, banner)
        self.assertEqual(data["alert_id"], source["alert_id"])
        self.assertEqual(data["type"], "alert")
        self.assertEqual(data["summary"], banner["title"])
        self.assertEqual(data["detail"], banner["body"])
        self.assertFalse(set(data) & {"project", "host", "check", "dedup_key", "token"})
        self.assertNotIn("private", str(data))
        self.assertEqual(source["summary"], "private fixture details")
