"""Explicit local disk-space monitor; reusable by cron and a future desktop agent.

Default is a network-free preview. The optional sender uses the existing
canonical event contract; acceptance never means notification or human ACK.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import shutil
import ssl
import stat
import sys
import tempfile
import urllib.request
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import asdict, dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from app.schemas.events import EventStatus, IncomingEvent
from app.services.event_adapters import normalize_payload

_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:-]*\Z", re.ASCII)
_MAX_STATE = 4096
_MAX_RECEIPT = 16384


class DiskMonitorError(RuntimeError):
    """Coarse local error code only; never expose paths, credentials or HTTP bodies."""


def _identifier(value: str, length: int) -> bool:
    return isinstance(value, str) and len(value) <= length and bool(_ID.fullmatch(value))


def _digest(*values: object) -> str:
    return hashlib.sha256(json.dumps(values, separators=(",", ":"), ensure_ascii=True).encode()).hexdigest()


@dataclass(frozen=True)
class DiskConfig:
    project: str
    host: str
    source_instance: str
    volume: str
    path: str
    low_percent: int
    recovery_percent: int
    severity: str
    require_mount: bool = True

    def __post_init__(self) -> None:
        if not all((_identifier(self.project, 96), _identifier(self.host, 200),
                    _identifier(self.source_instance, 96), _identifier(self.volume, 64))):
            raise DiskMonitorError("invalid_identifier")
        if (not isinstance(self.path, str) or not os.path.isabs(self.path)
                or self.path.startswith(("//", "\\\\"))
                or any(ord(c) < 32 for c in self.path)):
            raise DiskMonitorError("absolute_local_path_required")
        if (type(self.low_percent) is not int or type(self.recovery_percent) is not int
                or not 0 < self.low_percent < self.recovery_percent <= 100):
            raise DiskMonitorError("invalid_thresholds")
        if self.severity not in ("warning", "critical") or type(self.require_mount) is not bool:
            raise DiskMonitorError("invalid_policy")

    @property
    def check(self) -> str:
        # Existing Check is keyed by project+key; avoid sharing its key across hosts/volumes.
        return "disk_space:" + _digest(self.host, self.source_instance, self.volume)[:32]

    def scope(self, endpoint: str) -> str:
        # A changed path, policy or destination cannot silently inherit active/pending state.
        # The exact local path and endpoint never enter the event or the persisted state.
        return _digest("disk-monitor-state-v1", asdict(self), endpoint)


@dataclass(frozen=True)
class DiskSample:
    total: int
    free: int
    at: datetime

    def __post_init__(self) -> None:
        if (type(self.total) is not int or type(self.free) is not int
                or self.total <= 0 or not 0 <= self.free <= self.total
                or not isinstance(self.at, datetime) or self.at.tzinfo is None
                or self.at.utcoffset() is None):
            raise DiskMonitorError("invalid_disk_sample")

    @property
    def free_percent(self) -> float:
        return 100.0 * (self.free / self.total)


def probe(config: DiskConfig, *,
          usage: Callable[[str], Any] = shutil.disk_usage,
          directory: Callable[[str], bool] = os.path.isdir,
          is_mount: Callable[[str], bool] = os.path.ismount,
          now: Callable[[], datetime] = lambda: datetime.now(UTC)) -> DiskSample:
    try:
        if not directory(config.path):
            raise DiskMonitorError("disk_unavailable")
        if config.require_mount and not is_mount(config.path):
            raise DiskMonitorError("expected_mount_unavailable")
        result = usage(config.path)
        return DiskSample(result.total, result.free, now())
    except DiskMonitorError:
        raise
    except (OSError, ValueError, TypeError, AttributeError, OverflowError):
        raise DiskMonitorError("disk_unavailable") from None


@dataclass(frozen=True)
class DiskState:
    scope: str
    phase: str  # healthy / active / pending
    target: str | None = None
    version: int = 1

    def __post_init__(self) -> None:
        if (type(self.version) is not int or self.version != 1
                or not isinstance(self.scope, str)
                or not re.fullmatch(r"[0-9a-f]{64}", self.scope)
                or self.phase not in ("healthy", "active", "pending")
                or (self.target not in ("healthy", "active") if self.phase == "pending"
                    else self.target is not None)):
            raise DiskMonitorError("invalid_state")


def _strict_json(raw: bytes) -> object:
    def unique(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
        result: dict[str, Any] = {}
        for key, value in pairs:
            if key in result:
                raise ValueError("duplicate")
            result[key] = value
        return result

    def reject_constant(_: str) -> Any:
        raise ValueError("nonfinite")

    return json.loads(raw.decode("utf-8"), object_pairs_hook=unique,
                      parse_constant=reject_constant)


def decode_state(raw: bytes, scope: str) -> DiskState:
    try:
        if len(raw) > _MAX_STATE:
            raise ValueError("oversize")
        data = _strict_json(raw)
        if type(data) is not dict or set(data) != {"version", "scope", "phase", "target"}:
            raise ValueError("shape")
        result = DiskState(**data)
        if result.scope != scope:
            raise DiskMonitorError("state_scope_mismatch")
        return result
    except DiskMonitorError:
        raise
    except (UnicodeError, ValueError, TypeError):
        raise DiskMonitorError("invalid_state") from None


def desired_phase(config: DiskConfig, sample: DiskSample, previous: str) -> str:
    if previous not in ("healthy", "active"):
        raise DiskMonitorError("pending_reconciliation_required")
    # Compare integers, not rounded display values. A missing probe cannot reach here.
    if sample.free * 100 <= config.low_percent * sample.total:
        return "active"
    if sample.free * 100 >= config.recovery_percent * sample.total:
        return "healthy"
    return previous


def build_event(config: DiskConfig, sample: DiskSample, phase: str) -> IncomingEvent:
    if phase not in ("healthy", "active"):
        raise DiskMonitorError("invalid_state")
    status = "firing" if phase == "active" else "resolved"
    data = normalize_payload(
        "cron",
        {"format": "cron-event-v1", "host": config.host, "check": config.check,
         "severity": config.severity, "status": status,
         "occurred_at": sample.at.astimezone(UTC).isoformat()},
        project=config.project, source_instance=config.source_instance,
    )[0].model_dump()
    threshold = config.low_percent if phase == "active" else config.recovery_percent
    data["summary"] = (
        f"Disk {config.volume}: {sample.free_percent:.1f}% free; "
        f"{'low' if phase == 'active' else 'recovered'} threshold {threshold}%"
    )
    data["labels"] = {"source": "disk-monitor", "source_instance": config.source_instance,
                      "volume": config.volume}
    return IncomingEvent.model_validate(data)


@dataclass(frozen=True)
class CycleResult:
    phase: str
    outcome: str  # no_event / accepted; accepted is HTTP ingestion only


def run_cycle(config: DiskConfig, sample: DiskSample, scope: str,
              state: DiskState | None, save: Callable[[DiskState], None],
              submit: Callable[[IncomingEvent], None]) -> CycleResult:
    """Caller holds the exclusive local state lock. submit must validate a matching 202."""
    previous = state.phase if state else "healthy"
    if state and state.scope != scope:
        raise DiskMonitorError("state_scope_mismatch")
    target = desired_phase(config, sample, previous)
    if target == previous:
        if state is None:
            save(DiskState(scope, target))
        return CycleResult(target, "no_event")
    event = build_event(config, sample, target)
    # Persist before any network I/O, even if a crash occurs immediately after acceptance.
    save(DiskState(scope, "pending", target))
    try:
        submit(event)
    except Exception:  # noqa: BLE001 - never leak transport details or replay an unknown outcome
        raise DiskMonitorError("submission_unconfirmed_reconcile") from None
    save(DiskState(scope, target))
    return CycleResult(target, "accepted")


class StateFile:
    """Use an existing, private, local directory. A crashed lock requires manual reconciliation."""

    def __init__(self, path: Path, scope: str):
        if (not path.is_absolute() or not path.name
                or any(ord(c) < 32 for c in str(path))):
            raise DiskMonitorError("private_state_file_required")
        self.path = path
        self.scope = scope
        self.lock_path = path.with_name(path.name + ".lock")

    def _private_dir(self) -> None:
        try:
            if not self.path.is_absolute() or self.path.parent.is_symlink():
                raise DiskMonitorError("private_state_directory_required")
            info = self.path.parent.stat()
            if not stat.S_ISDIR(info.st_mode):
                raise DiskMonitorError("private_state_directory_required")
            if os.name == "posix" and (info.st_uid != os.getuid() or info.st_mode & 0o077):
                raise DiskMonitorError("private_state_directory_required")
        except OSError:
            raise DiskMonitorError("state_unavailable") from None

    @contextmanager
    def locked(self) -> Iterator[None]:
        self._private_dir()
        try:
            fd = os.open(self.lock_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            os.close(fd)
        except FileExistsError:
            raise DiskMonitorError("state_locked_reconcile") from None
        except OSError:
            raise DiskMonitorError("state_unavailable") from None
        try:
            yield
        finally:
            try:
                self.lock_path.unlink()
            except OSError:
                raise DiskMonitorError("state_lock_release_failed") from None

    def load(self) -> DiskState | None:
        try:
            if self.path.is_symlink():
                raise DiskMonitorError("invalid_state")
            try:
                info = self.path.stat()
            except FileNotFoundError:
                return None
            if not stat.S_ISREG(info.st_mode) or (
                os.name == "posix" and (info.st_uid != os.getuid() or info.st_mode & 0o077)
            ):
                raise DiskMonitorError("invalid_state")
            with self.path.open("rb") as stream:
                return decode_state(stream.read(_MAX_STATE + 1), self.scope)
        except OSError:
            raise DiskMonitorError("state_unavailable") from None

    def save(self, state: DiskState) -> None:
        if state.scope != self.scope:
            raise DiskMonitorError("state_scope_mismatch")
        temp: str | None = None
        try:
            if self.path.is_symlink():
                raise DiskMonitorError("invalid_state")
            fd, temp = tempfile.mkstemp(prefix=".disk-state-", dir=self.path.parent)
            with os.fdopen(fd, "wb") as stream:
                stream.write(json.dumps(asdict(state), sort_keys=True).encode("ascii") + b"\n")
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(temp, self.path)
            temp = None
            if os.name == "posix":
                directory = os.open(self.path.parent, os.O_RDONLY)
                try:
                    os.fsync(directory)
                finally:
                    os.close(directory)
        except OSError:
            raise DiskMonitorError("state_write_failed") from None
        finally:
            if temp is not None:
                try:
                    os.unlink(temp)
                except OSError:
                    pass

    def reconcile_confirmed(self, phase: str) -> None:
        prior = self.load()
        if prior is None or prior.phase != "pending" or phase not in ("healthy", "active"):
            raise DiskMonitorError("no_pending_state")
        # Explicit local operator action only; no network or inferred acceptance.
        self.save(DiskState(self.scope, phase))


def validate_endpoint(url: str) -> str:
    try:
        if (not isinstance(url, str) or len(url) > 512
                or any(ord(c) <= 32 or ord(c) >= 127 for c in url) or "\\" in url or "?" in url or "#" in url):
            raise ValueError("url")
        u = urlsplit(url)
        if (u.scheme != "https" or u.path != "/api/v1/events" or u.query or u.fragment
                or u.username is not None or u.password is not None or not u.hostname
                or not re.fullmatch(r"[A-Za-z0-9.-]+", u.hostname, re.ASCII)
                or (u.port is not None and not 1 <= u.port <= 65535)):
            raise ValueError("url")
        return url
    except (ValueError, TypeError):
        raise DiskMonitorError("invalid_https_endpoint") from None


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args: Any, **kwargs: Any) -> None:
        return None


def validate_receipt(raw: bytes, event: IncomingEvent) -> None:
    try:
        if len(raw) > _MAX_RECEIPT:
            raise ValueError("oversize")
        data = _strict_json(raw)
        if (type(data) is not dict or not _identifier(data.get("alert_id"), 128)
                or data.get("dedup_key") != event.resolved_dedup_key
                or data.get("status") != event.status.value
                or type(data.get("occurrences")) is not int or data["occurrences"] < 1
                or type(data.get("duplicate")) is not bool):
            raise ValueError("receipt")
    except (ValueError, UnicodeError, TypeError):
        raise DiskMonitorError("invalid_acceptance_receipt") from None


class HttpsSubmitter:
    def __init__(self, url: str, api_key: str, *, opener: Any = None) -> None:
        self.url = validate_endpoint(url)
        if (not isinstance(api_key, str) or not 1 <= len(api_key) <= 4096
                or any(ord(c) <= 32 or ord(c) >= 127 for c in api_key)):
            raise DiskMonitorError("missing_or_invalid_api_key")
        self._key = api_key
        try:
            self._opener = opener if opener is not None else urllib.request.build_opener(
                urllib.request.ProxyHandler({}), _NoRedirect(),
                urllib.request.HTTPSHandler(context=ssl.create_default_context()),
            )
        except Exception:  # noqa: BLE001 - TLS configuration errors may include private paths
            raise DiskMonitorError("https_transport_unavailable") from None

    def __call__(self, event: IncomingEvent) -> None:
        request = urllib.request.Request(  # noqa: S310 - exact HTTPS URL validated above
            self.url, method="POST", data=event.model_dump_json().encode("utf-8"),
            headers={"Content-Type": "application/json", "Accept": "application/json",
                     "X-API-Key": self._key},
        )
        try:
            with self._opener.open(request, timeout=8.0) as response:
                if (response.status != 202 or
                        response.headers.get_content_type() != "application/json"):
                    raise DiskMonitorError("unconfirmed_http_acceptance")
                validate_receipt(response.read(_MAX_RECEIPT + 1), event)
        except DiskMonitorError:
            raise
        except Exception:  # noqa: BLE001 - do not emit provider body/URL/key; never retry
            raise DiskMonitorError("unconfirmed_http_acceptance") from None


def main(argv: Sequence[str] | None = None, *, env: Mapping[str, str] = os.environ) -> int:
    parser = argparse.ArgumentParser(description="Local disk-space check (preview by default)")
    for key in ("project", "host", "source-instance", "volume", "path"):
        parser.add_argument("--" + key, required=True)
    parser.add_argument("--low-percent", type=int, required=True)
    parser.add_argument("--recovery-percent", type=int, required=True)
    parser.add_argument("--severity", choices=("warning", "critical"), required=True)
    parser.add_argument("--allow-directory", action="store_true",
                        help="Explicitly measure containing filesystem rather than require mount root")
    parser.add_argument("--state", type=Path)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--send", action="store_true")
    mode.add_argument("--reconcile-confirmed", choices=("healthy", "active"),
                      help="Only after verifying pending state on the actual server")
    args = parser.parse_args(argv)
    try:
        config = DiskConfig(args.project, args.host, args.source_instance, args.volume,
                            args.path, args.low_percent, args.recovery_percent,
                            args.severity, not args.allow_directory)
        if not args.send and not args.reconcile_confirmed:
            sample = probe(config)
            phase = desired_phase(config, sample, "healthy")
            event = build_event(config, sample, phase) if phase == "active" else None
            print(json.dumps({"mode": "preview", "phase": phase,
                              "free_percent": round(sample.free_percent, 1),
                              "event": event.model_dump(mode="json") if event else None}))
            return 0
        if args.state is None:
            raise DiskMonitorError("private_state_file_required")
        url = validate_endpoint(env.get("ADMIN_ALERT_EVENTS_URL", ""))
        scope = config.scope(url)
        state_file = StateFile(args.state, scope)
        if args.reconcile_confirmed:
            with state_file.locked():
                state_file.reconcile_confirmed(args.reconcile_confirmed)
            print(json.dumps({"mode": "reconciled", "phase": args.reconcile_confirmed,
                              "outcome": "operator_confirmed_only"}))
            return 0
        sender = HttpsSubmitter(url, env.get("ADMIN_ALERT_API_KEY", ""))
        with state_file.locked():
            state = state_file.load()
            if state and state.phase == "pending":
                raise DiskMonitorError("pending_reconciliation_required")
            result = run_cycle(config, probe(config), scope, state, state_file.save, sender)
        print(json.dumps({"mode": "send", **asdict(result)}))
        return 0
    except DiskMonitorError as exc:
        print(str(exc), file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
