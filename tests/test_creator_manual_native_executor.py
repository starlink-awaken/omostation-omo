from __future__ import annotations

import hashlib
import json
import subprocess
from datetime import UTC, datetime
from pathlib import Path

import pytest
import yaml

from omo.creator_manual_native_executor import (
    NativeCreatorManualExecutorError,
    _persist_native_task_binding,
    _record_native_completion_evidence,
    execute_native_creator_manual,
)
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
        "source_receipts": [
            {
                "capability_id": "bos-service:runtime.environment.switch",
                "source_digest": "sha256:" + "e" * 64,
                "receipt_digest": "sha256:" + "f" * 64,
            }
        ],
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
    identity["capability_requirements_digest"] = (
        "sha256:"
        + hashlib.sha256(
            json.dumps(identity["capability_requirements"], sort_keys=True, separators=(",", ":")).encode()
        ).hexdigest()
    )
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
        for key in ("protocol", "decision", "principal_id", "task_id", "dispatch_id", "approval_id", "signed_at")
    }
    payload_file = tmp_path / "confirmation.payload"
    payload_file.write_text(json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":")))
    subprocess.run(
        ["ssh-keygen", "-q", "-Y", "sign", "-f", str(key), "-n", "genesis-omo", str(payload_file)], check=True
    )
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
        capability_health={
            "status": "healthy",
            "capabilities": {"bos-service:runtime.environment.switch": {"available": True}},
        },
        runner=lambda command, cwd: (
            0,
            "native ok",
            _digest("native ok"),
            {
                "protocol": ACK_PROTOCOL,
                "worker_id": "creator-manual",
                "task_id": "TASK-EXACT-NATIVE",
                "dispatch_id": "dispatch-exact-native",
                "state": "settled_observed",
                "evidence_digest": _digest("native ok"),
            },
        ),
        ttl_seconds=86400,
    )
    assert result["status"] == "succeeded"
    assert result["snapshot_state"] == "succeeded"
    snapshot = WorkflowMeshStore(tmp_path / ".omo").snapshot("run-exact-native")
    assert snapshot["admission"]["admission_id"] == result["grant_id"]
    assert snapshot["worker_completion_receipt"]["status"] == "succeeded"
    assert snapshot["worker"]["worker_id"] == "creator-manual"
    step_run = snapshot["step_runs"]["run-exact-native:execute"]
    assert step_run["state"] == "succeeded"
    assert snapshot["step_states"]["run-exact-native:execute"]["state"] == "succeeded"
    evidence = snapshot["evidence"]["native-completion:dispatch-exact-native"]
    assert evidence["result_state"] == "succeeded"
    assert evidence["step_run_id"] == "run-exact-native:execute"
    event_count = len(WorkflowMeshStore(tmp_path / ".omo").events())
    _record_native_completion_evidence(
        WorkflowMeshStore(tmp_path / ".omo"),
        workflow_run_id="run-exact-native",
        trace_id="run-exact-native",
        dispatch_id="dispatch-exact-native",
        step_run_id="run-exact-native:execute",
        admission_id=result["grant_id"],
        run_ref=result["run_ref"],
        receipt=TransportReceipt(**result["receipt"]),
        completion=result["worker_done"],
    )
    assert len(WorkflowMeshStore(tmp_path / ".omo").events()) == event_count
    run = yaml.safe_load((tmp_path / ".omo/workers/runs/dispatch-exact-native.yaml").read_text())
    assert run["receipt_digest"] == snapshot["worker_completion_receipt"]["receipt_digest"]


def test_native_binding_rolls_back_when_run_write_fails(tmp_path: Path, monkeypatch) -> None:
    import omo.creator_manual_native_executor as native_executor

    _setup(tmp_path)
    task_path = tmp_path / ".omo/tasks/active/TASK-EXACT-NATIVE.yaml"
    original = task_path.read_bytes()
    real_write = native_executor.write_yaml_atomic

    def fail_run(path, payload):
        if path.name == "dispatch-atomic-failure.yaml":
            raise OSError("injected run write failure")
        return real_write(path, payload)

    monkeypatch.setattr(native_executor, "write_yaml_atomic", fail_run)
    with pytest.raises(OSError, match="injected run write failure"):
        _persist_native_task_binding(
            tmp_path,
            omo_dir=".omo",
            task_id="TASK-EXACT-NATIVE",
            worker_id="creator-manual",
            dispatch_id="dispatch-atomic-failure",
            workflow_run_id="run-atomic-failure",
            admission_id="admit-atomic-failure",
            step_run_id="step-atomic-failure",
            now="2026-12-22T00:20:00Z",
        )
    assert task_path.read_bytes() == original
    assert not (tmp_path / ".omo/workers/runs/dispatch-atomic-failure.yaml").exists()


def test_native_binding_reports_rollback_failure(tmp_path: Path, monkeypatch) -> None:
    import omo.creator_manual_native_executor as native_executor

    _setup(tmp_path)
    task_path = tmp_path / ".omo/tasks/active/TASK-EXACT-NATIVE.yaml"
    real_write = native_executor.write_yaml_atomic

    def fail_run(path, payload):
        if path.name == "dispatch-rollback-failure.yaml":
            raise OSError("injected run write failure")
        return real_write(path, payload)

    monkeypatch.setattr(native_executor, "write_yaml_atomic", fail_run)
    original_write_bytes = Path.write_bytes

    def fail_restore(path, data):
        if path == task_path:
            raise OSError("injected rollback failure")
        return original_write_bytes(path, data)

    monkeypatch.setattr(Path, "write_bytes", fail_restore)
    with pytest.raises(NativeCreatorManualExecutorError, match="rollback_failed:injected rollback failure"):
        _persist_native_task_binding(
            tmp_path,
            omo_dir=".omo",
            task_id="TASK-EXACT-NATIVE",
            worker_id="creator-manual",
            dispatch_id="dispatch-rollback-failure",
            workflow_run_id="run-rollback-failure",
            admission_id="admit-rollback-failure",
            step_run_id="step-rollback-failure",
            now="2026-12-22T00:20:00Z",
        )


@pytest.mark.parametrize("failure_stage", ["evidence", "run"])
def test_native_terminal_projection_failure_marks_task_and_run_failed(
    tmp_path: Path,
    monkeypatch,
    failure_stage: str,
) -> None:
    registry, request, values = _setup(tmp_path)
    monkeypatch.setattr("omo.workflow_dispatch_helpers._verify_approval_signature", lambda *_args: None)
    monkeypatch.setattr("omo.creator_manual_transport._verify_approval_signature", lambda *_args: None)
    monkeypatch.setattr(
        "omo.creator_manual_native_executor._validate_creator_confirmation", lambda *_args, **_kwargs: None
    )
    monkeypatch.setattr("omo.creator_manual_transport._validate_creator_confirmation", lambda *_args, **_kwargs: None)

    def fail_projection(*_args, **_kwargs):
        raise RuntimeError(f"{failure_stage}_projection_failed")

    target = (
        "omo.creator_manual_native_executor._record_native_completion_evidence"
        if failure_stage == "evidence"
        else "omo.creator_manual_native_executor._finalize_native_task_binding"
    )
    monkeypatch.setattr(target, fail_projection)

    with pytest.raises(NativeCreatorManualExecutorError, match="native_terminal_projection:"):
        execute_native_creator_manual(
            tmp_path,
            task_id="TASK-EXACT-NATIVE",
            backend="creator-manual",
            worker_registry=registry,
            transport_request=request,
            creator_confirmation=values["confirmation"],
            request_identity=values["request_identity"],
            required_capabilities=["bos-service:runtime.environment.switch"],
            capability_health={
                "status": "healthy",
                "capabilities": {"bos-service:runtime.environment.switch": {"available": True}},
            },
            runner=lambda command, cwd: (
                0,
                "native terminal failure probe",
                _digest("native terminal failure probe"),
                {
                    "protocol": ACK_PROTOCOL,
                    "worker_id": "creator-manual",
                    "task_id": "TASK-EXACT-NATIVE",
                    "dispatch_id": "dispatch-exact-native",
                    "state": "settled_observed",
                    "evidence_digest": _digest("native terminal failure probe"),
                },
            ),
            ttl_seconds=86400,
        )

    task = yaml.safe_load((tmp_path / ".omo/tasks/active/TASK-EXACT-NATIVE.yaml").read_text())
    assert task["status"] == "failed"
    run = yaml.safe_load((tmp_path / task["run_ref"]).read_text())
    assert run["status"] == "failed"
    assert run["error"].startswith("native_terminal_projection:")
    snapshot = WorkflowMeshStore(tmp_path / ".omo").snapshot("run-exact-native")
    assert snapshot["state"] == "failed"
    assert snapshot["last_event_type"] == "WorkflowFailed"


def test_native_coordinator_reopens_rolling_task_after_observation(tmp_path: Path, monkeypatch) -> None:
    registry, request, values = _setup(tmp_path)
    monkeypatch.setattr("omo.workflow_dispatch_helpers._verify_approval_signature", lambda *_args: None)
    monkeypatch.setattr("omo.creator_manual_transport._verify_approval_signature", lambda *_args: None)
    monkeypatch.setattr(
        "omo.creator_manual_native_executor._validate_creator_confirmation", lambda *_args, **_kwargs: None
    )
    monkeypatch.setattr("omo.creator_manual_transport._validate_creator_confirmation", lambda *_args, **_kwargs: None)

    result = execute_native_creator_manual(
        tmp_path,
        task_id="TASK-EXACT-NATIVE",
        backend="creator-manual",
        worker_registry=registry,
        transport_request=request,
        creator_confirmation=values["confirmation"],
        request_identity=values["request_identity"],
        required_capabilities=["bos-service:runtime.environment.switch"],
        capability_health={
            "status": "healthy",
            "capabilities": {"bos-service:runtime.environment.switch": {"available": True}},
        },
        runner=lambda command, cwd: (
            0,
            "rolling observation",
            _digest("rolling observation"),
            {
                "protocol": ACK_PROTOCOL,
                "worker_id": "creator-manual",
                "task_id": "TASK-EXACT-NATIVE",
                "dispatch_id": "dispatch-exact-native",
                "state": "settled_observed",
                "evidence_digest": _digest("rolling observation"),
            },
        ),
        ttl_seconds=86400,
        rolling=True,
    )

    assert result["status"] == "succeeded"
    assert result["task_status"] == "pending"
    task = yaml.safe_load((tmp_path / ".omo/tasks/active/TASK-EXACT-NATIVE.yaml").read_text())
    assert task["status"] == "pending"
    assert task["assigned_to"] is None
    assert task["dispatch_id"] is None
    assert task["run_ref"] is None
    observations = task["metadata"]["native_observations"]
    assert len(observations) == 1
    assert observations[0]["run_ref"] == ".omo/workers/runs/dispatch-exact-native.yaml"
    assert observations[0]["status"] == "succeeded"
    run = yaml.safe_load((tmp_path / ".omo/workers/runs/dispatch-exact-native.yaml").read_text())
    assert run["status"] == "succeeded"


def test_native_rolling_reopen_failure_marks_task_and_run_failed(tmp_path: Path, monkeypatch) -> None:
    registry, request, values = _setup(tmp_path)
    monkeypatch.setattr("omo.workflow_dispatch_helpers._verify_approval_signature", lambda *_args: None)
    monkeypatch.setattr("omo.creator_manual_transport._verify_approval_signature", lambda *_args: None)
    monkeypatch.setattr(
        "omo.creator_manual_native_executor._validate_creator_confirmation", lambda *_args, **_kwargs: None
    )
    monkeypatch.setattr("omo.creator_manual_transport._validate_creator_confirmation", lambda *_args, **_kwargs: None)

    def fail_reopen(*_args, **_kwargs):
        raise RuntimeError("rolling_reopen_failed")

    monkeypatch.setattr("omo.creator_manual_native_executor._reopen_rolling_task", fail_reopen)

    with pytest.raises(NativeCreatorManualExecutorError, match="native_rolling_reopen:rolling_reopen_failed"):
        execute_native_creator_manual(
            tmp_path,
            task_id="TASK-EXACT-NATIVE",
            backend="creator-manual",
            worker_registry=registry,
            transport_request=request,
            creator_confirmation=values["confirmation"],
            request_identity=values["request_identity"],
            required_capabilities=["bos-service:runtime.environment.switch"],
            capability_health={
                "status": "healthy",
                "capabilities": {"bos-service:runtime.environment.switch": {"available": True}},
            },
            runner=lambda command, cwd: (
                0,
                "rolling reopen failure probe",
                _digest("rolling reopen failure probe"),
                {
                    "protocol": ACK_PROTOCOL,
                    "worker_id": "creator-manual",
                    "task_id": "TASK-EXACT-NATIVE",
                    "dispatch_id": "dispatch-exact-native",
                    "state": "settled_observed",
                    "evidence_digest": _digest("rolling reopen failure probe"),
                },
            ),
            ttl_seconds=86400,
            rolling=True,
        )

    task = yaml.safe_load((tmp_path / ".omo/tasks/active/TASK-EXACT-NATIVE.yaml").read_text())
    assert task["status"] == "failed"
    run = yaml.safe_load((tmp_path / task["run_ref"]).read_text())
    assert run["status"] == "failed"
    assert run["error"] == "native_rolling_reopen:rolling_reopen_failed"
    snapshot = WorkflowMeshStore(tmp_path / ".omo").snapshot("run-exact-native")
    assert snapshot["state"] == "failed"
    assert snapshot["last_event_type"] == "WorkflowFailed"


def test_native_coordinator_records_failed_terminal_state(tmp_path: Path, monkeypatch) -> None:
    registry, request, values = _setup(tmp_path)
    monkeypatch.setattr("omo.workflow_dispatch_helpers._verify_approval_signature", lambda *_args: None)
    monkeypatch.setattr("omo.creator_manual_transport._verify_approval_signature", lambda *_args: None)
    monkeypatch.setattr(
        "omo.creator_manual_native_executor._validate_creator_confirmation", lambda *_args, **_kwargs: None
    )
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
            capability_health={
                "status": "healthy",
                "capabilities": {"bos-service:runtime.environment.switch": {"available": True}},
            },
            runner=lambda *_args: (_ for _ in ()).throw(AssertionError("runner must not be called")),
            ttl_seconds=86400,
        )
    snapshot = WorkflowMeshStore(tmp_path / ".omo").snapshot("run-exact-native")
    assert snapshot["state"] == "failed"
    assert snapshot["last_event_type"] == "StepFailed"
    task = yaml.safe_load((tmp_path / ".omo/tasks/active/TASK-EXACT-NATIVE.yaml").read_text())
    assert task["status"] == "failed"
    assert task["dispatch_id"] == "dispatch-exact-native"
    assert task["run_ref"] == ".omo/workers/runs/dispatch-exact-native.yaml"
    run = yaml.safe_load((tmp_path / task["run_ref"]).read_text())
    assert run["status"] == "failed"
    assert run["error"] == "manual_transport_failed:runner_failed"


def test_native_coordinator_converts_runner_exception_to_terminal_failure(tmp_path: Path, monkeypatch) -> None:
    registry, request, values = _setup(tmp_path)
    monkeypatch.setattr("omo.workflow_dispatch_helpers._verify_approval_signature", lambda *_args: None)
    monkeypatch.setattr("omo.creator_manual_transport._verify_approval_signature", lambda *_args: None)
    monkeypatch.setattr(
        "omo.creator_manual_native_executor._validate_creator_confirmation", lambda *_args, **_kwargs: None
    )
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
            capability_health={
                "status": "healthy",
                "capabilities": {"bos-service:runtime.environment.switch": {"available": True}},
            },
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
    monkeypatch.setattr(
        "omo.creator_manual_native_executor._validate_creator_confirmation", lambda *_args, **_kwargs: None
    )
    monkeypatch.setattr("omo.creator_manual_transport._validate_creator_confirmation", lambda *_args, **_kwargs: None)

    result = dispatch_admitted_workflow(
        tmp_path,
        task_id="TASK-EXACT-NATIVE",
        worker_id="creator-manual",
        allowed_write_paths=["reports/"],
        backend="creator-manual",
        required_capabilities=["bos-service:runtime.environment.switch"],
        capability_health={
            "status": "healthy",
            "capabilities": {"bos-service:runtime.environment.switch": {"available": True}},
        },
        workflow_run_id="run-exact-native",
        request_identity=values["request_identity"],
        native_transport_request=request,
        creator_confirmation=values["confirmation"],
        native_runner=lambda command, cwd: (
            0,
            "native dispatch",
            _digest("native dispatch"),
            {
                "protocol": ACK_PROTOCOL,
                "worker_id": "creator-manual",
                "task_id": "TASK-EXACT-NATIVE",
                "dispatch_id": "dispatch-exact-native",
                "state": "settled_observed",
                "evidence_digest": _digest("native dispatch"),
            },
        ),
        ttl_seconds=86400,
    )

    assert result["dispatch_state"] == "completed"
    assert result["snapshot_state"] == "succeeded"

    task = yaml.safe_load((tmp_path / ".omo/tasks/active/TASK-EXACT-NATIVE.yaml").read_text())
    assert task["status"] == "in_progress"
    assert task["assigned_to"] == "creator-manual"
    assert task["dispatch_id"] == "dispatch-exact-native"
    assert task["run_ref"] == ".omo/workers/runs/dispatch-exact-native.yaml"

    run = yaml.safe_load((tmp_path / task["run_ref"]).read_text())
    assert run["status"] == "succeeded"
    assert run["grant_id"] == result["grant_id"]
    assert run["workflow_run_id"] == "run-exact-native"

    from omo.omo_ingress_task_execution import complete_task

    complete_task(
        tmp_path / ".omo",
        task_id="TASK-EXACT-NATIVE",
        actor="creator-manual",
        source_ref="test:native-closeout",
        evidence_paths=[".omo/workers/runs/dispatch-exact-native.yaml"],
        now="2026-12-22T00:20:00Z",
    )
    done = yaml.safe_load((tmp_path / ".omo/tasks/done/TASK-EXACT-NATIVE.yaml").read_text())
    assert done["status"] == "done"
    assert done["assigned_to"] == "creator-manual"
    assert done["dispatch_id"] == "dispatch-exact-native"
    assert done["run_ref"] == ".omo/workers/runs/dispatch-exact-native.yaml"


def test_repair_done_task_binding_from_success_evidence(tmp_path: Path) -> None:
    from omo.creator_manual_native_executor import repair_done_task_binding
    from omo.omo_ingress_task_execution import complete_task

    _registry, _request, _values = _setup(tmp_path)
    evidence_path = tmp_path / ".omo" / "evidence" / "native-binding.json"
    evidence_path.parent.mkdir(parents=True, exist_ok=True)
    evidence_path.write_text(
        json.dumps(
            {
                "observed_at": "2026-12-22T00:18:38Z",
                "dispatch_id": "dispatch-repair",
                "executor": "creator-manual",
                "approval": {"status": "granted", "approval_ref": ".omo/workers/runs/approval.yaml"},
                "mesh_snapshot": {
                    "workflow_run_id": "run-repair",
                    "admission": {
                        "admission_id": "admit-repair",
                        "workflow_run_id": "run-repair",
                        "step_run_ids": ["step-repair"],
                    },
                },
                "result": {
                    "status": "succeeded",
                    "task_id": "TASK-EXACT-NATIVE",
                    "dispatch_id": "dispatch-repair",
                    "workflow_run_id": "run-repair",
                    "grant_id": "admit-repair",
                    "snapshot_state": "succeeded",
                    "result_digest": "sha256:result",
                    "claim": {"worker_id": "creator-manual", "dispatch_id": "dispatch-repair"},
                    "worker_done": {"payload": {"worker_completion_receipt": {"receipt_digest": "sha256:receipt"}}},
                },
            },
            sort_keys=True,
        )
    )
    complete_task(
        tmp_path / ".omo",
        task_id="TASK-EXACT-NATIVE",
        actor="creator-manual",
        source_ref="test:repair-precondition",
        evidence_paths=[".omo/evidence/native-binding.json"],
        now="2026-12-22T00:19:00Z",
    )

    repaired = repair_done_task_binding(
        tmp_path,
        task_id="TASK-EXACT-NATIVE",
        evidence_path=evidence_path,
        actor="creator-manual-repair",
        now="2026-12-22T00:20:00Z",
    )

    task = yaml.safe_load((tmp_path / ".omo/tasks/done/TASK-EXACT-NATIVE.yaml").read_text())
    assert task["assigned_to"] == "creator-manual"
    assert task["dispatch_id"] == "dispatch-repair"
    assert task["run_ref"] == ".omo/workers/runs/dispatch-repair.yaml"
    assert task["metadata"]["binding_repair"]["original_sha256"] == repaired["original_task_sha256"]
    assert list((tmp_path / ".omo/backups").glob("*"))
    run = yaml.safe_load((tmp_path / task["run_ref"]).read_text())
    assert run["status"] == "succeeded"
    assert run["grant_id"] == "admit-repair"
    artifact_path = Path(repaired["artifact_ref"])
    assert artifact_path.exists()
    artifact = json.loads(artifact_path.read_text())
    assert artifact["status"] == "applied"
    assert artifact["original_task_sha256"] == repaired["original_task_sha256"]


def test_repair_done_task_binding_validates_before_new_run_write(tmp_path: Path, monkeypatch) -> None:
    import omo.creator_manual_native_executor as native_executor
    from omo.creator_manual_native_executor import repair_done_task_binding
    from omo.omo_ingress_task_execution import complete_task

    _registry, _request, _values = _setup(tmp_path)
    evidence_path = tmp_path / ".omo" / "evidence" / "native-binding-invalid.json"
    evidence_path.parent.mkdir(parents=True, exist_ok=True)
    evidence_path.write_text(
        json.dumps(
            {
                "observed_at": "2026-12-22T00:18:38Z",
                "dispatch_id": "dispatch-repair-invalid",
                "executor": "creator-manual",
                "approval": {"status": "granted", "approval_ref": ".omo/workers/runs/approval.yaml"},
                "mesh_snapshot": {
                    "workflow_run_id": "run-repair-invalid",
                    "admission": {
                        "admission_id": "admit-repair-invalid",
                        "workflow_run_id": "run-repair-invalid",
                        "step_run_ids": ["step-repair-invalid"],
                    },
                },
                "result": {
                    "status": "succeeded",
                    "task_id": "TASK-EXACT-NATIVE",
                    "dispatch_id": "dispatch-repair-invalid",
                    "workflow_run_id": "run-repair-invalid",
                    "grant_id": "admit-repair-invalid",
                    "snapshot_state": "succeeded",
                    "result_digest": "sha256:result",
                    "claim": {"worker_id": "creator-manual", "dispatch_id": "dispatch-repair-invalid"},
                    "worker_done": {"payload": {"worker_completion_receipt": {"receipt_digest": "sha256:receipt"}}},
                },
            },
            sort_keys=True,
        )
    )
    complete_task(
        tmp_path / ".omo",
        task_id="TASK-EXACT-NATIVE",
        actor="creator-manual",
        source_ref="test:repair-invalid-precondition",
        evidence_paths=[".omo/evidence/native-binding-invalid.json"],
        now="2026-12-22T00:19:00Z",
    )
    task_path = tmp_path / ".omo/tasks/done/TASK-EXACT-NATIVE.yaml"
    original_bytes = task_path.read_bytes()
    monkeypatch.setattr(native_executor, "validate_task_data", lambda *_args, **_kwargs: ["forced_invalid"])

    with pytest.raises(NativeCreatorManualExecutorError, match="invalid repaired task"):
        repair_done_task_binding(
            tmp_path,
            task_id="TASK-EXACT-NATIVE",
            evidence_path=evidence_path,
            actor="creator-manual-repair",
            now="2026-12-22T00:20:00Z",
        )

    assert task_path.read_bytes() == original_bytes
    assert not (tmp_path / ".omo/workers/runs/dispatch-repair-invalid.yaml").exists()
    assert not list((tmp_path / ".omo/backups").glob("*"))


def test_repair_done_task_binding_rolls_back_when_artifact_write_fails(tmp_path: Path, monkeypatch) -> None:
    import omo.creator_manual_native_executor as native_executor
    from omo.creator_manual_native_executor import repair_done_task_binding
    from omo.omo_ingress_task_execution import complete_task

    _setup(tmp_path)
    evidence_path = tmp_path / ".omo/evidence/native-binding-failure.json"
    evidence_path.parent.mkdir(parents=True, exist_ok=True)
    evidence_path.write_text(
        json.dumps(
            {
                "observed_at": "2026-12-22T00:18:38Z",
                "dispatch_id": "dispatch-repair-failure",
                "executor": "creator-manual",
                "approval": {"status": "granted", "approval_ref": ".omo/workers/runs/approval.yaml"},
                "mesh_snapshot": {
                    "workflow_run_id": "run-repair-failure",
                    "admission": {
                        "admission_id": "admit-repair-failure",
                        "workflow_run_id": "run-repair-failure",
                        "step_run_ids": ["step-repair-failure"],
                    },
                },
                "result": {
                    "status": "succeeded",
                    "task_id": "TASK-EXACT-NATIVE",
                    "dispatch_id": "dispatch-repair-failure",
                    "workflow_run_id": "run-repair-failure",
                    "grant_id": "admit-repair-failure",
                    "snapshot_state": "succeeded",
                    "result_digest": "sha256:result",
                    "claim": {"worker_id": "creator-manual", "dispatch_id": "dispatch-repair-failure"},
                    "worker_done": {"payload": {"worker_completion_receipt": {"receipt_digest": "sha256:receipt"}}},
                },
            }
        )
    )
    complete_task(
        tmp_path / ".omo",
        task_id="TASK-EXACT-NATIVE",
        actor="creator-manual",
        source_ref="test:repair-write-failure",
        evidence_paths=[".omo/evidence/native-binding-failure.json"],
        now="2026-12-22T00:19:00Z",
    )
    task_path = tmp_path / ".omo/tasks/done/TASK-EXACT-NATIVE.yaml"
    original = task_path.read_bytes()
    real_write = native_executor.write_text_atomic

    def fail_artifact(path, payload):
        if path.name.endswith("native-binding-repair-20261222T002000Z.json"):
            raise OSError("injected artifact write failure")
        return real_write(path, payload)

    monkeypatch.setattr(native_executor, "write_text_atomic", fail_artifact)
    with pytest.raises(OSError, match="injected artifact write failure"):
        repair_done_task_binding(
            tmp_path,
            task_id="TASK-EXACT-NATIVE",
            evidence_path=evidence_path,
            actor="creator-manual-repair",
            now="2026-12-22T00:20:00Z",
        )
    assert task_path.read_bytes() == original
    assert not list((tmp_path / ".omo/backups").glob("*"))
    assert not list((tmp_path / ".omo/evidence").glob("*native-binding-repair*"))


def test_candidate_registry_remains_declared_and_disabled() -> None:
    registry = yaml.safe_load((Path(__file__).parents[1] / ".omo" / "_truth" / "registry" / "workers.yaml").read_text())
    worker = next(item for item in registry["workers"] if item.get("id") == "creator-manual")
    assert worker["enabled"] is True
    assert worker["admission_state"] == "admitted"
    transport = worker["transports"]["acp_stdio"]
    assert transport["worker_ack_protocol"] == ACK_PROTOCOL
    assert worker["write_scope"]["mode"] == "human_gated"
    assert worker["supervision"]["controller_approval"] == "required"
