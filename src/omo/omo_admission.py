#!/usr/bin/env python3
from __future__ import annotations

from pathlib import Path
from typing import Any

from yaml import YAMLError

from .omo_governance import propose_truth_mutation
from .omo_io import write_yaml_atomic
from .omo_shared import load_yaml_value_docs


class _AdmissionDocumentError(ValueError):
    """Raised when an admission YAML document cannot be read or parsed."""

def _load_yaml(path: Path) -> Any:
    if not path.exists():
        return {}
    try:
        return load_yaml_value_docs(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, YAMLError) as exc:
        raise _AdmissionDocumentError(str(path)) from exc


def _resolve_required_capabilities(
    matrix: dict[str, Any], action: str, fallback: list[str]
) -> tuple[list[str], str]:
    for rule in matrix["rules"]:
        if rule.get("action") == action:
            return list(rule.get("required_capabilities", [])), rule.get("decision", "deny")
    return fallback, "deny"


def _invalid_admission_result(
    context: dict[str, Any], missing_fields: list[str], *, error_code: str
) -> dict[str, Any]:
    """Return a stable denial for an incomplete envelope instead of raising ``KeyError``."""
    required_capabilities = context.get("required_capabilities", [])
    if not isinstance(required_capabilities, list):
        required_capabilities = []
    return {
        "space_ref": context.get("space_ref"),
        "membership_ref": context.get("membership_ref"),
        "action": context.get("action"),
        "required_capabilities": list(required_capabilities),
        "granted_capabilities": [],
        "missing_capabilities": [],
        "decision": "deny",
        "approval_required": False,
        "error_code": error_code,
        "missing_context_fields": missing_fields,
    }


def _resolve_scoped_ref(root: Path, ref: str, field: str) -> tuple[Path | None, list[str]]:
    """Resolve a relative admission reference while keeping it below ``root``."""
    if not isinstance(ref, str) or not ref or Path(ref).is_absolute():
        return None, [field]
    try:
        root_path = root.resolve()
        resolved = (root_path / ref).resolve()
        resolved.relative_to(root_path)
    except (OSError, RuntimeError, ValueError):
        return None, [field]
    return resolved, []


def evaluate_worker_envelope(root: Path, envelope_ref: Path, matrix_ref: Path | None = None) -> dict[str, Any]:
    envelope_path, invalid_envelope_ref = _resolve_scoped_ref(root, str(envelope_ref), "envelope_ref")
    if invalid_envelope_ref:
        return _invalid_admission_result({}, invalid_envelope_ref, error_code="INVALID_ENVELOPE")
    try:
        envelope = _load_yaml(envelope_path)
    except _AdmissionDocumentError:
        return _invalid_admission_result({}, ["envelope"], error_code="INVALID_ENVELOPE")
    if not isinstance(envelope, dict):
        return _invalid_admission_result({}, ["envelope"], error_code="INVALID_ENVELOPE")

    context = envelope.get("execution_context", {})
    if not isinstance(context, dict):
        return _invalid_admission_result({}, ["execution_context"], error_code="INVALID_EXECUTION_CONTEXT")

    required_context_fields = ("space_ref", "membership_ref", "action", "admission_contract_ref")
    missing_context_fields = [
        field
        for field in required_context_fields
        if not isinstance(context.get(field), str) or not context[field].strip()
    ]
    if missing_context_fields:
        return _invalid_admission_result(
            context,
            missing_context_fields,
            error_code="INVALID_EXECUTION_CONTEXT",
        )
    context_capabilities = context.get("required_capabilities", [])
    if not isinstance(context_capabilities, list) or not all(
        isinstance(capability, str) for capability in context_capabilities
    ):
        return _invalid_admission_result(
            context,
            ["required_capabilities"],
            error_code="INVALID_EXECUTION_CONTEXT",
        )

    contract_path, invalid_contract_ref = _resolve_scoped_ref(
        root,
        context["admission_contract_ref"],
        "admission_contract_ref",
    )
    if invalid_contract_ref:
        return _invalid_admission_result(
            context,
            invalid_contract_ref,
            error_code="INVALID_ADMISSION_CONTRACT",
        )
    try:
        contract = _load_yaml(contract_path)
    except _AdmissionDocumentError:
        return _invalid_admission_result(
            context,
            ["contract"],
            error_code="INVALID_ADMISSION_CONTRACT",
        )
    if not isinstance(contract, dict):
        return _invalid_admission_result(
            context,
            ["contract"],
            error_code="INVALID_ADMISSION_CONTRACT",
        )
    if matrix_ref is None and not contract.get("admission_matrix_ref"):
        return _invalid_admission_result(
            context,
            ["admission_matrix_ref"],
            error_code="INVALID_ADMISSION_CONTRACT",
        )
    bindings = contract.get("capability_bindings", [])
    if not isinstance(bindings, list) or any(not isinstance(binding, dict) for binding in bindings):
        return _invalid_admission_result(
            context,
            ["capability_bindings"],
            error_code="INVALID_ADMISSION_CONTRACT",
        )
    if any(
        "capabilities" in binding
        and (
            not isinstance(binding["capabilities"], list)
            or not all(isinstance(capability, str) for capability in binding["capabilities"])
        )
        for binding in bindings
    ):
        return _invalid_admission_result(
            context,
            ["capability_bindings.capabilities"],
            error_code="INVALID_ADMISSION_CONTRACT",
        )

    matrix_ref_value = str(matrix_ref) if matrix_ref is not None else contract["admission_matrix_ref"]
    matrix_path, invalid_matrix_ref = _resolve_scoped_ref(root, matrix_ref_value, "admission_matrix_ref")
    if invalid_matrix_ref:
        return _invalid_admission_result(
            context,
            invalid_matrix_ref,
            error_code="INVALID_ADMISSION_MATRIX",
        )
    try:
        matrix = _load_yaml(matrix_path)
    except _AdmissionDocumentError:
        return _invalid_admission_result(
            context,
            ["matrix"],
            error_code="INVALID_ADMISSION_MATRIX",
        )
    if not isinstance(matrix, dict):
        return _invalid_admission_result(
            context,
            ["matrix"],
            error_code="INVALID_ADMISSION_MATRIX",
        )
    rules = matrix.get("rules")
    if not isinstance(rules, list) or any(not isinstance(rule, dict) for rule in rules):
        return _invalid_admission_result(
            context,
            ["rules"],
            error_code="INVALID_ADMISSION_MATRIX",
        )
    for rule in rules:
        if "required_capabilities" in rule and (
            not isinstance(rule["required_capabilities"], list)
            or not all(isinstance(capability, str) for capability in rule["required_capabilities"])
        ):
            return _invalid_admission_result(
                context,
                ["rules.required_capabilities"],
                error_code="INVALID_ADMISSION_MATRIX",
            )

    required_capabilities, decision = _resolve_required_capabilities(
        matrix,
        context["action"],
        list(context_capabilities),
    )

    granted_capabilities = sorted(
        {
            capability
            for binding in bindings
            if binding.get("membership_ref") == context["membership_ref"]
            for capability in binding.get("capabilities", [])
        }
    )
    missing_capabilities = [
        capability for capability in required_capabilities if capability not in granted_capabilities
    ]

    if missing_capabilities:
        decision = "deny"

    return {
        "space_ref": context["space_ref"],
        "membership_ref": context["membership_ref"],
        "action": context["action"],
        "required_capabilities": required_capabilities,
        "granted_capabilities": granted_capabilities,
        "missing_capabilities": missing_capabilities,
        "decision": decision,
        "approval_required": decision == "conditional_approval",
    }


def _approval_ref_for_envelope(envelope_ref: Path) -> str:
    stem = envelope_ref.stem
    stem = stem.removesuffix("-envelope")
    return f".omo/workers/runs/{stem}-approval.yaml"


def _review_ref(envelope: dict) -> str | None:
    for ref in envelope.get("handoff_refs", []):
        if str(ref).endswith("review.md"):
            return ref
    return None


def request_conditional_approval(
    root: Path,
    envelope_ref: Path,
    requested_by: str,
    now: str,
) -> dict[str, str]:
    result = evaluate_worker_envelope(root, envelope_ref)
    if result["decision"] != "conditional_approval":
        raise ValueError("conditional approval required before requesting governance approval")

    envelope_path = root / envelope_ref
    envelope = _load_yaml(envelope_path)
    approval_ref = _approval_ref_for_envelope(envelope_ref)
    approval_id = Path(approval_ref).stem

    approval_record = {
        "version": 1,
        "approval_id": approval_id,
        "task_id": envelope["task_id"],
        "dispatch_id": Path(envelope["run_ref"]).stem.replace("-dispatch", ""),
        "worker_id": envelope["worker_id"],
        "approval_status": "requested",
        "requested_operation_level": "L2",
        "release_scope": {
            "exact_action": result["action"],
            "allowed_paths": [result["space_ref"]],
            "denied_paths": [],
        },
        "requested_at": now,
        "approved_at": None,
        "expires_at": None,
        "approver": None,
        "refs": {
            "task_ref": envelope["task_yaml"],
            "run_ref": envelope["run_ref"],
            "review_ref": _review_ref(envelope),
        },
        "evidence": {
            "request_evidence": [str(envelope_ref)],
            "approval_evidence": [],
        },
    }
    write_yaml_atomic(root / approval_ref, approval_record)

    envelope.setdefault("gates", {})
    envelope["gates"]["approval_ref"] = approval_ref
    write_yaml_atomic(envelope_path, envelope)

    proposal_id = f"{approval_id}-proposal"
    propose_truth_mutation(
        root,
        {
            "id": proposal_id,
            "title": f"Grant conditional approval for {result['action']}",
            "operation_level": "L2",
            "requested_by": requested_by,
            "target": {"ref": approval_ref},
            "changes": {"set": {"approval_status": "granted"}},
            "change_summary": f"Grant {result['action']} for {result['membership_ref']}",
            "impact": "Releases a conditional approval request into the governance chain.",
            "verification_plan": [
                f"python3 scripts/omo_worker.py worker admission-eval {envelope_ref}",
            ],
            "rollback_plan": [
                f"Set {approval_ref} approval_status back to requested if approval must be withdrawn.",
            ],
            "secret_refs": [],
            "trace_id": f"trace-{approval_id}",
        },
        now=now,
    )

    return {
        "approval_ref": approval_ref,
        "proposal_id": proposal_id,
        "decision": str(result["decision"]),
    }
