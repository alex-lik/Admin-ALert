"""Actual dispatcher and FCM JSON envelope with only a mock HTTP transport."""
from dataclasses import replace
from datetime import UTC, datetime, timedelta
import json
from types import SimpleNamespace
from unittest import IsolatedAsyncioTestCase
from unittest.mock import AsyncMock

import httpx

from app.services.apns_policy import CriticalGrant, CriticalPolicy
from app.services.dispatch import DeviceRef, PushDispatcher
from app.services.escalation import Target
from app.services.push import FcmClient, ServiceAccount


def alert_fixture(**changes):
    values = dict(id="alt_fixture", project_id="prj_fixture", check_id="chk_fixture",
                  profile_id="critical-vip", severity="critical", state="triggered",
                  summary="private fixture details", dedup_key="private dedup",
                  project=SimpleNamespace(name="private project"),
                  host=SimpleNamespace(name="private host"),
                  check=SimpleNamespace(key="private check"), occurrences=1)
    values.update(changes)
    return SimpleNamespace(**values)


class ApnsDispatchContract(IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.messages = []

        def handle(request: httpx.Request):
            # Reject any request other than the synthetic FCM send lane.
            self.assertEqual(request.url.host, "fcm.googleapis.com")
            self.messages.append(json.loads(request.content.decode())["message"])
            return httpx.Response(200, json={"name": "fixture"})

        self.http = httpx.AsyncClient(transport=httpx.MockTransport(handle))
        self.fcm = FcmClient(ServiceAccount("fixture", "fixture@example.invalid", "not a key"), http=self.http)
        # A synthetic in-memory token prevents an OAuth exchange; no secrets or network.
        self.fcm._tokens._access_token = "fixture-token"
        self.fcm._tokens._expires_at = 4102444800
        self.alert = alert_fixture()
        self.target = Target("adm_fixture", "fixture")
        self.ios = DeviceRef("dev_ios", "fixture-ios-token", "ios")
        self.other = DeviceRef("dev_other", "fixture-other-token", "ios")
        self.android = DeviceRef("dev_android", "fixture-android-token", "android")

    async def asyncTearDown(self):
        await self.fcm.aclose()

    def dispatcher(self, devices=None, **kwargs):
        obj = PushDispatcher(lambda: None, self.fcm, **kwargs)
        obj._devices_of = AsyncMock(return_value=devices or [self.ios, self.android])
        obj.load_for_notify = AsyncMock(return_value=self.alert)
        return obj

    def grant(self, context, **changes):
        moment = datetime.now(UTC)
        values = dict(context=context, policy_revision="approved-fixture",
                      checked_at=moment-timedelta(seconds=1), valid_until=moment+timedelta(seconds=30),
                      incident_approved=True, is_test=False, recipient_verified=True,
                      entitlement_verified=True, device_consent_verified=True)
        values.update(changes)
        return CriticalGrant(**values)

    @staticmethod
    def policy():
        return CriticalPolicy("approved-fixture", frozenset({("prj_fixture", "chk_fixture")}))

    def assert_ordinary(self, msg, title):
        aps = msg["apns"]["payload"]["aps"]
        self.assertEqual(aps["alert"]["title"], title)
        self.assertEqual(aps["sound"], "default")
        self.assertEqual(aps["interruption-level"], "active")
        self.assertNotIn("private", json.dumps(msg, ensure_ascii=False))

    async def test_legacy_global_flag_cannot_enable_critical(self):
        dispatcher = self.dispatcher(apns_critical=True)
        outcome, _ = await dispatcher.send("push", self.alert, self.target)
        self.assertEqual(outcome, "delivered")
        self.assertEqual(len(self.messages), 2)
        ios, android = self.messages
        self.assert_ordinary(ios, "Активный инцидент")
        self.assertEqual(ios["data"]["summary"], "Активный инцидент")
        self.assertEqual(ios["data"]["alert_id"], self.alert.id)
        self.assertNotIn("dedup_key", ios["data"])
        self.assertNotIn("collapse_key", ios["android"])
        self.assertNotIn("apns", android)
        self.assertEqual(android["data"]["summary"], self.alert.summary)
        self.assertEqual(android["android"]["collapse_key"], self.alert.dedup_key)

    async def test_verified_grant_only_same_device_and_recipient(self):
        def read(context):
            if context.device_id == self.ios.id:
                return self.grant(context)
            return self.grant(replace(context, admin_id="other_admin"))
        reader = AsyncMock(side_effect=read)
        dispatcher = self.dispatcher([self.ios, self.other, self.android], apns_critical=True,
                                     apns_policy=self.policy(), apns_grant_reader=reader)
        await dispatcher.send("push", self.alert, self.target)
        first, second, android = self.messages
        self.assertEqual(first["apns"]["payload"]["aps"]["sound"], {"critical": 1, "name": "default", "volume": 1.0})
        self.assertEqual(first["apns"]["payload"]["aps"]["interruption-level"], "critical")
        self.assertNotIn("private", json.dumps(first, ensure_ascii=False))
        self.assert_ordinary(second, "Активный инцидент")
        self.assertNotIn("apns", android)
        self.assertEqual(reader.await_count, 2)

    async def test_warning_resolved_terminal_and_nonallowlisted_skip_reader(self):
        reader = AsyncMock(side_effect=self.grant)
        dispatcher = self.dispatcher([self.ios], apns_critical=True,
                                     apns_policy=self.policy(), apns_grant_reader=reader)
        for changes, title in [
            ({"severity": "warning"}, "Активный инцидент"),
            ({"state": "acked"}, "Обновление алерта"),
            ({"state": "expired"}, "Обновление алерта"),
            ({"check_id": "not-approved"}, "Активный инцидент"),
        ]:
            self.alert = alert_fixture(**changes)
            dispatcher.load_for_notify.return_value = self.alert
            await dispatcher.send("push", self.alert, self.target)
            self.assert_ordinary(self.messages[-1], title)
        self.alert = alert_fixture(state="resolved")
        await dispatcher.send_resolved(self.alert, self.target)
        self.assert_ordinary(self.messages[-1], "Проблема устранена")
        self.assertEqual(self.messages[-1]["data"]["type"], "resolved")
        reader.assert_not_awaited()

    async def test_revocation_and_reader_error_degrade_to_ordinary(self):
        reader = AsyncMock(side_effect=lambda context: self.grant(context, device_consent_verified=False))
        dispatcher = self.dispatcher([self.ios], apns_critical=True,
                                     apns_policy=self.policy(), apns_grant_reader=reader)
        await dispatcher.send("push", self.alert, self.target)
        self.assert_ordinary(self.messages[-1], "Активный инцидент")
        reader.side_effect = RuntimeError("private fixture failure")
        with self.assertLogs("admin-alert.dispatch", level="WARNING") as logs:
            await dispatcher.send("push", self.alert, self.target)
        self.assert_ordinary(self.messages[-1], "Активный инцидент")
        self.assertNotIn("private fixture failure", str(logs.output))

    async def test_kill_switch_stops_even_trusted_grant_reader(self):
        reader = AsyncMock(side_effect=self.grant)
        dispatcher = self.dispatcher([self.ios], apns_critical=False,
                                     apns_policy=self.policy(), apns_grant_reader=reader)
        await dispatcher.send("push", self.alert, self.target)
        self.assert_ordinary(self.messages[-1], "Активный инцидент")
        reader.assert_not_awaited()
