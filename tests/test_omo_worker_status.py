from __future__ import annotations

from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
import yaml

from omo.omo_worker_status import collect_worker_status, scan_runtime_watchdog


def _write_dispatch(
    root: Path,
    *,
    dispatch_state: str,
    last_checkpoint_at: str | None = None,
    last_material_write_at: str | None = None,
) -> None:
    (root / ".omo/tasks/active").mkdir(parents=True, exist_ok=True)
    (root / ".omo/workers/runs").mkdir(parents=True, exist_ok=True)
    (root / ".omo/tasks/active/TASK-STATUS.yaml").write_text(
        yaml.safe_dump(
            {
                "id": "TASK-STATUS",
                "run_ref": ".omo/workers/runs/dispatch-status-dispatch.yaml",
            }
        ),
        encoding="utf-8",
    )
    (root / ".omo/workers/runs/dispatch-status-dispatch.yaml").write_text(
        yaml.safe_dump(
            {
                "task_id": "TASK-STATUS",
                "worker_id": "codex",
                "dispatch_state": dispatch_state,
                "launched_at": "2026-12-18T00:00:00Z",
                "lease": {
                    "warning_after_seconds": 900,
                    "lease_expired_after_seconds": 1200,
                    "reclaim_after_seconds": 1800,
                    "last_checkpoint_at": last_checkpoint_at,
                    "last_material_write_at": last_material_write_at,
                },
                "execution": {"checkpoint_refs": [".omo/workers/runs/dispatch-status-checkpoint.md"]},
                "handoff": {"output_summary_ref": None},
                "reclaim": {"note_ref": None},
            }
        ),
        encoding="utf-8",
    )


@pytest.mark.parametrize("dispatch_state", ["dispatched", "active", "checkpointed"])
def test_missing_heartbeat_is_not_healthy(tmp_path: Path, dispatch_state: str) -> None:
    _write_dispatch(tmp_path, dispatch_state=dispatch_state)

    result = scan_runtime_watchdog(tmp_path, now="2026-12-20T00:00:00Z")

    assert result["counts"] == {"healthy": 0, "warning": 1, "stale": 0, "reclaim_due": 0}
    run = result["runs"][0]
    assert run["age_seconds"] is None
    assert run["health"] == "warning"
    assert run["health_reason"] == "missing_lease_timestamp"


@pytest.mark.parametrize(
    ("age_seconds", "expected_health"),
    [(600, "healthy"), (1200, "stale"), (1800, "reclaim_due")],
)
def test_existing_heartbeat_thresholds_remain_unchanged(
    tmp_path: Path, age_seconds: int, expected_health: str
) -> None:
    now = "2026-12-20T00:00:00Z"
    _write_dispatch(tmp_path, dispatch_state="active", last_checkpoint_at="2026-12-20T00:00:00Z")
    path = tmp_path / ".omo/workers/runs/dispatch-status-dispatch.yaml"
    data = yaml.safe_load(path.read_text(encoding="utf-8"))
    timestamp = datetime.fromisoformat(now.replace("Z", "+00:00")) - timedelta(seconds=age_seconds)
    data["lease"]["last_checkpoint_at"] = timestamp.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")
    path.write_text(yaml.safe_dump(data), encoding="utf-8")

    result = scan_runtime_watchdog(tmp_path, now=now)

    assert result["runs"][0]["health"] == expected_health


def test_absolute_omo_dir_is_used_without_root_prefix(tmp_path: Path) -> None:
    absolute_omo = tmp_path / "external-state" / ".omo"
    (tmp_path / ".omo/tasks/active").mkdir(parents=True)
    (tmp_path / ".omo/tasks/active/ROOT-SENTINEL.yaml").write_text(
        yaml.safe_dump({"id": "ROOT-SENTINEL", "run_ref": ".omo/missing.yaml"}),
        encoding="utf-8",
    )
    active_dir = absolute_omo / "tasks" / "active"
    runs_dir = absolute_omo / "workers" / "runs"
    active_dir.mkdir(parents=True)
    runs_dir.mkdir(parents=True)
    dispatch_path = runs_dir / "dispatch-absolute-dispatch.yaml"
    dispatch_path.write_text(
        yaml.safe_dump(
            {
                "task_id": "TASK-ABSOLUTE",
                "worker_id": "codex",
                "dispatch_state": "dispatched",
                "lease": {"last_checkpoint_at": None, "last_material_write_at": None},
                "execution": {"checkpoint_refs": []},
                "handoff": {},
                "reclaim": {},
            }
        ),
        encoding="utf-8",
    )
    (active_dir / "TASK-ABSOLUTE.yaml").write_text(
        yaml.safe_dump({"id": "TASK-ABSOLUTE", "run_ref": ".omo/workers/runs/dispatch-absolute-dispatch.yaml"}),
        encoding="utf-8",
    )

    result = collect_worker_status(tmp_path, omo_dir=absolute_omo)

    assert result["active_dispatches"] == 1
    assert result["runs"][0]["task_id"] == "TASK-ABSOLUTE"
