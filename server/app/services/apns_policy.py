"""Fail-closed iOS banner/privacy and selective Critical Alert policy.

No device consent or Apple entitlement is inferred from a push token, a
global flag, a VIP profile, or client-supplied event labels. The current
database has no verified grant provider; the production factory must leave
this policy unbound until a reviewed source is available.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta


ACTIVE_STATES = frozenset({"triggered", "notifying", "escalated"})
MAX_GRANT_AGE = timedelta(minutes=5)


@dataclass(frozen=True)
class CriticalContext:
    platform: str
    event_type: str
    severity: str
    state: str
    alert_id: str
    project_id: str
    check_id: str
    admin_id: str
    device_id: str


@dataclass(frozen=True)
class CriticalGrant:
    """Evidence supplied only by a future trusted server-side grant reader.

    Binding the complete context prevents reuse across devices, recipients,
    projects, checks, incidents or a changed alert state. The reader must
    verify current approved policy, on-call recipient, Apple entitlement
    and device authorization; this DTO by itself is not proof.
    """

    context: CriticalContext
    policy_revision: str
    checked_at: datetime
    valid_until: datetime
    incident_approved: bool
    is_test: bool
    recipient_verified: bool
    entitlement_verified: bool
    device_consent_verified: bool


@dataclass(frozen=True)
class CriticalPolicy:
    revision: str
    approved_checks: frozenset[tuple[str, str]]

    def candidate(self, context: CriticalContext) -> bool:
        return (
            bool(self.revision)
            and context.platform == "ios"
            and context.event_type == "alert"
            and context.severity == "critical"
            and context.state in ACTIVE_STATES
            and all(
                isinstance(value, str) and bool(value)
                for value in (
                    context.alert_id,
                    context.project_id,
                    context.check_id,
                    context.admin_id,
                    context.device_id,
                )
            )
            and (context.project_id, context.check_id) in self.approved_checks
        )

    def permits(
        self, context: CriticalContext, grant: CriticalGrant | None, moment: datetime
    ) -> bool:
        if not self.candidate(context) or not isinstance(grant, CriticalGrant):
            return False
        if (
            grant.context != context
            or grant.policy_revision != self.revision
            or grant.incident_approved is not True
            or grant.is_test is not False
            or grant.recipient_verified is not True
            or grant.entitlement_verified is not True
            or grant.device_consent_verified is not True
        ):
            return False
        try:
            # Never reinterpret a naive timestamp as a valid permission grant.
            if any(
                not isinstance(value, datetime) or value.utcoffset() is None
                for value in (moment, grant.checked_at, grant.valid_until)
            ):
                return False
            return (
                grant.checked_at <= moment < grant.valid_until
                and grant.valid_until - grant.checked_at <= MAX_GRANT_AGE
            )
        except (TypeError, ValueError, OverflowError):
            return False


def ios_banner(event_type: str, state: str) -> dict[str, str]:
    """Show truthful but non-sensitive text at the system/Lock Screen level."""
    if event_type == "resolved" and state == "resolved":
        return {
            "title": "Проблема устранена",
            "body": "Откройте Admin-ALert для просмотра.",
        }
    if event_type == "alert" and state in ACTIVE_STATES:
        return {
            "title": "Активный инцидент",
            "body": "Откройте Admin-ALert для просмотра и подтверждения.",
        }
    # Disagreeing/unknown state must not claim either active or resolved.
    return {
        "title": "Обновление алерта",
        "body": "Откройте Admin-ALert для просмотра.",
    }


_IOS_ROUTING_FIELDS = frozenset(
    {"type", "alert_id", "channel", "step_channel", "severity", "state", "occurrences", "sent_at"}
)


def ios_data(data: dict[str, str], banner: dict[str, str]) -> dict[str, str]:
    """Keep routing fields; omit names, free text and raw dedup identifiers.

    The existing Android payload is untouched. For iOS, information displayed
    by the client as well as APNs' banner stays neutral. Authenticated incident
    details remain on the server; do not add them to the push envelope.
    """
    result = {
        key: value
        for key, value in data.items()
        if key in _IOS_ROUTING_FIELDS and isinstance(value, str)
    }
    result["summary"] = banner["title"]
    result["detail"] = banner["body"]
    return result
