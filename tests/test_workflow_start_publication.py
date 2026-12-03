"""BET-Y2Q4-T10-388: run 记录先于锁落盘 + 原子写。

生产者侧不变量: 「锁存在 ⇒ 持有者可见」。

旧序 (先建锁, 后写 run 记录) 留出一个「锁活着、读侧看不到持有者」的窗口,
孤儿清扫器 (bin/gac/fix-orphan-locks.py) 会把那把活锁当孤儿归档。
本文件钉住三件事:

- A1: 加锁那一刻, run 记录已落盘且可解析;
- A2: 加锁失败 ⇒ run 记录与本次新建的锁都不留残迹, 对方的锁不受影响;
- A3: run 记录落盘是原子的 (临时文件 + os.replace), 目录里不留半截记录。
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
import yaml

import omo.omo_io as omo_io
import omo.workflow.core as core_mod
import omo.workflow.lifecycle as lifecycle_mod
from omo.workflow.core import WorkflowError
from omo.workflow.lifecycle import start_run, write_run


@pytest.fixture()
def registry(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    (tmp_path / "runs").mkdir()
    (tmp_path / "locks").mkdir()
    (tmp_path / "ledger").mkdir()
    monkeypatch.setattr(core_mod, "WORKSPACE", tmp_path)
    monkeypatch.setattr(lifecycle_mod, "WORKSPACE", tmp_path)
    monkeypatch.setattr(lifecycle_mod, "emit_workflow_mesh_event", lambda *a, **k: False)
    return {
        "runner": {
            "run_state_dir": "runs",
            "lock_state_dir": "locks",
            "ledger_path": "ledger/events.jsonl",
        },
        "workflows": [
            {
                "id": "test-workflow",
                "title": "Test",
                "purpose": "test",
                "agents": {"test-agent": {"actor": "tester"}},
                "allowed_lanes": [],
                "lock_scopes": ["path:first.py", "path:second.py"],
                "phases": {},
            }
        ],
        "agent_profiles": {
            "test-agent": {
                "id": "test-agent",
                "actor": "tester",
                "allowed_workflows": ["*"],
            }
        },
    }


def _context() -> dict[str, str]:
    return {
        "actor": "tester",
        "profile": "test-agent",
        "project": "",
        "format": "openspec",
        "source_file": "",
        "run_id": "",
    }


def _runs_dir(registry: dict[str, Any]) -> Path:
    return lifecycle_mod.WORKSPACE / registry["runner"]["run_state_dir"]


def _locks_dir(registry: dict[str, Any]) -> Path:
    return lifecycle_mod.WORKSPACE / registry["runner"]["lock_state_dir"]


def _write_live_lock(registry: dict[str, Any], name: str, scope: str, run_id: str) -> Path:
    """Write a lock that classifies as live (fresh heartbeat, unexpired TTL)."""
    now = datetime.now(UTC)
    payload = {
        "run_id": run_id,
        "actor": "other-agent",
        "scope": scope,
        "created_at": now.isoformat(),
        "last_heartbeat": now.isoformat(),
        "expires_at": (now + timedelta(hours=24)).isoformat(),
    }
    lock_path = _locks_dir(registry) / name
    lock_path.write_text(yaml.safe_dump(payload, allow_unicode=True), encoding="utf-8")
    return lock_path


def test_run_record_is_published_before_locks_are_acquired(
    registry: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """A1: 加锁那一刻, run 记录已存在且可解析 —— 持有者对读侧可见。"""
    observed: list[dict[str, Any]] = []
    real_acquire = lifecycle_mod.acquire_locks

    def observing_acquire(reg: dict[str, Any], scopes: list[str], run_id: str, actor: str, force: bool):
        run_file = _runs_dir(registry) / f"{run_id}.yaml"
        payload = yaml.safe_load(run_file.read_text(encoding="utf-8")) if run_file.exists() else None
        observed.append(
            {
                "exists": run_file.exists(),
                "parses": isinstance(payload, dict),
                "run_id": (payload or {}).get("run_id"),
                "status": (payload or {}).get("status"),
            }
        )
        return real_acquire(reg, scopes, run_id, actor, force)

    monkeypatch.setattr(lifecycle_mod, "acquire_locks", observing_acquire)

    record = start_run(
        registry,
        registry["workflows"][0],
        _context(),
        "publish before lock",
        False,
        False,
    )

    assert observed == [
        {
            "exists": True,
            "parses": True,
            "run_id": record["run_id"],
            "status": "active",
        }
    ]


def test_successful_start_records_the_acquired_locks(registry: dict[str, Any], monkeypatch: pytest.MonkeyPatch) -> None:
    """记录先落盘不改变锁的记账: 落盘的 locks 字段仍是本次取得的锁。"""
    monkeypatch.setattr(lifecycle_mod, "emit_workflow_mesh_event", lambda *a, **k: False)

    record = start_run(
        registry,
        registry["workflows"][0],
        _context(),
        "lock bookkeeping",
        False,
        False,
    )

    payload = yaml.safe_load((_runs_dir(registry) / f"{record['run_id']}.yaml").read_text(encoding="utf-8"))
    assert payload["run_id"] == record["run_id"]
    assert len(payload["locks"]) == 2
    assert payload["locks"] == record["locks"]
    assert all((_locks_dir(registry) / Path(entry).name).exists() for entry in payload["locks"])


def test_failed_lock_acquisition_leaves_no_record_and_no_new_lock(
    registry: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """A2: 撞活锁失败 ⇒ 刚建的锁与刚落的记录都不留残迹, 对方的锁不受影响。"""
    monkeypatch.setattr(lifecycle_mod, "emit_workflow_mesh_event", lambda *a, **k: False)
    peer_lock = _write_live_lock(registry, "path_second.py.lock.yaml", "path:second.py", "peer-run")
    peer_before = peer_lock.read_bytes()

    with pytest.raises(WorkflowError, match="lock HELD"):
        start_run(
            registry,
            registry["workflows"][0],
            _context(),
            "collide with a live lock",
            False,
            False,
        )

    assert list(_runs_dir(registry).glob("*.yaml")) == []
    assert not (_locks_dir(registry) / "path_first.py.lock.yaml").exists()
    assert peer_lock.exists()
    assert peer_lock.read_bytes() == peer_before


def test_write_run_publishes_atomically_without_leaving_temp_files(tmp_path: Path) -> None:
    """A3: write_run 走临时文件 + os.replace, 目录里不留半截记录或临时文件。"""
    run_path = tmp_path / "run.yaml"
    write_run(run_path, {"run_id": "run-1", "status": "active"})

    payload = yaml.safe_load(run_path.read_text(encoding="utf-8"))
    assert payload["run_id"] == "run-1"
    assert payload["status"] == "active"
    assert payload["updated_at"]
    assert [path.name for path in tmp_path.iterdir()] == ["run.yaml"]


def test_write_run_never_publishes_partial_content(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A3: 发布环节失败时, 盘上仍是上一版完整记录 —— 读侧看不到半截记录。"""
    run_path = tmp_path / "run.yaml"
    write_run(run_path, {"run_id": "run-1", "status": "active"})
    published = run_path.read_text(encoding="utf-8")

    def boom(*args: Any, **kwargs: Any) -> None:
        raise OSError("replace failed")

    monkeypatch.setattr(omo_io.os, "replace", boom)

    with pytest.raises(OSError):
        write_run(run_path, {"run_id": "run-1", "status": "closed"})

    assert run_path.read_text(encoding="utf-8") == published
