"""Human-gated creator-manual provider transport.

This module is an isolated adapter for the ``src/omo`` checkout layout.  It
never infers human approval from registry state or from a worker ACK.  A caller
must provide a task-scoped approval mapping, an explicit confirmation callback,
and a provider runner.  The default runner is shell-free ``subprocess.run`` and
is reached only after all gates pass.

The adapter deliberately does not write OMO state, create claims, or emit a
``worker_done`` event.  Those actions belong to the native OMO admission and
lifecycle layers after this candidate has been accepted.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import subprocess
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path, PurePosixPath
from typing import Any, Callable, Mapping, Sequence

from .workflow_dispatch_helpers import _verify_approval_signature

TRANSPORT_ID = "creator_manual"
WORKER_ID = "creator-manual"
ACK_PROTOCOL = "omo-worker-origin-ack/v1"
CREATOR_CONFIRMATION_PROTOCOL = "omo-creator-confirmation/v1"
OPERATION_LEVEL = "L2"
WRITE_SCOPE = "human_gated"
AWAITING_HUMAN_ACTION = "awaiting_human_action"
SETTLED_OBSERVED = "settled_observed"
FAILED = "failed"
FORBIDDEN_PATHS = (
    ".omo/state/system.yaml",
    ".omo/goals/current.yaml",
    "production_database",
    "credentials",
    "network_configuration",
)
_LEGACY_SUPERVISOR = "bin/gac/orca-codex-supervisor.py"
_APPROVAL_TRUST_ROOT = Path("/etc/genesis/creator_allowed_signers")
_SIGNATURE_NAMESPACE = "genesis-omo"


class CreatorManualTransportError(ValueError):
    """Raised when the transport contract cannot be satisfied."""


@dataclass(frozen=True)
class TransportRequest:
    task_id: str
    dispatch_id: str
    workspace_root: Path
    command: tuple[str, ...]
    prompt_digest: str
    allowed_write_paths: tuple[str, ...]
    approval: Mapping[str, Any]
    origin_ack: Mapping[str, Any] | None = None
    operation_level: str = OPERATION_LEVEL
    write_scope: str = WRITE_SCOPE
    worker_id: str = WORKER_ID
    transport_id: str = TRANSPORT_ID


@dataclass(frozen=True)
class TransportReceipt:
    schema: str
    worker_id: str
    transport_id: str
    task_id: str
    dispatch_id: str
    operation_level: str
    write_scope: str
    state: str
    human_action_required: bool
    ack_protocol: str
    command_digest: str
    evidence_digest: str | None = None
    return_code: int | None = None
    error: str | None = None

    def as_dict(self) -> dict[str, Any]:
        return {
            key: value
            for key, value in {
                "schema": self.schema,
                "worker_id": self.worker_id,
                "transport_id": self.transport_id,
                "task_id": self.task_id,
                "dispatch_id": self.dispatch_id,
                "operation_level": self.operation_level,
                "write_scope": self.write_scope,
                "state": self.state,
                "human_action_required": self.human_action_required,
                "ack_protocol": self.ack_protocol,
                "command_digest": self.command_digest,
                "evidence_digest": self.evidence_digest,
                "return_code": self.return_code,
                "error": self.error,
            }.items()
            if value is not None
        }


Runner = Callable[[Sequence[str], Path], tuple[int, str, str, Mapping[str, Any] | None]]
Confirm = Callable[[TransportReceipt], Mapping[str, Any] | None]


def _utc_now() -> datetime:
    return datetime.now(UTC)


def _parse_timestamp(value: Any) -> datetime | None:
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        return None
    return parsed.astimezone(UTC)


def _digest(value: Any) -> str:
    payload = json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return "sha256:" + hashlib.sha256(payload.encode("utf-8")).hexdigest()


def _digest_command(command: Sequence[str]) -> str:
    return _digest([str(arg) for arg in command])


def _normalise_write_scope_path(value: str, *, workspace_root: Path) -> str:
    """Normalize an in-workspace scope and reject external/symlink escape."""
    raw = str(value).replace("\\\\", "/").strip()
    if not raw:
        raise CreatorManualTransportError("write_scope_path_invalid")
    blocked_root = workspace_root.resolve(strict=True)
    if not raw.startswith("/") and ".." in PurePosixPath(raw).parts:
        raise CreatorManualTransportError("write_scope_path_escape")
    lexical = Path(raw) if raw.startswith("/") else blocked_root / PurePosixPath(raw)
    cursor = blocked_root if not raw.startswith("/") else Path(lexical.anchor)
    try:
        parts = lexical.relative_to(blocked_root).parts if not raw.startswith("/") else lexical.parts[1:]
    except ValueError as exc:
        raise CreatorManualTransportError("write_scope_path_escape") from exc
    for part in parts:
        cursor = cursor / part
        if cursor.is_symlink():
            raise CreatorManualTransportError("write_scope_path_symlink")
    candidate = lexical.resolve(strict=False)
    try:
        candidate.relative_to(blocked_root)
    except ValueError as exc:
        raise CreatorManualTransportError("write_scope_path_escape") from exc
    for blocked in FORBIDDEN_PATHS:
        blocked_path = (blocked_root / blocked).resolve(strict=False)
        if candidate == blocked_path or blocked_path in candidate.parents or candidate in blocked_path.parents:
            raise CreatorManualTransportError("write_scope_forbidden_overlap")
    if raw.startswith("/"):
        return str(candidate)
    return candidate.relative_to(blocked_root).as_posix().rstrip("/") or "."


def _path_overlaps(left: str, right: str) -> bool:
    a = PurePosixPath(left).parts
    b = PurePosixPath(right).parts
    return a == b or (len(a) < len(b) and b[: len(a)] == a) or (len(b) < len(a) and a[: len(b)] == b)


def _project_root(root: Path) -> Path:
    """Resolve a checkout root from either OMO or governed-workspace layout."""
    if (root / "src" / "omo").is_dir():
        return root
    candidate = root / "projects" / "omo"
    if (candidate / "src" / "omo").is_dir():
        return candidate
    raise CreatorManualTransportError("omo_src_layout_missing")


def _resolve_scope_path(value: str, *, root: Path) -> Path:
    path = Path(value)
    return (path if path.is_absolute() else root / path).resolve(strict=False)


def _scope_allows(path: Path, *, root: Path, allowed: Sequence[str]) -> bool:
    candidate = path.resolve(strict=False)
    for value in allowed:
        permitted = _resolve_scope_path(value, root=root)
        if candidate == permitted or permitted in candidate.parents:
            return True
    return False


def _scope_contains_symlink(root: Path, allowed: Sequence[str]) -> bool:
    for value in allowed:
        scope = _resolve_scope_path(value, root=root)
        if not scope.exists():
            continue
        if scope.is_symlink():
            return True
        if scope.is_dir():
            for current, dirs, files in os.walk(scope, followlinks=False):
                current_path = Path(current)
                if any((current_path / name).is_symlink() for name in dirs + files):
                    return True
    return False


def _command_write_targets(command: Sequence[str]) -> list[str]:
    """Extract literal write targets from common write forms and inline Python."""
    targets: list[str] = []
    executable = Path(str(command[0])).name if command else ""
    write_commands = {"touch", "mkdir", "mkdirs", "rm", "rmdir", "install", "tee", "cp", "mv"}
    if executable in write_commands:
        values = [str(item) for item in command[1:] if not str(item).startswith("-")]
        if executable in {"cp", "mv"}:
            values = values[-1:]
        targets.extend(values)
    markers = (
        "write_text(",
        "write_bytes(",
        "open(",
        "unlink(",
        "remove(",
        "rename(",
        "replace(",
        "mkdir(",
        "makedirs(",
    )
    patterns = (
        r"Path\(\s*['\"]([^'\"]+)['\"]\s*\)\.(?:write_text|write_bytes|unlink|mkdir|rmdir)",
        r"(?:open|unlink|remove|rename|replace|mkdir|makedirs)\(\s*['\"]([^'\"]+)['\"]",
    )
    for arg in command:
        text = str(arg)
        if any(marker in text for marker in markers):
            for pattern in patterns:
                targets.extend(re.findall(pattern, text))
    return targets


def _validate_command_write_targets(
    command: Sequence[str],
    *,
    root: Path,
    allowed: Sequence[str],
) -> None:
    for target in _command_write_targets(command):
        if target in {"w", "wb", "a", "ab", "x", "xb"}:
            continue
        candidate = _resolve_scope_path(target, root=root)
        if not _scope_allows(candidate, root=root, allowed=allowed):
            raise CreatorManualTransportError("provider_command_write_scope_violation")


def _snapshot_tree(root: Path) -> dict[Path, tuple[str, bytes]]:
    """Snapshot only the governed workspace, whose scope is validated first."""
    snapshot: dict[Path, tuple[str, bytes]] = {}
    if not root.is_dir():
        return snapshot
    for current, dirs, files in os.walk(root, followlinks=False):
        current_path = Path(current)
        dirs[:] = list(dirs)
        for name in dirs:
            path = current_path / name
            try:
                if path.is_symlink():
                    snapshot[path] = ("symlink", os.readlink(path).encode("utf-8"))
                else:
                    snapshot[path] = ("dir", b"")
            except OSError:
                continue
        for name in files:
            path = current_path / name
            try:
                if path.is_symlink():
                    snapshot[path] = ("symlink", os.readlink(path).encode("utf-8"))
                else:
                    snapshot[path] = ("file", path.read_bytes())
            except OSError:
                continue
    return snapshot


def _symlink_escapes_scope(
    snapshot: Mapping[Path, tuple[str, bytes]],
    *,
    root: Path,
    allowed: Sequence[str],
) -> list[Path]:
    escapes: list[Path] = []
    for path, (kind, raw_target) in snapshot.items():
        if kind != "symlink":
            continue
        target = Path(raw_target.decode("utf-8"))
        resolved = (target if target.is_absolute() else path.parent / target).resolve(strict=False)
        if not _scope_allows(resolved, root=root, allowed=allowed):
            escapes.append(path)
    return escapes


def _restore_tree_snapshot(
    root: Path, snapshot: Mapping[Path, tuple[str, bytes]], current: Mapping[Path, tuple[str, bytes]]
) -> None:
    changed = set(snapshot) | set(current)
    for path in sorted(changed, key=lambda item: len(item.parts), reverse=True):
        old = snapshot.get(path)
        new = current.get(path)
        if old == new:
            continue
        if path.exists() or path.is_symlink():
            if path.is_dir() and not path.is_symlink():
                path.rmdir()
            else:
                path.unlink(missing_ok=True)
        if old is None:
            continue
        path.parent.mkdir(parents=True, exist_ok=True)
        if old[0] == "symlink":
            path.symlink_to(old[1].decode("utf-8"))
        elif old[0] == "dir":
            path.mkdir(parents=True, exist_ok=True)
        else:
            path.write_bytes(old[1])


def _has_omo_src_layout(root: Path) -> bool:
    """Accept a checkout root or the governed workspace root.

    OMO runtime state is intentionally kept at the workspace root while the
    source checkout lives under ``projects/omo``.  The transport must validate
    both layouts without treating the runtime state directory as code.
    """
    return (root / "src" / "omo").is_dir() or (root / "projects" / "omo" / "src" / "omo").is_dir()


def build_omo_cli_command(workspace_root: Path, *args: str) -> tuple[str, ...]:
    """Build an executable command for the current ``src/omo`` checkout.

    The old ``bin/gac/orca-codex-supervisor.py`` entry point is intentionally
    rejected.  This helper only resolves the package entry point.  It does not
    invoke OMO or alter any state.
    """
    root = Path(workspace_root).expanduser()
    if not root.is_absolute() or root.is_symlink() or not root.is_dir():
        raise CreatorManualTransportError("workspace_root_invalid")
    project_root = _project_root(root)
    return ("uv", "run", "--project", str(project_root), "--frozen", "omo", *map(str, args))


def _validate_command(
    command: Sequence[str],
    *,
    root: Path | None = None,
    allowed: Sequence[str] = (),
) -> tuple[str, ...]:
    argv = tuple(str(arg) for arg in command)
    if not argv or any(not arg for arg in argv):
        raise CreatorManualTransportError("provider_command_missing")
    if any(_LEGACY_SUPERVISOR in arg for arg in argv):
        raise CreatorManualTransportError("legacy_supervisor_path_unsupported")
    if any(token in arg for arg in argv for token in ("&&", "||", ";", "|", ">", "<")):
        raise CreatorManualTransportError("provider_command_shell_syntax_forbidden")
    if root is not None:
        _validate_command_write_targets(argv, root=root, allowed=allowed)
    return argv


def _validate_approval(request: TransportRequest, *, now: datetime) -> None:
    approval = request.approval
    if not isinstance(approval, Mapping):
        raise CreatorManualTransportError("approval_missing")
    expected = {
        "task_id": request.task_id,
        "dispatch_id": request.dispatch_id,
        "approval_status": "granted",
        "approval_scope": "task.promote_apply",
        "requested_operation_level": OPERATION_LEVEL,
        "write_scope": WRITE_SCOPE,
        "executor_id": request.worker_id,
        "ack_protocol": ACK_PROTOCOL,
    }
    for key, value in expected.items():
        if approval.get(key) != value:
            raise CreatorManualTransportError("approval_scope_mismatch")
    if approval.get("principal_id") != "principal:creator":
        raise CreatorManualTransportError("approval_principal_invalid")
    if approval.get("revoked") is not False or approval.get("revoked_at"):
        raise CreatorManualTransportError("approval_revoked")
    if not isinstance(approval.get("signature"), str) or not approval["signature"].strip():
        raise CreatorManualTransportError("approval_signature_missing")
    expires_at = _parse_timestamp(approval.get("expires_at"))
    signed_at = _parse_timestamp(approval.get("signed_at"))
    if expires_at is None or expires_at <= now:
        raise CreatorManualTransportError("approval_expired")
    if signed_at is None or signed_at > now:
        raise CreatorManualTransportError("approval_signed_at_invalid")
    try:
        _verify_approval_signature(request.workspace_root, approval)
    except Exception as exc:
        raise CreatorManualTransportError("approval_signature_invalid") from exc


def _validate_creator_confirmation(
    request: TransportRequest,
    confirmation: Mapping[str, Any],
    *,
    root: Path,
    now: datetime,
) -> None:
    expected = {
        "protocol": CREATOR_CONFIRMATION_PROTOCOL,
        "decision": "approve",
        "principal_id": "principal:creator",
        "task_id": request.task_id,
        "dispatch_id": request.dispatch_id,
        "approval_id": request.approval.get("approval_id"),
    }
    for key, value in expected.items():
        if confirmation.get(key) != value:
            raise CreatorManualTransportError("creator_confirmation_scope_mismatch")
    signed_at = _parse_timestamp(confirmation.get("signed_at"))
    if signed_at is None or signed_at > now:
        raise CreatorManualTransportError("creator_confirmation_timestamp_invalid")
    signature_fields = ("signature_ref", "signer_identity", "signed_payload_digest")
    if not all(isinstance(confirmation.get(key), str) and confirmation[key].strip() for key in signature_fields):
        raise CreatorManualTransportError("creator_confirmation_signature_missing")
    payload = {
        key: confirmation.get(key)
        for key in (
            "protocol",
            "decision",
            "principal_id",
            "task_id",
            "dispatch_id",
            "approval_id",
            "signed_at",
        )
    }
    expected_digest = _digest(payload)
    if confirmation.get("signed_payload_digest") != expected_digest:
        raise CreatorManualTransportError("creator_confirmation_digest_mismatch")
    _verify_detached_signature(
        root,
        signature_ref=confirmation["signature_ref"],
        signer_identity=confirmation["signer_identity"],
        signed_payload_digest=confirmation["signed_payload_digest"],
        payload=payload,
    )


def _verify_detached_signature(
    root: Path,
    *,
    signature_ref: str,
    signer_identity: str,
    signed_payload_digest: str,
    payload: Mapping[str, Any],
) -> None:
    if signer_identity != "genesis-creator":
        raise CreatorManualTransportError("creator_confirmation_signer_invalid")
    expected_digest = _digest(payload)
    if signed_payload_digest != expected_digest:
        raise CreatorManualTransportError("creator_confirmation_digest_mismatch")
    candidate = Path(signature_ref)
    if candidate.is_absolute() or ".." in candidate.parts:
        raise CreatorManualTransportError("creator_confirmation_signature_path_invalid")
    signature_path = root / candidate
    cursor = root
    for part in candidate.parts:
        cursor = cursor / part
        if cursor.is_symlink():
            raise CreatorManualTransportError("creator_confirmation_signature_missing")
    try:
        resolved_signature = signature_path.resolve(strict=True)
        resolved_signature.relative_to(root.resolve())
    except (OSError, ValueError) as exc:
        raise CreatorManualTransportError("creator_confirmation_signature_path_invalid") from exc
    if not resolved_signature.is_file():
        raise CreatorManualTransportError("creator_confirmation_signature_missing")
    signature_path = resolved_signature
    trust_root = _APPROVAL_TRUST_ROOT
    if trust_root.is_symlink() or not trust_root.is_file():
        raise CreatorManualTransportError("creator_confirmation_trust_root_missing")
    try:
        result = subprocess.run(
            [
                "ssh-keygen",
                "-Y",
                "verify",
                "-f",
                str(trust_root),
                "-I",
                signer_identity,
                "-n",
                _SIGNATURE_NAMESPACE,
                "-s",
                str(signature_path),
            ],
            input=json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":")),
            text=True,
            capture_output=True,
            check=False,
            timeout=5,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise CreatorManualTransportError("creator_confirmation_signature_invalid") from exc
    if result.returncode != 0:
        raise CreatorManualTransportError("creator_confirmation_signature_invalid")


def _validate_origin_ack(request: TransportRequest, ack: Mapping[str, Any] | None) -> str:
    if not isinstance(ack, Mapping):
        raise CreatorManualTransportError("worker_origin_ack_missing")
    if ack.get("protocol") != ACK_PROTOCOL or ack.get("worker_id") != request.worker_id:
        raise CreatorManualTransportError("worker_origin_ack_protocol_invalid")
    if ack.get("task_id") != request.task_id or ack.get("dispatch_id") != request.dispatch_id:
        raise CreatorManualTransportError("worker_origin_ack_scope_mismatch")
    state = ack.get("state")
    if state not in {AWAITING_HUMAN_ACTION, SETTLED_OBSERVED, FAILED}:
        raise CreatorManualTransportError("worker_origin_ack_state_invalid")
    evidence_digest = ack.get("evidence_digest")
    if not isinstance(evidence_digest, str) or not evidence_digest.startswith("sha256:"):
        raise CreatorManualTransportError("worker_origin_ack_evidence_missing")
    return evidence_digest


def _subprocess_runner(command: Sequence[str], cwd: Path) -> tuple[int, str, str, Mapping[str, Any] | None]:
    completed = subprocess.run(
        list(command),
        cwd=str(cwd),
        capture_output=True,
        text=True,
        shell=False,
        check=False,
    )
    output = (completed.stdout or "") + (completed.stderr or "")
    return completed.returncode, output, _digest(output), None


class CreatorManualTransport:
    """Prepare and optionally execute one human-gated provider invocation."""

    schema = "omo-creator-manual-transport/v1"

    def __init__(self, request: TransportRequest, *, now: Callable[[], datetime] = _utc_now) -> None:
        self.request = request
        self._now = now

    def _validate(self) -> tuple[Path, tuple[str, ...], str]:
        request = self.request
        root = Path(request.workspace_root).expanduser()
        if not root.is_absolute() or root.is_symlink() or not root.is_dir():
            raise CreatorManualTransportError("workspace_root_invalid")
        if not _has_omo_src_layout(root):
            raise CreatorManualTransportError("omo_src_layout_missing")
        if request.operation_level != OPERATION_LEVEL:
            raise CreatorManualTransportError("operation_level_invalid")
        if request.write_scope != WRITE_SCOPE:
            raise CreatorManualTransportError("write_scope_invalid")
        if request.transport_id != TRANSPORT_ID or request.worker_id != WORKER_ID:
            raise CreatorManualTransportError("transport_identity_invalid")
        if not request.task_id.strip() or not request.dispatch_id.strip():
            raise CreatorManualTransportError("dispatch_identity_missing")
        if not isinstance(request.prompt_digest, str) or not request.prompt_digest.startswith("sha256:"):
            raise CreatorManualTransportError("prompt_digest_invalid")
        allowed = tuple(
            _normalise_write_scope_path(value, workspace_root=root) for value in request.allowed_write_paths
        )
        command = _validate_command(request.command, root=root, allowed=allowed)
        forbidden = tuple(PurePosixPath(value).as_posix() for value in FORBIDDEN_PATHS)
        for candidate in allowed:
            if any(_path_overlaps(candidate, blocked) for blocked in forbidden):
                raise CreatorManualTransportError("write_scope_forbidden_overlap")
        if _scope_contains_symlink(root, allowed):
            raise CreatorManualTransportError("write_scope_path_symlink")
        _validate_approval(request, now=self._now())
        return root, command, _digest_command(command)

    def prepare(self) -> TransportReceipt:
        """Validate the request and stop before any provider or filesystem write."""
        _, _, command_digest = self._validate()
        return TransportReceipt(
            schema=self.schema,
            worker_id=self.request.worker_id,
            transport_id=self.request.transport_id,
            task_id=self.request.task_id,
            dispatch_id=self.request.dispatch_id,
            operation_level=self.request.operation_level,
            write_scope=self.request.write_scope,
            state=AWAITING_HUMAN_ACTION,
            human_action_required=True,
            ack_protocol=ACK_PROTOCOL,
            command_digest=command_digest,
        )

    def execute(self, confirm: Confirm | None = None, *, runner: Runner | None = None) -> TransportReceipt:
        """Run only after explicit human confirmation and validate origin ACK.

        ``confirm`` is intentionally a callback.  Passing no callback leaves the
        transport in ``awaiting_human_action`` and never invokes ``runner``.
        """
        prepared = self.prepare()
        if confirm is None:
            return prepared
        root, command, command_digest = self._validate()
        confirmation = confirm(prepared)
        if not isinstance(confirmation, Mapping):
            return TransportReceipt(
                **{
                    **prepared.as_dict(),
                    "state": FAILED,
                    "human_action_required": False,
                    "error": "human_confirmation_unbound",
                }
            )
        try:
            _validate_creator_confirmation(self.request, confirmation, root=root, now=self._now())
        except CreatorManualTransportError as exc:
            return TransportReceipt(
                **{
                    **prepared.as_dict(),
                    "state": FAILED,
                    "human_action_required": False,
                    "error": str(exc),
                }
            )
        if runner is None:
            return TransportReceipt(
                **{
                    **prepared.as_dict(),
                    "state": FAILED,
                    "human_action_required": False,
                    "error": "sandbox_runner_required",
                }
            )
        allowed = tuple(
            _normalise_write_scope_path(value, workspace_root=root) for value in self.request.allowed_write_paths
        )
        if _scope_contains_symlink(root, allowed):
            return TransportReceipt(
                **{
                    **prepared.as_dict(),
                    "state": FAILED,
                    "human_action_required": False,
                    "error": "provider_write_scope_symlink",
                }
            )
        before_snapshot = _snapshot_tree(root)
        return_code, output, evidence_digest, ack = runner(command, root)
        after_snapshot = _snapshot_tree(root)
        changed_paths = [
            path
            for path in set(before_snapshot) | set(after_snapshot)
            if before_snapshot.get(path) != after_snapshot.get(path)
        ]
        out_of_scope = [path for path in changed_paths if not _scope_allows(path, root=root, allowed=allowed)]
        created_symlinks = [path for path in changed_paths if after_snapshot.get(path, ("", b""))[0] == "symlink"]
        symlink_escapes = _symlink_escapes_scope(
            after_snapshot,
            root=root,
            allowed=allowed,
        )
        if out_of_scope or created_symlinks or symlink_escapes:
            _restore_tree_snapshot(root, before_snapshot, after_snapshot)
            error = (
                "provider_write_scope_violation:external_symlink_target_not_rollbackable"
                if symlink_escapes
                else "provider_write_scope_violation"
            )
            return TransportReceipt(
                **{
                    **prepared.as_dict(),
                    "state": FAILED,
                    "human_action_required": False,
                    "return_code": return_code,
                    "error": error,
                    "evidence_digest": _digest(output),
                }
            )
        output_digest = _digest(output)
        if evidence_digest != output_digest:
            return TransportReceipt(
                **{
                    **prepared.as_dict(),
                    "state": FAILED,
                    "human_action_required": False,
                    "return_code": return_code,
                    "error": "runner_output_digest_mismatch",
                    "evidence_digest": output_digest,
                }
            )
        try:
            ack_digest = _validate_origin_ack(self.request, ack)
        except CreatorManualTransportError as exc:
            return TransportReceipt(
                **{
                    **prepared.as_dict(),
                    "state": FAILED,
                    "human_action_required": False,
                    "return_code": return_code,
                    "error": str(exc),
                    "evidence_digest": evidence_digest,
                }
            )
        if ack_digest != output_digest:
            return TransportReceipt(
                **{
                    **prepared.as_dict(),
                    "state": FAILED,
                    "human_action_required": False,
                    "return_code": return_code,
                    "error": "worker_origin_ack_evidence_mismatch",
                    "evidence_digest": ack_digest,
                }
            )
        state = SETTLED_OBSERVED if return_code == 0 and ack.get("state") == SETTLED_OBSERVED else FAILED
        error = None if state == SETTLED_OBSERVED else "provider_failed_or_ack_not_settled"
        return TransportReceipt(
            **{
                **prepared.as_dict(),
                "state": state,
                "human_action_required": False,
                "return_code": return_code,
                "error": error,
                "evidence_digest": ack_digest,
            }
        )


def request_from_mapping(payload: Mapping[str, Any], *, workspace_root: Path) -> TransportRequest:
    """Construct a request from a registry-like mapping without reading OMO state."""
    command = payload.get("command")
    if not isinstance(command, (list, tuple)):
        raise CreatorManualTransportError("provider_command_must_be_argv")
    return TransportRequest(
        task_id=str(payload.get("task_id") or ""),
        dispatch_id=str(payload.get("dispatch_id") or ""),
        workspace_root=workspace_root,
        command=tuple(str(value) for value in command),
        prompt_digest=str(payload.get("prompt_digest") or ""),
        allowed_write_paths=tuple(str(value) for value in payload.get("allowed_write_paths", ())),
        approval=payload.get("approval") if isinstance(payload.get("approval"), Mapping) else {},
        origin_ack=payload.get("origin_ack") if isinstance(payload.get("origin_ack"), Mapping) else None,
        operation_level=str(payload.get("operation_level") or OPERATION_LEVEL),
        write_scope=str(payload.get("write_scope") or WRITE_SCOPE),
        worker_id=str(payload.get("worker_id") or WORKER_ID),
        transport_id=str(payload.get("transport_id") or TRANSPORT_ID),
    )


__all__ = [
    "ACK_PROTOCOL",
    "AWAITING_HUMAN_ACTION",
    "CreatorManualTransport",
    "CreatorManualTransportError",
    "FAILED",
    "FORBIDDEN_PATHS",
    "OPERATION_LEVEL",
    "SETTLED_OBSERVED",
    "TRANSPORT_ID",
    "TransportReceipt",
    "TransportRequest",
    "WORKER_ID",
    "WRITE_SCOPE",
    "build_omo_cli_command",
    "request_from_mapping",
]
