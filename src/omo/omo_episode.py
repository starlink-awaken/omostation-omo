"""Task-level Episode decision/bind/status commands.

The episode is the durable execution boundary for a Task or Run.  This module
implements the narrow local ledger surface: create one ``Episode.Decision.v1``,
bind an active ``DelegationMandate`` to it, and read the resulting episode back.
All writes go through :class:`EventLedgerSurface`; no Task/Run files are mutated.
"""

from __future__ import annotations

import hashlib
import json
import re
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from .event_ledger.broker import DuplicateEventError, LedgerError
from .event_ledger.surface import EventLedgerSurface
from .omo_paths import find_omo_dir
from .omo_shared import load_yaml
from .omo_task_schema import VALID_STATUSES, validate_task_file
from .omo_worker_core import _require_admitted_worker, _require_worker_ack_protocol

_DECISION_TYPE = "Episode.Decision.v1"
_BOUND_TYPE = "Episode.Bound.v1"
_ID_RE = re.compile(r"^episode_[A-Za-z0-9_-]{8,}$")
_EXECUTOR_RE = re.compile(r"^agent:[A-Za-z0-9_:.-]+$")
_EVIDENCE_RE = re.compile(r"^[A-Za-z][A-Za-z0-9+.-]*:\S+$")
_SHA256_RE = re.compile(r"^[0-9a-fA-F]{64}$")


class EpisodeError(Exception):
    def __init__(self, reason: str, message: str = "") -> None:
        super().__init__(message or reason)
        self.reason = reason
        self.message = message or reason


def _require(params: dict[str, Any], key: str, label: str | None = None) -> str:
    value = params.get(key)
    if not isinstance(value, str) or not value.strip():
        raise EpisodeError("missing_field", f"{label or key} is required")
    return value.strip()


def _optional(params: dict[str, Any], key: str) -> str | None:
    value = params.get(key)
    if value is None:
        return None
    if not isinstance(value, str) or not value.strip():
        raise EpisodeError("invalid_field", f"{key} must be a nonempty string or null")
    return value.strip()


def _compute_episode_id(task_id: str, run_id: str | None, request_id: str) -> str:
    raw = "\x1f".join((task_id, run_id or "", request_id))
    return "episode_task_" + hashlib.sha256(raw.encode("utf-8")).hexdigest()[:20]


def _validate_episode_id(value: str) -> str:
    if not _ID_RE.fullmatch(value):
        raise EpisodeError("invalid_episode_id", "episode id must match episode_ + 8+ alnum/_/- characters")
    return value


def _validate_identity_fields(
    *,
    principal_id: str,
    role_context_id: str,
    responsibility_id: str,
    executor_id: str,
) -> None:
    if not principal_id.startswith("principal:"):
        raise EpisodeError("invalid_principal_id", "principal-id must start with principal:")
    if not role_context_id.startswith("role:"):
        raise EpisodeError("invalid_role_context_id", "role-context-id must start with role:")
    if not responsibility_id.startswith("responsibility:"):
        raise EpisodeError("invalid_responsibility_id", "responsibility-id must start with responsibility:")
    if not _EXECUTOR_RE.fullmatch(executor_id):
        raise EpisodeError("invalid_executor_id", "executor-id must match agent:<local-agent-id>")


def _worker_agent_id(worker: dict[str, Any]) -> str:
    explicit = worker.get("executor_id") or worker.get("agent_id")
    if isinstance(explicit, str) and explicit.strip():
        return explicit.strip()
    return f"agent:{worker.get('id')}"


def _load_worker_registry(omo_dir: Path) -> dict[str, Any]:
    registry_path = omo_dir / "_truth" / "registry" / "workers.yaml"
    if not registry_path.is_file():
        raise EpisodeError("worker_registry_missing", f"worker registry not found: {registry_path}")
    try:
        registry = load_yaml(registry_path)
    except Exception as exc:
        raise EpisodeError("worker_registry_invalid", f"cannot parse worker registry: {registry_path}: {exc}") from exc
    if not isinstance(registry, dict):
        raise EpisodeError("worker_registry_invalid", f"worker registry must be a mapping: {registry_path}")
    return registry


def _validate_worker_provenance(worker: dict[str, Any]) -> dict[str, str]:
    provenance = worker.get("provenance")
    if not isinstance(provenance, dict):
        raise EpisodeError("worker_provenance_missing", f"worker {worker.get('id')} is missing provenance")
    missing = [
        key
        for key in ("approved_by", "approval_ref", "artifact_sha256")
        if not isinstance(provenance.get(key), str) or not provenance[key].strip()
    ]
    if missing:
        raise EpisodeError(
            "worker_provenance_missing",
            f"worker {worker.get('id')} provenance missing fields: {', '.join(missing)}",
        )
    approved_by = provenance["approved_by"].strip()
    approval_ref = provenance["approval_ref"].strip()
    artifact_sha256 = provenance["artifact_sha256"].strip()
    if not approved_by.startswith("principal:"):
        raise EpisodeError("worker_provenance_invalid", "worker provenance approved_by must start with principal:")
    if not _SHA256_RE.fullmatch(artifact_sha256):
        raise EpisodeError("worker_provenance_invalid", "worker provenance artifact_sha256 must be 64 hex chars")
    return {
        "approved_by": approved_by,
        "approval_ref": approval_ref,
        "artifact_sha256": artifact_sha256,
    }


def _validate_worker_mapping(
    params: dict[str, Any],
    omo_dir: Path,
) -> dict[str, Any]:
    backend_label = params.get("backend_label")
    worker_id = params.get("worker_id")
    transport = params.get("transport") or "cli_prompt"
    result: dict[str, Any] = {
        "worker_id": worker_id,
        "agent_id": None,
        "provenance": None,
        "registry": None,
    }

    if backend_label not in {"pi", "oh-my-pi"} and not worker_id:
        return result

    registry = _load_worker_registry(omo_dir)
    result["registry"] = registry
    workers = [candidate for candidate in registry.get("workers", []) if isinstance(candidate, dict)]

    if worker_id:
        worker = next((candidate for candidate in workers if candidate.get("id") == worker_id), None)
        if worker is None:
            raise EpisodeError("not_registered", f"worker_id={worker_id} reason=not_registered")
        if backend_label in {"pi", "oh-my-pi"}:
            labels = worker.get("frontend_labels")
            if not isinstance(labels, list) or backend_label not in labels:
                raise EpisodeError(
                    "executor_mapping_missing",
                    f"worker {worker_id} does not carry frontend label {backend_label!r}",
                )
    else:
        candidates = [
            candidate
            for candidate in workers
            if candidate.get("enabled") is True
            and candidate.get("admission_state") == "admitted"
            and isinstance(candidate.get("frontend_labels"), list)
            and backend_label in candidate.get("frontend_labels", [])
        ]
        if len(candidates) != 1:
            raise EpisodeError(
                "executor_mapping_missing",
                f"frontend label {backend_label!r} must resolve to exactly one admitted worker; found {len(candidates)}",
            )
        worker = candidates[0]
        worker_id = worker.get("id")
        if not isinstance(worker_id, str) or not worker_id:
            raise EpisodeError("worker_registry_invalid", "mapped worker has no id")
        result["worker_id"] = worker_id

    try:
        _require_admitted_worker(registry, worker_id, transport)
        _require_worker_ack_protocol(registry, worker_id, transport)
    except ValueError as exc:
        # omo_worker_core raises: "worker admission denied: worker_id=... reason=<reason> ..."
        match = re.search(r"reason=([a-z_]+)", str(exc))
        reason = match.group(1) if match else "worker_admission_denied"
        raise EpisodeError(reason, str(exc)) from exc

    result["provenance"] = _validate_worker_provenance(worker)
    result["agent_id"] = _worker_agent_id(worker)
    return result


def _scan_governance_runs(
    omo_dir: Path,
    *,
    task_id: str,
    executor_id: str,
    registry: dict[str, Any] | None,
) -> None:
    runs_dir = omo_dir / "workers" / "runs"
    if not runs_dir.is_dir():
        return
    workers = [
        candidate
        for candidate in (registry or {}).get("workers", [])
        if isinstance(candidate, dict)
    ]
    for path in sorted(runs_dir.glob("*-dispatch.yaml")):
        try:
            doc = load_yaml(path)
        except Exception as exc:
            raise EpisodeError("governance_scan_error", f"cannot parse governance run file {path}: {exc}") from exc
        if not isinstance(doc, dict):
            raise EpisodeError("governance_scan_error", f"governance run file is not a mapping: {path}")
        if doc.get("task_id") != task_id:
            continue
        if str(doc.get("dispatch_state") or "").strip() != "active":
            continue
        claimed_worker = doc.get("worker_id")
        if not isinstance(claimed_worker, str) or not claimed_worker.strip():
            raise EpisodeError("governance_scan_error", f"active dispatch lacks worker_id: {path}")
        mapped = next((worker for worker in workers if worker.get("id") == claimed_worker), None)
        if mapped is None:
            raise EpisodeError("governance_scan_error", f"cannot map active claim worker {claimed_worker!r} to agent")
        claimed_agent = _worker_agent_id(mapped)
        if claimed_agent != executor_id:
            raise EpisodeError(
                "governance_run_conflict",
                f"task {task_id} has active claim {claimed_worker} ({claimed_agent}), not {executor_id}",
            )


def _decision_events(events: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [event for event in events if event.get("event_type") == _DECISION_TYPE]


def _bound_events(events: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [event for event in events if event.get("event_type") == _BOUND_TYPE]


def _decision_matches(
    event: dict[str, Any],
    *,
    task_id: str,
    run_id: str | None,
    request_id: str,
    principal_id: str,
    role_context_id: str,
    responsibility_id: str,
    executor_id: str,
    backend_label: str | None,
    worker_id: str | None,
    provenance: dict[str, Any],
) -> bool:
    payload = _event_payload(event)
    return (
        payload.get("task_id") == task_id
        and payload.get("run_id") == run_id
        and payload.get("request_id") == request_id
        and payload.get("principal_id") == principal_id
        and payload.get("role_context_id") == role_context_id
        and payload.get("responsibility_id") == responsibility_id
        and payload.get("executor_id") == executor_id
        and payload.get("backend_label") == backend_label
        and payload.get("worker_id") == worker_id
        and payload.get("provenance") == provenance
    )


def _read_episode(surface: EventLedgerSurface, episode_id: str) -> list[dict[str, Any]]:
    return surface.read(episode_id=episode_id).events


def _event_payload(event: dict[str, Any]) -> dict[str, Any]:
    """Decode the stored payload_json column into a dict (events store JSON, not dicts)."""
    raw = event.get("payload_json")
    if not raw:
        return {}
    try:
        value = json.loads(str(raw))
    except (TypeError, ValueError):
        return {}
    return value if isinstance(value, dict) else {}


def _cmd_episode_create(surface: EventLedgerSurface, params: dict[str, Any], is_json: bool) -> int:
    from .omo_ledger import _emit_error, _emit_receipt

    try:
        omo_dir = Path(params.get("omo_dir") or find_omo_dir(Path.cwd()))
        task_id = _require(params, "task_id")
        principal_id = _require(params, "principal_id")
        role_context_id = _require(params, "role_context_id")
        responsibility_id = _require(params, "responsibility_id")
        executor_id = _require(params, "executor_id")
        request_id = _require(params, "request_id")
        run_id = _optional(params, "run_id")
        backend_label = _optional(params, "backend_label")
        worker_id = _optional(params, "worker_id")
        implementer_id = _optional(params, "implementer_id") or executor_id
        source_ref = _optional(params, "source_ref") or f"task:{task_id}"
        purpose = params.get("purpose") or "Task-level Episode"

        _validate_identity_fields(
            principal_id=principal_id,
            role_context_id=role_context_id,
            responsibility_id=responsibility_id,
            executor_id=executor_id,
        )
        mapping = _validate_worker_mapping(params, omo_dir)
        worker_id = mapping.get("worker_id") or worker_id
        if mapping.get("agent_id") and executor_id != mapping["agent_id"]:
            raise EpisodeError(
                "executor_mapping_missing",
                f"executor-id {executor_id!r} does not match mapped worker agent {mapping['agent_id']!r}",
            )
        decision_provenance = {"implementer_id": implementer_id, "source_ref": source_ref}

        task_path = omo_dir / "tasks" / "active" / f"{task_id}.yaml"
        if not task_path.is_file():
            raise EpisodeError("task_not_found", f"active task not found: {task_path}")
        errors = validate_task_file(task_path)
        if errors:
            raise EpisodeError("task_invalid", "; ".join(errors))
        task = load_yaml(task_path)
        status = task.get("status")
        if status not in VALID_STATUSES:
            raise EpisodeError("task_invalid", f"unknown task status: {status!r}")
        if status == "candidate":
            raise EpisodeError("task_not_executable", "candidate tasks must be promoted to pending before episode creation")

        episode_id = _validate_episode_id(params.get("episode_id") or _compute_episode_id(task_id, run_id, request_id))

        events = _read_episode(surface, episode_id)
        decisions = _decision_events(events)
        if decisions:
            if len(decisions) != 1:
                raise EpisodeError("episode_inconsistent", f"expected 1 Episode.Decision.v1, found {len(decisions)}")
            if not _decision_matches(
                decisions[0],
                task_id=task_id,
                run_id=run_id,
                request_id=request_id,
                principal_id=principal_id,
                role_context_id=role_context_id,
                responsibility_id=responsibility_id,
                executor_id=executor_id,
                backend_label=backend_label,
                worker_id=worker_id,
                provenance=decision_provenance,
            ):
                raise EpisodeError("episode_decision_conflict", "episode id already exists with a different decision")
            _emit_receipt(
                {
                    "ok": True,
                    "episode_id": episode_id,
                    "decision_sequence": decisions[0]["sequence"],
                    "decision_event_id": decisions[0]["event_id"],
                    "idempotent": True,
                    "db_path": str(surface.db_path),
                },
                is_json,
                False,
            )
            return 0

        if _bound_events(events):
            raise EpisodeError("episode_inconsistent", "episode has a binding but no Episode.Decision.v1")

        _scan_governance_runs(
            omo_dir,
            task_id=task_id,
            executor_id=executor_id,
            registry=mapping.get("registry"),
        )

        occurred_at = datetime.now(UTC).isoformat()
        payload = {
            "episode_id": episode_id,
            "task_id": task_id,
            "run_id": run_id,
            "request_id": request_id,
            "principal_id": principal_id,
            "role_context_id": role_context_id,
            "responsibility_id": responsibility_id,
            "executor_id": executor_id,
            "backend_label": backend_label,
            "worker_id": worker_id,
            "provenance": decision_provenance,
            "purpose": purpose,
            "created_at": occurred_at,
            "schema": "omo-episode-decision/v1",
        }
        result = surface.append(
            event_type=_DECISION_TYPE,
            producer="omo-ledger-episode",
            principal_id="omo-governance",
            space_id="default",
            payload=payload,
            episode_id=episode_id,
            role_context_id=role_context_id,
            responsibility_id=responsibility_id,
            occurred_at=occurred_at,
        )
        _emit_receipt(
            {
                "ok": True,
                "episode_id": episode_id,
                "sequence": result.sequence,
                "event_id": result.event_id,
                "idempotent": False,
                "db_path": str(surface.db_path),
            },
            is_json,
            False,
        )
        return 0
    except EpisodeError as exc:
        _emit_error({"ok": False, "error": exc.message, "reason": exc.reason}, is_agora=False, is_json=is_json)
        return 1
    except DuplicateEventError as exc:
        _emit_error({"ok": False, "error": str(exc), "reason": "duplicate_event"}, is_agora=False, is_json=is_json)
        return 1
    except (LedgerError, OSError) as exc:
        _emit_error({"ok": False, "error": str(exc), "reason": "ledger_error"}, is_agora=False, is_json=is_json)
        return 1


def _cmd_episode_bind(surface: EventLedgerSurface, params: dict[str, Any], is_json: bool) -> int:
    from .omo_ledger import _emit_error, _emit_receipt
    from .sovereignty import MandateError, MandateManager

    try:
        episode_id = _validate_episode_id(_require(params, "episode_id"))
        mandate_id = _require(params, "mandate_id")
        principal_id = _require(params, "principal_id")

        events = _read_episode(surface, episode_id)
        decisions = _decision_events(events)
        if len(decisions) == 0:
            raise EpisodeError("episode_not_found", f"no Episode.Decision.v1 for episode: {episode_id}")
        if len(decisions) != 1:
            raise EpisodeError("episode_inconsistent", f"expected 1 Episode.Decision.v1, found {len(decisions)}")
        decision = decisions[0]

        manager = MandateManager(surface.broker)
        mandate = manager.get(mandate_id, principal_id)
        if mandate is None:
            raise EpisodeError("mandate_not_found", f"mandate not found for principal: {mandate_id}")
        if mandate.status != "active":
            raise EpisodeError("mandate_not_active", f"mandate {mandate_id} is {mandate.status}")
        if mandate.episode_id != episode_id:
            raise EpisodeError("mandate_episode_mismatch", "mandate episode_id does not match")

        payload = _event_payload(decision)
        if (
            payload.get("executor_id") != mandate.executor_id
            or payload.get("role_context_id") != mandate.role_context_id
            or payload.get("responsibility_id") != mandate.responsibility_id
        ):
            raise EpisodeError("episode_mandate_mismatch", "mandate identity does not match episode decision")

        binds = _bound_events(events)
        if binds:
            existing = binds[0]
            existing_payload = _event_payload(existing)
            if existing_payload.get("mandate_id") == mandate_id:
                _emit_receipt(
                    {
                        "ok": True,
                        "episode_id": episode_id,
                        "mandate_id": mandate_id,
                        "sequence": existing["sequence"],
                        "event_id": existing["event_id"],
                        "idempotent": True,
                        "db_path": str(surface.db_path),
                    },
                    is_json,
                    False,
                )
                return 0
            raise EpisodeError("episode_already_bound", f"episode already bound by {existing_payload.get('mandate_id')}")

        now = datetime.now(UTC)
        expires_at = mandate.expires_at
        if isinstance(expires_at, str):
            expires_at = datetime.fromisoformat(expires_at.replace("Z", "+00:00"))
        if expires_at.tzinfo is None:
            expires_at = expires_at.replace(tzinfo=UTC)
        if now >= expires_at:
            raise EpisodeError("mandate_expired", f"mandate {mandate_id} expired at {mandate.expires_at}")

        result = surface.append(
            event_type=_BOUND_TYPE,
            producer="omo-ledger-episode",
            principal_id="omo-governance",
            space_id="default",
            payload={
                "episode_id": episode_id,
                "mandate_id": mandate_id,
                "principal_id": principal_id,
                "executor_id": mandate.executor_id,
                "role_context_id": mandate.role_context_id,
                "responsibility_id": mandate.responsibility_id,
                "decision_sequence": decision["sequence"],
                "decision_event_id": decision["event_id"],
                "bound_at": now.isoformat(),
                "schema": "omo-episode-bound/v1",
            },
            episode_id=episode_id,
            mandate_id=mandate_id,
            causation_id=decision["event_id"],
            occurred_at=now.isoformat(),
        )
        _emit_receipt(
            {
                "ok": True,
                "episode_id": episode_id,
                "mandate_id": mandate_id,
                "sequence": result.sequence,
                "event_id": result.event_id,
                "idempotent": False,
                "db_path": str(surface.db_path),
            },
            is_json,
            False,
        )
        return 0
    except EpisodeError as exc:
        _emit_error({"ok": False, "error": exc.message, "reason": exc.reason}, is_agora=False, is_json=is_json)
        return 1
    except MandateError as exc:
        _emit_error({"ok": False, "error": exc.message, "reason": exc.reason}, is_agora=False, is_json=is_json)
        return 1
    except DuplicateEventError as exc:
        _emit_error({"ok": False, "error": str(exc), "reason": "duplicate_event"}, is_agora=False, is_json=is_json)
        return 1
    except (LedgerError, OSError) as exc:
        _emit_error({"ok": False, "error": str(exc), "reason": "ledger_error"}, is_agora=False, is_json=is_json)
        return 1


def _cmd_episode_status(surface: EventLedgerSurface, params: dict[str, Any], is_json: bool) -> int:
    from .omo_ledger import _emit_error, _emit_receipt

    try:
        episode_id = _validate_episode_id(_require(params, "episode_id"))
        events = _read_episode(surface, episode_id)
        decisions = _decision_events(events)
        if len(decisions) == 0:
            raise EpisodeError("episode_not_found", f"no Episode.Decision.v1 for episode: {episode_id}")
        if len(decisions) != 1:
            raise EpisodeError("episode_inconsistent", f"expected 1 Episode.Decision.v1, found {len(decisions)}")
        decision = decisions[0]
        binds = _bound_events(events)
        verify = surface.verify()
        if not verify.ok:
            _emit_error(
                {
                    "ok": False,
                    "error": verify.error or "ledger chain verification failed",
                    "reason": "ledger_chain_invalid",
                    "first_bad_sequence": verify.first_bad_sequence,
                    "db_path": str(surface.db_path),
                },
                is_agora=False,
                is_json=is_json,
            )
            return 1
        receipt = {
            "ok": True,
            "episode_id": episode_id,
            "decision_sequence": decision["sequence"],
            "decision_event_id": decision["event_id"],
            "decision_payload": _event_payload(decision),
            "bindings": [
                {
                    "sequence": binding["sequence"],
                    "event_id": binding["event_id"],
                    "mandate_id": _event_payload(binding).get("mandate_id"),
                }
                for binding in binds
            ],
            "last_sequence": max([event["sequence"] for event in events]),
            "chain_ok": True,
            "db_path": str(surface.db_path),
        }
        if params.get("verify"):
            decision_payload = _event_payload(decision)
            provenance = decision_payload.get("provenance")
            implementer_id = (
                provenance.get("implementer_id")
                if isinstance(provenance, dict)
                else None
            )
            verifier_id = params.get("verifier_id")
            evidence_refs = params.get("evidence_ref") or params.get("evidence_refs") or []
            if isinstance(evidence_refs, str):
                evidence_refs = [evidence_refs]
            if not isinstance(verifier_id, str) or not verifier_id.strip():
                raise EpisodeError("verification_rejected", "verifier-id is required for verification")
            if not isinstance(implementer_id, str) or not implementer_id.strip():
                raise EpisodeError("verification_rejected", "episode decision has no implementer_id provenance")
            if verifier_id.strip() == implementer_id.strip():
                raise EpisodeError("verification_rejected", "verifier-id must differ from implementer-id")
            if not isinstance(evidence_refs, list) or not evidence_refs:
                raise EpisodeError("verification_rejected", "evidence-ref is required for verification")
            normalized_refs: list[str] = []
            for ref in evidence_refs:
                if not isinstance(ref, str) or not _EVIDENCE_RE.fullmatch(ref.strip()):
                    raise EpisodeError("verification_rejected", f"unparseable evidence-ref: {ref!r}")
                normalized_refs.append(ref.strip())
            receipt.update(
                {
                    "verified": True,
                    "verifier_id": verifier_id.strip(),
                    "implementer_id": implementer_id.strip(),
                    "evidence_refs": normalized_refs,
                }
            )
        _emit_receipt(receipt, is_json, False)
        return 0
    except EpisodeError as exc:
        _emit_error({"ok": False, "error": exc.message, "reason": exc.reason}, is_agora=False, is_json=is_json)
        return 1
    except (LedgerError, OSError) as exc:
        _emit_error({"ok": False, "error": str(exc), "reason": "ledger_error"}, is_agora=False, is_json=is_json)
        return 1
