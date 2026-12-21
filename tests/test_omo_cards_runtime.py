from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest


def test_cards_cli_uses_explicit_runtime_database(tmp_path: Path) -> None:
    db = tmp_path / "runtime" / "cards.db"
    env = os.environ.copy()
    env["OMO_CARDS_DB"] = str(db)
    env["PYTHONPATH"] = str(Path(__file__).resolve().parents[1] / "src")

    result = subprocess.run(
        [sys.executable, "-m", "omo.omo_cards", "list", "--limit", "1"],
        cwd=Path(__file__).resolve().parents[1],
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )

    assert result.returncode == 0, result.stderr
    assert db.is_file()
    assert "(no cards)" in result.stdout


def test_cards_db_path_reads_late_environment_changes(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from omo import omo_cards

    monkeypatch.delenv("OMO_CARDS_DB", raising=False)
    first_state = tmp_path / "first-state"
    second_state = tmp_path / "second-state"
    monkeypatch.setenv("OMOSTATION_STATE_ROOT", str(first_state))
    assert omo_cards.cards_db_path() == first_state / "data" / "cards" / "cards.db"

    monkeypatch.setenv("OMOSTATION_STATE_ROOT", str(second_state))
    assert omo_cards.cards_db_path() == second_state / "data" / "cards" / "cards.db"


def test_cards_db_path_explicit_database_wins_over_state_root(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from omo import omo_cards

    state_root = tmp_path / "state"
    explicit = tmp_path / "explicit" / "cards.db"
    monkeypatch.setenv("OMOSTATION_STATE_ROOT", str(state_root))
    monkeypatch.setenv("OMO_CARDS_DB", str(explicit))
    assert omo_cards.cards_db_path() == explicit


def test_get_db_follows_late_state_root_for_writes(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from omo import omo_cards

    monkeypatch.delenv("OMO_CARDS_DB", raising=False)
    first_state = tmp_path / "first-state"
    second_state = tmp_path / "second-state"

    monkeypatch.setenv("OMOSTATION_STATE_ROOT", str(first_state))
    conn = omo_cards._get_db()
    conn.close()
    assert (first_state / "data" / "cards" / "cards.db").is_file()

    monkeypatch.setenv("OMOSTATION_STATE_ROOT", str(second_state))
    conn = omo_cards._get_db()
    conn.close()
    assert (second_state / "data" / "cards" / "cards.db").is_file()
