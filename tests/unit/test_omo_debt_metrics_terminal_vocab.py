"""词汇契约单测 — resolved 与 closed 同为终结态 (2026-08-22 health=0 假象修复)."""

import importlib.util
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace

import pytest

from omo.omo_debt_metrics import TERMINAL_STATES, collect_stale_evidence_item_ids, compute_debt_metrics


def _item(id_, state, *, evidence=True):
    ev = Path(__file__) if evidence else None
    return SimpleNamespace(
        id=id_,
        lifecycle_state=state,
        dimension="governance",
        evidence_refs=[str(ev)] if ev else [],
        mitigation_refs=[],
        last_reviewed_at=None,
        next_review_at=None,
        owner="governance-team",
        gate_level="none",
        weight=1,
        affected_roots=["bin/"],
    )


def test_terminal_states_contains_both_vocab():
    assert "closed" in TERMINAL_STATES
    assert "resolved" in TERMINAL_STATES


def test_resolved_not_counted_open():
    """回归: D-1~D-7 用 resolved 关闭后曾被误计开放 -> health 归零."""
    items = (_item("D-1", "resolved"), _item("OPEN-1", "registered"))
    open_items = [i for i in items if i.lifecycle_state not in TERMINAL_STATES]
    assert [i.id for i in open_items] == ["OPEN-1"]


def test_stale_collector_skips_resolved(tmp_path):
    resolved_no_ev = _item("D-X", "resolved", evidence=False)
    open_no_ev = _item("OPEN-2", "registered", evidence=False)
    stale = collect_stale_evidence_item_ids((resolved_no_ev, open_no_ev))
    assert "D-X" not in stale
    assert "OPEN-2" in stale


def test_stale_collector_does_not_require_mitigation_refs():
    """`mitigation_refs` 为空不再是硬条件 (它仍作为证据参与下面的检查)。

    债 `OMO-DEBT-EVIDENCE-REF-ACCEPTANCE-TWO-JUDGES` §2/§7③: 该字段的必填性在
    `.omo/standards/` / `docs/governance/` / registry 三处都没有出处, 而绝大多数
    条目为空 —— 当硬条件会让它们永远脱离不了 stale。反面对照见下一条。
    """
    recent = datetime.now(UTC).isoformat()
    item = SimpleNamespace(
        id="OPEN-MIT",
        lifecycle_state="identified",
        dimension="governance",
        evidence_refs=[str(Path(__file__))],
        mitigation_refs=[],
        last_reviewed_at=recent,
        weight=1,
        affected_roots=["bin/"],
    )
    assert collect_stale_evidence_item_ids((item,)) == set()


def test_stale_collector_still_flags_missing_evidence_refs():
    """反面对照: evidence_refs 为空仍判 stale —— 别把「有 ref 就豁免」做成「永不 stale」。"""
    recent = datetime.now(UTC).isoformat()
    item = SimpleNamespace(
        id="OPEN-NOEV",
        lifecycle_state="identified",
        dimension="governance",
        evidence_refs=[],
        mitigation_refs=["bin/gac/ledger-safe-insert.py"],
        last_reviewed_at=recent,
        weight=1,
        affected_roots=["bin/"],
    )
    assert collect_stale_evidence_item_ids((item,)) == {"OPEN-NOEV"}


def test_closed_item_ids_counts_resolved():
    """`closed_item_ids` 是「终结态」清单, 不是「closed 这个词」的清单。

    债 DEBT-LIFECYCLE-STATE-DUAL-VOCABULARY: 50 条 legacy `resolved` 同为终结态,
    只认 `closed` 会让它们从 review pack 的 Closed 段整批消失。
    """
    metrics = compute_debt_metrics(
        (_item("D-RES", "resolved"), _item("D-CLO", "closed"), _item("OPEN", "identified")),
        now="2026-06-10T00:00:00Z",
    )
    assert "D-RES" in metrics.closed_item_ids
    assert "D-CLO" in metrics.closed_item_ids
    assert "OPEN" not in metrics.closed_item_ids


def test_review_sections_treat_resolved_as_closed():
    """`classify_review_sections` 同口径: `resolved` 进 closed 段, 不再落 drifted。"""
    from omo.omo_debt_lifecycle import classify_review_sections

    def _sec(id_, state):
        return SimpleNamespace(
            id=id_,
            lifecycle_state=state,
            entropy_class="pointer",
            gate_level="none",
            history=[{"action": "register"}],
        )

    sections = classify_review_sections((_sec("D-RES", "resolved"), _sec("OPEN", "identified")))
    assert "D-RES" in sections["closed"]
    assert "D-RES" not in sections["drifted"]
    assert "OPEN" in sections["drifted"]
