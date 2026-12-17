"""TDD tests for omo ledger episode-* entry points (item 110 / e2633).

Synthetic temporary ledger only: every test builds a fresh sqlite3 ledger under
tmp_path and a fake .omo workspace; no active ledger/Task is ever touched.
Contract is anchored to the CLI parser dest names and the receipt JSON emitted
by _emit_receipt (stdout).
"""

from __future__ import annotations

import json

import pytest

from omo.event_ledger.surface import EventLedgerSurface
from omo.omo_episode import _cmd_episode_bind, _cmd_episode_create, _cmd_episode_status

# ---------------------------------------------------------------- fixtures

WORKER_YAML = """\
workers:
  - id: coder-e2e
    enabled: true
    admission_state: admitted
    frontend_labels: [pi, oh-my-pi]
    provenance:
      approved_by: principal:creator
      approval_ref: owner-dm:msg_episode_test_approval
      artifact_sha256: aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa
    transports:
      cli_prompt:
        command: /bin/echo
        worker_ack_protocol: omo-worker-origin-ack/v1
  - id: coder-pending
    enabled: true
    admission_state: pending
    frontend_labels: [pi, oh-my-pi]
    provenance:
      approved_by: principal:creator
      approval_ref: owner-dm:msg_episode_test_approval
      artifact_sha256: bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb
    transports:
      cli_prompt:
        command: /bin/echo
        worker_ack_protocol: omo-worker-origin-ack/v1
"""

TASK_ACTIVE = """\
id: TASK-E2E0001
title: E2E executable task (pending)
status: pending
assigned_to: ""
dispatch_id: ""
run_ref: ""
approval_ref: ""
review_ref: ""
knowledge_refs: []
handoff_refs: []
risk_level: L1
allowed_operation_level: L1
human_approval_required: false
source_docs:
  - doc:episode-e2e
entry_gate: []
evidence_required:
  - evidence:ledger-smoke
test_plan:
  - step: isolated ledger smoke
"""

TASK_CANDIDATE = TASK_ACTIVE.replace(
    "id: TASK-E2E0001", "id: TASK-E2E0002"
).replace("status: pending", "status: candidate").replace(
    "TASK-E2E0001", "TASK-E2E0002"
)


def call(capsys, surface, fn, params):
    """Invoke a _cmd_* entry and return the emitted receipt JSON."""
    rc = fn(surface, params, True)
    out = capsys.readouterr().out
    return json.loads(out)


@pytest.fixture()
def workspace(tmp_path, monkeypatch, capsys):
    """Fresh synthetic .omo workspace + ledger; cwd-switched; role binding active."""
    (tmp_path / ".omo" / "tasks" / "active").mkdir(parents=True)
    (tmp_path / ".omo" / "tasks" / "planned").mkdir(parents=True)
    (tmp_path / ".omo" / "_truth" / "registry").mkdir(parents=True)
    (tmp_path / ".omo" / "tasks" / "active" / "TASK-E2E0001.yaml").write_text(TASK_ACTIVE)
    (tmp_path / ".omo" / "tasks" / "active" / "TASK-E2E0002.yaml").write_text(TASK_CANDIDATE)
    (tmp_path / ".omo" / "_truth" / "registry" / "workers.yaml").write_text(WORKER_YAML)
    monkeypatch.chdir(tmp_path)
    surface = EventLedgerSurface(db_path=str(tmp_path / "ledger.sqlite3"))
    # prerequisite: active role binding so episode-create authority passes
    from omo.omo_ledger import _cmd_sovereignty_assign

    out = call(
        capsys,
        surface,
        _cmd_sovereignty_assign,
        {
            "principal_id": "principal:test",
            "role_id": "role:test",
            "responsibilities": "authorize-episode",
        },
    )
    assert out["ok"] is True, out
    return tmp_path


def surface_for(tmp_path) -> EventLedgerSurface:
    return EventLedgerSurface(db_path=str(tmp_path / "ledger.sqlite3"))


def create_params(workspace, **over):
    base = {
        "task_id": "TASK-E2E0001",
        "request_id": "req-001",
        "principal_id": "principal:test",
        "role_context_id": "role:test",
        "responsibility_id": "responsibility:authorize-episode",
        "executor_id": "agent:coder-e2e",
        "backend_label": "pi",
        "worker_id": "coder-e2e",
        # explicit omo_dir: find_omo_dir resolves the module-level WORKSPACE_ROOT
        # (import-time constant, the real ~/Workspace) before walking cwd, so cwd
        # alone can never point the service at the synthetic workspace.
        "omo_dir": str(workspace / ".omo"),
    }
    base.update(over)
    return base


def grant_mandate(capsys, surface, episode_id: str) -> str:
    from omo.omo_ledger_mandates import _cmd_mandate_grant

    out = call(
        capsys,
        surface,
        _cmd_mandate_grant,
        {
            "mandate_id": "mandate:e2e-main",
            "episode_id": episode_id,
            "executor_id": "agent:coder-e2e",
            "capability": ["bos://tasks/TASK-E2E0001"],
            "autonomy_level": "A1",
            "risk_ceiling": "R1",
            "approval_mode": "matrix",
            "disclosure_policy": "disclosure:standard",
            "budget_limit": "10",
            "budget_unit": "call",
            "revocable": True,
            "principal_id": "principal:test",
            "role_context_id": "role:test",
            "responsibility_id": "responsibility:authorize-episode",
        },
    )
    assert out["ok"] is True, out
    return out["mandate_id"]


def bind_params(workspace, episode_id: str, mandate_id: str, **over) -> dict:
    base = {
        "episode_id": episode_id,
        "mandate_id": mandate_id,
        "principal_id": "principal:test",
        "omo_dir": str(workspace / ".omo"),
    }
    base.update(over)
    return base


# ---------------------------------------------------------------- create

def test_create_happy_path_deterministic_id(workspace, capsys):
    out = call(capsys, surface_for(workspace), _cmd_episode_create, create_params(workspace))
    assert out["ok"] is True
    assert out["episode_id"].startswith("episode_task_")
    assert len(out["episode_id"]) == len("episode_task_") + 20


def test_create_replay_idempotent(workspace, capsys):
    surface = surface_for(workspace)
    first = call(capsys, surface, _cmd_episode_create, create_params(workspace))
    again = call(capsys, surface, _cmd_episode_create, create_params(workspace))
    assert again["ok"] is True
    assert again["idempotent"] is True
    assert again["decision_event_id"] == first["event_id"]


def test_create_conflict_on_different_decision(workspace, capsys):
    surface = surface_for(workspace)
    first = call(capsys, surface, _cmd_episode_create, create_params(workspace))
    # same explicit episode id, different request id -> different decision payload
    out = call(
        capsys,
        surface,
        _cmd_episode_create,
        create_params(workspace, request_id="req-999", episode_id=first["episode_id"]),
    )
    assert out["ok"] is False
    assert out["reason"] == "episode_decision_conflict"


def test_create_rejects_candidate_task(workspace, capsys):
    out = call(capsys, surface_for(workspace), _cmd_episode_create, create_params(workspace, task_id="TASK-E2E0002"))
    assert out["ok"] is False
    assert out["reason"] == "task_not_executable"


def test_create_rejects_missing_task(workspace, capsys):
    out = call(capsys, surface_for(workspace), _cmd_episode_create, create_params(workspace, task_id="TASK-NOPE"))
    assert out["ok"] is False
    assert out["reason"] == "task_not_found"


def test_create_resolves_frontend_label_to_admitted_worker(workspace, capsys):
    surface = surface_for(workspace)
    out = call(
        capsys,
        surface,
        _cmd_episode_create,
        create_params(workspace, worker_id=None),
    )
    assert out["ok"] is True
    st = call(capsys, surface, _cmd_episode_status, {"episode_id": out["episode_id"]})
    assert st["decision_payload"]["worker_id"] == "coder-e2e"


def test_create_rejects_frontend_label_without_mapping(workspace, capsys):
    (workspace / ".omo" / "_truth" / "registry" / "workers.yaml").write_text(
        WORKER_YAML.replace("    frontend_labels: [pi, oh-my-pi]\n", "")
    )
    out = call(
        capsys,
        surface_for(workspace),
        _cmd_episode_create,
        create_params(workspace, worker_id=None),
    )
    assert out["ok"] is False
    assert out["reason"] == "executor_mapping_missing"


def test_create_rejects_missing_worker_provenance(workspace, capsys):
    (workspace / ".omo" / "_truth" / "registry" / "workers.yaml").write_text(
        WORKER_YAML.replace(
            "    provenance:\n"
            "      approved_by: principal:creator\n"
            "      approval_ref: owner-dm:msg_episode_test_approval\n"
            "      artifact_sha256: aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa\n",
            "",
        )
    )
    out = call(capsys, surface_for(workspace), _cmd_episode_create, create_params(workspace))
    assert out["ok"] is False
    assert out["reason"] == "worker_provenance_missing"


def test_create_rejects_active_claim_by_other_executor(workspace, capsys):
    runs = workspace / ".omo" / "workers" / "runs"
    runs.mkdir(parents=True)
    (runs / "d-1-dispatch.yaml").write_text(
        "task_id: TASK-E2E0001\nworker_id: coder-pending\ndispatch_state: active\n"
    )
    out = call(capsys, surface_for(workspace), _cmd_episode_create, create_params(workspace))
    assert out["ok"] is False
    assert out["reason"] == "governance_run_conflict"


def test_create_rejects_corrupt_governance_run_file(workspace, capsys):
    runs = workspace / ".omo" / "workers" / "runs"
    runs.mkdir(parents=True)
    (runs / "d-1-dispatch.yaml").write_text("task_id: [unterminated\n")
    out = call(capsys, surface_for(workspace), _cmd_episode_create, create_params(workspace))
    assert out["ok"] is False
    assert out["reason"] == "governance_scan_error"


def test_create_rejects_unadmitted_worker(workspace, capsys):
    out = call(
        capsys,
        surface_for(workspace),
        _cmd_episode_create,
        create_params(workspace, worker_id="coder-pending"),
    )
    assert out["ok"] is False
    assert out["reason"] == "not_admitted"


def test_create_rejects_non_agent_executor(workspace, capsys):
    out = call(
        capsys,
        surface_for(workspace),
        _cmd_episode_create,
        create_params(workspace, executor_id="oh-my-pi"),
    )
    assert out["ok"] is False
    assert out["reason"] == "invalid_executor_id"


# ---------------------------------------------------------------- bind + status

def test_bind_and_status_full_chain(workspace, capsys):
    surface = surface_for(workspace)
    created = call(capsys, surface, _cmd_episode_create, create_params(workspace))
    episode_id = created["episode_id"]
    mandate_id = grant_mandate(capsys, surface, episode_id)
    out = call(capsys, surface, _cmd_episode_bind, bind_params(workspace, episode_id, mandate_id))
    assert out["ok"] is True
    # idempotent replay: same binding event, no second event written
    replay = call(capsys, surface, _cmd_episode_bind, bind_params(workspace, episode_id, mandate_id))
    assert replay["ok"] is True
    assert replay["event_id"] == out["event_id"]
    # status: decoded payload, bindings, verified chain
    status = call(capsys, surface, _cmd_episode_status, {"episode_id": episode_id, "omo_dir": str(workspace / ".omo")})
    assert status["ok"] is True
    assert status["decision_payload"].get("task_id") == "TASK-E2E0001"
    assert status["chain_ok"] is True
    assert [b["mandate_id"] for b in status["bindings"]] == [mandate_id]


def test_bind_unknown_episode_reports_not_found(workspace, capsys):
    surface = surface_for(workspace)
    created = call(capsys, surface, _cmd_episode_create, create_params(workspace))
    mandate_id = grant_mandate(capsys, surface, created["episode_id"])
    out = call(capsys, surface, _cmd_episode_bind, bind_params(workspace, "episode_task_nonexistent0000000", mandate_id))
    assert out["ok"] is False
    assert out["reason"] == "episode_not_found"


def test_bind_unknown_mandate(workspace, capsys):
    surface = surface_for(workspace)
    created = call(capsys, surface, _cmd_episode_create, create_params(workspace))
    out = call(capsys, surface, _cmd_episode_bind, bind_params(workspace, created["episode_id"], "mandate:nope"))
    assert out["ok"] is False
    assert out["reason"] == "mandate_not_found"


def test_bind_cross_episode_rejected(workspace, capsys):
    surface = surface_for(workspace)
    ep1 = call(capsys, surface, _cmd_episode_create, create_params(workspace))["episode_id"]
    ep2 = call(capsys, surface, _cmd_episode_create, create_params(workspace, request_id="req-002"))["episode_id"]
    mandate2 = grant_mandate(capsys, surface, ep2)
    out = call(capsys, surface, _cmd_episode_bind, bind_params(workspace, ep1, mandate2))
    assert out["ok"] is False
    assert out["reason"] == "mandate_episode_mismatch"


def test_status_unknown_episode(workspace, capsys):
    out = call(
        capsys,
        surface_for(workspace),
        _cmd_episode_status,
        {"episode_id": "episode_task_nonexistent0000000", "omo_dir": str(workspace / ".omo")},
    )
    assert out["ok"] is False
    assert out["reason"] == "episode_not_found"


def test_status_verify_accepts_different_verifier_with_evidence(workspace, capsys):
    surface = surface_for(workspace)
    created = call(capsys, surface, _cmd_episode_create, create_params(workspace))
    out = call(
        capsys,
        surface,
        _cmd_episode_status,
        {
            "episode_id": created["episode_id"],
            "verify": True,
            "verifier_id": "principal:independent-reviewer",
            "evidence_ref": ["evidence:ledger-smoke"],
        },
    )
    assert out["ok"] is True
    assert out["verified"] is True
    assert out["implementer_id"] == "agent:coder-e2e"
    assert out["verifier_id"] == "principal:independent-reviewer"


def test_status_verify_rejects_implementer_as_verifier(workspace, capsys):
    surface = surface_for(workspace)
    created = call(capsys, surface, _cmd_episode_create, create_params(workspace))
    out = call(
        capsys,
        surface,
        _cmd_episode_status,
        {
            "episode_id": created["episode_id"],
            "verify": True,
            "verifier_id": "agent:coder-e2e",
            "evidence_ref": ["evidence:ledger-smoke"],
        },
    )
    assert out["ok"] is False
    assert out["reason"] == "verification_rejected"


def test_status_verify_rejects_missing_evidence(workspace, capsys):
    surface = surface_for(workspace)
    created = call(capsys, surface, _cmd_episode_create, create_params(workspace))
    out = call(
        capsys,
        surface,
        _cmd_episode_status,
        {
            "episode_id": created["episode_id"],
            "verify": True,
            "verifier_id": "principal:independent-reviewer",
        },
    )
    assert out["ok"] is False
    assert out["reason"] == "verification_rejected"
