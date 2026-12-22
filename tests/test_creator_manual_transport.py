from __future__ import annotations

import json
import subprocess
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from omo.creator_manual_transport import (
    ACK_PROTOCOL,
    AWAITING_HUMAN_ACTION,
    CREATOR_CONFIRMATION_PROTOCOL,
    FAILED,
    SETTLED_OBSERVED,
    CreatorManualTransport,
    CreatorManualTransportError,
    TransportRequest,
    _digest,
    build_omo_cli_command,
)

NOW = datetime(2026, 12, 21, 10, 0, tzinfo=UTC)


@pytest.fixture(autouse=True)
def isolate_approval_signature_verification(monkeypatch: pytest.MonkeyPatch) -> None:
    """Keep approval fixtures offline; confirmation signatures are exercised for real below."""
    monkeypatch.setattr("omo.creator_manual_transport._verify_approval_signature", lambda *_args: None)


@pytest.fixture
def creator_signing_material(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    key = tmp_path / "creator-test-key"
    subprocess.run(["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-f", str(key)], check=True)
    trust_root = tmp_path / "allowed_signers"
    trust_root.write_text(f"genesis-creator {key.with_suffix('.pub').read_text().strip()}\n")
    monkeypatch.setattr("omo.creator_manual_transport._APPROVAL_TRUST_ROOT", trust_root)
    return key


def _root(tmp_path: Path) -> Path:
    (tmp_path / "src" / "omo").mkdir(parents=True, exist_ok=True)
    return tmp_path


def _approval(*, task_id: str = "TASK-1", dispatch_id: str = "DISPATCH-1", expires: str | None = None) -> dict:
    return {
        "approval_id": "APPROVAL-1",
        "task_id": task_id,
        "dispatch_id": dispatch_id,
        "approval_status": "granted",
        "approval_scope": "task.promote_apply",
        "requested_operation_level": "L2",
        "write_scope": "human_gated",
        "executor_id": "creator-manual",
        "ack_protocol": ACK_PROTOCOL,
        "principal_id": "principal:creator",
        "signature": "native-signature-ref",
        "revoked": False,
        "signed_at": "2026-12-21T09:00:00Z",
        "expires_at": expires or "2026-12-21T11:00:00Z",
        "refs": {"task_ref": "tasks/TASK-1.yaml"},
        "signature_ref": "receipts/approval.sig",
        "signer_identity": "genesis-creator",
        "signed_payload_digest": "sha256:" + "d" * 64,
    }


def _request(tmp_path: Path, **overrides) -> TransportRequest:
    values = {
        "task_id": "TASK-1",
        "dispatch_id": "DISPATCH-1",
        "workspace_root": _root(tmp_path),
        "command": ("echo", "manual-confirmed"),
        "prompt_digest": "sha256:" + "a" * 64,
        "allowed_write_paths": ("reports/",),
        "approval": _approval(),
    }
    values.update(overrides)
    return TransportRequest(**values)


def _transport(tmp_path: Path, **overrides) -> CreatorManualTransport:
    return CreatorManualTransport(_request(tmp_path, **overrides), now=lambda: NOW)


def _confirmation(tmp_path: Path, key: Path) -> dict:
    payload = {
        "protocol": CREATOR_CONFIRMATION_PROTOCOL,
        "decision": "approve",
        "principal_id": "principal:creator",
        "task_id": "TASK-1",
        "dispatch_id": "DISPATCH-1",
        "approval_id": "APPROVAL-1",
        "signed_at": "2026-12-21T09:30:00Z",
    }
    signature_payload = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    payload_file = tmp_path / "confirmation.payload"
    payload_file.write_text(signature_payload)
    receipts = tmp_path / "receipts"
    receipts.mkdir(exist_ok=True)
    signature_file = receipts / "confirmation.sig"
    subprocess.run(
        ["ssh-keygen", "-q", "-Y", "sign", "-f", str(key), "-n", "genesis-omo", str(payload_file)], check=True
    )
    payload_file.with_name(payload_file.name + ".sig").replace(signature_file)
    return {
        **payload,
        "signature_ref": "receipts/confirmation.sig",
        "signer_identity": "genesis-creator",
        "signed_payload_digest": _digest(payload),
    }


def test_build_omo_cli_command_uses_src_layout_and_never_legacy_supervisor(tmp_path: Path) -> None:
    root = _root(tmp_path)
    command = build_omo_cli_command(root, "worker", "status")
    assert command[:6] == ("uv", "run", "--project", str(root), "--frozen", "omo")
    assert command[-2:] == ("worker", "status")


def test_build_omo_cli_command_accepts_governed_workspace_root(tmp_path: Path) -> None:
    (tmp_path / "projects" / "omo" / "src" / "omo").mkdir(parents=True)
    command = build_omo_cli_command(tmp_path, "worker", "status")
    assert command[:6] == ("uv", "run", "--project", str(tmp_path / "projects" / "omo"), "--frozen", "omo")
    assert command[-2:] == ("worker", "status")


def test_build_omo_cli_command_rejects_missing_src_layout(tmp_path: Path) -> None:
    with pytest.raises(CreatorManualTransportError, match="omo_src_layout_missing"):
        build_omo_cli_command(tmp_path)


def test_legacy_supervisor_command_is_rejected_before_execution(tmp_path: Path) -> None:
    transport = _transport(
        tmp_path,
        command=("python3", "bin/gac/orca-codex-supervisor.py", "start"),
    )
    with pytest.raises(CreatorManualTransportError, match="legacy_supervisor_path_unsupported"):
        transport.prepare()


def test_prepare_requires_l2_human_gated_approval(tmp_path: Path) -> None:
    with pytest.raises(CreatorManualTransportError, match="approval_scope_mismatch"):
        _transport(tmp_path, approval={**_approval(), "write_scope": "bounded"}).prepare()
    with pytest.raises(CreatorManualTransportError, match="operation_level_invalid"):
        _transport(tmp_path, operation_level="L1").prepare()


def test_forbidden_path_overlap_is_rejected(tmp_path: Path) -> None:
    transport = _transport(tmp_path, allowed_write_paths=(".omo/",))
    with pytest.raises(CreatorManualTransportError, match="write_scope_forbidden_overlap"):
        transport.prepare()


def test_absolute_external_write_scope_is_rejected_and_omo_state_is_not(tmp_path: Path) -> None:
    external = tmp_path.parent / "world-genesis" / ".venv"
    request = _request(tmp_path, allowed_write_paths=(str(external),))
    with pytest.raises(CreatorManualTransportError, match="write_scope_path_escape"):
        CreatorManualTransport(request, now=lambda: NOW).prepare()

    forbidden = _request(tmp_path, allowed_write_paths=(str(tmp_path / ".omo" / "state"),))
    with pytest.raises(CreatorManualTransportError, match="write_scope_forbidden_overlap"):
        CreatorManualTransport(forbidden, now=lambda: NOW).prepare()


def test_symlink_inside_allowed_scope_is_rejected(tmp_path: Path) -> None:
    reports = tmp_path / "reports"
    reports.mkdir()
    outside = tmp_path.parent / "outside-target"
    outside.mkdir()
    (reports / "escape").symlink_to(outside, target_is_directory=True)
    request = _request(tmp_path, allowed_write_paths=("reports/",))
    with pytest.raises(CreatorManualTransportError, match="write_scope_path_symlink|provider_write_scope_symlink"):
        CreatorManualTransport(request, now=lambda: NOW).prepare()


def test_runner_scope_guard_rejects_new_symlink(tmp_path: Path, creator_signing_material: Path) -> None:
    request = _request(tmp_path)
    link = tmp_path / "reports" / "new-escape"

    def runner(_command, _cwd):
        link.parent.mkdir(parents=True, exist_ok=True)
        link.symlink_to(tmp_path.parent)
        return (
            0,
            "ok",
            _digest("ok"),
            {
                "protocol": ACK_PROTOCOL,
                "worker_id": "creator-manual",
                "task_id": "TASK-1",
                "dispatch_id": "DISPATCH-1",
                "state": SETTLED_OBSERVED,
                "evidence_digest": _digest("ok"),
            },
        )

    receipt = CreatorManualTransport(request, now=lambda: NOW).execute(
        confirm=lambda _: _confirmation(tmp_path, creator_signing_material),
        runner=runner,
    )
    assert receipt.state == FAILED
    assert receipt.error.startswith("provider_write_scope_violation")
    assert not link.exists()


def test_runner_symlink_escape_rejects_but_does_not_claim_external_rollback(
    tmp_path: Path,
    creator_signing_material: Path,
) -> None:
    request = _request(tmp_path)
    outside = tmp_path.parent / "outside-symlink-target.txt"
    link = tmp_path / "reports" / "escape"

    def runner(_command, _cwd):
        link.parent.mkdir(parents=True, exist_ok=True)
        link.symlink_to(outside)
        link.write_text("external side effect")
        return (
            0,
            "ok",
            _digest("ok"),
            {
                "protocol": ACK_PROTOCOL,
                "worker_id": "creator-manual",
                "task_id": "TASK-1",
                "dispatch_id": "DISPATCH-1",
                "state": SETTLED_OBSERVED,
                "evidence_digest": _digest("ok"),
            },
        )

    receipt = CreatorManualTransport(request, now=lambda: NOW).execute(
        confirm=lambda _: _confirmation(tmp_path, creator_signing_material),
        runner=runner,
    )
    assert receipt.state == FAILED
    assert receipt.error == "provider_write_scope_violation:external_symlink_target_not_rollbackable"
    assert not link.exists()
    assert outside.exists()
    assert outside.read_text() == "external side effect"


def test_expired_or_revoked_approval_is_rejected(tmp_path: Path) -> None:
    with pytest.raises(CreatorManualTransportError, match="approval_expired"):
        _transport(tmp_path, approval=_approval(expires="2026-12-21T09:59:59Z")).prepare()
    with pytest.raises(CreatorManualTransportError, match="approval_revoked"):
        _transport(tmp_path, approval={**_approval(), "revoked": True}).prepare()


def test_without_confirmation_runner_is_never_called(tmp_path: Path) -> None:
    calls: list[tuple] = []

    def runner(*args):
        calls.append(args)
        raise AssertionError("runner must not be called before human confirmation")

    receipt = _transport(tmp_path).execute(runner=runner)
    assert receipt.state == AWAITING_HUMAN_ACTION
    assert receipt.human_action_required is True
    assert calls == []
    assert not (tmp_path / ".omo").exists()


def test_confirmed_execution_requires_origin_ack_and_settles(tmp_path: Path, creator_signing_material: Path) -> None:
    def runner(command, cwd):
        assert command == ("echo", "manual-confirmed")
        assert cwd == _root_path
        return (
            0,
            "observed output",
            _digest("observed output"),
            {
                "protocol": ACK_PROTOCOL,
                "worker_id": "creator-manual",
                "task_id": "TASK-1",
                "dispatch_id": "DISPATCH-1",
                "state": SETTLED_OBSERVED,
                "evidence_digest": _digest("observed output"),
            },
        )

    _root_path = _root(tmp_path)
    receipt = _transport(tmp_path).execute(
        confirm=lambda _item: _confirmation(tmp_path, creator_signing_material), runner=runner
    )
    assert receipt.state == SETTLED_OBSERVED
    assert receipt.human_action_required is False
    assert receipt.ack_protocol == ACK_PROTOCOL
    assert receipt.evidence_digest == _digest("observed output")
    assert receipt.return_code == 0


def test_missing_or_mismatched_origin_ack_fails_closed(tmp_path: Path, creator_signing_material: Path) -> None:
    def runner(_command, _cwd):
        return 0, "output", _digest("output"), None

    receipt = _transport(tmp_path).execute(
        confirm=lambda _: _confirmation(tmp_path, creator_signing_material), runner=runner
    )
    assert receipt.state == FAILED
    assert receipt.error == "worker_origin_ack_missing"

    def wrong_ack(_command, _cwd):
        return (
            0,
            "output",
            _digest("output"),
            {
                "protocol": ACK_PROTOCOL,
                "worker_id": "creator-manual",
                "task_id": "TASK-OTHER",
                "dispatch_id": "DISPATCH-1",
                "state": SETTLED_OBSERVED,
                "evidence_digest": "sha256:" + "c" * 64,
            },
        )

    receipt = _transport(tmp_path).execute(
        confirm=lambda _: _confirmation(tmp_path, creator_signing_material), runner=wrong_ack
    )
    assert receipt.state == FAILED
    assert receipt.error == "worker_origin_ack_scope_mismatch"


def test_nonzero_provider_is_failed_even_with_ack(tmp_path: Path, creator_signing_material: Path) -> None:
    def runner(_command, _cwd):
        return (
            7,
            "failed",
            _digest("failed"),
            {
                "protocol": ACK_PROTOCOL,
                "worker_id": "creator-manual",
                "task_id": "TASK-1",
                "dispatch_id": "DISPATCH-1",
                "state": FAILED,
                "evidence_digest": _digest("failed"),
            },
        )

    receipt = _transport(tmp_path).execute(
        confirm=lambda _: _confirmation(tmp_path, creator_signing_material), runner=runner
    )
    assert receipt.state == FAILED
    assert receipt.return_code == 7
    assert receipt.error == "provider_failed_or_ack_not_settled"


def test_boolean_confirmation_is_rejected_as_unbound(tmp_path: Path) -> None:
    receipt = _transport(tmp_path).execute(
        confirm=lambda _: True, runner=lambda *_: (_ for _ in ()).throw(AssertionError())
    )
    assert receipt.state == FAILED
    assert receipt.error == "human_confirmation_unbound"


def test_tampered_creator_confirmation_fails_before_runner(tmp_path: Path, creator_signing_material: Path) -> None:
    confirmation = _confirmation(tmp_path, creator_signing_material)
    confirmation["signed_payload_digest"] = "sha256:" + "0" * 64
    receipt = _transport(tmp_path).execute(
        confirm=lambda _item: confirmation,
        runner=lambda *_: (_ for _ in ()).throw(AssertionError("runner must not execute")),
    )
    assert receipt.state == FAILED
    assert receipt.error == "creator_confirmation_digest_mismatch"


def test_creator_confirmation_rejects_symlinked_signature_parent(
    tmp_path: Path, creator_signing_material: Path
) -> None:
    confirmation = _confirmation(tmp_path, creator_signing_material)
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "confirmation.sig").write_bytes((tmp_path / "receipts" / "confirmation.sig").read_bytes())
    (tmp_path / "receipts" / "confirmation.sig").unlink()
    (tmp_path / "receipts").rmdir()
    (tmp_path / "receipts").symlink_to(outside, target_is_directory=True)
    receipt = _transport(tmp_path).execute(
        confirm=lambda _item: confirmation,
        runner=lambda *_: (_ for _ in ()).throw(AssertionError("runner must not execute")),
    )
    assert receipt.state == FAILED
    assert receipt.error == "creator_confirmation_signature_missing"


def test_runner_is_required_after_creator_confirmation(tmp_path: Path, creator_signing_material: Path) -> None:
    receipt = _transport(tmp_path).execute(confirm=lambda _: _confirmation(tmp_path, creator_signing_material))
    assert receipt.state == FAILED
    assert receipt.error == "sandbox_runner_required"


def test_origin_ack_must_bind_runner_output_digest(tmp_path: Path, creator_signing_material: Path) -> None:
    def runner(_command, _cwd):
        return (
            0,
            "output",
            _digest("output"),
            {
                "protocol": ACK_PROTOCOL,
                "worker_id": "creator-manual",
                "task_id": "TASK-1",
                "dispatch_id": "DISPATCH-1",
                "state": SETTLED_OBSERVED,
                "evidence_digest": _digest("different output"),
            },
        )

    receipt = _transport(tmp_path).execute(
        confirm=lambda _: _confirmation(tmp_path, creator_signing_material), runner=runner
    )
    assert receipt.state == FAILED
    assert receipt.error == "worker_origin_ack_evidence_mismatch"


def test_runner_scope_guard_rejects_inline_write_outside_allowed_path(
    tmp_path: Path, creator_signing_material: Path
) -> None:
    request = _request(
        tmp_path,
        command=("python3", "-c", "Path('secret.txt').write_text('x')"),
    )
    calls: list[tuple] = []
    with pytest.raises(CreatorManualTransportError, match="provider_command_write_scope_violation"):
        CreatorManualTransport(request, now=lambda: NOW).prepare()
    assert calls == []


def test_runner_scope_guard_rolls_back_observed_out_of_scope_write(
    tmp_path: Path, creator_signing_material: Path
) -> None:
    request = _request(tmp_path)
    outside = tmp_path / "private.txt"

    def runner(_command, _cwd):
        outside.write_text("must be rolled back")
        return (
            0,
            "ok",
            _digest("ok"),
            {
                "protocol": ACK_PROTOCOL,
                "worker_id": "creator-manual",
                "task_id": "TASK-1",
                "dispatch_id": "DISPATCH-1",
                "state": SETTLED_OBSERVED,
                "evidence_digest": _digest("ok"),
            },
        )

    receipt = CreatorManualTransport(request, now=lambda: NOW).execute(
        confirm=lambda _: _confirmation(tmp_path, creator_signing_material),
        runner=runner,
    )
    assert receipt.state == FAILED
    assert receipt.error == "provider_write_scope_violation"
    assert not outside.exists()
