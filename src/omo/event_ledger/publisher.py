"""Canonical, lease-based publisher for the Event Ledger outbox."""

from __future__ import annotations

import hashlib
import json
import os
import sys
from argparse import ArgumentParser
from dataclasses import asdict, dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, Callable

from .broker import (
    OUTBOX_FAILED,
    OUTBOX_PENDING,
    OUTBOX_SENT,
    OUTBOX_UNCERTAIN,
    LedgerBroker,
)

PublishFn = Callable[[str, dict[str, Any], str], str]
_BACKOFF_SECONDS = (5, 30, 120, 600)
_LEASE_SECONDS = 30
_PERSISTENT_BUS_ROOT_ENV = "OMO_PERSISTENT_BUS_ROOT"
_PERSISTENT_BUS_SCHEMA_ROOT = "runtime/omo"


@dataclass(frozen=True)
class PublishResult:
    event_id: str
    destination: str
    state: str
    attempts: int
    receipt_id: str | None
    next_attempt_at: str
    error_class: str | None


class PublishUncertainError(RuntimeError):
    """The transport outcome is unknown; the row must not become sent."""


def _parse_time(value: str) -> datetime:
    return datetime.fromisoformat(value.replace("Z", "+00:00")).astimezone(UTC)


def _format_time(value: datetime) -> str:
    return value.astimezone(UTC).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def _backoff_time(now: str, attempts: int) -> str:
    index = min(max(attempts - 1, 0), len(_BACKOFF_SECONDS) - 1)
    return _format_time(_parse_time(now) + timedelta(seconds=_BACKOFF_SECONDS[index]))


def _failure_receipt(event_id: str, destination: str, attempts: int) -> str:
    value = f"{event_id}\0{destination}\0{attempts}".encode()
    return "failure:" + hashlib.sha256(value).hexdigest()


def _result(row: dict[str, Any]) -> PublishResult:
    return PublishResult(
        event_id=str(row["event_id"]),
        destination=str(row["destination"]),
        state=str(row["state"]),
        attempts=int(row["attempts"]),
        receipt_id=row.get("receipt_id"),
        next_attempt_at=str(row["next_attempt_at"]),
        error_class=row.get("error_class"),
    )


def _sent_replays(broker: LedgerBroker, destination: str, limit: int) -> list[PublishResult]:
    rows = [
        row
        for row in broker.outbox_entries()
        if row.get("destination") == destination and row.get("state") == OUTBOX_SENT
    ]
    return [_result(row) for row in rows[:limit]]


def publish_due(
    broker: LedgerBroker,
    destination: str,
    publish: PublishFn,
    *,
    worker_id: str,
    now: str,
    limit: int = 100,
) -> list[PublishResult]:
    """Lease and publish due rows, preserving uncertain outcomes conservatively."""
    lease_expires_at = _format_time(_parse_time(now) + timedelta(seconds=_LEASE_SECONDS))
    claimed = broker.outbox_claim_due(
        destination,
        worker_id=worker_id,
        now=now,
        lease_expires_at=lease_expires_at,
        limit=limit,
    )
    if not claimed:
        return _sent_replays(broker, destination, limit)

    results: list[PublishResult] = []
    for row in claimed:
        event_id = str(row["event_id"])
        attempts = int(row["attempts"]) + 1
        try:
            payload = broker.outbox_event_payload(event_id)
            receipt_id = publish(event_id, payload, destination)
            if not isinstance(receipt_id, str) or not receipt_id.strip():
                raise ValueError("publisher returned an empty receipt")
            finalized = broker.outbox_finalize(
                event_id,
                destination,
                worker_id=worker_id,
                state=OUTBOX_SENT,
                attempts=attempts,
                next_attempt_at=now,
                receipt_id=receipt_id,
            )
        except (TimeoutError, ConnectionError, ConnectionResetError, PublishUncertainError) as exc:
            finalized = broker.outbox_finalize(
                event_id,
                destination,
                worker_id=worker_id,
                state=OUTBOX_UNCERTAIN,
                attempts=attempts,
                next_attempt_at=_backoff_time(now, attempts),
                error_class=type(exc).__name__,
            )
        except Exception as exc:
            deterministic_state = OUTBOX_FAILED if attempts >= len(_BACKOFF_SECONDS) + 1 else OUTBOX_PENDING
            finalized = broker.outbox_finalize(
                event_id,
                destination,
                worker_id=worker_id,
                state=deterministic_state,
                attempts=attempts,
                next_attempt_at=now if deterministic_state == OUTBOX_FAILED else _backoff_time(now, attempts),
                receipt_id=_failure_receipt(event_id, destination, attempts)
                if deterministic_state == OUTBOX_FAILED
                else None,
                error_class=type(exc).__name__,
            )
        results.append(_result(finalized))
    return results


def _build_envelope(
    event_id: str,
    payload: dict[str, Any],
    destination: str,
    *,
    envelope_id: str | None = None,
) -> Any:
    from bus_foundation.envelope import OmniEnvelope, OmniPlane

    kwargs: dict[str, Any] = {
        "plane": OmniPlane.EVENT,
        "topic": destination,
        "source_uri": "bos://event-ledger/outbox",
        "trace_id": event_id,
        "payload": {"event_id": event_id, "payload": payload},
    }
    if envelope_id is not None:
        kwargs["id"] = envelope_id
    return OmniEnvelope(
        **kwargs,
    )


def _persistent_bus_allowed_root() -> Path:
    """Return the resolved runtime root permitted for persistent bus state."""
    configured_root = os.environ.get(_PERSISTENT_BUS_ROOT_ENV, "").strip()
    if configured_root:
        root = Path(configured_root).expanduser()
        if not root.is_absolute():
            raise PublishUncertainError(f"{_PERSISTENT_BUS_ROOT_ENV} must be an absolute path")
        return root.resolve(strict=False)

    from ..omo_paths import state_root

    return (state_root() / _PERSISTENT_BUS_SCHEMA_ROOT).resolve(strict=False)


def resolve_persistent_bus_db(value: str | Path) -> Path:
    """Resolve a persistent bus DB and enforce the runtime directory boundary."""
    raw = Path(value).expanduser()
    if not raw.is_absolute():
        raise PublishUncertainError("persistent bus DB path must be absolute")
    resolved = raw.resolve(strict=False)
    root = _persistent_bus_allowed_root()
    try:
        resolved.relative_to(root)
    except ValueError as exc:
        raise PublishUncertainError(f"persistent bus DB must be below allowed runtime root: {root}") from exc
    return resolved


def publish_to_persistent_bus(event_id: str, payload: dict[str, Any], destination: str) -> str:
    """Publish one event to an explicitly configured durable bus SQLite file.

    Persistent transport is opt-in so the historical in-process eventbus
    remains the default.  The database path is mandatory to prevent an
    accidental fallback to a process-local or implicit production location.
    """
    db_value = os.environ.get("OMO_PERSISTENT_BUS_DB", "").strip()
    if not db_value:
        raise PublishUncertainError("persistent transport requires OMO_PERSISTENT_BUS_DB to be set")
    from bus_foundation.backends.persistent_bus import PersistentBusBackend

    backend = PersistentBusBackend(db_path=resolve_persistent_bus_db(db_value))
    try:
        receipt = backend.publish(_build_envelope(event_id, payload, destination, envelope_id=event_id))
    finally:
        backend.close()
    if not isinstance(receipt, str) or not receipt.strip():
        raise PublishUncertainError("persistent bus returned no durable event id")
    return receipt


def publish_to_bus(event_id: str, payload: dict[str, Any], destination: str) -> str:
    """Publish through the selected Bus Foundation transport.

    ``eventbus`` keeps the legacy in-process behavior.  ``persistent`` is an
    explicit opt-in and requires ``OMO_PERSISTENT_BUS_DB``.
    """
    transport = os.environ.get("OMO_EVENT_TRANSPORT", "eventbus").strip().lower()
    if transport == "persistent":
        return publish_to_persistent_bus(event_id, payload, destination)
    if transport != "eventbus":
        raise PublishUncertainError(f"unsupported OMO_EVENT_TRANSPORT: {transport!r}")

    from bus_foundation import publish

    receipt = publish(_build_envelope(event_id, payload, destination))
    if not isinstance(receipt, str) or not receipt.strip():
        raise PublishUncertainError("bus returned no durable event id")
    return receipt


def run_once(
    broker: LedgerBroker,
    destination: str,
    publish: PublishFn = publish_to_bus,
    *,
    worker_id: str,
    now: str,
    limit: int = 100,
) -> list[PublishResult]:
    """Run one production publisher tick through the canonical publisher."""
    return publish_due(
        broker,
        destination,
        publish,
        worker_id=worker_id,
        now=now,
        limit=limit,
    )


def main(argv: list[str] | None = None) -> int:
    parser = ArgumentParser(description="Publish due Event Ledger outbox rows")
    parser.add_argument("--db", required=True, help="Event Ledger SQLite path")
    parser.add_argument("--destination", required=True)
    parser.add_argument("--worker-id", required=True)
    parser.add_argument("--now", default=None)
    parser.add_argument("--limit", type=int, default=100)
    args = parser.parse_args(argv)
    now = args.now or _format_time(datetime.now(UTC))
    with LedgerBroker.connect(args.db) as broker:
        results = run_once(
            broker,
            args.destination,
            worker_id=args.worker_id,
            now=now,
            limit=args.limit,
        )
    print(json.dumps([asdict(result) for result in results], ensure_ascii=False, sort_keys=True))
    return 0 if all(result.state == OUTBOX_SENT for result in results) else 1


if __name__ == "__main__":  # pragma: no cover - exercised by the process canary
    sys.exit(main())


__all__ = [
    "PublishFn",
    "PublishResult",
    "PublishUncertainError",
    "publish_due",
    "publish_to_persistent_bus",
    "resolve_persistent_bus_db",
    "publish_to_bus",
    "run_once",
]
