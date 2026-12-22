from __future__ import annotations

import hashlib
import json
from datetime import UTC, datetime
from pathlib import Path

import pytest
import yaml

from omo.worker_lifecycle import (
    acknowledge_worker,
    new_worker_ack_origin_proof,
    record_step_dispatch,
    record_worker_completion,
)
from omo.workflow_dispatch import WorkflowDispatchError, admit_workflow
from omo.workflow_mesh import (
    WorkflowMeshEventError,
    WorkflowMeshStore,
    _canonical_admission,
    _validate_admission_payload,
    new_workflow_event,
)


def _task(root: Path) -> None:
    task_dir = root / ".omo" / "tasks" / "active"
    task_dir.mkdir(parents=True)
    (task_dir / "TASK-EXACT-ADAPTER.yaml").write_text(
        yaml.safe_dump(
            {
                "id": "TASK-EXACT-ADAPTER",
                "title": "exact adapter",
                "status": "pending",
                "assigned_to": None,
                "dispatch_id": None,
                "run_ref": None,
                "approval_ref": None,
                "review_ref": None,
                "knowledge_refs": [],
                "handoff_refs": [],
                "risk_level": "L1",
                "allowed_operation_level": "L1",
                "human_approval_required": False,
                "source_docs": ["docs/source.md"],
                "entry_gate": [],
                "evidence_required": ["receipt"],
                "deliverables": ["docs/result.md"],
                "test_plan": ["pytest"],
            },
            sort_keys=False,
        ),
        encoding="utf-8",
    )


def _health() -> dict[str, object]:
    return {
        "status": "healthy",
        "source": "test",
        "observed_at": datetime.now(UTC).isoformat(),
        "capabilities": {"bos-service:runtime.environment.switch": {"available": True, "health": "green"}},
    }


def test_exact_wrapper_closes_through_ack_and_completion(tmp_path: Path) -> None:
    _task(tmp_path)
    requirements = [
        {
            "capability_id": "bos-service:runtime.environment.switch",
            "operation": "invoke",
            "effect": "effectful",
        }
    ]
    requirements_digest = (
        "sha256:" + hashlib.sha256(json.dumps(requirements, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
    )
    packet_id = "WP-EXACT-ADAPTER-0123456789abcdef"
    packet_hash = "sha256:" + "a" * 64
    instruction = {
        "instruction_ref": "repo://docs/exact-adapter.md",
        "instruction_version": "exact-adapter/v1",
        "content_digest": "sha256:" + "b" * 64,
        "instruction_profile": "executor",
    }
    run_id = "run-exact-adapter"
    dispatch_id = "dispatch-exact-adapter"
    exact_identity = {
        "bet_id": "BET-EXACT-ADAPTER",
        "workflow_id": "workflow-exact-adapter",
        "correlation_id": run_id,
        "workflow_run_id": run_id,
        "packet_id": packet_id,
        "packet_hash": packet_hash,
        "assignment_id": "assignment:exact-adapter",
        "dispatch_id": dispatch_id,
        "actor_id": "agent:creator-manual",
        "delivery_attempt_id": "delivery:exact-adapter:1",
        "capability_requirements": requirements,
        "capability_requirements_digest": requirements_digest,
    }
    request_identity = {
        "bet_id": exact_identity["bet_id"],
        "packet_id": packet_id,
        "packet_hash": packet_hash,
        "task_ref": ".omo/tasks/active/TASK-EXACT-ADAPTER.yaml",
        "instruction_binding": instruction,
        "exact_request_discriminator": "agent-workflow-exact/v1",
        "exact_request_identity": exact_identity,
        "source_receipts": [
            {
                "capability_id": "bos-service:runtime.environment.switch",
                "source_digest": "sha256:" + "c" * 64,
                "receipt_digest": "sha256:" + "d" * 64,
            }
        ],
    }

    packet = admit_workflow(
        tmp_path,
        task_id="TASK-EXACT-ADAPTER",
        backend="creator-manual",
        required_capabilities=["bos-service:runtime.environment.switch"],
        capability_health=_health(),
        workflow_run_id=run_id,
        request_identity=request_identity,
        ttl_seconds=300,
    )
    grant = packet["admission"]
    admitted_payload = next(
        event["payload"]
        for event in WorkflowMeshStore(tmp_path / ".omo").events()
        if event["event_type"] == "WorkflowAdmitted"
    )
    tampered_payload = json.loads(json.dumps(admitted_payload))
    tampered_payload["policy"].pop("backend")
    tampered_policy_digest = hashlib.sha256(_canonical_admission(tampered_payload["policy"])).hexdigest()
    tampered_payload["policy_digest"] = tampered_policy_digest
    tampered_payload["admission"]["policy_digest"] = tampered_policy_digest
    unsigned_admission = {key: value for key, value in tampered_payload["admission"].items() if key != "proof"}
    tampered_payload["admission"]["proof"] = hashlib.sha256(_canonical_admission(unsigned_admission)).hexdigest()
    with pytest.raises(WorkflowMeshEventError, match="policy identity mismatch"):
        _validate_admission_payload(
            tampered_payload,
            exact_request_identity=packet["exact_request_identity"],
            requested_workflow_id=packet["exact_request_identity"]["workflow_id"],
            allow_legacy_backend=False,
        )
    step_run_id = grant["step_run_ids"][0]
    proof = new_worker_ack_origin_proof()
    record_step_dispatch(
        tmp_path / ".omo",
        workflow_run_id=run_id,
        trace_id=run_id,
        dispatch_id=dispatch_id,
        worker_id="creator-manual",
        step_run_id=step_run_id,
        admission_id=grant["admission_id"],
        policy_digest=grant["policy_digest"],
        packet_id=packet_id,
        packet_hash=packet_hash,
        instruction_binding=instruction,
        ack_origin_proof=proof,
    )
    acknowledge_worker(
        tmp_path / ".omo",
        workflow_run_id=run_id,
        trace_id=run_id,
        dispatch_id=dispatch_id,
        worker_id="creator-manual",
        step_run_id=step_run_id,
        admission_id=grant["admission_id"],
        packet_id=packet_id,
        packet_hash=packet_hash,
        instruction_binding=instruction,
        ack_decision="proceed",
        origin_proof=proof,
    )
    WorkflowMeshStore(tmp_path / ".omo").append(
        new_workflow_event(
            "StepStarted",
            run_id,
            trace_id=run_id,
            producer="creator-manual",
            idempotency_key=f"{run_id}:step-started",
            payload={
                "step_run_id": step_run_id,
                "step_name": "execute",
                "admission_id": grant["admission_id"],
            },
        )
    )
    result = record_worker_completion(
        tmp_path / ".omo",
        workflow_run_id=run_id,
        trace_id=run_id,
        dispatch_id=dispatch_id,
        worker_id="creator-manual",
        step_run_id=step_run_id,
        admission_id=grant["admission_id"],
        origin_proof=proof,
        result_digest="sha256:" + "e" * 64,
    )

    assert result["event_type"] == "WorkflowSucceeded"
    snapshot = WorkflowMeshStore(tmp_path / ".omo").snapshot(run_id)
    assert snapshot["state"] == "succeeded"
    assert snapshot["worker_completion_receipt"]["status"] == "succeeded"
    assert snapshot["exact_request_identity"] == exact_identity


def test_live_append_rejects_versionless_exact_admission(tmp_path: Path) -> None:
    _task(tmp_path)
    requirements = [
        {"capability_id": "bos-service:runtime.environment.switch", "operation": "invoke", "effect": "effectful"}
    ]
    requirements_digest = (
        "sha256:" + hashlib.sha256(json.dumps(requirements, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
    )
    exact = {
        "bet_id": "BET-LIVE-LEGACY-REJECT",
        "workflow_id": "workflow-live-legacy-reject",
        "correlation_id": "run-source",
        "workflow_run_id": "run-source",
        "packet_id": "WP-LIVE-LEGACY-REJECT-0123456789abcdef",
        "packet_hash": "sha256:" + "a" * 64,
        "assignment_id": "assignment:live-legacy-reject",
        "dispatch_id": "dispatch:live-legacy-reject",
        "actor_id": "agent:creator-manual",
        "delivery_attempt_id": "delivery:live-legacy-reject:1",
        "capability_requirements": requirements,
        "capability_requirements_digest": requirements_digest,
    }
    identity = {
        "bet_id": exact["bet_id"],
        "packet_id": exact["packet_id"],
        "packet_hash": exact["packet_hash"],
        "task_ref": ".omo/tasks/active/TASK-EXACT-ADAPTER.yaml",
        "instruction_binding": {
            "instruction_ref": "repo://docs/exact-adapter.md",
            "instruction_version": "v1",
            "content_digest": "sha256:" + "b" * 64,
            "instruction_profile": "executor",
        },
        "exact_request_discriminator": "agent-workflow-exact/v1",
        "exact_request_identity": exact,
        "source_receipts": [
            {
                "capability_id": requirements[0]["capability_id"],
                "source_digest": "sha256:" + "c" * 64,
                "receipt_digest": "sha256:" + "d" * 64,
            }
        ],
    }
    packet = admit_workflow(
        tmp_path,
        task_id="TASK-EXACT-ADAPTER",
        backend="creator-manual",
        required_capabilities=["bos-service:runtime.environment.switch"],
        capability_health=_health(),
        workflow_run_id="run-source",
        request_identity=identity,
    )
    events = WorkflowMeshStore(tmp_path / ".omo").events()
    requested = next(event for event in events if event["event_type"] == "WorkflowRequested")
    admitted = next(event for event in events if event["event_type"] == "WorkflowAdmitted")
    run_id = "run-live-legacy-reject"
    requested_payload = json.loads(json.dumps(requested["payload"]))
    requested_payload["request_identity"]["workflow_run_id"] = run_id
    requested_payload["request_identity"]["correlation_id"] = run_id
    requested_event = new_workflow_event(
        "WorkflowRequested",
        run_id,
        payload=requested_payload,
        producer="test",
    )
    payload = json.loads(json.dumps(admitted["payload"]))
    payload["admission"]["workflow_run_id"] = run_id
    payload["admission"]["trace_id"] = run_id
    payload["admission"]["request_identity"]["workflow_run_id"] = run_id
    payload["admission"]["request_identity"]["correlation_id"] = run_id
    payload["policy"]["workflow_run_id"] = run_id
    payload["policy"].pop("policy_schema_version")
    payload["policy"].pop("backend", None)
    policy_digest = hashlib.sha256(_canonical_admission(payload["policy"])).hexdigest()
    payload["policy_digest"] = policy_digest
    payload["admission"]["policy_digest"] = policy_digest
    unsigned = {key: value for key, value in payload["admission"].items() if key != "proof"}
    payload["admission"]["proof"] = hashlib.sha256(_canonical_admission(unsigned)).hexdigest()
    with pytest.raises(WorkflowMeshEventError, match="policy identity mismatch"):
        store = WorkflowMeshStore(tmp_path / ".omo")
        store.append(new_workflow_event("WorkflowRequested", run_id, payload=requested_payload, producer="test"))
        store.append(new_workflow_event("WorkflowAdmitted", run_id, payload=payload, producer="test"))


def test_exact_admission_is_idempotent_for_same_identity(tmp_path: Path) -> None:
    _task(tmp_path)
    requirements = [
        {"capability_id": "bos-service:runtime.environment.switch", "operation": "invoke", "effect": "effectful"}
    ]
    requirements_digest = (
        "sha256:" + hashlib.sha256(json.dumps(requirements, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
    )
    exact = {
        "bet_id": "BET-IDEMPOTENT",
        "workflow_id": "workflow-idempotent",
        "correlation_id": "run-idempotent",
        "workflow_run_id": "run-idempotent",
        "packet_id": "WP-IDEMPOTENT-0123456789abcdef",
        "packet_hash": "sha256:" + "a" * 64,
        "assignment_id": "assignment:idempotent",
        "dispatch_id": "dispatch:idempotent",
        "actor_id": "agent:creator-manual",
        "delivery_attempt_id": "delivery:idempotent:1",
        "capability_requirements": requirements,
        "capability_requirements_digest": requirements_digest,
    }
    identity = {
        "bet_id": exact["bet_id"],
        "packet_id": exact["packet_id"],
        "packet_hash": exact["packet_hash"],
        "task_ref": ".omo/tasks/active/TASK-EXACT-ADAPTER.yaml",
        "instruction_binding": {
            "instruction_ref": "repo://docs/exact-adapter.md",
            "instruction_version": "v1",
            "content_digest": "sha256:" + "b" * 64,
            "instruction_profile": "executor",
        },
        "exact_request_discriminator": "agent-workflow-exact/v1",
        "exact_request_identity": exact,
        "source_receipts": [
            {
                "capability_id": requirements[0]["capability_id"],
                "source_digest": "sha256:" + "c" * 64,
                "receipt_digest": "sha256:" + "d" * 64,
            }
        ],
    }
    kwargs = dict(
        root=tmp_path,
        task_id="TASK-EXACT-ADAPTER",
        backend="creator-manual",
        required_capabilities=["bos-service:runtime.environment.switch"],
        capability_health=_health(),
        workflow_run_id="run-idempotent",
        request_identity=identity,
    )
    first = admit_workflow(**kwargs)
    second = admit_workflow(**kwargs)
    assert first["dispatch_state"] == "admitted"
    assert second["status"] == "deduplicated"
    assert len(WorkflowMeshStore(tmp_path / ".omo").events()) == 2


def test_exact_admission_rejects_backend_change_for_same_identity(tmp_path: Path) -> None:
    _task(tmp_path)
    requirements = [
        {"capability_id": "bos-service:runtime.environment.switch", "operation": "invoke", "effect": "effectful"}
    ]
    requirements_digest = (
        "sha256:" + hashlib.sha256(json.dumps(requirements, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
    )
    exact = {
        "bet_id": "BET-BACKEND-CONFLICT",
        "workflow_id": "workflow-backend-conflict",
        "correlation_id": "run-backend-conflict",
        "workflow_run_id": "run-backend-conflict",
        "packet_id": "WP-BACKEND-CONFLICT-0123456789abcdef",
        "packet_hash": "sha256:" + "a" * 64,
        "assignment_id": "assignment:backend-conflict",
        "dispatch_id": "dispatch:backend-conflict",
        "actor_id": "agent:creator-manual",
        "delivery_attempt_id": "delivery:backend-conflict:1",
        "capability_requirements": requirements,
        "capability_requirements_digest": requirements_digest,
    }
    identity = {
        "bet_id": exact["bet_id"],
        "packet_id": exact["packet_id"],
        "packet_hash": exact["packet_hash"],
        "task_ref": ".omo/tasks/active/TASK-EXACT-ADAPTER.yaml",
        "instruction_binding": {
            "instruction_ref": "repo://docs/exact-adapter.md",
            "instruction_version": "v1",
            "content_digest": "sha256:" + "b" * 64,
            "instruction_profile": "executor",
        },
        "exact_request_discriminator": "agent-workflow-exact/v1",
        "exact_request_identity": exact,
        "source_receipts": [
            {
                "capability_id": requirements[0]["capability_id"],
                "source_digest": "sha256:" + "c" * 64,
                "receipt_digest": "sha256:" + "d" * 64,
            }
        ],
    }
    kwargs = dict(
        root=tmp_path,
        task_id="TASK-EXACT-ADAPTER",
        backend="creator-manual",
        required_capabilities=["bos-service:runtime.environment.switch"],
        capability_health=_health(),
        workflow_run_id="run-backend-conflict",
        request_identity=identity,
    )
    admit_workflow(**kwargs)
    with pytest.raises(WorkflowDispatchError, match="conflicting policy"):
        admit_workflow(**{**kwargs, "backend": "different-backend"})
    assert len(WorkflowMeshStore(tmp_path / ".omo").events()) == 2


def test_exact_wrapper_rejects_missing_packet_binding(tmp_path: Path) -> None:
    _task(tmp_path)
    with pytest.raises(WorkflowDispatchError, match="wrapper is incomplete"):
        admit_workflow(
            tmp_path,
            task_id="TASK-EXACT-ADAPTER",
            backend="creator-manual",
            required_capabilities=["bos-service:runtime.environment.switch"],
            capability_health=_health(),
            workflow_run_id="run-malformed-wrapper",
            request_identity={"exact_request_identity": {}},
        )
