from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from .omo_io import write_text_atomic
from .omo_worker_core import (
    _find_dispatch_file,
    _load_yaml,
    _omo_path,
    _parse_iso8601,
    _utc_now,
    _write_yaml,
)


def collect_worker_status(root: Path, omo_dir: str | Path = ".omo") -> dict[str, Any]:
    omo_path = _omo_path(root, omo_dir)
    active_dir = omo_path / "tasks" / "active"
    dispatch_root = omo_path.parent
    runs: list[dict[str, Any]] = []

    for task_file in sorted(active_dir.glob("*.yaml")):
        task = _load_yaml(task_file)
        run_ref = task.get("run_ref")
        if not run_ref:
            continue

        run_path = Path(run_ref)
        dispatch_path = run_path if run_path.is_absolute() else dispatch_root / run_path
        if not dispatch_path.exists():
            continue

        dispatch = _load_yaml(dispatch_path)
        runs.append(
            {
                "task_id": dispatch.get("task_id", task.get("id")),
                "worker_id": dispatch.get("worker_id"),
                "dispatch_state": dispatch.get("dispatch_state"),
                "checkpoint_refs": dispatch.get("execution", {}).get("checkpoint_refs", []),
                "reclaim_ref": dispatch.get("reclaim", {}).get("note_ref"),
                "review_ref": dispatch.get("handoff", {}).get("output_summary_ref"),
                "lease": dispatch.get("lease", {}),
            }
        )

    return {
        "active_dispatches": len(runs),
        "runs": runs,
    }


def update_dispatch_checkpoint(
    root: Path,
    dispatch_id: str,
    completed_step: str,
    changed_files: list[str],
    note: str,
    now: str | None = None,
    omo_dir: str | Path = ".omo",
) -> dict[str, Any]:
    omo_path = _omo_path(root, omo_dir)
    dispatch_root = omo_path.parent
    dispatch_path = _find_dispatch_file(omo_path / "workers" / "runs", dispatch_id)
    dispatch = _load_yaml(dispatch_path)
    checkpoint_refs = dispatch.get("execution", {}).get("checkpoint_refs", [])
    checkpoint_ref = checkpoint_refs[-1] if checkpoint_refs else None
    if not checkpoint_ref:
        raise ValueError(f"dispatch {dispatch_id} has no checkpoint ref")

    checkpoint_path = Path(checkpoint_ref)
    checkpoint_path = checkpoint_path if checkpoint_path.is_absolute() else dispatch_root / checkpoint_path
    timestamp = now or _utc_now()
    changed_file_lines = [f"- `{path}`" for path in changed_files] or ["- None"]
    checkpoint_lines = [
        "# Checkpoint Note",
        "",
        "## Last completed step",
        "",
        completed_step,
        "",
        "## Changed files",
        "",
        *changed_file_lines,
        "",
        "## Operator note",
        "",
        note,
        "",
    ]
    write_text_atomic(checkpoint_path, "\n".join(checkpoint_lines))

    dispatch["dispatch_state"] = "checkpointed"
    dispatch["lease"]["last_checkpoint_at"] = timestamp
    dispatch["lease"]["last_material_write_at"] = timestamp
    _write_yaml(dispatch_path, dispatch)
    return dispatch


def scan_runtime_watchdog(root: Path, now: str | None = None, omo_dir: str | Path = ".omo") -> dict[str, Any]:
    current_time = _parse_iso8601(now) or datetime.now(UTC)
    status = collect_worker_status(root, omo_dir=omo_dir)
    runs: list[dict[str, Any]] = []
    counts = {"healthy": 0, "warning": 0, "stale": 0, "reclaim_due": 0}

    for run in status["runs"]:
        lease = run.get("lease", {})
        last_seen = _parse_iso8601(lease.get("last_material_write_at")) or _parse_iso8601(
            lease.get("last_checkpoint_at")
        )
        age_seconds = int((current_time - last_seen).total_seconds()) if last_seen else None
        health = "healthy"
        health_reason = None
        if age_seconds is None and run.get("dispatch_state") in {"dispatched", "active", "checkpointed"}:
            # A live-looking dispatch without either heartbeat is not evidence of
            # health. Keep it non-reclaiming until a native owner reconciles it.
            health = "warning"
            health_reason = "missing_lease_timestamp"
        elif age_seconds is not None:
            if age_seconds >= lease.get("reclaim_after_seconds", 0):
                health = "reclaim_due"
            elif age_seconds >= lease.get("lease_expired_after_seconds", 0):
                health = "stale"
            elif age_seconds >= lease.get("warning_after_seconds", 0):
                health = "warning"
        counts[health] += 1
        runs.append(
            {
                **run,
                "age_seconds": age_seconds,
                "health": health,
                "health_reason": health_reason,
            }
        )

    return {"counts": counts, "runs": runs}
