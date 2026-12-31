"""Offline source normalization for the existing Admin-ALert event contract.

This module does not authenticate, send HTTP, create alerts or notify devices.
The caller chooses the project and source instance from trusted local config.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import math
import re
import sys
from datetime import UTC, datetime
from typing import Any, BinaryIO, TextIO

from pydantic import ValidationError

from app.models.enums import Severity
from app.schemas.events import EventStatus, IncomingEvent

SOURCES = ("alertmanager", "uptime-kuma", "zabbix", "cron")
MAX_INPUT_BYTES = 262_144
MAX_EVENTS = 100
MAX_ID = 9_223_372_036_854_775_807
_IDENTIFIER = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:-]*\Z", re.ASCII)
_FINGERPRINT = re.compile(r"[0-9A-Fa-f]{16,64}\Z", re.ASCII)
_TIMESTAMP = re.compile(
    r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d{1,9})?(?:Z|[+-]\d{2}:\d{2})\Z",
    re.ASCII,
)


class AdapterError(ValueError):
    """Coarse error code only; never embeds arbitrary provider input."""


def _object(value: object) -> dict[str, Any]:
    if type(value) is not dict:
        raise AdapterError("object_required")
    return value


def _identifier(value: object, max_length: int) -> str:
    if (
        not isinstance(value, str)
        or len(value) > max_length
        or not _IDENTIFIER.fullmatch(value)
    ):
        raise AdapterError("invalid_identifier")
    return value


def _numeric_id(value: object) -> str:
    if type(value) is int:
        number = value
    elif isinstance(value, str) and re.fullmatch(r"[1-9][0-9]{0,18}", value, re.ASCII):
        number = int(value)
    else:
        raise AdapterError("invalid_numeric_id")
    if not 1 <= number <= MAX_ID:
        raise AdapterError("invalid_numeric_id")
    return str(number)


def _severity(value: object) -> Severity:
    if not isinstance(value, str) or value not in ("warning", "critical"):
        raise AdapterError("unsupported_severity")
    return Severity(value)


def _status(value: object) -> EventStatus:
    if not isinstance(value, str) or value not in ("firing", "resolved"):
        raise AdapterError("unsupported_status")
    return EventStatus(value)


def _timestamp(value: object) -> datetime | None:
    if value is None:
        return None
    if not isinstance(value, str) or not _TIMESTAMP.fullmatch(value):
        raise AdapterError("invalid_timestamp")
    try:
        result = datetime.fromisoformat(value.replace("Z", "+00:00"))
        if result.tzinfo is None:
            raise ValueError("timezone required")
        return result.astimezone(UTC)
    except (ValueError, OverflowError):
        raise AdapterError("invalid_timestamp") from None


def _key(project: str, source: str, instance: str, *identity: str) -> str:
    # Canonical array avoids delimiter ambiguity. Project and instance scope
    # are explicit, including before project-scoped DB dedup rollout.
    body = json.dumps(
        [project, source, instance, *identity], ensure_ascii=True, separators=(",", ":")
    ).encode("ascii")
    return "adapter-v1:" + hashlib.sha256(body).hexdigest()


def _event(
    project: str,
    source: str,
    instance: str,
    host: str,
    check: str,
    severity: Severity,
    status: EventStatus,
    identity: tuple[str, ...],
    occurred_at: datetime | None = None,
) -> IncomingEvent:
    try:
        return IncomingEvent(
            project=project,
            host=host,
            check=check,
            severity=severity,
            status=status,
            summary=f"{source} {check}: {status.value}",
            dedup_key=_key(project, source, instance, *identity),
            occurred_at=occurred_at,
            labels={"source": source, "source_instance": instance},
        )
    except ValidationError:
        raise AdapterError("canonical_validation_failed") from None


def _alertmanager(
    payload: dict[str, Any], project: str, instance: str
) -> list[IncomingEvent]:
    if payload.get("version") != "4":
        raise AdapterError("unsupported_alertmanager_version")
    _status(payload.get("status"))  # aggregate group is NOT per-alert authority
    truncated = payload.get("truncatedAlerts")
    if type(truncated) is not int or truncated != 0:
        raise AdapterError("incomplete_alertmanager_batch")
    alerts = payload.get("alerts")
    if type(alerts) is not list or not 1 <= len(alerts) <= MAX_EVENTS:
        raise AdapterError("invalid_alert_batch")
    result: list[IncomingEvent] = []
    seen: set[str] = set()
    for raw in alerts:
        alert = _object(raw)
        status = _status(alert.get("status"))
        fingerprint = alert.get("fingerprint")
        if not isinstance(fingerprint, str) or not _FINGERPRINT.fullmatch(fingerprint):
            raise AdapterError("invalid_fingerprint")
        identity = fingerprint.lower()
        if identity in seen:
            raise AdapterError("ambiguous_duplicate_in_batch")
        seen.add(identity)
        labels = _object(alert.get("labels"))
        host = _identifier(labels.get("instance"), 200)
        check = _identifier(labels.get("alertname"), 120)
        severity = _severity(labels.get("severity"))
        at = _timestamp(alert.get("endsAt" if status is EventStatus.RESOLVED else "startsAt"))
        result.append(
            _event(
                project, "alertmanager", instance, host, check, severity, status, (identity,), at
            )
        )
    # No output until the entire bounded batch is valid.
    return result


def _uptime_kuma(
    payload: dict[str, Any], project: str, instance: str, severity: Severity
) -> list[IncomingEvent]:
    heartbeat = _object(payload.get("heartbeat"))
    monitor = _object(payload.get("monitor"))
    raw_status = heartbeat.get("status")
    if type(raw_status) is not int or raw_status not in (0, 1):
        raise AdapterError("unsupported_kuma_heartbeat_status")
    identity = _numeric_id(monitor.get("id"))
    for field in ("monitorID", "monitor_id"):
        if field in heartbeat and _numeric_id(heartbeat[field]) != identity:
            raise AdapterError("inconsistent_monitor_id")
    status = EventStatus.FIRING if raw_status == 0 else EventStatus.RESOLVED
    # Provider heartbeat time may be timezone-less. Do not invent UTC.
    return [
        _event(
            project, "uptime-kuma", instance, "monitor-" + identity,
            "availability", severity, status, (identity,),
        )
    ]


def _zabbix(
    payload: dict[str, Any], project: str, instance: str
) -> list[IncomingEvent]:
    # Zabbix supports user-defined media scripts rather than one universal
    # raw webhook body. Accept only this explicit installed template contract.
    if payload.get("format") != "zabbix-event-v1":
        raise AdapterError("unsupported_zabbix_envelope")
    host = _numeric_id(payload.get("host_id"))
    check = _numeric_id(payload.get("trigger_id"))
    incident = _numeric_id(payload.get("problem_event_id"))
    raw_status = payload.get("status")
    if raw_status not in ("problem", "resolved"):
        raise AdapterError("unsupported_zabbix_status")
    status = EventStatus.FIRING if raw_status == "problem" else EventStatus.RESOLVED
    severity = _severity(payload.get("severity"))
    return [
        _event(
            project, "zabbix", instance, "host-" + host, "trigger-" + check,
            severity, status, (host, check, incident), _timestamp(payload.get("occurred_at")),
        )
    ]


def _cron(
    payload: dict[str, Any], project: str, instance: str
) -> list[IncomingEvent]:
    if payload.get("format") != "cron-event-v1":
        raise AdapterError("unsupported_cron_envelope")
    host = _identifier(payload.get("host"), 200)
    check = _identifier(payload.get("check"), 120)
    return [
        _event(
            project, "cron", instance, host, check,
            _severity(payload.get("severity")), _status(payload.get("status")),
            (host, check), _timestamp(payload.get("occurred_at")),
        )
    ]


def normalize_payload(
    source: str,
    payload: object,
    *,
    project: str,
    source_instance: str,
    kuma_severity: str | None = None,
) -> list[IncomingEvent]:
    """Normalize a parsed payload; does not grant permission or deliver it."""
    project = _identifier(project, 96)
    instance = _identifier(source_instance, 96)
    body = _object(payload)
    if source != "uptime-kuma" and kuma_severity is not None:
        raise AdapterError("unexpected_kuma_severity")
    if source == "alertmanager":
        return _alertmanager(body, project, instance)
    if source == "uptime-kuma":
        return _uptime_kuma(body, project, instance, _severity(kuma_severity))
    if source == "zabbix":
        return _zabbix(body, project, instance)
    if source == "cron":
        return _cron(body, project, instance)
    raise AdapterError("unsupported_source")


def _unique_pairs(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise AdapterError("duplicate_json_key")
        result[key] = value
    return result


def _reject_constant(_value: str) -> Any:
    raise AdapterError("nonfinite_json_number")


def _finite_float(value: str) -> float:
    result = float(value)
    if not math.isfinite(result):
        raise AdapterError("nonfinite_json_number")
    return result


def parse_payload(raw: bytes) -> object:
    if not isinstance(raw, bytes) or not 0 < len(raw) <= MAX_INPUT_BYTES:
        raise AdapterError("input_size")
    try:
        return json.loads(
            raw.decode("utf-8"),
            object_pairs_hook=_unique_pairs,
            parse_constant=_reject_constant,
            parse_float=_finite_float,
        )
    except AdapterError:
        raise
    except (UnicodeError, ValueError, RecursionError):
        raise AdapterError("invalid_json") from None


def main(
    argv: list[str] | None = None,
    *,
    input_stream: BinaryIO | None = None,
    output_stream: TextIO | None = None,
    error_stream: TextIO | None = None,
) -> int:
    parser = argparse.ArgumentParser(description="Offline normalize events; never sends HTTP")
    parser.add_argument("--source", required=True, choices=SOURCES)
    parser.add_argument("--project", required=True)
    parser.add_argument("--source-instance", required=True)
    parser.add_argument("--kuma-severity", choices=("warning", "critical"))
    args = parser.parse_args(argv)
    source = input_stream if input_stream is not None else sys.stdin.buffer
    target = output_stream if output_stream is not None else sys.stdout
    errors = error_stream if error_stream is not None else sys.stderr
    try:
        raw = source.read(MAX_INPUT_BYTES + 1)
        events = normalize_payload(
            args.source, parse_payload(raw),
            project=args.project, source_instance=args.source_instance,
            kuma_severity=args.kuma_severity,
        )
        # Entire result is validated/built before writing any output.
        result = json.dumps([e.model_dump(mode="json") for e in events], ensure_ascii=True)
    except AdapterError as exc:
        errors.write("adapter_error:" + str(exc) + "\n")
        return 2
    target.write(result + "\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
