from __future__ import annotations

import argparse

from omo.omo_debt_lifecycle import register_item


def _ns(**overrides) -> argparse.Namespace:
    base = dict(
        id="TEST-META-1",
        title="metadata flag 自测",
        dimension="governance",
        subdimension="reference",
        severity="low",
        owner="governance-team",
        actor="",
        x1_policy_ref="",
        x2_freshness="",
        x3_tier="",
        last_reviewed_at=None,
        next_review_at=None,
        # 2026-12-08 新增的元数据 flag；缺省值须与旧硬编码一致
        domain="workspace",
        scope="governance_kernel",
        weight=0.05,
        entropy_class="classification",
        affected_root=[],
        gate_level="none",
    )
    base.update(overrides)
    return argparse.Namespace(**base)


def test_register_item_defaults_match_old_hardcoding() -> None:
    """不传新 flag 时，产物必须与旧的硬编码完全一致（老调用方行为不变）。"""
    payload = register_item(_ns(), "2026-12-08T00:00:00+00:00")
    assert payload["domain"] == "workspace"
    assert payload["scope"] == "governance_kernel"
    assert payload["weight"] == 0.05
    assert payload["entropy_class"] == "classification"
    assert payload["affected_roots"] == [".omo"]
    assert payload["gate_level"] == "none"


def test_register_item_honours_metadata_flags() -> None:
    """新 flag 必须真的落进条目 —— 否则经 broker 登记的条目元数据永远不准。"""
    payload = register_item(
        _ns(
            domain="infrastructure",
            scope="governance_kernel",
            weight=0.12,
            entropy_class="medium",
            affected_root=[".omo/_truth/registry"],
            gate_level="gate",
        ),
        "2026-12-08T00:00:00+00:00",
    )
    assert payload["domain"] == "infrastructure"
    assert payload["weight"] == 0.12
    assert payload["entropy_class"] == "medium"
    assert payload["affected_roots"] == [".omo/_truth/registry"]
    assert payload["gate_level"] == "gate"


def test_register_item_affected_root_accepts_repeats() -> None:
    """`--affected-root` 可重复，顺序保留。"""
    payload = register_item(
        _ns(affected_root=["a", "b"]),
        "2026-12-08T00:00:00+00:00",
    )
    assert payload["affected_roots"] == ["a", "b"]
