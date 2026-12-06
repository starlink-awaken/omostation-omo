"""closeout 的 rc 与报告必须区分「被拒」与「已落盘但结果非 ok」。

债 `OMO-DEBT-WORKFLOW-CLOSEOUT-OK-FIELD-TAUTOLOGY` 的选项 ①：
`report["ok"]` 是 `status == "ok"` 的恒等式，与「这次收尾有没有真的写进 run 记录、
放掉锁」无关 —— 单看它，一次成功落盘的 `blocked` 收尾与一次被拒的收尾给出同一个
rc=1，调用方只能解析 stdout 区分（`&&` 链会把成功的 blocked 收尾判为失败并重试，
重试又撞上 `cannot heartbeat non-active run`）。

修法：报告补 `applied` / `outcome`，CLI 的 rc 改用 `applied`（被拒仍走
`WorkflowError` ⇒ rc=2）。`ok` 保留原语义，避免动到 mesh 载荷与既有消费者。
"""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path

import pytest
import yaml

import omo.workflow.lifecycle as lifecycle_mod
from omo.workflow.cli import _closeout_exit_code
from omo.workflow.core import WorkflowError
from omo.workflow.lifecycle import acquire_locks, closeout_run


@pytest.fixture()
def registry(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> dict:
    lock_dir = tmp_path / "locks"
    lock_dir.mkdir()
    import omo.workflow.core as core_mod

    monkeypatch.setattr(core_mod, "WORKSPACE", tmp_path)
    monkeypatch.setattr(lifecycle_mod, "WORKSPACE", tmp_path)
    return {"runner": {"lock_state_dir": "locks"}}


def _seed_run(registry: dict, run_id: str = "run-co") -> Path:
    acquire_locks(registry, ["path:co.py"], run_id, "agent-a", False)
    rdir = lifecycle_mod.WORKSPACE / ".omo/_delivery/agent-workflows/runs"
    rdir.mkdir(parents=True, exist_ok=True)
    ts = datetime.now(UTC).replace(microsecond=0).isoformat().replace("+00:00", "Z")
    record = {
        "run_id": run_id,
        "workflow_id": "test-wf",
        "status": "active",
        "actor": "agent-a",
        "created_at": ts,
        "updated_at": ts,
    }
    path = rdir / f"{run_id}.yaml"
    path.write_text(yaml.safe_dump(record, allow_unicode=True, sort_keys=False), encoding="utf-8")
    return path


def _patch_reports(monkeypatch: pytest.MonkeyPatch, *, verify_ok: bool = True) -> None:
    from omo.workflow import diagnostics as diag_mod

    monkeypatch.setattr(
        diag_mod,
        "build_verify_report",
        lambda *a, **kw: {
            "ok": verify_ok,
            "check_count": 3,
            "checks": [],
            "reason": "" if verify_ok else "synthetic verify failure",
        },
    )
    monkeypatch.setattr(
        diag_mod,
        "build_observe_report",
        lambda *a, **kw: {"ok": True, "decision": "continue"},
    )


def _closeout(registry: dict, run_id: str, status: str) -> dict:
    return closeout_run(registry, run_id, status, [], [], False, False, False, False)


def test_blocked_closeout_is_applied_with_outcome(registry: dict, monkeypatch: pytest.MonkeyPatch) -> None:
    """成功落盘的 blocked 收尾：applied=True / outcome=blocked / ok 仍是恒等式的 False。"""
    path = _seed_run(registry)
    _patch_reports(monkeypatch)

    report = _closeout(registry, "run-co", "blocked")

    assert report["applied"] is True
    assert report["outcome"] == "blocked"
    assert report["ok"] is False
    assert _closeout_exit_code(report) == 0

    record = yaml.safe_load(path.read_text(encoding="utf-8"))
    assert record["status"] == "blocked"
    assert record.get("released_locks")


def test_ok_closeout_is_applied(registry: dict, monkeypatch: pytest.MonkeyPatch) -> None:
    path = _seed_run(registry)
    _patch_reports(monkeypatch)

    report = _closeout(registry, "run-co", "ok")

    assert report["applied"] is True
    assert report["outcome"] == "ok"
    assert report["ok"] is True
    assert _closeout_exit_code(report) == 0
    assert yaml.safe_load(path.read_text(encoding="utf-8"))["status"] == "ok"


def test_ok_closeout_with_failed_verify_is_still_rejected(registry: dict, monkeypatch: pytest.MonkeyPatch) -> None:
    """被拒的收尾不落盘，rc 走 2（WorkflowError），与「已落盘但非 ok」分开。"""
    path = _seed_run(registry)
    _patch_reports(monkeypatch, verify_ok=False)

    with pytest.raises(WorkflowError, match="closeout blocked"):
        _closeout(registry, "run-co", "ok")

    assert yaml.safe_load(path.read_text(encoding="utf-8"))["status"] == "active"


def test_exit_code_helper_separates_applied_from_ok() -> None:
    assert _closeout_exit_code({"applied": True, "ok": False}) == 0
    assert _closeout_exit_code({"applied": True, "ok": True}) == 0
    assert _closeout_exit_code({"applied": False, "ok": False}) == 1
    assert _closeout_exit_code({}) == 1
