"""A monthly metrics report carries explicit measurement coverage and JSON stdout."""

from __future__ import annotations

import json

import pytest

from omo import omo_logs


@pytest.fixture
def logs(tmp_path, monkeypatch):
    monkeypatch.setattr(omo_logs, "knowledge_dir", lambda: tmp_path)
    return tmp_path


def write_rows(path, rows):
    path.write_text("".join(json.dumps(row) + "\n" for row in rows), encoding="utf-8")


def checked_row():
    return {"ts": "2026-12-29T00:00:00Z", "action": "check", "debt_id": "", "actor": "fixture", "details": ""}


def metrics(capsys, **kwargs):
    code = omo_logs.cmd_logs_audit(metrics=True, **kwargs)
    output = capsys.readouterr()
    return code, json.loads(output.out), output.err


def test_empty_is_not_measured(logs, capsys):
    code, payload, _ = metrics(capsys)
    assert code == 2
    assert payload["measured"] is False
    assert payload["reason"] == "no_mapped_records"
    assert payload["health_grade"] is None
    assert payload["debt_density"] is None
    assert payload["measured_records"] == 0


def test_one_valid_mapped_record_is_clean(logs, capsys):
    write_rows(logs / "omo_audit.jsonl", [checked_row()])
    code, payload, _ = metrics(capsys)
    assert code == 0
    assert payload["measured"] is True
    assert payload["partial"] is False
    assert payload["total_records"] == payload["measured_records"] == 1
    assert payload["health_grade"] == "R0"


def test_unmapped_rows_do_not_dilute_drift_density(logs, capsys):
    write_rows(logs / "omo_audit.jsonl", [{"ts": "2026-12-29T00:00:00Z"}])
    write_rows(logs / "unknown-log.jsonl", [{"ok": True}] * 200)
    code, payload, diagnostics = metrics(capsys)
    assert code == 2
    assert payload["measured"] is True and payload["partial"] is True
    assert payload["total_records"] == 201
    assert payload["measured_records"] == 1
    assert payload["unmapped_records"] == 200
    assert payload["drift_count"] == 1
    assert payload["debt_density"] == 1.0
    assert payload["health_grade"] == "R5"
    assert "no schema mapped" in diagnostics


def test_non_object_records_cannot_be_a_clean_full_measurement(logs, capsys):
    write_rows(logs / "omo_audit.jsonl", [checked_row(), ["not an object"]])
    code, payload, _ = metrics(capsys)
    assert code == 2
    assert payload["measured"] is True and payload["partial"] is True
    assert payload["invalid_records"] == 1
    assert payload["measured_records"] == 1


def test_consumer_missing_is_structured_not_measured(logs, capsys):
    code, payload, _ = metrics(capsys, consumer="omo_audit")
    assert code == 2
    assert payload["measured"] is False
    assert payload["reason"] == "consumer_not_found"
