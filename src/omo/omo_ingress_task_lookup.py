"""Read-only source identity and original creation evidence in the native broker."""

from __future__ import annotations

import fcntl
import os
import re
import stat
from pathlib import Path
from typing import Any

import yaml

from omo.omo_ingress_paths import _delivery_root, _lock_path, _mutation_log_path, _registry_path
from omo.omo_ingress_task_lifecycle import _task_lifecycle_dirs, _verify_creation_readback
from omo.omo_io import read_jsonl
from omo.omo_shared import load_yaml_value_required


def _reply(source_ref: str, status: str, reason: str, ids: set[str] | None = None, **details: Any) -> dict:
    return {
        "schema": "omo-task-source-readback/v1",
        "source_ref": source_ref,
        "status": status,
        "reason": reason,
        "task_ids": sorted(ids or ()),
        "creation_verified": status == "complete",
        # Absence from currently inspected records is not permission to replay.
        "scope": "existing_native_registry_tasks_creation_artifacts_mutation_log",
        **details,
    }


def _safe_id(value: Any) -> str:
    if not isinstance(value, str) or not re.fullmatch(r"[A-Za-z0-9_.-]+", value) or value in (".", ".."):
        raise ValueError("invalid task identity")
    return value


def _mode(path: Path) -> int | None:
    try:
        mode = path.lstat().st_mode
    except FileNotFoundError:
        return None
    if stat.S_ISLNK(mode):
        raise ValueError("symbolic link in evidence path")
    return mode


def _mapping(path: Path) -> dict:
    if (mode := _mode(path)) is None or not stat.S_ISREG(mode):
        raise ValueError("evidence file missing or not regular")
    value = load_yaml_value_required(path)
    if not isinstance(value, dict) or not value:
        raise ValueError("evidence not a nonempty mapping")
    return value


def _yaml_paths(directory: Path, *, recursive: bool = True):
    """Strict iteration: unlike glob, do not turn an unreadable directory into an empty one."""
    mode = _mode(directory)
    if mode is None:
        return
    if not stat.S_ISDIR(mode):
        raise ValueError("task evidence directory is not a directory")
    for child in sorted(directory.iterdir()):
        mode = _mode(child)
        if mode is None:
            raise ValueError("evidence changed during read")
        if stat.S_ISDIR(mode):
            if recursive:
                yield from _yaml_paths(child)
        elif child.suffix == ".yaml":
            if not stat.S_ISREG(mode):
                raise ValueError("task evidence is not regular")
            yield child


def _read_locked(omo_dir: Path, source_ref: str) -> dict:
    index_path = _registry_path(omo_dir)
    registered = _mode(index_path) is not None
    registry = _mapping(index_path) if registered else {}
    bucket = registry.get("tasks", {}) if not registered else registry.get("tasks")
    if not isinstance(bucket, dict):
        raise ValueError("missing task registry")
    by_id = bucket.get("by_id", {}) if not registered else bucket.get("by_id")
    by_source = bucket.get("by_source_ref", {}) if not registered else bucket.get("by_source_ref")
    if not isinstance(by_id, dict) or not isinstance(by_source, dict):
        raise ValueError("invalid task registry")
    ids: set[str] = set()
    mapped = by_source.get(source_ref)
    for ref, task_id in by_source.items():
        if not isinstance(ref, str):
            raise ValueError("invalid source registry key")
        _safe_id(task_id)
    if source_ref in by_source:
        ids.add(_safe_id(mapped))
    for task_id, entry in by_id.items():
        _safe_id(task_id)
        if not isinstance(entry, dict) or not isinstance(entry.get("source_ref"), str):
            raise ValueError("invalid task registry entry")
        if entry["source_ref"] == source_ref:
            ids.add(task_id)

    # Scan the same lifecycle roots as the writer. The history may move a task,
    # but a task's source identity and original creation evidence must agree.
    locations: dict[str, list[tuple[Path, dict]]] = {}
    for directory in _task_lifecycle_dirs(omo_dir):
        for path in _yaml_paths(directory):
            task = _mapping(path)
            metadata = task.get("metadata", {})
            if not isinstance(metadata, dict):
                raise ValueError("invalid task metadata")
            task_id = task.get("id")
            if metadata.get("source_ref") == source_ref:
                ids.add(_safe_id(task_id))
            if isinstance(task_id, str):
                locations.setdefault(task_id, []).append((path, task))
    for path in _yaml_paths(_delivery_root(omo_dir) / "tasks", recursive=False):
        artifact = _mapping(path)
        if artifact.get("kind") == "planned_task_created" and artifact.get("source_ref") == source_ref:
            ids.add(_safe_id(artifact.get("task_id")))

    mutation_path = _mutation_log_path(omo_dir)
    mutation_mode = _mode(mutation_path)
    if mutation_mode is not None:
        if not stat.S_ISREG(mutation_mode):
            raise ValueError("invalid mutation log")
        for entry in read_jsonl(mutation_path):
            if not isinstance(entry, dict) or "raw" in entry:
                raise ValueError("invalid mutation log row")
            if entry.get("action") == "create_planned_task" and entry.get("source_ref") == source_ref:
                ids.add(_safe_id(entry.get("task_id")))

    if len(ids) > 1:
        return _reply(source_ref, "conflict", "multiple_original_task_ids", ids)
    if not ids:
        if not registered or (by_id and mutation_mode is None):
            return _reply(source_ref, "unknown", "original_registry_or_mutation_log_unavailable")
        return _reply(source_ref, "not_found", "no_match_in_inspected_authority")

    task_id = next(iter(ids))
    task_locations = locations.get(task_id, [])
    if len(task_locations) > 1:
        return _reply(source_ref, "conflict", "multiple_lifecycle_paths", ids)
    artifact_ref = f"runtime/omo/_delivery/ingress/tasks/{task_id}.yaml"
    expected_artifact = _delivery_root(omo_dir) / "tasks" / f"{task_id}.yaml"
    details: dict[str, Any] = {
        "task_id": task_id,
        "artifact_ref": artifact_ref,
        "artifact_path": str(expected_artifact),
    }
    if task_locations:
        path, task = task_locations[0]
        details.update(task_path=str(path), task_status=task.get("status"))
        if task.get("metadata", {}).get("source_ref") != source_ref:
            return _reply(source_ref, "conflict", "task_source_mismatch", ids, **details)
    else:
        return _reply(source_ref, "incomplete", "task_payload_missing", ids, **details)

    record = by_id.get(task_id)
    if mapped != task_id or not isinstance(record, dict):
        return _reply(source_ref, "incomplete", "source_registry_mapping_missing", ids, **details)
    fingerprint = record.get("fingerprint")
    if not isinstance(fingerprint, dict):
        return _reply(source_ref, "incomplete", "original_fingerprint_missing", ids, **details)
    metadata = fingerprint.get("metadata")
    if (
        record.get("source_ref") != source_ref
        or fingerprint.get("id") != task_id
        or not isinstance(metadata, dict)
        or metadata.get("source_ref") != source_ref
        or not isinstance(metadata.get("ingress_plane"), str)
        or not metadata.get("ingress_plane")
        or task.get("metadata", {}).get("ingress_plane") != metadata["ingress_plane"]
    ):
        return _reply(source_ref, "conflict", "original_identity_mismatch", ids, **details)
    try:
        _verify_creation_readback(
            omo_dir,
            task_id=task_id,
            ingress_plane=metadata["ingress_plane"],
            source_ref=source_ref,
            artifact_ref=artifact_ref,
            payload=fingerprint,
            record=record,
        )
    except ValueError:
        return _reply(source_ref, "incomplete", "original_creation_evidence_missing_or_mismatched", ids, **details)
    return _reply(source_ref, "complete", "original_creation_evidence_verified", ids, **details)


def lookup_task_source(omo_dir: Path, source_ref: str) -> dict:
    """Inspect an existing broker lock without creating it or touching state.

    This is creation provenance, not a claim about current execution success.
    No match covers currently inspected native records only, not purged history.
    A busy/unavailable lock or unreadable evidence is explicitly unknown.
    """
    if not isinstance(source_ref, str) or not source_ref.strip():
        raise ValueError("source_ref must not be empty")
    lock = _lock_path(omo_dir)
    try:
        fd = os.open(lock, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except OSError:
        return _reply(source_ref, "unknown", "ingress_lock_unavailable")
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            return _reply(source_ref, "unknown", "ingress_lock_invalid")
        try:
            fcntl.flock(fd, fcntl.LOCK_SH | fcntl.LOCK_NB)
        except BlockingIOError:
            return _reply(source_ref, "unknown", "ingress_busy")
        receipt = _read_locked(omo_dir, source_ref)
        identity = os.fstat(fd)
        current = lock.lstat()
        if (identity.st_dev, identity.st_ino) != (current.st_dev, current.st_ino):
            return _reply(source_ref, "unknown", "ingress_lock_changed")
        return receipt
    except (OSError, ValueError, TypeError, yaml.YAMLError):
        return _reply(source_ref, "unknown", "authority_unreadable_or_invalid")
    finally:
        os.close(fd)
