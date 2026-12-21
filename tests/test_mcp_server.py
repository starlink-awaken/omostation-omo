from __future__ import annotations

import os
import subprocess
from pathlib import Path

import pytest

from omo import mcp_server


def test_default_workspace_root_is_workspace_not_projects_directory() -> None:
    expected = Path(__file__).resolve().parents[3]
    if not (expected / ".omo").is_dir() or not (expected / "projects" / "omo").is_dir():
        pytest.skip("requires a Workspace checkout rather than standalone OMO CI")

    assert mcp_server._default_workspace_root() == expected
    assert (expected / ".omo").is_dir()
    assert (expected / "projects" / "omo").is_dir()
    if "WORKSPACE_ROOT" not in os.environ:
        assert mcp_server.WORKSPACE_ROOT == expected


def test_default_workspace_root_contains_omo_and_project_tree() -> None:
    root = mcp_server._default_workspace_root()
    if not (root / ".omo").is_dir() or not (root / "projects" / "omo").is_dir():
        pytest.skip("requires a Workspace checkout rather than standalone OMO CI")

    assert (root / ".omo").is_dir()
    assert (root / "projects" / "omo").is_dir()


def test_workspace_root_environment_override_is_resolved(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    configured = tmp_path / "configured" / ".." / "workspace"
    monkeypatch.setenv("WORKSPACE_ROOT", str(configured))

    assert mcp_server._resolve_workspace_root() == configured.resolve()


@pytest.mark.asyncio
async def test_worker_dispatch_cli_is_pinned_to_workspace_root(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    workspace_root = tmp_path / "workspace"
    unrelated_cwd = tmp_path / "elsewhere"
    workspace_root.mkdir()
    unrelated_cwd.mkdir()
    observed: dict[str, object] = {}

    def fake_run(argv: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        observed["argv"] = argv
        observed.update(kwargs)
        return subprocess.CompletedProcess(argv, 0, stdout="dispatched\n", stderr="")

    monkeypatch.setattr(mcp_server, "WORKSPACE_ROOT", workspace_root)
    monkeypatch.setattr(mcp_server.subprocess, "run", fake_run)
    monkeypatch.chdir(unrelated_cwd)

    result = await mcp_server.omo_worker_dispatch(mcp_server.DispatchRequest(task_id="TASK-1", worker_id="pi"))

    assert result == "dispatched\n"
    assert observed["cwd"] == workspace_root
    assert observed["argv"] == [
        mcp_server.sys.executable,
        "-m",
        "omo.cli",
        "worker",
        "dispatch",
        "TASK-1",
        "--worker",
        "pi",
    ]


@pytest.mark.asyncio
async def test_cards_status_uses_current_interpreter_and_module_entrypoint(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    observed: dict[str, object] = {}

    def fake_run(argv: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        observed["argv"] = argv
        observed.update(kwargs)
        return subprocess.CompletedProcess(argv, 0, stdout='{"count":0}\n', stderr="")

    monkeypatch.setattr(mcp_server.subprocess, "run", fake_run)
    result = await mcp_server.cards_status(mcp_server.CardsStatusRequest(limit=7))

    assert result == '{"count":0}\n'
    assert observed["argv"] == [
        mcp_server.sys.executable,
        "-m",
        "omo.omo_cards",
        "list",
        "--limit",
        "7",
    ]
    assert observed["cwd"] == str(mcp_server.OMO_ROOT)


@pytest.mark.asyncio
async def test_debt_summary_uses_current_interpreter_and_module_entrypoint(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    observed: dict[str, object] = {}

    def fake_run(argv: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        observed["argv"] = argv
        observed.update(kwargs)
        return subprocess.CompletedProcess(argv, 0, stdout="debt report\n", stderr="")

    monkeypatch.setattr(mcp_server.subprocess, "run", fake_run)
    result = await mcp_server.omo_debt_summary(mcp_server.DebtSummaryRequest(omo_dir="/tmp/omo"))

    assert result == "debt report\n"
    assert observed["argv"] == [
        mcp_server.sys.executable,
        "-m",
        "omo.omo_debt",
        "report",
        "--omo-dir",
        "/tmp/omo",
    ]
    assert observed["cwd"] == str(mcp_server.OMO_ROOT)


def test_mcp_server_does_not_spawn_system_python() -> None:
    source = Path(mcp_server.__file__).read_text(encoding="utf-8")

    assert '"python3"' not in source


def test_cards_python_39_utc_fallback_is_timezone_utc() -> None:
    source = Path(mcp_server.__file__).with_name("omo_cards.py").read_text(encoding="utf-8")
    assert "UTC = timezone.utc" in source


def test_read_omo_debt_resource_uses_current_interpreter_and_module_entrypoint(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    observed: dict[str, object] = {}

    def fake_run(argv: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        observed["argv"] = argv
        observed.update(kwargs)
        return subprocess.CompletedProcess(argv, 0, stdout="reported latest\n", stderr="")

    monkeypatch.setattr(mcp_server.subprocess, "run", fake_run)
    assert mcp_server.read_omo_debt() == "reported latest\n"
    assert observed["argv"] == [
        mcp_server.sys.executable,
        "-m",
        "omo.omo_debt",
        "report",
        "--omo-dir",
        str(mcp_server.WORKSPACE_ROOT / ".omo"),
    ]
    assert observed["cwd"] == str(mcp_server.OMO_ROOT)
