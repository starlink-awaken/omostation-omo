from __future__ import annotations

import json
import subprocess
from pathlib import Path


def test_quota_cache_tracks_runtime_home_without_reload(monkeypatch, tmp_path: Path) -> None:
    from omo import omo_quota

    first = tmp_path / "runtime-one"
    second = tmp_path / "runtime-two"
    monkeypatch.setenv("RUNTIME_HOME", str(first))
    assert omo_quota._cache_file() == first / "cache" / "quota_rates.json"
    monkeypatch.setenv("RUNTIME_HOME", str(second))
    assert omo_quota._cache_file() == second / "cache" / "quota_rates.json"


def test_dashboard_kei_path_tracks_runtime_home_without_reload(monkeypatch, tmp_path: Path) -> None:
    from omo import omo_dashboard

    first = tmp_path / "runtime-one"
    second = tmp_path / "runtime-two"
    monkeypatch.setenv("RUNTIME_HOME", str(first))
    assert omo_dashboard.runtime_data_dir() / "kei_audit.jsonl" == first / "data" / "kei_audit.jsonl"
    monkeypatch.setenv("RUNTIME_HOME", str(second))
    assert omo_dashboard.runtime_data_dir() / "kei_audit.jsonl" == second / "data" / "kei_audit.jsonl"


def test_dashboard_omo_dir_tracks_override_without_reload(monkeypatch, tmp_path: Path) -> None:
    from omo import omo_dashboard

    first = tmp_path / "omo-one"
    second = tmp_path / "omo-two"
    monkeypatch.setenv("OMO_DIR", str(first))
    assert omo_dashboard._omo_dir() == first
    monkeypatch.setenv("OMO_DIR", str(second))
    assert omo_dashboard._omo_dir() == second


def test_quota_refresh_writes_runtime_cache_atomically(monkeypatch, tmp_path: Path) -> None:
    from omo import refresh_quota_cache

    runtime = tmp_path / "runtime"
    monkeypatch.setenv("RUNTIME_HOME", str(runtime))

    def fake_run(command, *, capture_output, text, timeout):
        del capture_output, text, timeout
        if command[:2] == ["models", "list"]:
            return type(
                "Result", (), {"returncode": 0, "stdout": '[{"id":"demo","input_cost":1.5,"output_cost":2.5}]'}
            )()
        return type("Result", (), {"returncode": 0, "stdout": '{"remaining": 42}'})()

    monkeypatch.setattr(refresh_quota_cache.subprocess, "run", fake_run)
    assert refresh_quota_cache.main() == 0

    cache = runtime / "cache" / "quota_rates.json"
    assert json.loads(cache.read_text(encoding="utf-8")) == {
        "rates": {"demo": {"input": 1.5, "output": 2.5}},
        "quota": {"remaining": 42},
    }
    assert not list(cache.parent.glob("*.tmp"))


def test_quota_refresh_preserves_cache_when_providers_are_unavailable(monkeypatch, tmp_path: Path) -> None:
    from omo import refresh_quota_cache

    runtime = tmp_path / "runtime"
    monkeypatch.setenv("RUNTIME_HOME", str(runtime))
    cache = runtime / "cache" / "quota_rates.json"
    cache.parent.mkdir(parents=True)
    original = {"rates": {"kept": {"input": 1.0, "output": 2.0}}, "quota": {"remaining": 9}}
    cache.write_text(json.dumps(original), encoding="utf-8")

    monkeypatch.setattr(refresh_quota_cache, "_run_json", lambda command, timeout: None)
    assert refresh_quota_cache.main() == 0
    assert json.loads(cache.read_text(encoding="utf-8")) == original


def test_quota_refresh_keeps_failed_provider_value(monkeypatch, tmp_path: Path) -> None:
    from omo import refresh_quota_cache

    runtime = tmp_path / "runtime"
    monkeypatch.setenv("RUNTIME_HOME", str(runtime))
    cache = runtime / "cache" / "quota_rates.json"
    cache.parent.mkdir(parents=True)
    cache.write_text(
        json.dumps({"rates": {"old": {"input": 1.0, "output": 1.0}}, "quota": {"remaining": 9}}),
        encoding="utf-8",
    )

    def fake_run(command, *, timeout):
        del timeout
        if command[:2] == ["models", "list"]:
            return [{"id": "new", "input_cost": 2.0, "output_cost": 3.0}]
        return None

    monkeypatch.setattr(refresh_quota_cache, "_run_json", fake_run)
    assert refresh_quota_cache.main() == 0
    assert json.loads(cache.read_text(encoding="utf-8")) == {
        "rates": {"new": {"input": 2.0, "output": 3.0}},
        "quota": {"remaining": 9},
    }


def test_quota_refresh_preserves_cache_on_provider_timeout(monkeypatch, tmp_path: Path) -> None:
    from omo import refresh_quota_cache

    runtime = tmp_path / "runtime"
    monkeypatch.setenv("RUNTIME_HOME", str(runtime))
    cache = runtime / "cache" / "quota_rates.json"
    cache.parent.mkdir(parents=True)
    original = {"rates": {"kept": {"input": 1.0, "output": 2.0}}, "quota": {"remaining": 9}}
    cache.write_text(json.dumps(original), encoding="utf-8")

    def timeout(command, *, capture_output, text, timeout):
        del capture_output, text
        raise subprocess.TimeoutExpired(command, timeout)

    monkeypatch.setattr(refresh_quota_cache.subprocess, "run", timeout)
    assert refresh_quota_cache.main() == 0
    assert json.loads(cache.read_text(encoding="utf-8")) == original
