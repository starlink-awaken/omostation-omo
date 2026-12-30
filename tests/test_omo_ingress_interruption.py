"""Native ingress recovery is fail-closed, not false idempotent success."""

import os
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Barrier

import pytest

from omo import omo_ingress as ingress
from omo import omo_ingress_task_lifecycle as lifecycle
from omo.omo_ingress_paths import _delivery_root, _registry_path
from omo.omo_io import write_yaml_atomic

SOURCE = "work-agent:fixture-approved-sha:candidate:fixture-candidate"
PLANE = "projects/omo:fixture"
STAMP = "2026-12-30T04:00:00Z"


def payload(task_id: str = "TASK-FIXTURE-1") -> dict:
    return {
        "id": task_id,
        "title": "Synthetic cross-project handoff",
        "status": "candidate",
        "task_type": "feature",
        "risk_level": "L0",
        "depends_on": [],
        "source_docs": ["fixture.md"],
        "deliverables": ["fixture output"],
        "imported_via": PLANE,
        "context_uri": f"bos://governance/tasks/planned/{task_id}",
        "assigned_to": None,
        "dispatch_id": None,
        "run_ref": None,
        "approval_ref": None,
        "review_ref": None,
        "knowledge_refs": [],
        "handoff_refs": [],
        "governance_refs": [".omo/standards/omo-governance-surfaces.md"],
        "entry_gate": [],
        "evidence_required": ["pytest"],
        "test_plan": ["pytest"],
        "allowed_operation_level": "L0",
        "human_approval_required": False,
        "metadata": {},
    }


def submit(omo_dir: Path, task_id: str = "TASK-FIXTURE-1", *, source_ref: str = SOURCE) -> dict:
    return lifecycle.create_planned_task(
        omo_dir, task_data=payload(task_id), ingress_plane=PLANE, source_ref=source_ref, now=STAMP
    )


def snapshot(root: Path) -> dict[str, bytes]:
    return {
        str(path.relative_to(root)): path.read_bytes()
        for path in root.rglob("*")
        if path.is_file() and not path.name.endswith(".lock")
    }


@pytest.mark.parametrize("boundary", ["artifact", "audit", "trail", "mutation", "registry"])
def test_interrupted_creation_never_succeeds_or_duplicates(tmp_path, monkeypatch, boundary):
    omo_dir = tmp_path / ".omo"

    def fail(*args, **kwargs):
        raise OSError("fixture interrupted")

    with monkeypatch.context() as patch:
        if boundary == "artifact":
            original = lifecycle.write_yaml_atomic

            def write(path, data):
                if path == _delivery_root(omo_dir) / "tasks" / "TASK-FIXTURE-1.yaml":
                    fail()
                original(path, data)

            patch.setattr(lifecycle, "write_yaml_atomic", write)
        elif boundary == "audit":
            patch.setattr(lifecycle, "record_audit", fail)
        else:
            patch.setattr(
                ingress,
                {"trail": "_record_trail", "mutation": "_record_mutation", "registry": "_write_registry"}[boundary],
                fail,
            )
        with pytest.raises(OSError, match="fixture interrupted"):
            submit(omo_dir)

    task_file = omo_dir / "tasks/planned/TASK-FIXTURE-1.yaml"
    assert task_file.is_file()
    assert not _registry_path(omo_dir).exists()
    before = snapshot(tmp_path)
    with pytest.raises(ValueError, match="ingress incomplete: TASK-FIXTURE-1"):
        submit(omo_dir)
    with pytest.raises(ValueError, match="reconcile original task.*TASK-FIXTURE-1"):
        submit(omo_dir, "TASK-FIXTURE-2")
    assert snapshot(tmp_path) == before
    assert list((omo_dir / "tasks/planned").glob("*.yaml")) == [task_file]


def test_normal_exact_retry_preserves_original_index_and_all_evidence(tmp_path):
    omo_dir = tmp_path / ".omo"
    result = submit(omo_dir)
    before = snapshot(tmp_path)
    replay = lifecycle.create_planned_task(
        omo_dir, task_data=payload(), ingress_plane=PLANE, source_ref=SOURCE, now="2026-12-31T04:00:00Z"
    )
    assert replay == result
    assert snapshot(tmp_path) == before
    with pytest.raises(ValueError, match="already mapped.*TASK-FIXTURE-1"):
        submit(omo_dir, "TASK-FIXTURE-2")


@pytest.mark.parametrize("missing", ["artifact", "audit", "trail", "mutation"])
def test_legacy_registered_partial_creation_does_not_return_success(tmp_path, missing):
    omo_dir = tmp_path / ".omo"
    submit(omo_dir)
    root = _delivery_root(omo_dir)
    paths = {
        "artifact": root / "tasks/TASK-FIXTURE-1.yaml",
        "audit": root / "ingress-audit.jsonl",
        "trail": root / "ingress-trail.jsonl",
        "mutation": tmp_path / "runtime/omo/change-log/mutations.jsonl",
    }
    paths[missing].unlink()
    before = snapshot(tmp_path)
    with pytest.raises(ValueError, match="ingress incomplete: TASK-FIXTURE-1"):
        submit(omo_dir)
    assert snapshot(tmp_path) == before


def test_registry_loss_and_moved_task_preserve_source_identity(tmp_path):
    omo_dir = tmp_path / ".omo"
    submit(omo_dir)
    _registry_path(omo_dir).unlink()
    old = omo_dir / "tasks/planned/TASK-FIXTURE-1.yaml"
    moved = omo_dir / "tasks/active/TASK-FIXTURE-1.yaml"
    moved.parent.mkdir()
    old.rename(moved)
    before = snapshot(tmp_path)
    with pytest.raises(ValueError, match="TASK-FIXTURE-1"):
        submit(omo_dir, "TASK-FIXTURE-2")
    with pytest.raises(ValueError, match="TASK-FIXTURE-1"):
        submit(omo_dir)
    assert snapshot(tmp_path) == before


def test_orphan_original_artifact_reserves_identity(tmp_path):
    omo_dir = tmp_path / ".omo"
    submit(omo_dir)
    _registry_path(omo_dir).unlink()
    (omo_dir / "tasks/planned/TASK-FIXTURE-1.yaml").unlink()
    before = snapshot(tmp_path)
    with pytest.raises(ValueError, match="TASK-FIXTURE-1"):
        submit(omo_dir, "TASK-FIXTURE-2")
    with pytest.raises(ValueError, match="TASK-FIXTURE-1"):
        submit(omo_dir)
    assert snapshot(tmp_path) == before


def test_registered_task_missing_planned_payload_is_not_recreated(tmp_path):
    omo_dir = tmp_path / ".omo"
    submit(omo_dir)
    (omo_dir / "tasks/planned/TASK-FIXTURE-1.yaml").unlink()
    before = snapshot(tmp_path)
    with pytest.raises(ValueError, match="registered task missing"):
        submit(omo_dir)
    assert snapshot(tmp_path) == before


def test_legacy_duplicate_source_is_not_hidden_by_missing_index(tmp_path):
    omo_dir = tmp_path / ".omo"
    submit(omo_dir)
    _registry_path(omo_dir).unlink()
    duplicate = lifecycle._task_payload_with_metadata(payload("TASK-FIXTURE-2"), ingress_plane=PLANE, source_ref=SOURCE)
    write_yaml_atomic(omo_dir / "tasks/planned/TASK-FIXTURE-2.yaml", duplicate)
    before = snapshot(tmp_path)
    with pytest.raises(ValueError, match="TASK-FIXTURE-1, TASK-FIXTURE-2"):
        submit(omo_dir, "TASK-FIXTURE-3")
    assert snapshot(tmp_path) == before


@pytest.mark.parametrize(
    "field, value", [("source_ref", "foreign"), ("ingress_plane", "foreign"), ("broker", "foreign")]
)
def test_metadata_identity_mismatch_has_no_side_effect(tmp_path, field, value):
    data = payload()
    data["metadata"][field] = value
    with pytest.raises(ValueError, match="metadata identity mismatch"):
        lifecycle.create_planned_task(tmp_path / ".omo", task_data=data, ingress_plane=PLANE, source_ref=SOURCE)
    assert snapshot(tmp_path) == {}


@pytest.mark.parametrize("same_id", [True, False])
def test_concurrent_ingress_only_one_creation(tmp_path, same_id):
    omo_dir = tmp_path / ".omo"
    barrier = Barrier(2)

    def run(task_id):
        barrier.wait(timeout=10)
        try:
            return submit(omo_dir, task_id)["id"]
        except ValueError as exc:
            return str(exc)

    second = "TASK-FIXTURE-1" if same_id else "TASK-FIXTURE-2"
    with ThreadPoolExecutor(max_workers=2) as pool:
        first_future = pool.submit(run, "TASK-FIXTURE-1")
        second_future = pool.submit(run, second)
        results = [first_future.result(timeout=10), second_future.result(timeout=10)]
    tasks = list((omo_dir / "tasks/planned").glob("*.yaml"))
    assert len(tasks) == 1
    if same_id:
        assert results == ["TASK-FIXTURE-1"] * 2
    else:
        assert tasks[0].stem in results
        assert any("already mapped" in result for result in results)
    assert len((_delivery_root(omo_dir) / "ingress-audit.jsonl").read_text().splitlines()) == 1


def test_existing_index_does_not_hide_legacy_duplicate(tmp_path):
    omo_dir = tmp_path / ".omo"
    submit(omo_dir)
    duplicate = lifecycle._task_payload_with_metadata(payload("TASK-FIXTURE-2"), ingress_plane=PLANE, source_ref=SOURCE)
    write_yaml_atomic(omo_dir / "tasks/archived/done/phase-fixture/TASK-FIXTURE-2.yaml", duplicate)
    before = snapshot(tmp_path)
    with pytest.raises(ValueError, match="TASK-FIXTURE-2"):
        submit(omo_dir)
    assert snapshot(tmp_path) == before


def test_real_process_exit_after_task_write_keeps_original_identity(tmp_path):
    omo_dir = tmp_path / ".omo"

    script = """
import os
import runpy
import sys
from pathlib import Path

fixture = runpy.run_path(sys.argv[1])
omo_dir = Path(sys.argv[2])
lifecycle = fixture["lifecycle"]
original = lifecycle.write_yaml_atomic

def write(path, data):
    if path == fixture["_delivery_root"](omo_dir) / "tasks" / "TASK-FIXTURE-1.yaml":
        os._exit(73)
    original(path, data)

lifecycle.write_yaml_atomic = write
fixture["submit"](omo_dir)
"""
    env = dict(os.environ)
    env["PYTHONPATH"] = os.pathsep.join([str(Path(__file__).resolve().parents[1] / "src"), env.get("PYTHONPATH", "")])
    child = subprocess.run(
        [sys.executable, "-c", script, str(Path(__file__).resolve()), str(omo_dir)],
        env=env,
        timeout=15,
        check=False,
    )
    assert child.returncode == 73
    assert (omo_dir / "tasks/planned/TASK-FIXTURE-1.yaml").exists()
    assert not _registry_path(omo_dir).exists()
    before = snapshot(tmp_path)
    with pytest.raises(ValueError, match="ingress incomplete: TASK-FIXTURE-1"):
        submit(omo_dir)
    with pytest.raises(ValueError, match="TASK-FIXTURE-1"):
        submit(omo_dir, "TASK-FIXTURE-2")
    assert snapshot(tmp_path) == before
