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
from pathlib import Path
from typing import Any

from .creator_manual_transport import (
    SETTLED_OBSERVED,
    CreatorManualTransport,
    CreatorManualTransportError,
    TransportReceipt,
    TransportRequest,
    _validate_creator_confirmation,
)
from .omo_shared import load_yaml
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
from .workflow_mesh import WorkflowMeshStore, new_workflow_event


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
    """Close a partially written lifecycle honestly when a later gate fails."""
    snapshot = store.snapshot(workflow_run_id)
    state = snapshot.get("state")
    if state in {"failed", "cancelled", "closed", "succeeded"}:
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

    origin_proof = new_worker_ack_origin_proof()
    instruction = request_identity.get("instruction_binding")
    if not isinstance(instruction, Mapping):
        raise NativeCreatorManualExecutorError("instruction_binding_missing")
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
        _record_failure(
            store,
            workflow_run_id=workflow_run_id,
            trace_id=trace_id,
            worker_id=transport_request.worker_id,
            step_run_id=step_run_id,
            admission_id=admission_id,
            error=f"native_lifecycle:{exc}",
        )
        raise NativeCreatorManualExecutorError(f"native_lifecycle:{exc}") from exc

    try:
        receipt: TransportReceipt = transport.execute(
            confirm=lambda _prepared: dict(creator_confirmation),
            runner=runner,
        )
    except Exception as exc:
        _record_failure(
            store,
            workflow_run_id=workflow_run_id,
            trace_id=trace_id,
            worker_id=transport_request.worker_id,
            step_run_id=step_run_id,
            admission_id=admission_id,
            error=f"manual_transport_exception:{exc}",
        )
        raise NativeCreatorManualExecutorError(f"manual_transport_exception:{exc}") from exc
    if receipt.state != SETTLED_OBSERVED or not receipt.evidence_digest:
        _record_failure(
            store,
            workflow_run_id=workflow_run_id,
            trace_id=trace_id,
            worker_id=transport_request.worker_id,
            step_run_id=step_run_id,
            admission_id=admission_id,
            error=receipt.error or receipt.state,
        )
        raise NativeCreatorManualExecutorError(
            f"manual_transport_failed:{receipt.error or receipt.state}"
        )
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
        _record_failure(
            store,
            workflow_run_id=workflow_run_id,
            trace_id=trace_id,
            worker_id=transport_request.worker_id,
            step_run_id=step_run_id,
            admission_id=admission_id,
            error=f"native_completion:{exc}",
        )
        raise NativeCreatorManualExecutorError(f"native_completion:{exc}") from exc
    snapshot = store.snapshot(workflow_run_id)
    return {
        "status": "succeeded",
        "workflow_run_id": workflow_run_id,
        "task_id": task_id,
        "dispatch_id": dispatch_id,
        "grant_id": grant.get("admission_id"),
        "claim": snapshot.get("worker"),
        "run": snapshot.get("step_runs", {}).get(step_run_id),
        "worker_done": completion,
        "receipt": receipt.as_dict(),
        "snapshot_state": snapshot.get("state"),
        "result_digest": _digest(receipt.as_dict()),
    }


__all__ = ["NativeCreatorManualExecutorError", "execute_native_creator_manual"]
