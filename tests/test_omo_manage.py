from __future__ import annotations

from pathlib import Path

import yaml

from omo import omo_manage


def _write_health_fixture(tmp_path: Path, goals: list[dict]) -> None:
    (tmp_path / "state").mkdir()
    (tmp_path / "state" / "system.yaml").write_text("status: active\n", encoding="utf-8")
    (tmp_path / "goals").mkdir()
    (tmp_path / "goals" / "current.yaml").write_text(
        yaml.safe_dump({"goals": goals}),
        encoding="utf-8",
    )


def test_cmd_health_accepts_goal_lifecycle_statuses(capsys, monkeypatch, tmp_path: Path) -> None:
    _write_health_fixture(
        tmp_path,
        [
            {"id": "active", "status": "active", "progress": 100},
            {"id": "in-progress", "status": "in_progress", "progress": 50},
            {"id": "pending", "status": "pending", "progress": 0},
            {"id": "done", "status": "done", "progress": 80},
            {"id": "completed", "status": "completed", "progress": 1},
            {"id": "archived", "status": "archived", "progress": 0},
        ],
    )
    monkeypatch.setattr(omo_manage, "OMO_ROOT", tmp_path)

    assert omo_manage.cmd_health() == 0
    assert "No issues found." in capsys.readouterr().out


def test_cmd_health_reports_unknown_status_and_invalid_progress(capsys, monkeypatch, tmp_path: Path) -> None:
    _write_health_fixture(
        tmp_path,
        [
            {"id": "unknown-status", "status": "paused", "progress": 20},
            {"id": "out-of-range", "status": "active", "progress": 101},
            {"id": "non-numeric", "status": "pending", "progress": "0"},
        ],
    )
    monkeypatch.setattr(omo_manage, "OMO_ROOT", tmp_path)

    assert omo_manage.cmd_health() == 0
    output = capsys.readouterr().out
    assert "3 issues found:" in output
    assert "Goal unknown-status has inconsistent status/progress" in output
    assert "Goal out-of-range has inconsistent status/progress" in output
    assert "Goal non-numeric has inconsistent status/progress" in output
