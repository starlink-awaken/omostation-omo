"""Contract tests for the two-phase unclaimed-run recovery broker.

BET-Y2Q4-T10-394 (architecture B): read-only `preflight-recovery` plus the
digest-bound, operator-confirmed `recover-unclaimed-run`. Every test is
hermetic: a temporary workspace, a seeded clone identity, and no production
`~/.omo`, authority store, or real recovery execution.
"""

from __future__ import annotations

import hashlib
import json
import uuid
from pathlib import Path
from typing import Any

import pytest
import yaml

from omo.workflow import claims_authority, lifecycle
from omo.workflow.claims_authority import AuthorityError

RUN_ID = "run-misbound"
ORIGINAL_ACTOR = "agent-old"
IDENTITY_ACTOR = "agent-a"
NOW = "2026-12-04T12:00:00Z"


def _digest(seed: str) -> str:
    return f"sha256:{hashlib.sha256(seed.encode()).hexdigest()}"


def _write_clone_identity(tmp_path: Path) -> None:
    git_dir = tmp_path / ".git"
    git_dir.mkdir(parents=True, exist_ok=True)
    identity = {
        "schema": "agent-clone-identity/v2",
        "actor_id": IDENTITY_ACTOR,
        "delivery_attempt_id": "attempt-a",
        "canonical_root": str(tmp_path),
        "frozen_root_sha": "a" * 40,
        "transport": {},
    }
    provenance = {
        "schema": "clone-provenance/v2",
        "working_branch": f"agent/{IDENTITY_ACTOR}--attempt-a",
        "repository": {"canonical_repository": "github.com/starlink-awaken/omostation"},
    }
    readiness = {"schema": "agent-clone-readiness/v1", "receipt_digest": "4" * 64}
    for name, payload in (
        ("agent-clone-identity.json", identity),
        ("agent-clone-provenance.json", provenance),
        ("agent-clone-readiness.json", readiness),
    ):
        (git_dir / name).write_text(json.dumps(payload, sort_keys=True, separators=(",", ":")), encoding="utf-8")
    (git_dir / "HEAD").write_text("a" * 40 + "\n", encoding="utf-8")


def _seed_misbound_run(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    run_actor: str = ORIGINAL_ACTOR,
    status: str = "active",
    claims: list[dict[str, Any]] | None = None,
    run_locks: bool = True,
) -> tuple[dict[str, Any], Path, Path]:
    """Active run whose historical actor differs from the clone identity."""
    monkeypatch.setattr(lifecycle, "WORKSPACE", tmp_path)
    _write_clone_identity(tmp_path)
    registry: dict[str, Any] = {
        "runner": {
            "workspace_root": str(tmp_path),
            "run_state_dir": "runs",
            "lock_state_dir": "locks",
            "ledger_path": "events.jsonl",
        }
    }
    lock_path = tmp_path / "locks/path_existing.py.lock.yaml"
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    lock_path.write_text(
        yaml.safe_dump(
            {
                "run_id": RUN_ID,
                "actor": run_actor,
                "scope": "path:existing.py",
                "created_at": NOW,
                "last_heartbeat": NOW,
                "expires_at": "2026-12-05T12:00:00Z",
            },
            sort_keys=False,
        ),
        encoding="utf-8",
    )
    run_path = tmp_path / f"runs/{RUN_ID}.yaml"
    run_path.parent.mkdir(parents=True, exist_ok=True)
    run_path.write_text(
        yaml.safe_dump(
            {
                "run_id": RUN_ID,
                "workflow_id": "bet-execution",
                "status": status,
                "actor": run_actor,
                "bet_id": "BET-Y2Q4-T10-394",
                "spec_binding": {
                    "spec_ref": "repo://docs/superpowers/specs/recovery.md",
                    "content_digest": _digest("spec"),
                },
                "work_packet": {"packet_id": "WP-BET-Y2Q4-T10-394"},
                "work_packet_hash": _digest("packet"),
                "claims": claims if claims is not None else [],
                "locks": [str(lock_path)] if run_locks else [],
                "created_at": NOW,
                "updated_at": NOW,
            },
            sort_keys=False,
        ),
        encoding="utf-8",
    )
    return registry, run_path, lock_path


@pytest.fixture
def hermetic_authority(monkeypatch: pytest.MonkeyPatch, tmp_path: Path):
    """Pin every authority read to a deterministic unactivated local state."""
    monkeypatch.setattr(
        lifecycle,
        "_authority_witness_state",
        lambda: {"activation_state": "unactivated", "code": "not_activated", "witness_state": "pristine"},
    )
    monkeypatch.setattr(
        lifecycle,
        "_authority_fixed_paths",
        lambda: {"authority_dir": tmp_path / "authority", "store": tmp_path / "authority/store.sqlite3"},
    )
    monkeypatch.setattr(
        lifecycle,
        "_call_claims_authority",
        lambda _verb, _request: {"activation_state": "unactivated"},
    )


def _state_digest(tmp_path: Path) -> str:
    """Byte-level digest of every run/lock/ledger file under the workspace."""
    parts: list[str] = []
    for directory in ("runs", "locks"):
        base = tmp_path / directory
        if not base.exists():
            continue
        for path in sorted(base.rglob("*")):
            if path.is_file():
                parts.append(f"{path.name}:{hashlib.sha256(path.read_bytes()).hexdigest()}")
    ledger = tmp_path / "events.jsonl"
    if ledger.exists():
        parts.append(f"events.jsonl:{hashlib.sha256(ledger.read_bytes()).hexdigest()}")
    return hashlib.sha256("|".join(parts).encode()).hexdigest()


def _events(tmp_path: Path) -> list[dict[str, Any]]:
    ledger = tmp_path / "events.jsonl"
    if not ledger.exists():
        return []
    return [json.loads(line) for line in ledger.read_text(encoding="utf-8").splitlines() if line.strip()]


# ---------------------------------------------------------------------------
# AC2: preflight is read-only and reproducible.
# ---------------------------------------------------------------------------


def test_preflight_is_reproducible_and_writes_nothing(tmp_path, monkeypatch, hermetic_authority):
    registry, run_path, lock_path = _seed_misbound_run(tmp_path, monkeypatch)
    before = _state_digest(tmp_path)

    first = lifecycle.preflight_recovery(registry, RUN_ID)
    second = lifecycle.preflight_recovery(registry, RUN_ID)

    assert first["eligible"] is True
    assert first["reason_code"] is None
    assert first["preflight_digest"] == second["preflight_digest"]
    assert first["preflight_digest"].startswith("sha256:")
    binding = first["binding"]
    assert binding["run_actor"] == ORIGINAL_ACTOR
    assert binding["identity_actor_id"] == IDENTITY_ACTOR
    assert binding["run_claims_count"] == 0
    assert binding["authority_claim_members"] == []
    assert binding["authority_pending_mutations"] == []
    assert binding["locks"][0]["owned_by_target"] is True
    assert _state_digest(tmp_path) == before


def test_preflight_reports_actor_mismatch_binding(tmp_path, monkeypatch, hermetic_authority):
    registry, _run_path, _lock_path = _seed_misbound_run(tmp_path, monkeypatch)
    result = lifecycle.preflight_recovery(registry, RUN_ID)
    assert result["binding"]["run_actor"] != result["binding"]["identity_actor_id"]


# ---------------------------------------------------------------------------
# AC3: the happy path preserves history and releases only target locks.
# ---------------------------------------------------------------------------


def test_recovery_happy_path_blocks_run_releases_only_target_locks(tmp_path, monkeypatch, hermetic_authority):
    registry, run_path, lock_path = _seed_misbound_run(tmp_path, monkeypatch)
    other_lock = tmp_path / "locks/other_path.lock.yaml"
    other_lock.write_text(
        yaml.safe_dump({"run_id": "run-other", "actor": "agent-b", "scope": "path:other"}),
        encoding="utf-8",
    )
    preflight = lifecycle.preflight_recovery(registry, RUN_ID)
    before = _state_digest(tmp_path)

    result = lifecycle.recover_unclaimed_run(
        registry,
        RUN_ID,
        preflight_digest=preflight["preflight_digest"],
        confirm_by_principal="decision-2026-12-04-001",
    )

    payload = yaml.safe_load(run_path.read_text(encoding="utf-8"))
    assert payload["status"] == "blocked"
    assert payload["actor"] == ORIGINAL_ACTOR, "history actor must never be rewritten"
    recovery = payload["recovery"]
    assert recovery["confirmed_by_principal"] == "decision-2026-12-04-001"
    assert recovery["preflight_digest"] == preflight["preflight_digest"]
    assert recovery["original_actor"] == ORIGINAL_ACTOR
    assert recovery["identity_actor"] == IDENTITY_ACTOR
    assert recovery["run_digest_before"].startswith("sha256:")
    assert recovery["lock_set_digest_before"].startswith("sha256:")
    assert not lock_path.exists(), "target-run lock must be released"
    assert other_lock.exists(), "third-party lock must be untouched"
    assert result["released_locks"]
    assert result["run_digest_after"].startswith("sha256:")

    events = [event for event in _events(tmp_path) if event.get("event") == "agent_workflow_unclaimed_run_recovery"]
    assert len(events) == 1
    event = events[0]
    assert event["preflight_digest"] == preflight["preflight_digest"]
    assert event["run_digest_after"] == result["run_digest_after"]
    assert event["effective_claim_authority"] == "v1"
    assert event["instruction_capable"] is False
    assert before != _state_digest(tmp_path)


def test_recovery_through_shadow_active_broker_begin_settle(tmp_path, monkeypatch, hermetic_authority):
    """Shadow-active authority: recovery rides the existing begin/settle path."""
    registry, _run_path, _lock_path = _seed_misbound_run(tmp_path, monkeypatch)
    monkeypatch.setattr(lifecycle, "_authority_mode", lambda _payload: "shadow-active")
    order: list[str] = []
    settle_args: dict[str, Any] = {}

    def fake_begin(_registry, _run_id, operation, snapshot):
        order.append(f"begin:{operation}")
        return {
            "settlement_request_id": str(uuid.uuid4()),
            "mutation_batch_id": "batch-1",
            "members": [],
            "mutation_process_identity_digest": _digest("process"),
            "pre_run_digest": snapshot["run_digest"],
        }

    def fake_settle(_registry, _run_id, operation, begin, snapshot, *, outcome):
        order.append(f"settle:{operation}:{outcome}")
        settle_args["run_digest"] = snapshot["run_digest"]
        return {"sequence": 9, "receipt_digest": _digest("receipt")}

    monkeypatch.setattr(lifecycle, "_authority_begin_mutation", fake_begin)
    monkeypatch.setattr(lifecycle, "_authority_settle_mutation", fake_settle)
    preflight = lifecycle.preflight_recovery(registry, RUN_ID)

    lifecycle.recover_unclaimed_run(
        registry,
        RUN_ID,
        preflight_digest=preflight["preflight_digest"],
        confirm_by_principal="decision-1",
    )

    assert order == ["begin:close", "settle:close:applied"]
    assert settle_args["run_digest"].startswith("sha256:")


def test_recovery_begin_failure_is_fail_closed(tmp_path, monkeypatch, hermetic_authority):
    """Authority begin rejection leaves run and locks byte-identical."""
    registry, run_path, lock_path = _seed_misbound_run(tmp_path, monkeypatch)
    monkeypatch.setattr(lifecycle, "_authority_mode", lambda _payload: "shadow-active")

    def failing_begin(*_args, **_kwargs):
        raise lifecycle.WorkflowError("IDENTITY_MISMATCH")

    monkeypatch.setattr(lifecycle, "_authority_begin_mutation", failing_begin)
    preflight = lifecycle.preflight_recovery(registry, RUN_ID)
    before = _state_digest(tmp_path)
    with pytest.raises(lifecycle.WorkflowError):
        lifecycle.recover_unclaimed_run(
            registry,
            RUN_ID,
            preflight_digest=preflight["preflight_digest"],
            confirm_by_principal="decision-1",
        )
    assert _state_digest(tmp_path) == before


# ---------------------------------------------------------------------------
# AC4: dangerous states are parametrized and leave zero partial writes.
# ---------------------------------------------------------------------------


def _authority_read_override(monkeypatch, *, members=None, pending=None):
    def fake_read(_run_id):
        return {
            "available": True,
            "activation_state": "shadow-active",
            "claim_members": members or [],
            "pending_mutations": pending or [],
            "operator_required_mutations": [
                item["mutation_id"] for item in (pending or []) if item.get("operator_required")
            ],
        }

    monkeypatch.setattr(lifecycle, "_recovery_authority_read", fake_read)


DANGEROUS_CASES = {
    "not_active": dict(seed_kwargs={"status": "closed"}, expect="RECOVERY_RUN_NOT_ACTIVE"),
    "actor_same": dict(seed_kwargs={"run_actor": IDENTITY_ACTOR}, expect="RECOVERY_ACTOR_MATCHES_IDENTITY"),
    "run_has_claims": dict(
        seed_kwargs={
            "claims": [{"paths": ["x"], "surfaces": [], "locks": [], "affected_graph": {"receipt_hash": "3" * 64}}]
        },
        expect="RECOVERY_RUN_HAS_CLAIMS",
    ),
    "authority_claim_member": dict(
        authority=dict(members=[{"claim_id": "claim-1", "state": "active"}]),
        expect="RECOVERY_AUTHORITY_CLAIM_MEMBERS",
    ),
    "authority_reserved_mutation": dict(
        authority=dict(
            pending=[{"mutation_id": "m1", "operation": "close", "state": "reserved", "operator_required": False}]
        ),
        expect="RECOVERY_AUTHORITY_PENDING_MUTATION",
    ),
    "authority_unknown_mutation": dict(
        authority=dict(
            pending=[{"mutation_id": "m2", "operation": "claim", "state": "unknown", "operator_required": False}]
        ),
        expect="RECOVERY_AUTHORITY_PENDING_MUTATION",
    ),
    "authority_operator_required_mutation": dict(
        authority=dict(
            pending=[{"mutation_id": "m3", "operation": "close", "state": "settled", "operator_required": True}]
        ),
        expect="RECOVERY_AUTHORITY_PENDING_MUTATION",
    ),
}


@pytest.mark.parametrize("case", sorted(DANGEROUS_CASES))
def test_dangerous_states_fail_closed_without_partial_writes(tmp_path, monkeypatch, hermetic_authority, case):
    spec = DANGEROUS_CASES[case]
    registry, _run_path, _lock_path = _seed_misbound_run(tmp_path, monkeypatch, **spec.get("seed_kwargs", {}))
    if "authority" in spec:
        _authority_read_override(monkeypatch, **spec["authority"])
    preflight = lifecycle.preflight_recovery(registry, RUN_ID)
    assert preflight["eligible"] is False
    assert preflight["reason_code"] == spec["expect"]
    before = _state_digest(tmp_path)

    with pytest.raises(lifecycle.WorkflowError, match="RECOVERY_INELIGIBLE"):
        lifecycle.recover_unclaimed_run(
            registry,
            RUN_ID,
            preflight_digest=preflight["preflight_digest"],
            confirm_by_principal="decision-1",
        )
    assert _state_digest(tmp_path) == before


def test_third_party_and_mixed_lock_ownership_fail_closed(tmp_path, monkeypatch, hermetic_authority):
    # Third-party owner on the run's own lock file.
    registry, _run_path, lock_path = _seed_misbound_run(tmp_path, monkeypatch)
    payload = yaml.safe_load(lock_path.read_text(encoding="utf-8"))
    payload["run_id"] = "run-someone-else"
    lock_path.write_text(yaml.safe_dump(payload), encoding="utf-8")
    preflight = lifecycle.preflight_recovery(registry, RUN_ID)
    assert preflight["eligible"] is False
    assert preflight["reason_code"] == "RECOVERY_LOCK_OWNERSHIP"
    before = _state_digest(tmp_path)
    with pytest.raises(lifecycle.WorkflowError, match="RECOVERY_INELIGIBLE"):
        lifecycle.recover_unclaimed_run(
            registry,
            RUN_ID,
            preflight_digest=preflight["preflight_digest"],
            confirm_by_principal="decision-1",
        )
    assert _state_digest(tmp_path) == before

    # Mixed ownership: a second lock listed for the run belongs to another run.
    registry2, _run2, _lock2 = _seed_misbound_run(tmp_path, monkeypatch)
    foreign = tmp_path / "locks/foreign.lock.yaml"
    foreign.write_text(
        yaml.safe_dump({"run_id": "run-foreign", "actor": "agent-c", "scope": "path:foreign"}), encoding="utf-8"
    )
    run_path2 = tmp_path / f"runs/{RUN_ID}.yaml"
    payload2 = yaml.safe_load(run_path2.read_text(encoding="utf-8"))
    payload2["locks"].append(str(foreign))
    run_path2.write_text(yaml.safe_dump(payload2, sort_keys=False), encoding="utf-8")
    preflight2 = lifecycle.preflight_recovery(registry2, RUN_ID)
    assert preflight2["eligible"] is False
    assert preflight2["reason_code"] == "RECOVERY_LOCK_OWNERSHIP"


def test_confirmation_is_required_and_bound(tmp_path, monkeypatch, hermetic_authority):
    registry, _run_path, _lock_path = _seed_misbound_run(tmp_path, monkeypatch)
    preflight = lifecycle.preflight_recovery(registry, RUN_ID)
    digest = preflight["preflight_digest"]
    before = _state_digest(tmp_path)
    for confirm in (None, ""):
        with pytest.raises(lifecycle.WorkflowError, match="RECOVERY_CONFIRMATION_INVALID"):
            lifecycle.recover_unclaimed_run(
                registry,
                RUN_ID,
                preflight_digest=digest,
                confirm_by_principal=confirm,
            )
    assert _state_digest(tmp_path) == before


def test_wrong_or_drifted_preflight_digest_is_refused(tmp_path, monkeypatch, hermetic_authority):
    registry, run_path, _lock_path = _seed_misbound_run(tmp_path, monkeypatch)
    preflight = lifecycle.preflight_recovery(registry, RUN_ID)
    before = _state_digest(tmp_path)
    with pytest.raises(lifecycle.WorkflowError, match="RECOVERY_PREFLIGHT_DRIFT"):
        lifecycle.recover_unclaimed_run(
            registry,
            RUN_ID,
            preflight_digest=_digest("not-the-state"),
            confirm_by_principal="decision-1",
        )
    assert _state_digest(tmp_path) == before

    # Digest drift after approval: any run mutation invalidates the digest.
    payload = yaml.safe_load(run_path.read_text(encoding="utf-8"))
    payload["objective"] = "drift"
    run_path.write_text(yaml.safe_dump(payload, sort_keys=False), encoding="utf-8")
    drifted = _state_digest(tmp_path)
    with pytest.raises(lifecycle.WorkflowError, match="RECOVERY_PREFLIGHT_DRIFT"):
        lifecycle.recover_unclaimed_run(
            registry,
            RUN_ID,
            preflight_digest=preflight["preflight_digest"],
            confirm_by_principal="decision-1",
        )
    assert _state_digest(tmp_path) == drifted
    final = yaml.safe_load(run_path.read_text(encoding="utf-8"))
    assert "recovery" not in final
    assert final["status"] == "active"


# ---------------------------------------------------------------------------
# Authority read-only projection (claims_authority.query_run_recovery_state).
# ---------------------------------------------------------------------------


def _raw_insert_claim(store: claims_authority._AuthorityStore, claim_id: str, run_id: str) -> None:
    store._connection.execute(
        "INSERT INTO claims(claim_id, run_id, authority_claim_version, authority_lease_epoch, state,"
        " intent_or_fence_id, expires_at, identity_digest, v1_snapshot_digest)"
        " VALUES(?,?,0,0,'active',NULL,'2026-12-31T00:00:00Z',?,?)",
        (claim_id, run_id, _digest(claim_id), _digest(f"snap-{claim_id}")),
    )


def _raw_insert_batch(
    store: claims_authority._AuthorityStore,
    mutation_id: str,
    run_id: str,
    *,
    state: str,
    operator_required: int = 0,
) -> None:
    store._connection.execute(
        "INSERT INTO claim_mutation_batches(mutation_id, run_id, operation, settlement_request_id,"
        " expected_v1_run_digest, expected_v1_lockset_digest, state, operator_required, created_at)"
        " VALUES(?,?, 'close', ?, ?, ?, ?, ?, ?)",
        (
            mutation_id,
            run_id,
            f"sr-{mutation_id}",
            _digest(f"run-{mutation_id}"),
            _digest(f"lock-{mutation_id}"),
            state,
            operator_required,
            NOW,
        ),
    )


@pytest.fixture(autouse=True)
def safe_sqlite_wal_runtime(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(claims_authority, "wal_allowed_for_current", lambda: True)


def test_store_recovery_query_projects_members_and_pending(tmp_path: Path):
    store = claims_authority._AuthorityStore.connect_for_test(
        tmp_path / "authority",
        authority_id=f"test:{uuid.uuid4()}",
    )
    try:
        _raw_insert_claim(store, "claim-keep", "run-keeper")
        _raw_insert_claim(store, "claim-other", "run-other")
        _raw_insert_batch(store, "m-reserved", "run-keeper", state="reserved")
        _raw_insert_batch(store, "m-settled", "run-keeper", state="settled")
        _raw_insert_batch(store, "m-operator", "run-keeper", state="settled", operator_required=1)
        _raw_insert_batch(store, "m-unknown", "run-unknown", state="unknown")

        read = store.query_run_recovery_state("run-keeper")
        assert read["available"] is True
        assert [member["claim_id"] for member in read["claim_members"]] == ["claim-keep"]
        assert [item["mutation_id"] for item in read["pending_mutations"]] == ["m-operator", "m-reserved"]
        assert read["operator_required_mutations"] == ["m-operator"]
        # Read-only: nothing written.
        assert store.scalar("SELECT COUNT(*) FROM receipts") == 0
    finally:
        store._connection.close()


def test_module_recovery_query_requires_canonical_request(monkeypatch, tmp_path):
    monkeypatch.setattr(
        claims_authority,
        "resolve_authority_paths",
        lambda: claims_authority.AuthorityPaths(
            account_home=tmp_path,
            integration_root=tmp_path / "Workspace",
            authority_dir=tmp_path / "authority",
            store=tmp_path / "authority/store.sqlite3",
            high_water=tmp_path / "authority/high-water.json",
            backups=tmp_path / "authority/backups",
            activation_witness=tmp_path / "authority/activation-witness.json",
        ),
    )
    zero = claims_authority.query_run_recovery_state(
        {"schema": "claims-recovery-query/v1", "authority_id": "omo-claims-authority-r0", "run_id": RUN_ID}
    )
    assert zero == {
        "schema": "claims-recovery-read/v1",
        "authority_id": "omo-claims-authority-r0",
        "run_id": RUN_ID,
        "available": True,
        "activation_state": "unactivated",
        "claim_members": [],
        "pending_mutations": [],
        "operator_required_mutations": [],
    }
    with pytest.raises(AuthorityError, match="REQUEST_SCHEMA_INVALID"):
        claims_authority.query_run_recovery_state(
            {
                "schema": "claims-recovery-query/v1",
                "authority_id": "omo-claims-authority-r0",
                "run_id": RUN_ID,
                "extra": 1,
            }
        )
    with pytest.raises(AuthorityError, match="IDENTITY_MISMATCH"):
        claims_authority.query_run_recovery_state(
            {"schema": "claims-recovery-query/v1", "authority_id": "omo-claims-authority-r0", "run_id": "../escape"}
        )


def test_unavailable_authority_read_fails_preflight_closed(tmp_path, monkeypatch):
    """Any authority read gap yields an ineligible preflight, never eligible."""
    registry, _run_path, _lock_path = _seed_misbound_run(tmp_path, monkeypatch)

    def broken_read(_run_id):
        raise lifecycle.WorkflowError("RECOVERY_AUTHORITY_READ_UNAVAILABLE: AUTHORITY_STORE_CORRUPT")

    monkeypatch.setattr(lifecycle, "_recovery_authority_read", broken_read)
    result = lifecycle.preflight_recovery(registry, RUN_ID)
    assert result["eligible"] is False
    assert result["reason_code"] == "RECOVERY_AUTHORITY_READ_UNAVAILABLE"


# ---------------------------------------------------------------------------
# CLI wiring (bin/agent-workflow.py verbs).
# ---------------------------------------------------------------------------


def _write_registry_yaml(tmp_path: Path) -> Path:
    registry_path = tmp_path / "registry.yaml"
    registry_path.write_text(
        yaml.safe_dump(
            {
                "runner": {
                    "workspace_root": str(tmp_path),
                    "run_state_dir": "runs",
                    "lock_state_dir": "locks",
                    "ledger_path": "events.jsonl",
                },
                "workflows": [{"id": "bet-execution", "title": "t", "allowed_lanes": []}],
            },
            sort_keys=False,
        ),
        encoding="utf-8",
    )
    return registry_path


def _outer_runner_script() -> Path:
    return Path(__file__).resolve().parents[3] / "bin/agent-workflow.py"


def _run_cli(capsys, argv: list[str]) -> int:
    import importlib.util
    import sys as _sys

    script = _outer_runner_script()
    if not script.is_file():
        import pytest

        pytest.skip("outer-repo bin/agent-workflow.py 不在独立 omo 检出内；CLI 接线在托管克隆面验证")
    spec = importlib.util.spec_from_file_location("agent_workflow_cli_under_test", script)
    module = importlib.util.module_from_spec(spec)
    _sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    code = module.wrapped_main(argv)
    _sys.modules.pop(spec.name, None)
    return code


def test_cli_preflight_recovery_and_recover_verb(tmp_path, monkeypatch, hermetic_authority, capsys):
    registry_path = _write_registry_yaml(tmp_path)
    _seed_misbound_run(tmp_path, monkeypatch)
    rc = _run_cli(capsys, ["preflight-recovery", RUN_ID, "--registry", str(registry_path), "--json"])
    assert rc == 0
    preflight = json.loads(capsys.readouterr().out)
    assert preflight["eligible"] is True

    rc = _run_cli(
        capsys,
        [
            "recover-unclaimed-run",
            RUN_ID,
            "--preflight-digest",
            preflight["preflight_digest"],
            "--confirm-by-principal",
            "decision-2026-12-04-001",
            "--registry",
            str(registry_path),
            "--json",
        ],
    )
    assert rc == 0
    result = json.loads(capsys.readouterr().out)
    assert result["status"] == "blocked"
    assert result["original_actor"] == ORIGINAL_ACTOR

    rc = _run_cli(capsys, ["recover-unclaimed-run", RUN_ID, "--registry", str(registry_path), "--json"])
    assert rc == 1
    assert "RECOVERY_CONFIRMATION_INVALID" in capsys.readouterr().err


def test_cli_rejects_drifted_digest(tmp_path, monkeypatch, hermetic_authority, capsys):
    registry_path = _write_registry_yaml(tmp_path)
    _seed_misbound_run(tmp_path, monkeypatch)
    rc = _run_cli(
        capsys,
        [
            "recover-unclaimed-run",
            RUN_ID,
            "--preflight-digest",
            _digest("stale"),
            "--confirm-by-principal",
            "decision-1",
            "--registry",
            str(registry_path),
            "--json",
        ],
    )
    assert rc == 1
    assert "RECOVERY_PREFLIGHT_DRIFT" in capsys.readouterr().err
