"""债务条目 ref 的 stat 必须兜住异常 —— 长散文 ref 不得让投影平面崩。

`evidence_refs` 里写散文注解是既有用法 (见 `_resolve_ref_path` docstring),
而散文可以任意长。超长名在 Linux 上抛 `ENAMETOOLONG`, macOS 同名 `Errno 63`。
`collect_stale_evidence_item_ids` 此前直接 `ref.exists()` / `ref.stat()`:
只要 `any()` 没被前面的 ref 短路掉, 整个债务度量平面就当场抛 `OSError`。

2026-12-07 实证: 真实台账里 `DIRECT-IO-GATE-TWO-TREES-TWO-COPIES` 携带一条
400 字 ref; 它前面的 ref 目前恰好都不存在 (any 短路在它们身上), 所以缺陷是
**潜伏**的 —— 一旦那些 ref 被修成真文件, 平面立刻崩。

契约与终态面 `bin/ssot/_shared.py:_ref_is_existing_file` 对齐: 读不出当未命中
(⇒ 该条目判 stale, 可见), 而不是让异常上抛停摆整个平面。
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path

from omo.omo_debt_metrics import (
    _path_exists,
    _path_mtime,
    collect_stale_evidence_item_ids,
)
from omo.omo_debt_registry import DebtItem

# 真实台账里那条 ref 的等价形态 (400 字, 含 ASCII `: ` 与反引号)
LONG_PROSE_REF = (
    "green→red 边界: run 41999104798 (event=push, root `3a1c07702`, "
    "2026-11-05T09:02:22Z, success) 与 run 42137562580 (event=schedule, "
    "**同一个** root `3a1c07702`, 2026-11-06T00:32:28Z, failure); 两次之间 0 个 run, "
    "且 `git rev-list --count 3a1c07702..d5329c876` = 1 (下一个 root 提交 #5061 "
    "落在红点之后 41 分钟) —— 复算 `gh api repos/starlink-awaken/omostation/"
    "actions/workflows/submodule-freshness-gatekeeper.yml/runs?per_page=100`"
)


def _reviewed_after_now() -> str:
    """复审日必须相对 now 派生。

    写死日期 (如 `2026-12-06`) 是时钟炸弹: `_parse_iso8601` 把日期-only 解释为
    当日 23:59:59.999999Z, 而 fixture 文件的 mtime 是「跑用例的时刻」——
    一旦过了那一天, 文件就永远新于复审日 ⇒ `test_existing_refs_are_not_stale`
    从「正控制」变成恒红, 与代码零关系 (2026-12-07 起实测必红;
    main 最后一次 CI 跑在 12-06 ⇒ 陈旧绿)。取「明天」保证任何时刻都在 mtime 之后。
    """
    return (datetime.now(UTC) + timedelta(days=1)).date().isoformat()


def _item(
    tmp_path: Path,
    *,
    evidence_refs: tuple[str, ...],
    mitigation_refs: tuple[str, ...] = (),
    last_reviewed_at: str | None = None,
) -> DebtItem:
    return DebtItem(
        id="SYNTH-REF-ROBUSTNESS",
        title="synthetic",
        dimension="governance",
        subdimension="consistency",
        domain="workspace",
        scope="governance_kernel",
        severity="low",
        weight=0.0,
        entropy_class="classification",
        lifecycle_state="identified",
        owner="governance-agent",
        affected_roots=(),
        evidence_refs=evidence_refs,
        mitigation_refs=mitigation_refs,
        opened_at="2026-12-07T00:00:00+00:00",
        last_reviewed_at=last_reviewed_at or _reviewed_after_now(),
        next_review_at="2026-12-14",
        gate_level="none",
        history=(),
    )


def test_long_prose_ref_is_stale_without_raising(tmp_path: Path) -> None:
    """最小复现: 唯一 ref 是长散文 —— 修复前 `OSError: [Errno 63]`, 修复后判 stale。"""
    item = _item(tmp_path, evidence_refs=(LONG_PROSE_REF,))

    assert collect_stale_evidence_item_ids((item,), repo_root=tmp_path) == {item.id}


def test_long_prose_ref_after_existing_ref_does_not_raise(tmp_path: Path) -> None:
    """真实形态: 长 ref 前面恰好有一条真文件 —— `any()` 不短路, 修复前必崩。"""
    real = tmp_path / "evidence.md"
    real.write_text("evidence\n", encoding="utf-8")
    item = _item(tmp_path, evidence_refs=("evidence.md", LONG_PROSE_REF))

    assert collect_stale_evidence_item_ids((item,), repo_root=tmp_path) == {item.id}


def test_short_prose_ref_is_stale_without_raising(tmp_path: Path) -> None:
    """短散文同样不是文件 ⇒ 判 stale, 但走的是正常 ENOENT 路径。"""
    item = _item(tmp_path, evidence_refs=("同文件 :4-6 `push: branches: [main]` + :8 每日 schedule",))

    assert collect_stale_evidence_item_ids((item,), repo_root=tmp_path) == {item.id}


def test_existing_refs_are_not_stale(tmp_path: Path) -> None:
    """正控制: 全部 ref 为真文件且不新于复审日 ⇒ 不判 stale (检测器不是恒真)。"""
    old = tmp_path / "old.md"
    old.write_text("old\n", encoding="utf-8")
    item = _item(tmp_path, evidence_refs=("old.md",), mitigation_refs=("old.md",))

    assert collect_stale_evidence_item_ids((item,), repo_root=tmp_path) == set()


def test_path_helpers_report_unstatable_as_missing(tmp_path: Path) -> None:
    """`_path_exists` / `_path_mtime` 对超长名给出确定读数, 不抛。"""
    long_path = tmp_path / LONG_PROSE_REF
    assert _path_exists(long_path) is False
    assert _path_mtime(long_path) is None

    real = tmp_path / "real.md"
    real.write_text("x\n", encoding="utf-8")
    assert _path_exists(real) is True
    assert isinstance(_path_mtime(real), float)


def test_blank_ref_is_unresolvable_not_repo_root(tmp_path: Path) -> None:
    """空串/纯空白 ref 必须判「不可解析」, 不能静默等于 `.`(= 仓库根)。

    对拍实证 (2026-12-07): 终态面 `_ref_is_existing_file` 明确把空白判为未命中,
    而非终态面 `Path("") == Path(".")` ⇒ `repo_root / ""` 存在 ⇒ 两侧分歧 ——
    `evidence_refs: [""]` 竟算「证据存在」。
    """
    from omo.omo_debt_metrics import _resolve_ref_path

    for blank in ("", "   ", "\t"):
        assert _resolve_ref_path(tmp_path, blank) is None, repr(blank)
