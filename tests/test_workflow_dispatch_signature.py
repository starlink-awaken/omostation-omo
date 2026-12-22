from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import pytest

from omo import workflow_dispatch_helpers
from omo.workflow_dispatch_errors import WorkflowDispatchError


def _approval(tmp_path: Path) -> dict:
    signature = tmp_path / ".omo" / "workers" / "runs" / "promotion.yaml.sig"
    signature.parent.mkdir(parents=True, exist_ok=True)
    signature.write_bytes(b"SSH SIGNATURE")
    return {
        "approval_id": "promotion-1",
        "task_id": "TASK-1",
        "approval_status": "granted",
        "approval_scope": "task.promote_apply",
        "approver": "principal:creator",
        "approved_at": "2026-12-21T10:00:00+00:00",
        "expires_at": None,
        "refs": {"task_ref": ".omo/tasks/active/TASK-1.yaml"},
        "signature_ref": ".omo/workers/runs/promotion.yaml.sig",
        "signer_identity": "genesis-creator",
    }


def test_creator_approval_signature_verifies_against_fixed_trust_root(tmp_path: Path, monkeypatch):
    approval = _approval(tmp_path)
    payload = workflow_dispatch_helpers._approval_signature_payload(approval)
    approval["signed_payload_digest"] = "sha256:" + __import__("hashlib").sha256(payload).hexdigest()
    trust_root = tmp_path / "allowed_signers"
    trust_root.write_text("genesis-creator ssh-ed25519 AAAA\n", encoding="utf-8")
    monkeypatch.setattr(workflow_dispatch_helpers, "_APPROVAL_TRUST_ROOT", trust_root)
    calls = {}

    def fake_run(command, **kwargs):
        calls["command"] = command
        calls["kwargs"] = kwargs
        return SimpleNamespace(returncode=0, stdout=b"", stderr=b"")

    monkeypatch.setattr(workflow_dispatch_helpers.subprocess, "run", fake_run)
    workflow_dispatch_helpers._verify_approval_signature(tmp_path, approval)
    assert calls["command"][:5] == ["ssh-keygen", "-Y", "verify", "-f", str(trust_root)]
    assert calls["kwargs"]["input"] == payload
    assert calls["kwargs"]["check"] is False


def test_creator_approval_signature_rejects_digest_tampering(tmp_path: Path, monkeypatch):
    approval = _approval(tmp_path)
    approval["signed_payload_digest"] = "sha256:" + "0" * 64
    with pytest.raises(WorkflowDispatchError, match="digest mismatch"):
        workflow_dispatch_helpers._verify_approval_signature(tmp_path, approval)


def test_creator_approval_signature_rejects_untrusted_signer(tmp_path: Path):
    approval = _approval(tmp_path)
    approval["signer_identity"] = "b07-capability-reviewer"
    payload = workflow_dispatch_helpers._approval_signature_payload(approval)
    approval["signed_payload_digest"] = "sha256:" + __import__("hashlib").sha256(payload).hexdigest()
    with pytest.raises(WorkflowDispatchError, match="signer identity"):
        workflow_dispatch_helpers._verify_approval_signature(tmp_path, approval)


def test_creator_approval_signature_rejects_symlink_signature(tmp_path: Path, monkeypatch):
    approval = _approval(tmp_path)
    real_signature = tmp_path / ".omo" / "workers" / "runs" / "real.sig"
    real_signature.write_bytes(b"SSH SIGNATURE")
    symlink = tmp_path / ".omo" / "workers" / "runs" / "promotion.yaml.sig"
    symlink.unlink()
    symlink.symlink_to(real_signature)
    approval["signature_ref"] = ".omo/workers/runs/promotion.yaml.sig"
    payload = workflow_dispatch_helpers._approval_signature_payload(approval)
    approval["signed_payload_digest"] = "sha256:" + __import__("hashlib").sha256(payload).hexdigest()
    trust_root = tmp_path / "allowed_signers"
    trust_root.write_text("genesis-creator ssh-ed25519 AAAA\n", encoding="utf-8")
    monkeypatch.setattr(workflow_dispatch_helpers, "_APPROVAL_TRUST_ROOT", trust_root)
    with pytest.raises(WorkflowDispatchError, match="regular file"):
        workflow_dispatch_helpers._verify_approval_signature(tmp_path, approval)
