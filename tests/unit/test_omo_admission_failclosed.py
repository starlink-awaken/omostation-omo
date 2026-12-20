from __future__ import annotations

import sys
import types
from pathlib import Path

import pytest
import yaml

import omo.omo_worker_dispatch as worker_dispatch
from omo.omo_admission import evaluate_worker_envelope
from omo.omo_worker_status import collect_worker_status, update_dispatch_checkpoint


def _write_yaml(path: Path, value: object) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(yaml.safe_dump(value, sort_keys=False), encoding="utf-8")


def _write_valid_envelope(root: Path, *, contract_ref: str = "spaces/contract.yaml", **context: object) -> None:
    payload = {
        "space_ref": "spaces/system-space.yaml",
        "membership_ref": "limited-membership",
        "action": "project.dispatch",
        "admission_contract_ref": contract_ref,
        **context,
    }
    _write_yaml(root / ".omo/workers/runs/envelope.yaml", {"execution_context": payload})


def _write_valid_contract_and_matrix(root: Path) -> None:
    _write_yaml(
        root / "spaces/contract.yaml",
        {
            "admission_matrix_ref": "spaces/matrix.yaml",
            "capability_bindings": [
                {"membership_ref": "limited-membership", "capabilities": ["project.dispatch"]}
            ],
        },
    )
    _write_yaml(
        root / "spaces/matrix.yaml",
        {
            "rules": [
                {
                    "action": "project.dispatch",
                    "required_capabilities": ["project.dispatch"],
                    "decision": "conditional_approval",
                }
            ]
        },
    )


def test_admission_rejects_absolute_envelope_reference(tmp_path: Path) -> None:
    envelope = tmp_path / "envelope.yaml"
    _write_yaml(envelope, {"execution_context": {}})

    result = evaluate_worker_envelope(tmp_path, envelope)

    assert result["decision"] == "deny"
    assert result["error_code"] == "INVALID_ENVELOPE"
    assert result["missing_context_fields"] == ["envelope_ref"]


def test_admission_rejects_parent_escape_and_symlink_envelope(tmp_path: Path) -> None:
    outside = tmp_path.parent / "outside-envelope.yaml"
    _write_yaml(outside, {"execution_context": {}})
    _write_yaml(tmp_path / ".omo/workers/runs/inside.yaml", {"execution_context": {}})

    escaped = evaluate_worker_envelope(
        tmp_path,
        Path(".omo/workers/runs/../../../../outside-envelope.yaml"),
    )
    assert escaped["error_code"] == "INVALID_ENVELOPE"

    link = tmp_path / ".omo/workers/runs/linked.yaml"
    link.symlink_to(outside)
    linked = evaluate_worker_envelope(tmp_path, Path(".omo/workers/runs/linked.yaml"))
    assert linked["error_code"] == "INVALID_ENVELOPE"


def test_admission_rejects_absolute_contract_and_matrix_refs(tmp_path: Path) -> None:
    _write_valid_envelope(tmp_path, contract_ref=str(tmp_path / "contract.yaml"))
    _write_yaml(tmp_path / "contract.yaml", {"admission_matrix_ref": "spaces/matrix.yaml"})
    absolute_contract = evaluate_worker_envelope(tmp_path, Path(".omo/workers/runs/envelope.yaml"))
    assert absolute_contract["error_code"] == "INVALID_ADMISSION_CONTRACT"

    _write_valid_envelope(tmp_path)
    _write_yaml(tmp_path / "spaces/contract.yaml", {"admission_matrix_ref": str(tmp_path / "matrix.yaml")})
    absolute_matrix = evaluate_worker_envelope(tmp_path, Path(".omo/workers/runs/envelope.yaml"))
    assert absolute_matrix["error_code"] == "INVALID_ADMISSION_MATRIX"


def test_admission_fail_closes_non_mapping_contract_and_matrix(tmp_path: Path) -> None:
    _write_valid_envelope(tmp_path)
    _write_yaml(tmp_path / "spaces/contract.yaml", ["not-a-mapping"])
    contract_result = evaluate_worker_envelope(tmp_path, Path(".omo/workers/runs/envelope.yaml"))
    assert contract_result["decision"] == "deny"
    assert contract_result["error_code"] == "INVALID_ADMISSION_CONTRACT"

    _write_yaml(tmp_path / "spaces/contract.yaml", {"admission_matrix_ref": "spaces/matrix.yaml"})
    _write_yaml(tmp_path / "spaces/matrix.yaml", ["not-a-mapping"])
    matrix_result = evaluate_worker_envelope(tmp_path, Path(".omo/workers/runs/envelope.yaml"))
    assert matrix_result["decision"] == "deny"
    assert matrix_result["error_code"] == "INVALID_ADMISSION_MATRIX"


def test_admission_fail_closes_non_list_required_capabilities(tmp_path: Path) -> None:
    _write_valid_contract_and_matrix(tmp_path)
    _write_valid_envelope(tmp_path, required_capabilities="project.dispatch")
    context_result = evaluate_worker_envelope(tmp_path, Path(".omo/workers/runs/envelope.yaml"))
    assert context_result["decision"] == "deny"
    assert context_result["error_code"] == "INVALID_EXECUTION_CONTEXT"
    assert context_result["missing_context_fields"] == ["required_capabilities"]

    _write_valid_envelope(tmp_path)
    _write_yaml(
        tmp_path / "spaces/matrix.yaml",
        {"rules": [{"action": "project.dispatch", "required_capabilities": "project.dispatch"}]},
    )
    matrix_result = evaluate_worker_envelope(tmp_path, Path(".omo/workers/runs/envelope.yaml"))
    assert matrix_result["decision"] == "deny"
    assert matrix_result["error_code"] == "INVALID_ADMISSION_MATRIX"


def _write_worker_state(root: Path, omo_dir: Path) -> tuple[Path, Path]:
    active = omo_dir / "tasks/active"
    runs = omo_dir / "workers/runs"
    active.mkdir(parents=True, exist_ok=True)
    runs.mkdir(parents=True, exist_ok=True)
    dispatch_path = runs / "dispatch-absolute-dispatch.yaml"
    checkpoint_path = runs / "dispatch-absolute-checkpoint.md"
    _write_yaml(
        active / "TASK-ABSOLUTE.yaml",
        {"id": "TASK-ABSOLUTE", "run_ref": ".omo/workers/runs/dispatch-absolute-dispatch.yaml"},
    )
    _write_yaml(
        dispatch_path,
        {
            "task_id": "TASK-ABSOLUTE",
            "worker_id": "codex",
            "dispatch_state": "active",
            "lease": {},
            "execution": {"checkpoint_refs": [".omo/workers/runs/dispatch-absolute-checkpoint.md"]},
            "reclaim": {},
        },
    )
    return dispatch_path, checkpoint_path


def test_worker_status_uses_absolute_omo_dir_for_relative_run_and_checkpoint_refs(tmp_path: Path) -> None:
    omo_dir = tmp_path / "external-state/.omo"
    dispatch_path, checkpoint_path = _write_worker_state(tmp_path, omo_dir)

    status = collect_worker_status(tmp_path, omo_dir=omo_dir)
    assert status["active_dispatches"] == 1

    updated = update_dispatch_checkpoint(
        tmp_path,
        "dispatch-absolute",
        "validated absolute state root",
        ["src/example.py"],
        "checkpoint written",
        now="2026-12-20T00:00:00Z",
        omo_dir=omo_dir,
    )

    assert updated["dispatch_state"] == "checkpointed"
    assert "validated absolute state root" in checkpoint_path.read_text(encoding="utf-8")
    assert not (tmp_path / ".omo/workers/runs/dispatch-absolute-checkpoint.md").exists()
    assert dispatch_path.exists()


def test_yield_task_uses_absolute_omo_dir_for_relative_run_ref(tmp_path: Path, monkeypatch) -> None:
    omo_dir = tmp_path / "external-state/.omo"
    dispatch_path, _ = _write_worker_state(tmp_path, omo_dir)
    seen: dict[str, Path] = {}

    def fake_yield_task_to_planned(path: Path, **_kwargs):
        seen["omo_dir"] = path
        return {"id": "TASK-ABSOLUTE"}

    monkeypatch.setattr(worker_dispatch, "yield_task_to_planned", fake_yield_task_to_planned)

    assert worker_dispatch.yield_task(tmp_path, "TASK-ABSOLUTE", "test reason", omo_dir=omo_dir) == 0
    assert seen["omo_dir"] == omo_dir
    yielded = yaml.safe_load(dispatch_path.read_text(encoding="utf-8"))
    assert yielded["dispatch_state"] == "yielded"
    assert yielded["reclaim"]["required"] is True


def test_worker_status_keeps_relative_omo_dir_compatibility(tmp_path: Path) -> None:
    _write_worker_state(tmp_path, tmp_path / ".omo")

    updated = update_dispatch_checkpoint(
        tmp_path,
        "dispatch-absolute",
        "validated relative state root",
        [],
        "relative checkpoint written",
        now="2026-12-20T00:00:00Z",
        omo_dir=".omo",
    )

    assert updated["dispatch_state"] == "checkpointed"
    assert (tmp_path / ".omo/workers/runs/dispatch-absolute-checkpoint.md").exists()


@pytest.mark.parametrize("field", ["space_ref", "membership_ref", "action"])
def test_admission_fail_closes_non_string_context_fields(tmp_path: Path, field: str) -> None:
    _write_valid_contract_and_matrix(tmp_path)
    _write_valid_envelope(tmp_path, **{field: {"invalid": True}})

    result = evaluate_worker_envelope(tmp_path, Path(".omo/workers/runs/envelope.yaml"))

    assert result["decision"] == "deny"
    assert result["error_code"] == "INVALID_EXECUTION_CONTEXT"
    assert result["missing_context_fields"] == [field]


def test_admission_returns_stable_denial_for_malformed_yaml(tmp_path: Path) -> None:
    envelope_path = tmp_path / ".omo/workers/runs/envelope.yaml"
    envelope_path.parent.mkdir(parents=True, exist_ok=True)
    envelope_path.write_text("execution_context: [unterminated\n", encoding="utf-8")
    envelope_result = evaluate_worker_envelope(tmp_path, Path(".omo/workers/runs/envelope.yaml"))
    assert envelope_result["error_code"] == "INVALID_ENVELOPE"

    _write_valid_envelope(tmp_path)
    contract_path = tmp_path / "spaces/contract.yaml"
    contract_path.parent.mkdir(parents=True, exist_ok=True)
    contract_path.write_text("admission_matrix_ref: [unterminated\n", encoding="utf-8")
    contract_result = evaluate_worker_envelope(tmp_path, Path(".omo/workers/runs/envelope.yaml"))
    assert contract_result["error_code"] == "INVALID_ADMISSION_CONTRACT"

    _write_valid_contract_and_matrix(tmp_path)
    (tmp_path / "spaces/matrix.yaml").write_text("rules: [unterminated\n", encoding="utf-8")
    matrix_result = evaluate_worker_envelope(tmp_path, Path(".omo/workers/runs/envelope.yaml"))
    assert matrix_result["error_code"] == "INVALID_ADMISSION_MATRIX"


def test_dispatch_task_external_omo_dir_uses_absolute_display_paths(tmp_path: Path, monkeypatch) -> None:
    root = tmp_path / "workspace"
    omo_dir = tmp_path / "external-state/.omo"
    active_dir = omo_dir / "tasks/active"
    registry_dir = omo_dir / "_truth/registry"
    active_dir.mkdir(parents=True)
    registry_dir.mkdir(parents=True)
    _write_yaml(
        registry_dir / "workers.yaml",
        {
            "workers": [
                {
                    "id": "worker-a",
                    "enabled": True,
                    "admission_state": "admitted",
                    "transports": {
                        "acp_stdio": {
                            "command": "echo acp",
                            "worker_ack_protocol": "omo-worker-origin-ack/v1",
                        }
                    },
                    "capabilities": ["workflow.execute", "runtime"],
                }
            ]
        },
    )
    _write_yaml(
        active_dir / "TASK-EXTERNAL.yaml",
        {
            "id": "TASK-EXTERNAL",
            "title": "External OMO dispatch",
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
            "evidence_required": ["worker review"],
            "deliverables": ["docs/result.md"],
            "test_plan": ["pytest"],
        },
    )
    monkeypatch.setattr(worker_dispatch, "_bridge_dispatch_to_mesh", lambda *args, **kwargs: None)

    class FakeWorkflowMeshStore:
        def __init__(self, _omo):
            pass

        def snapshot(self, _run_id):
            return {}

    monkeypatch.setitem(
        sys.modules,
        "omo.workflow_mesh",
        types.SimpleNamespace(WorkflowMeshStore=FakeWorkflowMeshStore),
    )
    monkeypatch.setitem(
        sys.modules,
        "omo.worker_lifecycle",
        types.SimpleNamespace(new_worker_ack_origin_proof=lambda: "sha256:" + "d" * 64),
    )
    packet = {
        "workflow_run_id": "run-external-omo",
        "trace_id": "trace-external-omo",
        "request_identity": {
            "packet_id": "WP-EXTERNAL-OMO",
            "packet_hash": "sha256:" + "a" * 64,
            "bet_id": "BET-EXTERNAL-OMO",
            "instruction_binding": {"instruction_ref": "repo://instructions/v1"},
        },
        "admission": {
            "admission_id": "admit-external-omo",
            "step_run_ids": ["step-external-omo"],
            "policy_digest": "sha256:" + "b" * 64,
        },
    }

    result = worker_dispatch.dispatch_task(
        root,
        task_id="TASK-EXTERNAL",
        worker_id="worker-a",
        allowed_write_paths=["docs/"],
        workflow_packet=packet,
        worker_ack_origin_proof="sha256:" + "c" * 64,
        omo_dir=omo_dir,
        now="2026-12-20T00:00:00Z",
    )

    assert result["dispatch_path"].startswith(str(omo_dir))
    prompt = Path(result["prompt_path"]).read_text(encoding="utf-8")
    assert str(active_dir / "TASK-EXTERNAL.yaml") in prompt
