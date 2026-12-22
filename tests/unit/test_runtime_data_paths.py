"""Runtime data path resolution for the observability consumers."""

from __future__ import annotations

from pathlib import Path

from omo import omo_alert, omo_cost, omo_observability, omo_paths


def test_runtime_data_defaults_to_code_root(monkeypatch, tmp_path: Path) -> None:
    """The default follows the current code root instead of the user's home."""
    monkeypatch.delenv("RUNTIME_HOME", raising=False)
    monkeypatch.setattr(omo_paths, "code_root", lambda: tmp_path / "checkout")

    expected = tmp_path / "checkout" / "runtime" / "data"
    assert omo_paths.runtime_data_dir() == expected
    assert omo_observability._kei_audit_path() == expected / "kei_audit.jsonl"
    assert omo_observability._taskobject_log_path() == expected.parent / "taskobject_envelopes.jsonl"
    assert omo_cost._cost_file() == expected / "llm_cost.jsonl"
    assert omo_alert._kei_audit_path() == expected / "kei_audit.jsonl"


def test_runtime_home_override_is_resolved_after_import(monkeypatch, tmp_path: Path) -> None:
    """An explicit override wins and is observed without reloading modules."""
    monkeypatch.setenv("RUNTIME_HOME", str(tmp_path / "runtime-one"))
    first = tmp_path / "runtime-one" / "data"
    assert omo_observability._kei_audit_path() == first / "kei_audit.jsonl"
    assert omo_cost._cost_file() == first / "llm_cost.jsonl"
    assert omo_alert._kei_audit_path() == first / "kei_audit.jsonl"

    monkeypatch.setenv("RUNTIME_HOME", str(tmp_path / "runtime-two"))
    second = tmp_path / "runtime-two" / "data"
    assert omo_observability._kei_audit_path() == second / "kei_audit.jsonl"
    assert omo_cost._cost_file() == second / "llm_cost.jsonl"
    assert omo_alert._kei_audit_path() == second / "kei_audit.jsonl"
