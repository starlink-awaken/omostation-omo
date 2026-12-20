from pathlib import Path

import pytest

import omo.omo_worker_dispatch as worker_dispatch
from omo.omo_worker_dispatch import reclaim_task


def _write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)


def test_reclaim_rejects_missing_lease_without_writing(tmp_path: Path):
    root = tmp_path
    omo = root / ".omo"
    task_id = "TASK-WARN-001"
    dispatch_id = "dispatch-warn-001"
    task = omo / "tasks" / "active" / f"{task_id}.yaml"
    dispatch = omo / "workers" / "runs" / f"{dispatch_id}.yaml"
    reclaim_note = omo / "workers" / "runs" / f"{dispatch_id}-reclaim.md"

    _write(
        task,
        f"id: {task_id}\nstatus: in_progress\nrun_ref: .omo/workers/runs/{dispatch_id}.yaml\n",
    )
    dispatch_text = "\n".join(
        [
            "version: 1",
            f"dispatch_id: {dispatch_id}",
            f"task_id: {task_id}",
            "worker_id: codex",
            "dispatch_state: dispatched",
            "lease:",
            "  heartbeat_interval_seconds: 300",
            "  warning_after_seconds: 900",
            "  lease_expired_after_seconds: 1200",
            "  reclaim_after_seconds: 1800",
            "  last_checkpoint_at: null",
            "  last_material_write_at: null",
            "reclaim:",
            "  required: false",
            f"  note_ref: .omo/workers/runs/{dispatch_id}-reclaim.md",
            "execution:",
            "  checkpoint_refs: []",
            "",
        ]
    )
    _write(dispatch, dispatch_text)
    before_task = task.read_bytes()
    before_dispatch = dispatch.read_bytes()

    with pytest.raises(ValueError, match="health=warning"):
        reclaim_task(
            root,
            task_id=task_id,
            successor_worker_id="successor",
            allowed_write_paths=[],
            reason="test must fail closed",
            omo_dir=omo,
        )

    assert task.read_bytes() == before_task
    assert dispatch.read_bytes() == before_dispatch
    assert not reclaim_note.exists()


def test_reclaim_resolves_relative_run_ref_from_absolute_omo_dir(tmp_path: Path, monkeypatch):
    root = tmp_path / "cwd"
    omo = tmp_path / "external" / ".omo"
    task_id = "TASK-EXPIRED-001"
    dispatch_id = "dispatch-expired-001"
    task = omo / "tasks" / "active" / f"{task_id}.yaml"
    dispatch = omo / "workers" / "runs" / f"{dispatch_id}.yaml"
    reclaim_note = omo / "workers" / "runs" / f"{dispatch_id}-reclaim.md"

    _write(
        task,
        f"id: {task_id}\nstatus: in_progress\nrun_ref: .omo/workers/runs/{dispatch_id}.yaml\n",
    )
    _write(
        dispatch,
        "\n".join(
            [
                "version: 1",
                f"dispatch_id: {dispatch_id}",
                f"task_id: {task_id}",
                "worker_id: codex",
                "dispatch_state: dispatched",
                "lease:",
                "  heartbeat_interval_seconds: 300",
                "  warning_after_seconds: 900",
                "  lease_expired_after_seconds: 1200",
                "  reclaim_after_seconds: 1800",
                "  last_checkpoint_at: '2020-01-01T00:00:00Z'",
                "  last_material_write_at: '2020-01-01T00:00:00Z'",
                "reclaim:",
                "  required: false",
                f"  note_ref: .omo/workers/runs/{dispatch_id}-reclaim.md",
                "execution:",
                "  checkpoint_refs: []",
                "",
            ]
        ),
    )

    captured = {}

    def fake_dispatch(root_arg, **kwargs):
        captured["root"] = root_arg
        captured.update(kwargs)
        return {"dispatch_id": "successor-dispatch-001"}

    monkeypatch.setattr(worker_dispatch, "dispatch_task", fake_dispatch)
    result = reclaim_task(
        root,
        task_id=task_id,
        successor_worker_id="successor",
        allowed_write_paths=[],
        reason="expired lease test",
        omo_dir=omo,
    )

    assert result["dispatch_id"] == "successor-dispatch-001"
    assert captured["omo_dir"] == omo
    assert dispatch.exists()
    assert "dispatch_state: reclaimed" in dispatch.read_text()
    assert "successor_dispatch_id: successor-dispatch-001" in dispatch.read_text()
    assert reclaim_note.exists()
    assert not (root / ".omo" / "workers" / "runs" / f"{dispatch_id}.yaml").exists()
