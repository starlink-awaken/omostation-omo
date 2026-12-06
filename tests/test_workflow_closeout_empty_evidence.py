"""closeout/close 的 --evidence 拒绝空/纯空白。

债 OMO-DEBT-WORKFLOW-CLOSEOUT-EVIDENCE-UNVALIDATED-IMMUTABLE: `--evidence` 是
`action="append"`, `status=ok` 只要求「至少一个」⇒ `--evidence ""` 能以 rc=0 落进
run 审计记录。
"""

from __future__ import annotations

import pytest

from omo.workflow import cli


def test_close_rejects_empty_evidence(tmp_path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(cli, "REGISTRY_PATH", tmp_path / "registry.yaml", raising=False)
    with pytest.raises(SystemExit) as exc:
        cli.main(["close", "run-1", "--status", "ok", "--evidence", ""])
    assert exc.value.code == 2


def test_close_rejects_whitespace_evidence(tmp_path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(cli, "REGISTRY_PATH", tmp_path / "registry.yaml", raising=False)
    with pytest.raises(SystemExit) as exc:
        cli.main(["close", "run-1", "--status", "ok", "--evidence", "   "])
    assert exc.value.code == 2


def test_closeout_rejects_empty_evidence(tmp_path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(cli, "REGISTRY_PATH", tmp_path / "registry.yaml", raising=False)
    with pytest.raises(SystemExit) as exc:
        cli.main(["closeout", "run-1", "--evidence", ""])
    assert exc.value.code == 2
