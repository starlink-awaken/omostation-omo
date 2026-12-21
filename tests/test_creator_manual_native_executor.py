from __future__ import annotations

import hashlib
import json
import subprocess
from datetime import UTC, datetime
from pathlib import Path

import pytest
import yaml

from omo.creator_manual_native_executor import NativeCreatorManualExecutorError, execute_native_creator_manual
from omo.creator_manual_transport import (
    ACK_PROTOCOL,
    CREATOR_CONFIRMATION_PROTOCOL,
    FAILED,
    TransportReceipt,
    TransportRequest,
    _digest,
)
from omo.workflow_mesh import WorkflowMeshStore


def _setup(root: Path) -> tuple[dict, TransportRequest, dict]:
    (root / "src" / "omo").mkdir(parents=True)
    task_dir = root / ".omo" / "tasks" / "active"
    task_dir.mkdir(parents=True)
    (task_dir / "TASK-EXACT-NATIVE.yaml").write_text(
        yaml.safe_dump(
            {
                "id": "TASK-EXACT-NATIVE",
                "title": "exact native",
                "status": "pending",
                "assigned_to": None,
                "dispatch_id": None,
                "run_ref": None,
                "approval_ref": ".omo/approval.yaml",
                "review_ref": None,
                "risk_level": "L2",
                "allowed_operation_level": "L2",
                "human_approval_required": True,
                "deliverables": ["reports/result.md"],
                "required_capabilities": ["bos-service:runtime.environment.switch"],
                "knowledge_refs": ["reports/input.md"],
                "source_docs": ["reports/input.md"],
                "entry_gate": [],
                "handoff_refs": [],
                "evidence_required": ["receipt"],
                "test_plan": ["pytest"],
            },
            sort_keys=False,
        )
    )
    (root / ".omo" / "approval.yaml").write_text(
        yaml.safe_dump(
            {
                "approval_id": "APPROVAL-EXACT-NATIVE",
                "task_id": "TASK-EXACT-NATIVE",
                "approval_status": "granted",
                "approval_scope": "task.promote_apply",
                "approver": "principal:creator",
                "approved_at": "2026-12-21T09:00:00+00:00",
                "expires_at": "2027-01-01T00:00:00+00:00",
                "refs": {"task_ref": ".omo/tasks/active/TASK-EXACT-NATIVE.yaml"},
            },
            sort_keys=False,
        )
    )
    registry = {
        "workers": [
            {
                "id": "creator-manual",
                "enabled": True,
                "admission_state": "admitted",
                "allowed_operation_level": "L2",
                "capabilities": ["bos-service:runtime.environment.switch"],
                "transports": {"acp_stdio": {"command": "creator-manual", "worker_ack_protocol": ACK_PROTOCOL}},
                "write_scope": {"mode": "human_gated"},
                "require_explicit_capabilities": True,
            }
        ]
    }
    identity = {
        "bet_id": "BET-EXACT-NATIVE",
        "workflow_id": "workflow-exact-native",
        "correlation_id": "run-exact-native",
        "workflow_run_id": "run-exact-native",
        "packet_id": "WP-EXACT-NATIVE-0123456789abcdef",
        "packet_hash": "sha256:" + "a" * 64,
        "assignment_id": "assignment:exact-native",
        "dispatch_id": "dispatch-exact-native",
        "actor_id": "agent:creator-manual",
        "delivery_attempt_id": "delivery:exact-native:1",
        "capability_requirements": [
            {"capability_id": "bos-service:runtime.environment.switch", "operation": "invoke", "effect": "effectful"}
        ],
        "capability_requirements_digest": "sha256:" + "b" * 64,
    }
    instruction = {
        "instruction_ref": "repo://reports/input.md",
        "instruction_version": "v1",
        "content_digest": "sha256:" + "c" * 64,
        "instruction_profile": "executor",
    }
    request_identity = {
        "bet_id": identity["bet_id"],
        "packet_id": identity["packet_id"],
        "packet_hash": identity["packet_hash"],
        "task_ref": ".omo/tasks/active/TASK-EXACT-NATIVE.yaml",
        "instruction_binding": instruction,
        "exact_request_discriminator": "agent-workflow-exact/v1",
        "exact_request_identity": identity,
        "source_receipts": [{
            "capability_id": "bos-service:runtime.environment.switch",
            "source_digest": "sha256:" + "e" * 64,
            "receipt_digest": "sha256:" + "f" * 64,
        }],
    }
    approval = {
        "approval_id": "APPROVAL-EXACT-NATIVE",
        "task_id": "TASK-EXACT-NATIVE",
        "dispatch_id": "dispatch-exact-native",
        "approval_status": "granted",
        "approval_scope": "task.promote_apply",
        "requested_operation_level": "L2",
        "write_scope": "human_gated",
        "executor_id": "creator-manual",
        "ack_protocol": ACK_PROTOCOL,
        "principal_id": "principal:creator",
        "signature": "native-signature-ref",
        "revoked": False,
        "signed_at": "2026-12-21T09:00:00Z",
        "expires_at": "2027-01-01T00:00:00Z",
    }
    request = TransportRequest(
        task_id="TASK-EXACT-NATIVE",
        dispatch_id="dispatch-exact-native",
        workspace_root=root,
        command=("echo", "native-executor"),
        prompt_digest="sha256:" + "d" * 64,
        allowed_write_paths=("reports/",),
        approval=approval,
    )
    identity["capability_requirements_digest"] = "sha256:" + hashlib.sha256(
        json.dumps(identity["capability_requirements"], sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()
    payload = {
        "protocol": CREATOR_CONFIRMATION_PROTOCOL,
        "decision": "approve",
        "principal_id": "principal:creator",
        "task_id": "TASK-EXACT-NATIVE",
        "dispatch_id": "dispatch-exact-native",
        "approval_id": "APPROVAL-EXACT-NATIVE",
        "signed_at": "2026-12-21T09:30:00Z",
    }
    confirmation = {
        **payload,
        "signature_ref": "confirmation.sig",
        "signer_identity": "genesis-creator",
        "signed_payload_digest": _digest(payload),
    }
    return registry, request, {"request_identity": request_identity, "approval": approval, "confirmation": confirmation}


def test_native_coordinator_closes_authenticated_lifecycle(tmp_path: Path, monkeypatch) -> None:
    registry, request, values = _setup(tmp_path)
    monkeypatch.setattr(
        "omo.workflow_dispatch_helpers._verify_approval_signature",
        lambda *_args: None,
    )
    monkeypatch.setattr("omo.creator_manual_transport._verify_approval_signature", lambda *_args: None)
    key = tmp_path / "creator-test-key"
    subprocess.run(["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-f", str(key)], check=True)
    trust_root = tmp_path / "allowed_signers"
    trust_root.write_text(f"genesis-creator {key.with_suffix('.pub').read_text().strip()}\n")
    monkeypatch.setattr("omo.creator_manual_transport._APPROVAL_TRUST_ROOT", trust_root)
    payload = {
        key: values["confirmation"][key]
        for key in (
            "protocol", "decision", "principal_id", "task_id", "dispatch_id", "approval_id", "signed_at"
        )
    }
    payload_file = tmp_path / "confirmation.payload"
    payload_file.write_text(json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":")))
    subprocess.run(["ssh-keygen", "-q", "-Y", "sign", "-f", str(key), "-n", "genesis-omo", str(payload_file)], check=True)
    payload_file.with_name("confirmation.sig").write_bytes((tmp_path / "confirmation.payload.sig").read_bytes())
    result = execute_native_creator_manual(
        tmp_path,
        task_id="TASK-EXACT-NATIVE",
        backend="creator-manual",
        worker_registry=registry,
        transport_request=request,
        creator_confirmation=values["confirmation"],
        request_identity=values["request_identity"],
        required_capabilities=["bos-service:runtime.environment.switch"],
        capability_health={"status": "healthy", "capabilities": {"bos-service:runtime.environment.switch": {"available": True}}},
        runner=lambda command, cwd: (0, "native ok", _digest("native ok"), {
            "protocol": ACK_PROTOCOL,
            "worker_id": "creator-manual",
            "task_id": "TASK-EXACT-NATIVE",
            "dispatch_id": "dispatch-exact-native",
            "state": "settled_observed",
            "evidence_digest": _digest("native ok"),
        }),
        ttl_seconds=86400,
    )
    assert result["status"] == "succeeded"
    assert result["snapshot_state"] == "succeeded"
    snapshot = WorkflowMeshStore(tmp_path / ".omo").snapshot("run-exact-native")
    assert snapshot["admission"]["admission_id"] == result["grant_id"]
    assert snapshot["worker_completion_receipt"]["status"] == "succeeded"
    assert snapshot["worker"]["worker_id"] == "creator-manual"


def test_native_coordinator_records_failed_terminal_state(tmp_path: Path, monkeypatch) -> None:
    registry, request, values = _setup(tmp_path)
    monkeypatch.setattr("omo.workflow_dispatch_helpers._verify_approval_signature", lambda *_args: None)
    monkeypatch.setattr("omo.creator_manual_transport._verify_approval_signature", lambda *_args: None)
    monkeypatch.setattr("omo.creator_manual_native_executor._validate_creator_confirmation", lambda *_args, **_kwargs: None)
    monkeypatch.setattr("omo.creator_manual_transport._validate_creator_confirmation", lambda *_args, **_kwargs: None)

    def failed_execute(self, *args, **kwargs):
        return TransportReceipt(
            schema=self.schema,
            worker_id=self.request.worker_id,
            transport_id=self.request.transport_id,
            task_id=self.request.task_id,
            dispatch_id=self.request.dispatch_id,
            operation_level=self.request.operation_level,
            write_scope=self.request.write_scope,
            state=FAILED,
            human_action_required=False,
            ack_protocol=ACK_PROTOCOL,
            command_digest="sha256:" + "a" * 64,
            error="runner_failed",
        )

    monkeypatch.setattr("omo.creator_manual_native_executor.CreatorManualTransport.execute", failed_execute)
    with pytest.raises(NativeCreatorManualExecutorError, match="manual_transport_failed:runner_failed"):
        execute_native_creator_manual(
            tmp_path,
            task_id="TASK-EXACT-NATIVE",
            backend="creator-manual",
            worker_registry=registry,
            transport_request=request,
            creator_confirmation=values["confirmation"],
            request_identity=values["request_identity"],
            required_capabilities=["bos-service:runtime.environment.switch"],
            capability_health={"status": "healthy", "capabilities": {"bos-service:runtime.environment.switch": {"available": True}}},
            runner=lambda *_args: (_ for _ in ()).throw(AssertionError("runner must not be called")),
            ttl_seconds=86400,
        )
    snapshot = WorkflowMeshStore(tmp_path / ".omo").snapshot("run-exact-native")
    assert snapshot["state"] == "failed"
    assert snapshot["last_event_type"] == "StepFailed"



def test_native_coordinator_converts_runner_exception_to_terminal_failure(tmp_path: Path, monkeypatch) -> None:
    registry, request, values = _setup(tmp_path)
    monkeypatch.setattr("omo.workflow_dispatch_helpers._verify_approval_signature", lambda *_args: None)
    monkeypatch.setattr("omo.creator_manual_transport._verify_approval_signature", lambda *_args: None)
    monkeypatch.setattr("omo.creator_manual_native_executor._validate_creator_confirmation", lambda *_args, **_kwargs: None)
    monkeypatch.setattr("omo.creator_manual_transport._validate_creator_confirmation", lambda *_args, **_kwargs: None)

    def failing_runner(*_args):
        raise RuntimeError("runner_boom")

    with pytest.raises(NativeCreatorManualExecutorError, match="manual_transport_exception:runner_boom"):
        execute_native_creator_manual(
            tmp_path,
            task_id="TASK-EXACT-NATIVE",
            backend="creator-manual",
            worker_registry=registry,
            transport_request=request,
            creator_confirmation=values["confirmation"],
            request_identity=values["request_identity"],
            required_capabilities=["bos-service:runtime.environment.switch"],
            capability_health={"status": "healthy", "capabilities": {"bos-service:runtime.environment.switch": {"available": True}}},
            runner=failing_runner,
            ttl_seconds=86400,
        )
    snapshot = WorkflowMeshStore(tmp_path / ".omo").snapshot("run-exact-native")
    assert snapshot["state"] == "failed"
    assert snapshot["last_event_type"] == "StepFailed"


def test_dispatch_admitted_workflow_routes_creator_manual_to_native_executor(tmp_path: Path, monkeypatch) -> None:
    from omo.workflow_dispatch import dispatch_admitted_workflow

    registry, request, values = _setup(tmp_path)
    registry_path = tmp_path / ".omo" / "_truth" / "registry"
    registry_path.mkdir(parents=True)
    registry_path.joinpath("workers.yaml").write_text(yaml.safe_dump(registry, sort_keys=False))
    monkeypatch.setattr("omo.workflow_dispatch_helpers._verify_approval_signature", lambda *_args: None)
    monkeypatch.setattr("omo.creator_manual_transport._verify_approval_signature", lambda *_args: None)
    monkeypatch.setattr("omo.creator_manual_native_executor._validate_creator_confirmation", lambda *_args, **_kwargs: None)
    monkeypatch.setattr("omo.creator_manual_transport._validate_creator_confirmation", lambda *_args, **_kwargs: None)

    result = dispatch_admitted_workflow(
        tmp_path,
        task_id="TASK-EXACT-NATIVE",
        worker_id="creator-manual",
        allowed_write_paths=["reports/"],
        backend="creator-manual",
        required_capabilities=["bos-service:runtime.environment.switch"],
        capability_health={"status": "healthy", "capabilities": {"bos-service:runtime.environment.switch": {"available": True}}},
        workflow_run_id="run-exact-native",
        request_identity=values["request_identity"],
        native_transport_request=request,
        creator_confirmation=values["confirmation"],
        native_runner=lambda command, cwd: (0, "native dispatch", _digest("native dispatch"), {
            "protocol": ACK_PROTOCOL,
            "worker_id": "creator-manual",
            "task_id": "TASK-EXACT-NATIVE",
            "dispatch_id": "dispatch-exact-native",
            "state": "settled_observed",
            "evidence_digest": _digest("native dispatch"),
        }),
        ttl_seconds=86400,
    )

    assert result["dispatch_state"] == "completed"
    assert result["snapshot_state"] == "succeeded"


def test_candidate_registry_remains_declared_and_disabled() -> None:
    registry = yaml.safe_load((Path(__file__).parents[1] / ".omo" / "_truth" / "registry" / "workers.yaml").read_text())
    worker = next(item for item in registry["workers"] if item.get("id") == "creator-manual")
    assert worker["enabled"] is False
    assert worker["admission_state"] == "declared"
    transport = worker["transports"]["acp_stdio"]
    assert transport["worker_ack_protocol"] == ACK_PROTOCOL
    assert worker["write_scope"]["mode"] == "human_gated"
    assert worker["supervision"]["controller_approval"] == "required"
