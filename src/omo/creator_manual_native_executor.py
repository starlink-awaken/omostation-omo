"""Native lifecycle coordinator for the human-gated creator-manual worker.

This module is intentionally small.  It does not invent a Grant, Claim, Run,
or completion receipt.  Those records are produced only by the existing
Workflow Mesh and worker lifecycle primitives after the signed Creator
confirmation, admitted worker, and exact request identity have all passed.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Mapping, Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Callable

import yaml

from .creator_manual_transport import (
    SETTLED_OBSERVED,
    CreatorManualTransport,
    CreatorManualTransportError,
    TransportReceipt,
    TransportRequest,
    _validate_creator_confirmation,
)
from .omo_ingress_paths import _lock_path
from .omo_io import fcntl_lock, write_text_atomic, write_yaml_atomic
from .omo_shared import load_yaml
from .omo_task_schema import validate_task_data
from .omo_worker_core import (
    _require_admitted_worker,
    _require_worker_ack_protocol,
    _require_worker_policy,
)
from .worker_lifecycle import (
    acknowledge_worker,
    new_worker_ack_origin_proof,
    record_step_dispatch,
    record_worker_completion,
)
from .workflow_dispatch import admit_workflow
from .workflow_mesh import WorkflowMeshEventError, WorkflowMeshStore, new_workflow_event


class NativeCreatorManualExecutorError(ValueError):
    """Raised when the native lifecycle cannot be completed safely."""


def _digest(value: Any) -> str:
    payload = json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return "sha256:" + hashlib.sha256(payload.encode("utf-8")).hexdigest()


def _requirements(required_capabilities: Sequence[str]) -> list[str]:
    values = [str(item).strip() for item in required_capabilities if str(item).strip()]
    if not values:
        raise NativeCreatorManualExecutorError("required_capabilities_missing")
    return list(dict.fromkeys(values))


def _transactional_writes(entries: Sequence[tuple[Path, Callable[[], None]]]) -> None:
    """Apply several atomic writers and fail closed if rollback is incomplete."""
    originals = {
        path: path.read_bytes() if path.exists() else None
        for path, _writer in entries
    }
    try:
        for _path, writer in entries:
            writer()
    except Exception as original_error:
        rollback_errors: list[Exception] = []
        for path, original in originals.items():
            try:
                if original is None:
                    path.unlink(missing_ok=True)
                else:
                    path.parent.mkdir(parents=True, exist_ok=True)
                    path.write_bytes(original)
            except Exception as rollback_error:
                rollback_errors.append(rollback_error)
        if rollback_errors:
            detail = "; ".join(str(item) for item in rollback_errors)
            raise NativeCreatorManualExecutorError(
                f"transaction_write_failed:{original_error}; rollback_failed:{detail}"
            ) from original_error
        raise


def _record_failure(
    store: WorkflowMeshStore,
    *,
    workflow_run_id: str,
    trace_id: str,
    worker_id: str,
    step_run_id: str,
    admission_id: str,
    error: str,
) -> None:
    """Close a partial lifecycle, compensating a previously succeeded Mesh run."""
    snapshot = store.snapshot(workflow_run_id)
    state = snapshot.get("state")
    if state in {"failed", "cancelled", "closed"}:
        return
    if state == "succeeded":
        store.append(
            new_workflow_event(
                "CompensationStarted",
                workflow_run_id,
                trace_id=trace_id,
                producer=worker_id,
                idempotency_key=f"{workflow_run_id}:native-compensation-start",
                payload={
                    "step_run_id": step_run_id,
                    "step_name": "execute",
                    "admission_id": admission_id,
                    "reason": error,
                },
            )
        )
        store.append(
            new_workflow_event(
                "WorkflowFailed",
                workflow_run_id,
                trace_id=trace_id,
                producer=worker_id,
                idempotency_key=f"{workflow_run_id}:native-terminal-failure",
                payload={
                    "error": error,
                    "worker_id": worker_id,
                    "step_run_id": step_run_id,
                    "admission_id": admission_id,
                    "terminal_projection": True,
                },
            )
        )
        return
    if state == "running":
        event_type = "StepFailed"
        payload = {
            "step_run_id": step_run_id,
            "step_name": "execute",
            "admission_id": admission_id,
            "error": error,
        }
    else:
        event_type = "WorkflowFailed"
        payload = {
            "error": error,
            "worker_id": worker_id,
            "step_run_id": step_run_id,
            "admission_id": admission_id,
        }
    store.append(
        new_workflow_event(
            event_type,
            workflow_run_id,
            trace_id=trace_id,
            producer=worker_id,
            idempotency_key=f"{workflow_run_id}:native-failure",
            payload=payload,
        )
    )


def _persist_native_task_binding(
    root: Path,
    *,
    omo_dir: str | Path,
    task_id: str,
    worker_id: str,
    dispatch_id: str,
    workflow_run_id: str,
    admission_id: str,
    step_run_id: str,
    now: str | None,
) -> tuple[Path, str]:
    """Persist the native Task -> Grant -> Claim -> Run binding under the OMO lock."""
    omo_path = root / Path(omo_dir)
    task_path = omo_path / "tasks" / "active" / f"{task_id}.yaml"
    run_path = omo_path / "workers" / "runs" / f"{dispatch_id}.yaml"
    timestamp = now or datetime.now(UTC).replace(microsecond=0).isoformat().replace("+00:00", "Z")
    if not task_path.exists():
        raise NativeCreatorManualExecutorError("active_task_missing")
    run_ref = str(run_path.relative_to(root))
    with fcntl_lock(_lock_path(omo_path)):
        task = load_yaml(task_path)
        if task.get("status") not in {"pending", "in_progress"}:
            raise NativeCreatorManualExecutorError("task_not_bindable")
        task["status"] = "in_progress"
        task["assigned_to"] = worker_id
        task["dispatch_id"] = dispatch_id
        task["run_ref"] = run_ref
        task["started_at"] = task.get("started_at") or timestamp
        metadata = task.setdefault("metadata", {})
        if not isinstance(metadata, dict):
            raise NativeCreatorManualExecutorError("task_metadata_invalid")
        metadata["native_binding"] = {
            "backend": "creator-manual",
            "worker_id": worker_id,
            "dispatch_id": dispatch_id,
            "workflow_run_id": workflow_run_id,
            "admission_id": admission_id,
            "step_run_id": step_run_id,
            "bound_at": timestamp,
        }
        errors = validate_task_data(task, group="active")
        if errors:
            raise NativeCreatorManualExecutorError("invalid bound task: " + "; ".join(errors))
        run_payload = {
            "schema": "omo-native-run-binding/v1",
            "task_id": task_id,
            "status": "in_progress",
            "backend": "creator-manual",
            "worker_id": worker_id,
            "dispatch_id": dispatch_id,
            "workflow_run_id": workflow_run_id,
            "admission_id": admission_id,
            "step_run_id": step_run_id,
            "grant_id": admission_id,
            "started_at": timestamp,
            "approval_ref": task.get("approval_ref"),
        }
        _transactional_writes(
            (
                (task_path, lambda: write_yaml_atomic(task_path, task)),
                (run_path, lambda: write_yaml_atomic(run_path, run_payload)),
            )
        )
    return run_path, run_ref


def _finalize_native_task_binding(
    *,
    run_path: Path,
    result: Mapping[str, Any],
    now: str | None,
) -> None:
    """Finalize the durable Run projection after WorkflowSucceeded."""
    if not run_path.exists():
        raise NativeCreatorManualExecutorError("native_run_binding_missing")
    timestamp = now or datetime.now(UTC).replace(microsecond=0).isoformat().replace("+00:00", "Z")
    with fcntl_lock(_lock_path(run_path.parents[2])):
        payload = load_yaml(run_path)
        payload["status"] = "succeeded"
        payload["completed_at"] = timestamp
        payload["result_digest"] = result.get("result_digest")
        worker_done = result.get("worker_done") or {}
        worker_payload = worker_done.get("payload") or {}
        completion_receipt = worker_payload.get("worker_completion_receipt") or {}
        payload["receipt_digest"] = (
            worker_done.get("receipt_digest")
            or completion_receipt.get("receipt_digest")
        )
        payload["snapshot_state"] = result.get("snapshot_state")
        write_yaml_atomic(run_path, payload)


def _record_native_completion_evidence(
    store: WorkflowMeshStore,
    *,
    workflow_run_id: str,
    trace_id: str,
    dispatch_id: str,
    step_run_id: str,
    admission_id: str,
    run_ref: str,
    receipt: TransportReceipt,
    completion: Mapping[str, Any],
) -> None:
    """Project the native receipt as terminal step evidence after success."""
    worker_done = completion.get("payload") or {}
    worker_completion_receipt = worker_done.get("worker_completion_receipt") or {}
    receipt_digest = worker_completion_receipt.get("receipt_digest")
    evidence_id = f"native-completion:{dispatch_id}"
    idempotency_key = f"{workflow_run_id}:native-evidence:{dispatch_id}"
    event = new_workflow_event(
        "EvidenceRecorded",
        workflow_run_id,
        trace_id=trace_id,
        producer="creator-manual",
        idempotency_key=idempotency_key,
        payload={
            "evidence_id": evidence_id,
            "kind": "native-worker-completion",
            "uri": run_ref,
            "sha256": receipt.evidence_digest.removeprefix("sha256:"),
            "evidence_schema": "native-execution-receipt/v1",
            "receipt_id": receipt_digest,
            "result_state": "succeeded",
            "step_run_id": step_run_id,
            "admission_id": admission_id,
        },
    )
    for existing in store.events():
        if existing.get("idempotency_key") != idempotency_key:
            continue
        if (
            existing.get("event_type") != event["event_type"]
            or existing.get("workflow_run_id") != workflow_run_id
            or existing.get("payload") != event["payload"]
        ):
            raise WorkflowMeshEventError("conflicting native completion evidence")
        return
    store.append(event)


def _finalize_native_task_failure(
    *,
    task_path: Path,
    run_path: Path,
    error: str,
    now: str | None,
) -> None:
    """Persist a terminal failed Task and Run after native binding exists."""
    if not task_path.exists() or not run_path.exists():
        raise NativeCreatorManualExecutorError("native_failure_binding_missing")
    timestamp = now or datetime.now(UTC).replace(microsecond=0).isoformat().replace("+00:00", "Z")
    omo_path = task_path.parents[2]
    with fcntl_lock(_lock_path(omo_path)):
        task = load_yaml(task_path)
        task["status"] = "failed"
        task["completed_at"] = timestamp
        metadata = task.setdefault("metadata", {})
        if not isinstance(metadata, dict):
            raise NativeCreatorManualExecutorError("task_metadata_invalid")
        metadata["native_failure"] = {"backend": "creator-manual", "failed_at": timestamp, "error": error}
        errors = validate_task_data(task, group="active")
        if errors:
            raise NativeCreatorManualExecutorError("invalid failed task: " + "; ".join(errors))
        run = load_yaml(run_path)
        run["status"] = "failed"
        run["completed_at"] = timestamp
        run["error"] = error
        _transactional_writes(
            (
                (task_path, lambda: write_yaml_atomic(task_path, task)),
                (run_path, lambda: write_yaml_atomic(run_path, run)),
            )
        )


def _reopen_rolling_task(
    *,
    task_path: Path,
    run_ref: str,
    dispatch_id: str,
    worker_id: str,
    workflow_run_id: str,
    admission_id: str,
    step_run_id: str,
    result_digest: str | None,
    receipt_digest: str | None,
    now: str | None,
) -> None:
    """Keep an ongoing goal task schedulable after one successful observation.

    A rolling task receives a durable Run binding, then returns to ``pending``
    with the observation retained in metadata.  This prevents a one-shot
    completion transition from closing an ongoing goal while preserving the
    exact execution evidence for later reconciliation.
    """
    timestamp = now or datetime.now(UTC).replace(microsecond=0).isoformat().replace("+00:00", "Z")
    omo_path = task_path.parents[2]
    with fcntl_lock(_lock_path(omo_path)):
        task = load_yaml(task_path)
        metadata = task.setdefault("metadata", {})
        if not isinstance(metadata, dict):
            raise NativeCreatorManualExecutorError("task_metadata_invalid")
        observations = metadata.setdefault("native_observations", [])
        if not isinstance(observations, list):
            raise NativeCreatorManualExecutorError("native_observations_invalid")
        observations.append(
            {
                "observed_at": timestamp,
                "worker_id": worker_id,
                "dispatch_id": dispatch_id,
                "workflow_run_id": workflow_run_id,
                "admission_id": admission_id,
                "step_run_id": step_run_id,
                "run_ref": run_ref,
                "result_digest": result_digest,
                "receipt_digest": receipt_digest,
                "status": "succeeded",
            }
        )
        task["status"] = "pending"
        task["assigned_to"] = None
        task["dispatch_id"] = None
        task["run_ref"] = None
        task["started_at"] = None
        task["completed_at"] = None
        metadata["last_native_observation"] = observations[-1]
        errors = validate_task_data(task, group="active")
        if errors:
            raise NativeCreatorManualExecutorError("invalid reopened rolling task: " + "; ".join(errors))
        write_yaml_atomic(task_path, task)


def repair_done_task_binding(
    root: Path,
    *,
    task_id: str,
    evidence_path: str | Path,
    actor: str,
    now: str | None = None,
    omo_dir: str | Path = ".omo",
) -> dict[str, Any]:
    """Repair one historical done-task projection from an immutable success receipt."""
    root = Path(root).resolve()
    omo_path = root / Path(omo_dir)
    task_path = omo_path / "tasks" / "done" / f"{task_id}.yaml"
    evidence_file = Path(evidence_path)
    if not evidence_file.is_absolute():
        evidence_file = root / evidence_file
    if not task_path.exists():
        raise NativeCreatorManualExecutorError("done_task_missing")
    if not evidence_file.exists():
        raise NativeCreatorManualExecutorError("binding_evidence_missing")

    evidence = json.loads(evidence_file.read_text(encoding="utf-8"))
    result = evidence.get("result")
    mesh = evidence.get("mesh_snapshot")
    admission = mesh.get("admission") if isinstance(mesh, Mapping) else None
    claim = result.get("claim") if isinstance(result, Mapping) else None
    approval = evidence.get("approval")
    if not isinstance(result, Mapping) or not isinstance(mesh, Mapping):
        raise NativeCreatorManualExecutorError("binding_evidence_shape_invalid")
    if not isinstance(admission, Mapping) or not isinstance(claim, Mapping):
        raise NativeCreatorManualExecutorError("binding_evidence_binding_missing")
    if not isinstance(approval, Mapping) or approval.get("status") != "granted":
        raise NativeCreatorManualExecutorError("binding_evidence_approval_missing")

    dispatch_id = str(result.get("dispatch_id") or evidence.get("dispatch_id") or "")
    workflow_run_id = str(result.get("workflow_run_id") or mesh.get("workflow_run_id") or "")
    worker_id = str(claim.get("worker_id") or evidence.get("executor") or "")
    admission_id = str(result.get("grant_id") or admission.get("admission_id") or "")
    step_run_ids = admission.get("step_run_ids")
    step_run_id = str(step_run_ids[0]) if isinstance(step_run_ids, list) and step_run_ids else ""
    approval_ref = str(approval.get("approval_ref") or "")
    if not all((dispatch_id, workflow_run_id, worker_id, admission_id, step_run_id, approval_ref)):
        raise NativeCreatorManualExecutorError("binding_evidence_fields_missing")
    if result.get("task_id") != task_id or evidence.get("dispatch_id") != dispatch_id:
        raise NativeCreatorManualExecutorError("binding_evidence_task_mismatch")
    if admission.get("workflow_run_id") != workflow_run_id or admission.get("admission_id") != admission_id:
        raise NativeCreatorManualExecutorError("binding_evidence_admission_mismatch")
    if claim.get("dispatch_id") != dispatch_id or claim.get("worker_id") != worker_id:
        raise NativeCreatorManualExecutorError("binding_evidence_claim_mismatch")
    if result.get("snapshot_state") != "succeeded" or result.get("status") != "succeeded":
        raise NativeCreatorManualExecutorError("binding_evidence_not_successful")

    timestamp = now or datetime.now(UTC).replace(microsecond=0).isoformat().replace("+00:00", "Z")
    run_ref = f"{Path(omo_dir) / 'workers' / 'runs' / f'{dispatch_id}.yaml'}"
    run_path = root / run_ref
    backup_path = omo_path / "backups" / f"{task_id}-native-binding-before-{timestamp.replace(':', '').replace('-', '')}.yaml"
    artifact_path = omo_path / "evidence" / f"{task_id}-native-binding-repair-{timestamp.replace(':', '').replace('-', '')}.json"

    with fcntl_lock(_lock_path(omo_path)):
        original_bytes = task_path.read_bytes()
        original_sha = hashlib.sha256(original_bytes).hexdigest()
        if backup_path.exists() or artifact_path.exists():
            raise NativeCreatorManualExecutorError("binding_repair_artifact_exists")
        task = load_yaml(task_path)
        if task.get("id") != task_id:
            raise NativeCreatorManualExecutorError("done_task_id_mismatch")
        existing_run = load_yaml(run_path) if run_path.exists() else None
        expected_run = {
            "schema": "omo-native-run-binding/v1",
            "task_id": task_id,
            "status": "succeeded",
            "backend": "creator-manual",
            "worker_id": worker_id,
            "dispatch_id": dispatch_id,
            "workflow_run_id": workflow_run_id,
            "admission_id": admission_id,
            "step_run_id": step_run_id,
            "grant_id": admission_id,
            "approval_ref": approval_ref,
            "result_digest": result.get("result_digest"),
            "receipt_digest": (result.get("worker_done") or {}).get("payload", {}).get("worker_completion_receipt", {}).get("receipt_digest"),
            "snapshot_state": result.get("snapshot_state"),
            "completed_at": evidence.get("observed_at"),
        }
        if existing_run is not None:
            for field in ("task_id", "dispatch_id", "workflow_run_id", "admission_id", "step_run_id"):
                if existing_run.get(field) != expected_run[field]:
                    raise NativeCreatorManualExecutorError(f"existing_run_{field}_mismatch")

        repaired = dict(task)
        repaired["assigned_to"] = worker_id
        repaired["dispatch_id"] = dispatch_id
        repaired["run_ref"] = run_ref
        repaired["approval_ref"] = repaired.get("approval_ref") or approval_ref
        metadata = repaired.setdefault("metadata", {})
        if not isinstance(metadata, dict):
            raise NativeCreatorManualExecutorError("task_metadata_invalid")
        metadata["native_binding"] = {
            "backend": "creator-manual",
            "worker_id": worker_id,
            "dispatch_id": dispatch_id,
            "workflow_run_id": workflow_run_id,
            "admission_id": admission_id,
            "step_run_id": step_run_id,
            "bound_at": evidence.get("observed_at") or timestamp,
        }
        metadata["binding_repair"] = {
            "actor": actor,
            "repaired_at": timestamp,
            "evidence_ref": str(evidence_file),
            "original_sha256": original_sha,
        }
        errors = validate_task_data(repaired, group="done")
        if errors:
            raise NativeCreatorManualExecutorError("invalid repaired task: " + "; ".join(errors))

        after_sha = hashlib.sha256(
            yaml.safe_dump(repaired, sort_keys=False, allow_unicode=True).encode("utf-8")
        ).hexdigest()
        artifact = {
            "schema": "omo-native-binding-repair/v1",
            "status": "applied",
            "task_id": task_id,
            "actor": actor,
            "repaired_at": timestamp,
            "task_ref": str(task_path),
            "run_ref": run_ref,
            "evidence_ref": str(evidence_file),
            "backup_ref": str(backup_path),
            "original_task_sha256": original_sha,
            "repaired_task_sha256": after_sha,
            "binding": expected_run,
        }
        _transactional_writes(
            (
                (backup_path, lambda: write_text_atomic(backup_path, original_bytes.decode("utf-8"))),
                (task_path, lambda: write_yaml_atomic(task_path, repaired)),
                *(
                    ((run_path, lambda: write_yaml_atomic(run_path, expected_run)),)
                    if existing_run is None
                    else ()
                ),
                (artifact_path, lambda: write_text_atomic(artifact_path, json.dumps(artifact, ensure_ascii=False, indent=2) + "\n")),
            )
        )
    return {**artifact, "artifact_ref": str(artifact_path)}


def execute_native_creator_manual(
    root: Path,
    *,
    task_id: str,
    backend: str,
    worker_registry: Mapping[str, Any],
    transport_request: TransportRequest,
    creator_confirmation: Mapping[str, Any],
    request_identity: Mapping[str, Any],
    required_capabilities: Sequence[str],
    capability_health: Mapping[str, Any],
    runner,
    now: str | None = None,
    omo_dir: str | Path = ".omo",
    ttl_seconds: int = 900,
    rolling: bool = False,
) -> dict[str, Any]:
    """Run one already-authorized manual action through native OMO lifecycle.

    The confirmation is verified before any mesh or worker lifecycle event is
    appended.  Once admitted, the runner result is bound to the authenticated
    ACK origin and the native ``WorkflowSucceeded`` receipt.
    """
    root = Path(root).resolve()
    if transport_request.task_id != task_id:
        raise NativeCreatorManualExecutorError("task_binding_mismatch")
    exact_identity = request_identity.get("exact_request_identity")
    dispatch_id = str(request_identity.get("dispatch_id") or (exact_identity or {}).get("dispatch_id") or "")
    if not dispatch_id or transport_request.dispatch_id != dispatch_id:
        raise NativeCreatorManualExecutorError("dispatch_binding_mismatch")
    if not isinstance(exact_identity, Mapping):
        raise NativeCreatorManualExecutorError("exact_request_identity_missing")
    workflow_run_id = str(exact_identity.get("workflow_run_id") or "")
    if not workflow_run_id or exact_identity.get("dispatch_id") != dispatch_id:
        raise NativeCreatorManualExecutorError("workflow_run_binding_mismatch")

    transport = CreatorManualTransport(transport_request)
    try:
        _validate_creator_confirmation(
            transport_request,
            creator_confirmation,
            root=root,
            now=transport._now(),
        )
    except CreatorManualTransportError as exc:
        raise NativeCreatorManualExecutorError(str(exc)) from exc

    required = _requirements(required_capabilities)
    registry = dict(worker_registry)
    worker = _require_admitted_worker(registry, transport_request.worker_id, "acp_stdio")
    _require_worker_ack_protocol(registry, transport_request.worker_id, "acp_stdio")
    task_path = root / Path(omo_dir) / "tasks" / "active" / f"{task_id}.yaml"
    if not task_path.exists():
        raise NativeCreatorManualExecutorError("active_task_missing")
    task = load_yaml(task_path)
    _require_worker_policy(
        registry,
        worker,
        task,
        allowed_write_paths=list(transport_request.allowed_write_paths),
        workflow_packet=None,
    )

    packet = admit_workflow(
        root,
        task_id=task_id,
        backend=backend,
        required_capabilities=required,
        capability_health=dict(capability_health),
        workflow_run_id=workflow_run_id,
        request_identity=dict(request_identity),
        ttl_seconds=ttl_seconds,
        now=now,
        omo_dir=omo_dir,
    )
    grant = packet.get("admission")
    if not isinstance(grant, Mapping):
        raise NativeCreatorManualExecutorError("native_grant_missing")
    admission_id = str(grant.get("admission_id") or "")
    step_run_ids = grant.get("step_run_ids")
    step_run_id = str(step_run_ids[0]) if isinstance(step_run_ids, list) and step_run_ids else ""
    if not admission_id or not step_run_id:
        raise NativeCreatorManualExecutorError("native_step_binding_missing")
    instruction = request_identity.get("instruction_binding")
    if not isinstance(instruction, Mapping):
        raise NativeCreatorManualExecutorError("instruction_binding_missing")
    run_path, run_ref = _persist_native_task_binding(
        root,
        omo_dir=omo_dir,
        task_id=task_id,
        worker_id=transport_request.worker_id,
        dispatch_id=dispatch_id,
        workflow_run_id=workflow_run_id,
        admission_id=admission_id,
        step_run_id=step_run_id,
        now=now,
    )

    def persist_binding_failure(error: str) -> str:
        try:
            _finalize_native_task_failure(
                task_path=task_path,
                run_path=run_path,
                error=error,
                now=now,
            )
        except Exception as exc:
            return f"{error}; binding_finalize:{exc}"
        return error

    origin_proof = new_worker_ack_origin_proof()
    store = WorkflowMeshStore(root / Path(omo_dir))
    trace_id = str(packet.get("trace_id") or workflow_run_id)
    try:
        record_step_dispatch(
            root / Path(omo_dir),
            workflow_run_id=workflow_run_id,
            trace_id=trace_id,
            dispatch_id=dispatch_id,
            worker_id=transport_request.worker_id,
            step_run_id=step_run_id,
            admission_id=admission_id,
            policy_digest=str(grant.get("policy_digest") or ""),
            packet_id=str(request_identity.get("packet_id") or ""),
            packet_hash=str(request_identity.get("packet_hash") or ""),
            instruction_binding=dict(instruction),
            ack_origin_proof=origin_proof,
        )
        acknowledge_worker(
            root / Path(omo_dir),
            workflow_run_id=workflow_run_id,
            trace_id=trace_id,
            dispatch_id=dispatch_id,
            worker_id=transport_request.worker_id,
            step_run_id=step_run_id,
            admission_id=admission_id,
            packet_id=str(request_identity.get("packet_id") or ""),
            packet_hash=str(request_identity.get("packet_hash") or ""),
            instruction_binding=dict(instruction),
            ack_decision="proceed",
            origin_proof=origin_proof,
            now=now,
        )
        store.append(
            new_workflow_event(
                "StepStarted",
                workflow_run_id,
                trace_id=trace_id,
                producer=transport_request.worker_id,
                idempotency_key=f"{workflow_run_id}:step-started",
                payload={"step_run_id": step_run_id, "step_name": "execute", "admission_id": admission_id},
            )
        )
    except Exception as exc:
        error = persist_binding_failure(f"native_lifecycle:{exc}")
        _record_failure(
            store,
            workflow_run_id=workflow_run_id,
            trace_id=trace_id,
            worker_id=transport_request.worker_id,
            step_run_id=step_run_id,
            admission_id=admission_id,
            error=error,
        )
        raise NativeCreatorManualExecutorError(error) from exc

    try:
        receipt: TransportReceipt = transport.execute(
            confirm=lambda _prepared: dict(creator_confirmation),
            runner=runner,
        )
    except Exception as exc:
        error = persist_binding_failure(f"manual_transport_exception:{exc}")
        _record_failure(
            store,
            workflow_run_id=workflow_run_id,
            trace_id=trace_id,
            worker_id=transport_request.worker_id,
            step_run_id=step_run_id,
            admission_id=admission_id,
            error=error,
        )
        raise NativeCreatorManualExecutorError(error) from exc
    if receipt.state != SETTLED_OBSERVED or not receipt.evidence_digest:
        error = persist_binding_failure(f"manual_transport_failed:{receipt.error or receipt.state}")
        _record_failure(
            store,
            workflow_run_id=workflow_run_id,
            trace_id=trace_id,
            worker_id=transport_request.worker_id,
            step_run_id=step_run_id,
            admission_id=admission_id,
            error=error,
        )
        raise NativeCreatorManualExecutorError(error)
    try:
        completion = record_worker_completion(
            root / Path(omo_dir),
            workflow_run_id=workflow_run_id,
            trace_id=trace_id,
            dispatch_id=dispatch_id,
            worker_id=transport_request.worker_id,
            step_run_id=step_run_id,
            admission_id=admission_id,
            origin_proof=origin_proof,
            result_digest=receipt.evidence_digest,
        )
    except Exception as exc:
        error = persist_binding_failure(f"native_completion:{exc}")
        _record_failure(
            store,
            workflow_run_id=workflow_run_id,
            trace_id=trace_id,
            worker_id=transport_request.worker_id,
            step_run_id=step_run_id,
            admission_id=admission_id,
            error=error,
        )
        raise NativeCreatorManualExecutorError(error) from exc
    try:
        _record_native_completion_evidence(
            store,
            workflow_run_id=workflow_run_id,
            trace_id=trace_id,
            dispatch_id=dispatch_id,
            step_run_id=step_run_id,
            admission_id=admission_id,
            run_ref=run_ref,
            receipt=receipt,
            completion=completion,
        )
        snapshot = store.snapshot(workflow_run_id)
        _finalize_native_task_binding(
            run_path=run_path,
            result={
                "result_digest": receipt.evidence_digest,
                "worker_done": completion,
                "snapshot_state": snapshot.get("state"),
            },
            now=now,
        )
    except Exception as exc:
        error = f"native_terminal_projection:{exc}"
        try:
            _finalize_native_task_failure(
                task_path=task_path,
                run_path=run_path,
                error=error,
                now=now,
            )
        except Exception as finalize_exc:
            error = f"{error}; binding_finalize:{finalize_exc}"
        _record_failure(
            store,
            workflow_run_id=workflow_run_id,
            trace_id=trace_id,
            worker_id=transport_request.worker_id,
            step_run_id=step_run_id,
            admission_id=admission_id,
            error=error,
        )
        raise NativeCreatorManualExecutorError(error) from exc
    if rolling:
        receipt_digest = (completion.get("payload") or {}).get("worker_completion_receipt", {}).get("receipt_digest")
        try:
            _reopen_rolling_task(
                task_path=task_path,
                run_ref=run_ref,
                dispatch_id=dispatch_id,
                worker_id=transport_request.worker_id,
                workflow_run_id=workflow_run_id,
                admission_id=admission_id,
                step_run_id=step_run_id,
                result_digest=receipt.evidence_digest,
                receipt_digest=receipt_digest,
                now=now,
            )
        except Exception as exc:
            error = f"native_rolling_reopen:{exc}"
            try:
                _finalize_native_task_failure(
                    task_path=task_path,
                    run_path=run_path,
                    error=error,
                    now=now,
                )
            except Exception as finalize_exc:
                error = f"{error}; binding_finalize:{finalize_exc}"
            _record_failure(
                store,
                workflow_run_id=workflow_run_id,
                trace_id=trace_id,
                worker_id=transport_request.worker_id,
                step_run_id=step_run_id,
                admission_id=admission_id,
                error=error,
            )
            raise NativeCreatorManualExecutorError(error) from exc
    return {
        "status": "succeeded",
        "workflow_run_id": workflow_run_id,
        "task_id": task_id,
        "dispatch_id": dispatch_id,
        "run_ref": run_ref,
        "grant_id": grant.get("admission_id"),
        "claim": snapshot.get("worker"),
        "run": snapshot.get("step_runs", {}).get(step_run_id),
        "worker_done": completion,
        "receipt": receipt.as_dict(),
        "snapshot_state": snapshot.get("state"),
        "result_digest": _digest(receipt.as_dict()),
        "task_status": "pending" if rolling else "in_progress",
    }


__all__ = [
    "NativeCreatorManualExecutorError",
    "execute_native_creator_manual",
    "repair_done_task_binding",
]
