"""verify 的空检查不得等价于通过（vacuous-ok）。

`build_verify_report` 用 `all(result.ok for result in results)` 汇总 —— results 为空时
`all()` 恒真, 于是「没有任何检查被执行」与「全部通过」同形, 而 closeout 把 verify 的
ok 当门禁 (lifecycle.py: `closeout blocked: verify failed`)。31 条 diff_check 无一条
`always: true`, 所以「改动文件不匹配任何 paths」是常见路径, 该缺陷会沉默放过未覆盖改动。

收紧只作用于**有改动却无任何 check 匹配**; 改动列表为空 (无 check 可选, 也没有需要
覆盖的东西) 不算未覆盖 —— 那是 closeout 的常见形态。
"""

from __future__ import annotations

import pytest

from omo.workflow.diagnostics_verify import build_verify_report


def _registry(checks: list[dict]) -> dict:
    return {"diff_checks": checks, "claim_policy": {"mode": "off"}}


def _verify(registry: dict, files: list[str], execute: bool = True) -> dict:
    return build_verify_report(
        registry,
        run_id=None,
        files=files,
        from_diff=False,
        include_untracked=False,
        all_checks=False,
        execute=execute,
    )


def test_empty_checks_with_execute_is_not_ok() -> None:
    report = _verify(_registry([]), ["docs/some-note.md"])
    assert report["ok"] is False
    assert report["check_count"] == 0
    assert "no diff check matched" in report["reason"]


def test_matching_check_passes() -> None:
    registry = _registry([{"id": "docs-lint", "paths": ["docs/**"], "command": ["true"]}])
    report = _verify(registry, ["docs/some-note.md"])
    assert report["ok"] is True
    assert report["check_count"] == 1
    assert report["reason"] == ""


def test_mutation_unmatched_check_fails() -> None:
    """变异对照: 同一条 check 的 paths 改成不匹配 ⇒ 立刻失败 (证明判据真的依赖匹配面)。"""
    registry = _registry([{"id": "docs-lint", "paths": ["bin/**"], "command": ["true"]}])
    report = _verify(registry, ["docs/some-note.md"])
    assert report["ok"] is False
    assert report["check_count"] == 0


def test_plan_mode_empty_is_not_failure() -> None:
    """execute=False 是预览 (checks 全是 skipped 占位), 空检查不视为失败。"""
    report = _verify(_registry([]), ["docs/some-note.md"], execute=False)
    assert report["ok"] is True
    assert report["check_count"] == 0


def test_no_changed_files_is_not_failure(monkeypatch: pytest.MonkeyPatch) -> None:
    """改动列表为空 ⇒ 无 check 可选, 也没有需要覆盖的东西, 不算未覆盖。

    这是 closeout 的常见形态 (未传 --file 时 from_diff 强制为 True, 而 worktree 里
    没有已跟踪文件的改动)。区别于「有改动却无任何 check 匹配」—— 后者必须失败。
    """
    import omo.workflow.diagnostics_verify as dv

    monkeypatch.setattr(dv, "changed_files_from_git", lambda include_untracked: [])
    report = build_verify_report(
        _registry([]),
        run_id=None,
        files=[],
        from_diff=True,
        include_untracked=False,
        all_checks=False,
        execute=True,
    )
    assert report["ok"] is True
    assert report["check_count"] == 0
    assert report["reason"] == ""
