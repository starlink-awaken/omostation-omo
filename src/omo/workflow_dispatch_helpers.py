#!/usr/bin/env python3
from __future__ import annotations

import hashlib
import json
import re
import subprocess
from collections.abc import Mapping
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from uuid import uuid4

from .omo_shared import load_yaml
from .omo_task_schema import validate_task_file
from .orchestration_contract import (
    OrchestrationContractError,
    validate_capability_requirements,
)
from .workflow_dispatch_errors import WorkflowDispatchError
from .workflow_mesh import WorkflowMeshStore, new_workflow_event

_APPROVAL_TRUST_ROOT = Path("/etc/genesis/creator_allowed_signers")
_APPROVAL_SIGNATURE_NAMESPACE = "genesis-omo"
_APPROVAL_SIGNERS = {
    "principal:creator": "genesis-creator",
}


def _canonical(value: dict[str, Any]) -> bytes:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")


def _proof(grant: dict[str, Any]) -> str:
    unsigned = {key: value for key, value in grant.items() if key != "proof"}
    return hashlib.sha256(_canonical(unsigned)).hexdigest()


def _approval_signature_payload(approval: Mapping[str, Any]) -> bytes:
    """Return the detached-signature payload for an immutable approval."""
    fields = (
        "approval_id",
        "task_id",
        "approval_status",
        "approval_scope",
        "approver",
        "approved_at",
        "expires_at",
        "refs",
    )
    return _canonical({field: approval.get(field) for field in fields})


def _safe_child_path(root: Path, ref: object, *, label: str) -> Path:
    if not isinstance(ref, str) or not ref.strip():
        raise WorkflowDispatchError(f"{label} is missing")
    candidate = Path(ref)
    if candidate.is_absolute():
        raise WorkflowDispatchError(f"{label} must be relative")
    if (root / candidate).is_symlink():
        raise WorkflowDispatchError(f"{label} must be a regular file")
    try:
        resolved = (root / candidate).resolve(strict=True)
        resolved.relative_to(root.resolve())
    except (OSError, ValueError) as exc:
        raise WorkflowDispatchError(f"{label} is missing or invalid") from exc
    if resolved.is_symlink() or not resolved.is_file():
        raise WorkflowDispatchError(f"{label} must be a regular file")
    return resolved


def _verify_approval_signature(root: Path, approval: Mapping[str, Any]) -> None:
    """Verify a Creator approval against the fixed system trust root.

    The trust root is deliberately not read from the approval artifact. This
    keeps a task from selecting its own authority and makes a missing or
    malformed signature fail closed before admission.
    """
    approver = approval.get("approver")
    signer_identity = approval.get("signer_identity")
    expected_signer = _APPROVAL_SIGNERS.get(approver)
    if expected_signer is None or signer_identity != expected_signer:
        raise WorkflowDispatchError("promotion approval signer identity is invalid")

    payload = _approval_signature_payload(approval)
    expected_digest = "sha256:" + hashlib.sha256(payload).hexdigest()
    if approval.get("signed_payload_digest") != expected_digest:
        raise WorkflowDispatchError("promotion approval signature digest mismatch")

    trust_root = _APPROVAL_TRUST_ROOT
    if trust_root.is_symlink() or not trust_root.is_file():
        raise WorkflowDispatchError("promotion approval trust root is unavailable")
    signature_path = _safe_child_path(root, approval.get("signature_ref"), label="promotion approval signature")
    try:
        result = subprocess.run(
            [
                "ssh-keygen",
                "-Y",
                "verify",
                "-f",
                str(trust_root),
                "-I",
                str(signer_identity),
                "-n",
                _APPROVAL_SIGNATURE_NAMESPACE,
                "-s",
                str(signature_path),
            ],
            input=payload,
            capture_output=True,
            check=False,
            timeout=5,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise WorkflowDispatchError("promotion approval signature verification failed") from exc
    if result.returncode != 0:
        raise WorkflowDispatchError("promotion approval signature verification failed")


def _approval_state(
    root: Path,
    task: dict[str, Any],
    task_file: Path,
    *,
    accepted_task_refs: set[str] | None = None,
    now: str | None = None,
) -> dict[str, Any]:
    required = (
        task.get("risk_level") in {"L2", "L3"}
        or task.get("allowed_operation_level") in {"L2", "L3"}
        or bool(task.get("human_approval_required"))
    )
    approval_ref = task.get("approval_ref")
    if not required:
        return {"required": False, "status": "not_required", "ref": approval_ref}
    if not approval_ref:
        raise WorkflowDispatchError("human approval is required before dispatch")
    if task_file.is_symlink() or not task_file.is_file():
        raise WorkflowDispatchError("task file must be a regular file")
    approval_candidate = root / str(approval_ref)
    if approval_candidate.is_symlink():
        raise WorkflowDispatchError("approval record must be a regular file")
    try:
        approval_path = approval_candidate.resolve(strict=True)
        approval_path.relative_to(root.resolve())
    except (OSError, ValueError) as exc:
        raise WorkflowDispatchError("approval record is missing or invalid") from exc
    if not approval_path.is_file():
        raise WorkflowDispatchError("approval record is missing or invalid")
    try:
        approval = load_yaml(approval_path)
    except (FileNotFoundError, OSError, ValueError) as exc:
        raise WorkflowDispatchError("approval record is missing or invalid") from exc
    if approval.get("task_id") != task.get("id"):
        raise WorkflowDispatchError("approval record task mismatch")
    if approval.get("approval_status") != "granted":
        raise WorkflowDispatchError("approval is not granted")
    expires_at = approval.get("expires_at")
    if expires_at:
        try:
            expiry = datetime.fromisoformat(str(expires_at))
            observed = datetime.fromisoformat(now) if now else datetime.now(UTC)
            if expiry <= observed:
                raise WorkflowDispatchError("approval record is expired")
        except WorkflowDispatchError:
            raise
        except (TypeError, ValueError) as exc:
            raise WorkflowDispatchError("approval expiry is invalid") from exc
    scope = approval.get("approval_scope")
    if scope not in {"workflow.execute", "task.promote_apply"}:
        raise WorkflowDispatchError("approval scope does not authorize execution")
    if scope == "task.promote_apply":
        approver = approval.get("approver")
        approved_at = approval.get("approved_at")
        if not isinstance(approver, str) or not approver.strip():
            raise WorkflowDispatchError("promotion approval identity is missing")
        if not approver.startswith("principal:"):
            raise WorkflowDispatchError("promotion approval principal is invalid")
        if not isinstance(approved_at, str) or not approved_at.strip():
            raise WorkflowDispatchError("promotion approval timestamp is missing")
        try:
            approved_time = datetime.fromisoformat(approved_at.replace("Z", "+00:00"))
        except ValueError as exc:
            raise WorkflowDispatchError("promotion approval timestamp is invalid") from exc
        if approved_time.tzinfo is None:
            raise WorkflowDispatchError("promotion approval timestamp must include timezone")
        observed_time = datetime.fromisoformat(now.replace("Z", "+00:00")) if now else datetime.now(UTC)
        if observed_time.tzinfo is None:
            observed_time = observed_time.replace(tzinfo=UTC)
        if approved_time > observed_time:
            raise WorkflowDispatchError("promotion approval timestamp is in the future")
    task_ref = str(task_file.relative_to(root))
    refs = approval.get("refs", {})
    valid_task_refs = {task_ref}
    # A promotion approval is created while the task is still in planned/.  The
    # subsequent native request is intentionally bound to the promoted active/
    # task.  Preserve that exact same-filename reference as a compatibility
    # alias, while limiting the relaxation to the promotion scope and an active
    # task.  This avoids accepting arbitrary historical or cross-task refs.
    if scope == "task.promote_apply" and task_file.parent.name == "active":
        planned_path = task_file.parent.parent / "planned" / task_file.name
        if planned_path.is_symlink():
            raise WorkflowDispatchError("planned task compatibility reference is a symlink")
        if planned_path.exists():
            if not planned_path.is_file() or planned_path.read_bytes() != task_file.read_bytes():
                raise WorkflowDispatchError("planned and active task payloads conflict")
        planned_task_ref = str(planned_path.relative_to(root))
        valid_task_refs.add(planned_task_ref)
    if refs.get("task_ref") not in valid_task_refs:
        raise WorkflowDispatchError("approval record task reference mismatch")
    if scope == "task.promote_apply":
        _verify_approval_signature(root, approval)
    return {
        "required": True,
        "status": "granted",
        "ref": str(approval_ref),
        "approval_id": approval.get("approval_id"),
        "scope": scope,
        "expires_at": expires_at,
    }


def _validated_request_identity(
    request_identity: Mapping[str, Any] | None,
    *,
    task_id: str,
    task_file: Path,
    root: Path,
) -> dict[str, Any]:
    if request_identity is None:
        return {}
    legacy_required = {
        "bet_id",
        "packet_id",
        "packet_hash",
        "task_ref",
        "instruction_binding",
    }
    exact_fields = {
        "capability_requirements",
        "capability_requirements_digest",
    }
    provided_fields = set(request_identity)
    if provided_fields != legacy_required and provided_fields != legacy_required | exact_fields:
        raise WorkflowDispatchError("request identity must contain the complete delivery binding")
    has_exact_requirements = exact_fields.issubset(provided_fields)
    scalar_fields = legacy_required - {"instruction_binding"}
    if has_exact_requirements:
        scalar_fields.add("capability_requirements_digest")
    identity: dict[str, Any] = {key: str(request_identity.get(key) or "").strip() for key in scalar_fields}
    if not all(identity.values()):
        raise WorkflowDispatchError("request identity fields must be non-empty")
    if not identity["packet_id"].startswith("WP-"):
        raise WorkflowDispatchError("request identity packet_id is invalid")
    if not re.fullmatch(r"sha256:[0-9a-f]{64}", identity["packet_hash"]):
        raise WorkflowDispatchError("request identity packet_hash is invalid")
    task_ref = str(task_file.relative_to(root))
    if identity["task_ref"] != task_ref:
        raise WorkflowDispatchError("request identity task_ref mismatch")
    instruction = request_identity.get("instruction_binding")
    instruction_fields = {
        "instruction_ref",
        "instruction_version",
        "content_digest",
        "instruction_profile",
    }
    if not isinstance(instruction, Mapping) or set(instruction) != instruction_fields:
        raise WorkflowDispatchError("request identity instruction_binding is incomplete")
    instruction_binding = {key: str(instruction.get(key) or "").strip() for key in instruction_fields}
    if not all(instruction_binding.values()):
        raise WorkflowDispatchError("request identity instruction_binding fields must be non-empty")
    if not re.fullmatch(r"sha256:[0-9a-f]{64}", instruction_binding["content_digest"]):
        raise WorkflowDispatchError("request identity instruction_binding digest is invalid")
    if instruction_binding["instruction_profile"] != "executor":
        raise WorkflowDispatchError("request identity instruction profile is invalid")
    identity["instruction_binding"] = instruction_binding
    if has_exact_requirements:
        try:
            capability_requirements = validate_capability_requirements(request_identity.get("capability_requirements"))
        except OrchestrationContractError as exc:
            raise WorkflowDispatchError("request identity capability requirements are invalid") from exc
        canonical_requirements = json.dumps(capability_requirements, sort_keys=True, separators=(",", ":"))
        expected_requirements_digest = "sha256:" + hashlib.sha256(canonical_requirements.encode()).hexdigest()
        if identity["capability_requirements_digest"] != expected_requirements_digest:
            raise WorkflowDispatchError("request identity capability requirements digest mismatch")
        identity["capability_requirements"] = capability_requirements
    return identity


def _build_admission_grant(
    *,
    workflow_run_id: str,
    trace_id: str,
    task_id: str,
    backend: str,
    required_capabilities: list[str],
    approval: dict[str, Any],
    health: dict[str, Any],
    requested_budget: float,
    ttl_seconds: int,
    now: str | None,
    request_identity: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    issued_at = now or datetime.now(UTC).replace(microsecond=0).isoformat()
    if ttl_seconds <= 0:
        raise WorkflowDispatchError("admission ttl must be positive")
    expires_at = (datetime.fromisoformat(issued_at) + timedelta(seconds=ttl_seconds)).isoformat()
    policy = {
        "task_id": task_id,
        "backend": backend,
        "required_capabilities": required_capabilities,
        "approval": approval,
        "health": health["snapshot_digest"],
        "requested_budget": requested_budget,
    }
    grant = {
        "admission_id": f"admit-{uuid4().hex}",
        "status": "admitted",
        "workflow_run_id": workflow_run_id,
        "trace_id": trace_id,
        "backend": backend,
        "step_run_ids": [f"{workflow_run_id}:execute"],
        "capabilities": required_capabilities,
        "policy_digest": hashlib.sha256(_canonical(policy)).hexdigest(),
        "issued_at": issued_at,
        "expires_at": expires_at,
        **({"request_identity": dict(request_identity)} if request_identity else {}),
    }
    grant["proof"] = _proof(grant)
    return grant


def renew_admission(
    root: Path,
    *,
    workflow_run_id: str,
    admission_id: str,
    ttl_seconds: int = 900,
    now: str | None = None,
    omo_dir: str | Path = ".omo",
) -> dict[str, Any]:
    """SR-06 gap-1: renew an expired-but-in-flight admission instead of deadlocking.

    事故 (2026-08-16 SR-06 演练): execute 失败重试时 dispatch 被 mesh 幂等拦截,
    admission 又已过 TTL — 两者互锁无路可走。本函数在 dispatched 态原位续期:
    追加 AdmissionRenewed 事件 (自环), 新 expires_at 写入事件 payload。
    终态 (failed/verified/closed...) 拒绝续期 — 防已结案复燃。
    """
    store = WorkflowMeshStore(root / Path(omo_dir))
    snapshot = store.snapshot(workflow_run_id)
    if snapshot.get("state") != "dispatched":
        raise WorkflowDispatchError(f"admission renewal requires dispatched state, got {snapshot.get('state')}")
    admission = snapshot.get("admission") or {}
    if admission.get("admission_id") != admission_id:
        raise WorkflowDispatchError("admission identity mismatch on renewal")
    issued_at = now or datetime.now(UTC).replace(microsecond=0).isoformat()
    if ttl_seconds <= 0:
        raise WorkflowDispatchError("renewal ttl must be positive")
    expires_at = (datetime.fromisoformat(issued_at) + timedelta(seconds=ttl_seconds)).isoformat()
    event = new_workflow_event(
        "AdmissionRenewed",
        workflow_run_id,
        producer="omo-workflow-dispatch",
        payload={
            "admission_id": admission_id,
            "previous_expires_at": admission.get("expires_at"),
            "expires_at": expires_at,
            "renewed_at": issued_at,
        },
        idempotency_key=f"{workflow_run_id}:admission-renewed:{issued_at}",
    )
    store.append(event)
    return {
        "renewed": True,
        "admission_id": admission_id,
        "expires_at": expires_at,
    }
