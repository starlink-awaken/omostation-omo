"""omo_ingress task lifecycle (从 God Module 拆出, SRP · P60+ 第七步第一批).

_task_payload_with_metadata / create_planned_task / create_blocked_task.
task 创建 (planned/blocked) + metadata 注入. 依赖 paths + registry + trail
+ omo_io + omo_audit + task_schema — 无循环.
"""

from __future__ import annotations

import os
import re
import signal
import subprocess
import sys as _sys
import threading
import time
from copy import deepcopy
from pathlib import Path
from typing import Any

from omo.omo_audit import record as record_audit
from omo.omo_ingress_paths import (
    _artifact_lifecycle_fields,
    _audit_log_path,
    _delivery_root,
    _done_task_group_dir,
    _find_task_path,
    _load_yaml,
    _lock_path,
    _mutation_log_path,
    _timestamp_slug,
    _trail_log_path,
    _utc_now,
    _workspace_relative,
)
from omo.omo_io import fcntl_lock, read_jsonl, write_text_atomic, write_yaml_atomic
from omo.omo_task_schema import validate_task_data

# 2026-08-29: task execution functions extracted to omo_ingress_task_execution.py
from .omo_ingress_task_execution import (
    complete_task,
    execute_controlled_task,
    get_controlled_process_status,
    record_task_consensus,
    record_task_execution,
    restart_controlled_task,
    start_controlled_task,
    stop_controlled_task,
    update_done_task_evidence_paths,
    update_planned_task_evidence_paths,
)

# P110 R1: 3 子模块 (promotion + contract + archive) extracted 936L from omo_ingress_task_lifecycle.py
# Re-export 保持向后兼容 (cli.py / worker / 外部 import 调用点不破)


def _task_payload_with_metadata(
    task_data: dict[str, Any],
    *,
    ingress_plane: str,
    source_ref: str,
) -> dict[str, Any]:
    payload = deepcopy(task_data)
    metadata = payload.setdefault("metadata", {})
    if isinstance(metadata, dict):
        metadata.setdefault("ingress_plane", ingress_plane)
        metadata.setdefault("broker", "projects/omo/src/omo/omo_ingress.py")
        if source_ref:
            metadata.setdefault("source_ref", source_ref)
    return payload


def _incomplete_task(task_id: str, reason: str) -> ValueError:
    return ValueError(f"planned task ingress incomplete: {task_id}; {reason}; reconcile original task before retry")


def _task_lifecycle_dirs(omo_dir: Path) -> tuple[Path, ...]:
    return (
        *(
            omo_dir / "tasks" / group
            for group in ("planned", "active", "blocked", "done", "remediation", "archived/done", "closed")
        ),
        _done_task_group_dir("done", omo_dir.parent),
    )


def _unindexed_creation_ids(omo_dir: Path, task_id: str, source_ref: str) -> set[str]:
    """Find task identities even if ingress registry publication was interrupted.

    Inspect the existing authority and original creation artifacts, never start
    or reconstruct tasks from this lookup. A missing index is not absence.
    """
    ids: set[str] = set()
    for directory in _task_lifecycle_dirs(omo_dir):
        for path in directory.rglob("*.yaml"):
            task = _load_yaml(path)
            metadata = task.get("metadata")
            same_source = bool(source_ref and isinstance(metadata, dict) and metadata.get("source_ref") == source_ref)
            if task.get("id") == task_id or same_source:
                existing_id = task.get("id")
                if not isinstance(existing_id, str) or not existing_id:
                    raise _incomplete_task(task_id, "source identity has no valid task ID")
                ids.add(existing_id)
    for path in (_delivery_root(omo_dir) / "tasks").glob("*.yaml"):
        artifact = _load_yaml(path)
        if artifact.get("kind") != "planned_task_created":
            if path.name == f"{task_id}.yaml":
                raise _incomplete_task(task_id, "original creation artifact invalid")
            continue
        if artifact.get("task_id") == task_id or (source_ref and artifact.get("source_ref") == source_ref):
            existing_id = artifact.get("task_id")
            if not isinstance(existing_id, str) or not existing_id:
                raise _incomplete_task(task_id, "source artifact has no valid task ID")
            ids.add(existing_id)
    # Mutation evidence survives some cleanup/migration paths. Its original
    # task ID also reserves the source even when all other records are absent.
    for row in read_jsonl(_mutation_log_path(omo_dir)):
        if not isinstance(row, dict) or "raw" in row:
            raise _incomplete_task(task_id, "mutation evidence invalid")
        if row.get("action") != "create_planned_task":
            continue
        if row.get("task_id") == task_id or (source_ref and row.get("source_ref") == source_ref):
            existing_id = row.get("task_id")
            if not isinstance(existing_id, str) or not existing_id:
                raise _incomplete_task(task_id, "source mutation has no valid task ID")
            ids.add(existing_id)
    return ids


def _verify_creation_readback(
    omo_dir: Path,
    *,
    task_id: str,
    ingress_plane: str,
    source_ref: str,
    artifact_ref: str,
    payload: dict[str, Any],
    record: Any,
) -> None:
    """Only an already complete original creation is a successful replay."""
    if not isinstance(record, dict):
        raise _incomplete_task(task_id, "registry identity missing")
    timestamp = record.get("created_at")
    if (
        not isinstance(timestamp, str)
        or not timestamp
        or record.get("source_ref") != source_ref
        or record.get("artifact_ref") != artifact_ref
        or record.get("fingerprint") != payload
    ):
        raise _incomplete_task(task_id, "registry identity mismatch")
    task_ref = f".omo/tasks/planned/{task_id}.yaml"
    artifact = _load_yaml(_delivery_root(omo_dir) / "tasks" / f"{task_id}.yaml")
    expected = {
        "kind": "planned_task_created",
        "task_id": task_id,
        "title": payload.get("title", ""),
        "ingress_plane": ingress_plane,
        "source_ref": source_ref,
        "created_at": timestamp,
        "task_ref": task_ref,
        "evidence_required": payload.get("evidence_required", []),
        "source_docs": payload.get("source_docs", []),
        **_artifact_lifecycle_fields(artifact_ref=artifact_ref),
    }
    if any(artifact.get(key) != value for key, value in expected.items()):
        raise _incomplete_task(task_id, "creation artifact absent or mismatched")
    audit_prefix = f"task_id={task_id} ingress_plane={ingress_plane} source_ref={source_ref or '-'} artifact="
    audit = [
        row
        for row in read_jsonl(_audit_log_path(omo_dir))
        if isinstance(row, dict)
        and row.get("action") == "ingress_create_planned_task"
        and row.get("actor") == ingress_plane
        and isinstance(row.get("details"), str)
        and row["details"].startswith(audit_prefix)
        and row["details"].endswith(artifact_ref)
    ]
    trail = [
        row
        for row in read_jsonl(_trail_log_path(omo_dir))
        if isinstance(row, dict)
        and row.get("action") == "create_planned_task"
        and row.get("actor") == f"broker:{ingress_plane}"
        and row.get("target") == task_ref
        and row.get("parent_step_id") == f"ingress:task:{task_id}:{timestamp}"
        and row.get("status") == "ok"
    ]
    mutation = [
        row
        for row in read_jsonl(_mutation_log_path(omo_dir))
        if isinstance(row, dict)
        and row.get("action") == "create_planned_task"
        and row.get("actor") == ingress_plane
        and row.get("target") == task_ref
        and row.get("artifact_ref") == artifact_ref
        and row.get("source_ref") == source_ref
        and row.get("created_at") == timestamp
        and row.get("task_id") == task_id
        and row.get("result") == "committed"
    ]
    if len(audit) != 1 or len(trail) != 1 or len(mutation) != 1:
        raise _incomplete_task(task_id, "original audit/trail/mutation evidence absent or ambiguous")


def create_planned_task(
    omo_dir: Path,
    *,
    task_data: dict[str, Any],
    ingress_plane: str,
    source_ref: str = "",
    now: str | None = None,
) -> dict[str, Any]:
    from omo.omo_ingress import (
        _load_registry,
        _record_mutation,
        _record_trail,
        _register_ingress,
        _write_registry,
    )

    errors = validate_task_data(task_data, group="planned")
    if errors:
        raise ValueError("invalid planned task: " + "; ".join(errors))

    task_id = str(task_data["id"])
    task_path = omo_dir / "tasks" / "planned" / f"{task_id}.yaml"
    timestamp = now or _utc_now()
    payload = _task_payload_with_metadata(task_data, ingress_plane=ingress_plane, source_ref=source_ref)
    metadata = payload.get("metadata")
    if (
        not isinstance(metadata, dict)
        or metadata.get("ingress_plane") != ingress_plane
        or metadata.get("source_ref", "") != source_ref
        or metadata.get("broker") != "projects/omo/src/omo/omo_ingress.py"
    ):
        raise ValueError(f"planned task ingress metadata identity mismatch: {task_id}")
    artifact_ref = f"runtime/omo/_delivery/ingress/tasks/{task_id}.yaml"

    with fcntl_lock(_lock_path(omo_dir)):
        registry = _load_registry(omo_dir)

        bucket = registry["tasks"]
        mapped_task_id = bucket["by_source_ref"].get(source_ref) if source_ref else None
        if mapped_task_id and mapped_task_id != task_id:
            raise ValueError(f"source_ref already mapped to different task: {source_ref} -> {mapped_task_id}")

        record = bucket["by_id"].get(task_id)
        if not mapped_task_id or task_path.exists():
            # A formerly written task may have moved to a different lifecycle
            # directory, or only its creation receipt may survive. The index
            # cannot establish absence until these original sources agree.
            known_ids = _unindexed_creation_ids(omo_dir, task_id, source_ref)
            if source_ref:
                known_ids.update(
                    existing_id
                    for existing_id, entry in bucket["by_id"].items()
                    if isinstance(entry, dict) and entry.get("source_ref") == source_ref
                )
            other_ids = known_ids - {task_id}
            if other_ids:
                raise ValueError(
                    f"source_ref already recorded; reconcile original task(s): {source_ref} -> "
                    + ", ".join(sorted(other_ids))
                )
            if known_ids and not task_path.exists():
                raise _incomplete_task(task_id, "original task or creation artifact exists outside planned path")
            if not mapped_task_id and source_ref and (known_ids or record is not None):
                if task_path.exists() and _load_yaml(task_path) != payload:
                    raise ValueError(f"planned task already exists with different payload: {task_id}")
                raise _incomplete_task(task_id, "source registry mapping missing")

        if task_path.exists():
            existing_payload = _load_yaml(task_path)
            if existing_payload != payload:
                raise ValueError(f"planned task already exists with different payload: {task_id}")
            _verify_creation_readback(
                omo_dir,
                task_id=task_id,
                ingress_plane=ingress_plane,
                source_ref=source_ref,
                artifact_ref=artifact_ref,
                payload=payload,
                record=record,
            )
            return existing_payload
        if mapped_task_id or record is not None:
            raise _incomplete_task(task_id, "registered task missing from planned path")

        write_yaml_atomic(task_path, payload)

        artifact = {
            "kind": "planned_task_created",
            "task_id": task_id,
            "title": payload.get("title", ""),
            "ingress_plane": ingress_plane,
            "source_ref": source_ref,
            "created_at": timestamp,
            "task_ref": f".omo/tasks/planned/{task_id}.yaml",
            "evidence_required": payload.get("evidence_required", []),
            "source_docs": payload.get("source_docs", []),
            **_artifact_lifecycle_fields(artifact_ref=artifact_ref),
        }
        artifact_path = _delivery_root(omo_dir) / "tasks" / f"{task_id}.yaml"
        write_yaml_atomic(artifact_path, artifact)
        parent_step_id = f"ingress:task:{task_id}:{timestamp}"
        details = (
            f"task_id={task_id} ingress_plane={ingress_plane} "
            f"source_ref={source_ref or '-'} artifact={_workspace_relative(artifact_path)}"
        )
        record_audit(
            action="ingress_create_planned_task",
            debt_id="",
            actor=ingress_plane,
            details=details,
            audit_file=_audit_log_path(omo_dir),
        )
        _record_trail(  # type: ignore[reportUndefinedVariable]  # rebound at module load from omo.omo_ingress
            omo_dir,
            actor=f"broker:{ingress_plane}",
            action="create_planned_task",
            target=f".omo/tasks/planned/{task_id}.yaml",
            parent_step_id=parent_step_id,
        )
        _record_mutation(  # type: ignore[reportUndefinedVariable]  # rebound at module load from omo.omo_ingress
            omo_dir,
            actor=ingress_plane,
            action="create_planned_task",
            target=f".omo/tasks/planned/{task_id}.yaml",
            artifact_ref=artifact["artifact_ref"],
            source_ref=source_ref,
            created_at=timestamp,
            extra={"task_id": task_id, "ingress_plane": ingress_plane},
        )
        # Publish the index only after the native creation evidence has been
        # written. An interruption before this point is not a successful replay.
        _register_ingress(  # type: ignore[reportUndefinedVariable]  # rebound at module load from omo.omo_ingress
            registry,
            kind="tasks",
            item_id=task_id,
            source_ref=source_ref,
            artifact_ref=artifact_ref,
            fingerprint=payload,
            created_at=timestamp,
        )
        _write_registry(omo_dir, registry)  # type: ignore[reportUndefinedVariable]  # rebound at module load from omo.omo_ingress

        return payload


def create_blocked_task(
    omo_dir: Path,
    *,
    task_data: dict[str, Any],
    actor: str,
    source_ref: str = "",
    now: str | None = None,
) -> dict[str, Any]:
    from omo.omo_ingress import _record_mutation, _record_trail

    errors = validate_task_data(task_data, group="blocked")
    if errors:
        raise ValueError("invalid blocked task: " + "; ".join(errors))

    task_id = str(task_data["id"])
    task_filename = f"{task_id.lower()}.yaml"
    task_path = omo_dir / "tasks" / "blocked" / task_filename
    timestamp = now or _utc_now()

    with fcntl_lock(_lock_path(omo_dir)):
        if task_path.exists():
            existing_payload = _load_yaml(task_path)
            if existing_payload == task_data:
                return existing_payload
            raise ValueError(f"blocked task already exists with different payload: {task_id}")

        write_yaml_atomic(task_path, task_data)

        artifact = {
            "kind": "blocked_task_created",
            "task_id": task_id,
            "task_ref": f".omo/tasks/blocked/{task_filename}",
            "actor": actor,
            "source_ref": source_ref,
            "created_at": timestamp,
        }
        artifact_path = _delivery_root(omo_dir) / "tasks" / f"{task_id}-blocked-{_timestamp_slug(timestamp)}.yaml"
        write_yaml_atomic(artifact_path, artifact)

        parent_step_id = f"ingress:task-blocked:{task_id}:{timestamp}"
        details = (
            f"task_id={task_id} actor={actor} source_ref={source_ref or '-'} "
            f"artifact={_workspace_relative(artifact_path)}"
        )
        record_audit(
            action="ingress_create_blocked_task",
            debt_id="",
            actor=actor,
            details=details,
            audit_file=_audit_log_path(omo_dir),
        )
        _record_trail(  # type: ignore[reportUndefinedVariable]  # rebound at module load from omo.omo_ingress
            omo_dir,
            actor=f"broker:{actor}",
            action="create_blocked_task",
            target=f".omo/tasks/blocked/{task_filename}",
            parent_step_id=parent_step_id,
        )
        _record_mutation(  # type: ignore[reportUndefinedVariable]  # rebound at module load from omo.omo_ingress
            omo_dir,
            actor=actor,
            action="create_blocked_task",
            target=f".omo/tasks/blocked/{task_filename}",
            artifact_ref=f"runtime/omo/_delivery/ingress/tasks/{artifact_path.name}",
            source_ref=source_ref,
            created_at=timestamp,
            extra={"task_id": task_id},
        )
        return deepcopy(task_data)


def _bind_helpers() -> None:
    mod = _sys.modules.get("omo.omo_ingress")
    if mod is None:
        return
    for _name in (
        "_record_trail",
        "_record_mutation",
        "_load_registry",
        "_register_ingress",
        "_write_registry",
    ):
        if hasattr(mod, _name) and _name not in globals():
            globals()[_name] = getattr(mod, _name)


try:
    _bind_helpers()
except Exception:
    pass
