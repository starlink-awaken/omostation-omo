"""Readback and exact state-root behavior at the real CLI and native broker."""

import json
from pathlib import Path

import pytest

from omo import cli, omo_task
from omo.omo_ingress_paths import _delivery_root, _lock_path, _registry_path
from omo.omo_ingress_task_lookup import lookup_task_source
from omo.omo_io import fcntl_lock, write_yaml_atomic
from omo.omo_shared import load_yaml_value_required

SOURCE = "work-agent:fixture-approved:candidate:fixture-one"


def _args(omo_dir: Path | None, source: str = SOURCE) -> list[str]:
    args = [
        "create",
        "--title",
        "fixture",
        "--desc",
        "fixture-only",
        "--source-doc",
        "fixture.md",
        "--test-plan",
        "fixture-only",
        "--evidence-required",
        "fixture-only",
        "--source-ref",
        source,
    ]
    return args + (["--omo-dir", str(omo_dir)] if omo_dir is not None else [])


def _create(omo_dir: Path, source: str = SOURCE) -> str:
    assert omo_task.main(_args(omo_dir, source)) == 0
    return load_yaml_value_required(_registry_path(omo_dir))["tasks"]["by_source_ref"][source]


def _snapshot(root: Path) -> dict[str, bytes]:
    return {str(p.relative_to(root)): p.read_bytes() for p in root.rglob("*") if p.is_file()}


def test_fresh_root_lookup_is_unknown_and_does_not_create_lock(tmp_path):
    omo_dir = tmp_path / "missing" / ".omo"
    receipt = lookup_task_source(omo_dir, SOURCE)
    assert receipt["status"] == "unknown"
    assert receipt["reason"] == "ingress_lock_unavailable"
    assert list(tmp_path.iterdir()) == []


def test_complete_and_scoped_not_found_do_not_change_any_state(tmp_path):
    omo_dir = tmp_path / ".omo"
    task_id = _create(omo_dir)
    before = _snapshot(tmp_path)
    result = lookup_task_source(omo_dir, SOURCE)
    assert result["status"] == "complete"
    assert result["task_id"] == task_id
    assert result["task_ids"] == [task_id]
    assert result["task_status"] == "candidate"
    assert result["creation_verified"] is True
    assert Path(result["artifact_path"]).is_file()
    assert Path(result["task_path"]).is_file()
    missing = lookup_task_source(omo_dir, "fixture:not-known")
    assert missing["status"] == "not_found"
    assert missing["creation_verified"] is False
    assert missing["task_ids"] == []
    assert _snapshot(tmp_path) == before


@pytest.mark.parametrize("part", ["artifact", "registry", "mutation", "task", "trail", "audit"])
def test_partial_source_keeps_original_id_without_completing_evidence(tmp_path, part):
    omo_dir = tmp_path / ".omo"
    task_id = _create(omo_dir)
    root = _delivery_root(omo_dir)
    paths = {
        "artifact": root / "tasks" / f"{task_id}.yaml",
        "registry": _registry_path(omo_dir),
        "mutation": tmp_path / "runtime/omo/change-log/mutations.jsonl",
        "task": omo_dir / "tasks/planned" / f"{task_id}.yaml",
        "trail": root / "ingress-trail.jsonl",
        "audit": root / "ingress-audit.jsonl",
    }
    paths[part].unlink()
    before = _snapshot(tmp_path)
    receipt = lookup_task_source(omo_dir, SOURCE)
    assert receipt["status"] == "incomplete"
    assert receipt["task_ids"] == [task_id]
    assert receipt["creation_verified"] is False
    assert _snapshot(tmp_path) == before


def test_mutation_only_reserves_old_source_and_writer_refuses_recreation(tmp_path, capsys):
    omo_dir = tmp_path / ".omo"
    task_id = _create(omo_dir)
    root = _delivery_root(omo_dir)
    _registry_path(omo_dir).unlink()
    (root / "tasks" / f"{task_id}.yaml").unlink()
    (omo_dir / "tasks/planned" / f"{task_id}.yaml").unlink()
    before = _snapshot(tmp_path)
    result = lookup_task_source(omo_dir, SOURCE)
    assert result["status"] == "incomplete" and result["task_ids"] == [task_id]
    assert omo_task.main(_args(omo_dir)) == 1
    assert task_id in capsys.readouterr().err
    assert _snapshot(tmp_path) == before


def test_moved_current_task_does_not_change_verified_creation(tmp_path):
    omo_dir = tmp_path / ".omo"
    task_id = _create(omo_dir)
    old = omo_dir / "tasks/planned" / f"{task_id}.yaml"
    path = omo_dir / "tasks/archived/done/fixture" / f"{task_id}.yaml"
    path.parent.mkdir(parents=True)
    task = load_yaml_value_required(old)
    task["status"] = "done"
    write_yaml_atomic(path, task)
    old.unlink()
    before = _snapshot(tmp_path)
    result = lookup_task_source(omo_dir, SOURCE)
    assert result["status"] == "complete"
    assert result["task_status"] == "done"
    assert result["task_path"] == str(path)
    assert _snapshot(tmp_path) == before


@pytest.mark.parametrize("same_id", [True, False])
def test_multiple_lifecycle_paths_or_ids_are_conflict(tmp_path, same_id):
    omo_dir = tmp_path / ".omo"
    tid = _create(omo_dir)
    task = load_yaml_value_required(omo_dir / "tasks/planned" / f"{tid}.yaml")
    if not same_id:
        task["id"] = "TASK-OTHER"
    write_yaml_atomic(omo_dir / "tasks/active" / f"{task['id']}.yaml", task)
    before = _snapshot(tmp_path)
    receipt = lookup_task_source(omo_dir, SOURCE)
    assert receipt["status"] == "conflict"
    assert receipt["task_ids"] == sorted({tid, task["id"]})
    assert _snapshot(tmp_path) == before


def test_busy_writer_is_unknown_without_creating_files(tmp_path):
    omo_dir = tmp_path / ".omo"
    _create(omo_dir)
    before = _snapshot(tmp_path)
    with fcntl_lock(_lock_path(omo_dir)):
        result = lookup_task_source(omo_dir, SOURCE)
        assert result["status"] == "unknown"
        assert result["reason"] == "ingress_busy"
    assert _snapshot(tmp_path) == before


def test_invalid_registry_or_corrupt_task_is_unknown_not_absence(tmp_path):
    omo_dir = tmp_path / ".omo"
    tid = _create(omo_dir)
    reg = _registry_path(omo_dir)
    old = reg.read_bytes()
    reg.write_text("tasks: [wrong-type]\n")
    before = _snapshot(tmp_path)
    assert lookup_task_source(omo_dir, "fixture:not-known")["status"] == "unknown"
    assert _snapshot(tmp_path) == before
    reg.write_bytes(old)
    (omo_dir / "tasks/planned" / f"{tid}.yaml").write_text("broken: [\n")
    before = _snapshot(tmp_path)
    assert lookup_task_source(omo_dir, "fixture:not-known")["status"] == "unknown"
    assert _snapshot(tmp_path) == before


def test_origin_identity_contradiction_is_conflict(tmp_path):
    omo_dir = tmp_path / ".omo"
    tid = _create(omo_dir)
    task_path = omo_dir / "tasks/planned" / f"{tid}.yaml"
    task = load_yaml_value_required(task_path)
    task["metadata"]["source_ref"] = "fixture:wrong"
    write_yaml_atomic(task_path, task)
    before = _snapshot(tmp_path)
    receipt = lookup_task_source(omo_dir, SOURCE)
    assert receipt["status"] == "conflict" and receipt["task_ids"] == [tid]
    assert _snapshot(tmp_path) == before


def test_cli_reports_real_artifact_required_evidence_and_conflict_without_traceback(tmp_path, capsys):
    omo_dir = tmp_path / ".omo"
    args = _args(omo_dir)
    assert omo_task.main(args) == 0
    result = capsys.readouterr()
    printed = next(line.split(": ", 1)[1] for line in result.out.splitlines() if line.startswith("Ingress artifact:"))
    assert Path(printed).is_file()
    assert "runtime/omo/_delivery/ingress/tasks/" in printed
    before = _snapshot(tmp_path)
    assert omo_task.main(args) == 1
    result = capsys.readouterr()
    assert "Task creation rejected" in result.err
    assert "Inspect source_ref before retry" in result.err
    assert "Traceback" not in result.err
    assert _snapshot(tmp_path) == before
    no_evidence = args.copy()
    i = no_evidence.index("--evidence-required")
    del no_evidence[i : i + 2]
    with pytest.raises(SystemExit) as exc:
        omo_task.main(no_evidence)
    assert exc.value.code == 2
    assert "--evidence-required" in capsys.readouterr().err
    assert _snapshot(tmp_path) == before


def test_outer_cli_mutation_hook_matches_explicit_root_and_no_read_refresh(tmp_path, capsys, monkeypatch):
    explicit = tmp_path / "explicit/.omo"
    declared = tmp_path / "profile"
    code = tmp_path / "code"
    code.mkdir()
    monkeypatch.setenv("OMOSTATION_STATE_ROOT", str(declared))
    monkeypatch.setenv("WORKSPACE_ROOT", str(code))
    calls = []
    monkeypatch.setattr(cli, "_refresh_dashboard_safely", lambda trigger, *, omo_dir: calls.append((trigger, omo_dir)))
    assert cli.main(["task", *_args(explicit)]) == 0
    assert calls == [("task", explicit)]
    assert cli.main(["task", "list", "--omo-dir", str(explicit)]) == 0
    capsys.readouterr()
    assert cli.main(["task", "lookup", "--omo-dir", str(explicit), "--source-ref", SOURCE, "--json"]) == 0
    out = json.loads(capsys.readouterr().out)
    assert out["status"] == "complete"
    assert calls == [("task", explicit)]
    assert cli.main(["task", *_args(None, "fixture:profile")]) == 0
    assert calls[-1] == ("task", declared / ".omo")
    assert not (code / ".omo").exists()
    assert len(calls) == 2
    assert cli.main(["task", *_args(explicit)]) == 1
    assert len(calls) == 2


def test_refresh_uses_selected_path_not_code_root(tmp_path, monkeypatch):
    from omo import omo_debt

    explicit = tmp_path / "explicit/.omo"
    explicit.mkdir(parents=True)
    code = tmp_path / "other/.omo"
    code.mkdir(parents=True)
    monkeypatch.setenv("WORKSPACE_ROOT", str(code.parent))
    calls = []
    monkeypatch.setattr(omo_debt, "refresh_outputs", lambda root, now: calls.append(root))
    cli._refresh_dashboard_safely("task", omo_dir=explicit)
    assert calls == [explicit]


@pytest.mark.parametrize("kind,exit_code", [("missing", 3), ("unknown", 4), ("incomplete", 5), ("conflict", 6)])
def test_lookup_cli_typed_non_success_json(tmp_path, capsys, kind, exit_code):
    omo_dir = tmp_path / ".omo"
    if kind != "unknown":
        tid = _create(omo_dir)
        if kind == "incomplete":
            (_delivery_root(omo_dir) / "tasks" / f"{tid}.yaml").unlink()
        elif kind == "conflict":
            data = load_yaml_value_required(omo_dir / "tasks/planned" / f"{tid}.yaml")
            data["id"] = "TASK-OTHER"
            write_yaml_atomic(omo_dir / "tasks/active/TASK-OTHER.yaml", data)
    capsys.readouterr()
    ref = "fixture:not-known" if kind == "missing" else SOURCE
    assert omo_task.main(["lookup", "--omo-dir", str(omo_dir), "--source-ref", ref, "--json"]) == exit_code
    captured = capsys.readouterr()
    assert json.loads(captured.out)["status"] == ("not_found" if kind == "missing" else kind)
    assert captured.err == ""
