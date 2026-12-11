from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

from .omo_debt_registry import DebtItem


@dataclass(frozen=True)
class DebtMetrics:
    debt_health: float
    classification_entropy: float
    state_entropy: float
    pointer_entropy: float
    time_entropy: float
    backlog_pressure: float
    coupling_load: float
    debt_watchlist_count: int
    debt_gate_count: int
    watchlist_item_ids: tuple[str, ...]
    gate_item_ids: tuple[str, ...]
    closed_item_ids: tuple[str, ...]


def _resolve_ref_path(repo_root: Path, ref: object) -> Path | None:
    """解析条目 ref; 非 str 返回 None 而不是抛 TypeError。

    refs 里写散文注解是既有用法, 而散文一旦出现 ASCII `: ` (如
    `CI workflow run: / .githooks`), YAML 就把整个**列表项**解析成 mapping;
    `_as_tuple` 只归一顶层 dict、不校验逐元素, `Path(dict)` 随即抛错。
    2026-11-23 实证: 一个这样的条目让 `com.omostation.omo-debt-refresh`
    连崩 59 次 (≈29.5 h), 四份投影冻结, 而冻结读数对外仍报
    `debt_health: 100.0` —— 一个坏条目不该停摆整个平面。
    """
    if not isinstance(ref, str):
        return None
    # 空串/纯空白不是路径: `Path("")` 静默等于 `.`(= repo_root), 于是
    # `evidence_refs: [""]` 会被当成「证据存在且就是仓库根」—— 终态面
    # `_ref_is_existing_file` 明确把空白判为未命中, 两侧对拍在此分歧。
    if not ref.strip():
        return None
    ref_path = Path(ref)
    if ref_path.is_absolute():
        return ref_path
    return repo_root / ref_path


def _path_exists(path: Path) -> bool:
    """`stat` 失败 ⇒ 未命中, 不上抛。

    与终态面 `bin/ssot/_shared.py:_ref_is_existing_file` 同一契约 (读不出当未命中)。
    refs 里写散文注解是既有用法, 而散文可以任意长: 超长名在 Linux 上抛
    `ENAMETOOLONG`, macOS 同名 `Errno 63`。不兜住就会让整份债务投影平面崩 ——
    2026-12-07 实证: 条目 `DIRECT-IO-GATE-TWO-TREES-TWO-COPIES` 的 400 字 ref,
    只要它前面的 ref 恰好都存在 (any 不短路), `collect_stale_evidence_item_ids`
    就当场抛 `OSError` (合成复现见 tests/test_omo_debt_metrics_ref_robustness.py)。
    """
    try:
        return path.exists()
    except (OSError, ValueError):
        return False


def _path_mtime(path: Path) -> float | None:
    """mtime 取不到返回 None (与「取到了」可分), 不折算成任何时刻。"""
    try:
        return path.stat().st_mtime
    except (OSError, ValueError):
        return None


def _parse_iso8601(value: str) -> datetime:
    """解析债务条目里的时间戳, naive 一律按 UTC 处理。

    条目里的 `last_reviewed_at` / `next_review_at` 绝大多数是日期-only
    (naive, 如 `2026-11-09`), 而文件 mtime 与 `now` 是 aware UTC —— 直接
    比较会抛 `TypeError: can't compare offset-naive and offset-aware
    datetimes`。2026-11-09 实证: 把 21 个未登记条目补登进 seed_items 后,
    任何一条「非终态 + refs 全部存在 + 日期-only」的条目都会让
    `collect_stale_evidence_item_ids` 崩溃, 进而整份 dashboard 生成失败。
    特别地，对长度为 10 的 date-only 字符串 (YYYY-MM-DD)，将其解释为当日 23:59:59.999999 UTC，
    消除当天检出的 worktree (文件 mtime 等于检出时刻) 与当天复审之间的假 stale 漂移。
    """
    parsed = datetime.fromisoformat(value)
    if parsed.tzinfo is None:
        if len(value.strip()) == 10:
            return parsed.replace(hour=23, minute=59, second=59, microsecond=999999, tzinfo=UTC)
        return parsed.replace(tzinfo=UTC)
    return parsed


TERMINAL_STATES = frozenset({"closed", "resolved"})
"""治理词汇契约: resolved 与 closed 同为终结态.

历史背景: .omo/debt/items/ 先例文件混用两种词汇 (D-* 用 resolved,
ATTIC_ORPHAN 用 closed)。度量引擎必须双认, 否则已解决债务被误计为
开放项 → pointer_entropy 虚高 → debt_health 归零假象 (2026-08-22)。
"""


def collect_stale_evidence_item_ids(items: tuple[DebtItem, ...], repo_root: Path | None = None) -> set[str]:
    repo_root = repo_root or Path(__file__).resolve().parents[1]
    stale_ids: set[str] = set()

    for item in items:
        if item.lifecycle_state in TERMINAL_STATES:
            continue
        # `mitigation_refs` 的必填性没有任何权威出处 (`.omo/standards/` /
        # `docs/governance/` / registry 三处均无), 而全库 154 条里 122 条为空 ——
        # 把它当硬条件等于让大多数条目永远脱离不了 stale。它仍作为证据参与下面的
        # 存在性/新鲜度检查 (有就查), 但「为空即 stale」不再成立。
        # 债 OMO-DEBT-EVIDENCE-REF-ACCEPTANCE-TWO-JUDGES §2 / §7③。
        if not item.evidence_refs:
            stale_ids.add(item.id)
            continue
        resolved = tuple(_resolve_ref_path(repo_root, ref) for ref in (*item.evidence_refs, *item.mitigation_refs))
        if any(path is None for path in resolved):
            # 畸形 ref ⇒ 该条目判 stale(可见), 而不是让整个投影平面停摆
            stale_ids.add(item.id)
            continue
        refs = tuple(path for path in resolved if path is not None)
        if any(not _path_exists(ref) for ref in refs):
            stale_ids.add(item.id)
            continue
        if not item.last_reviewed_at:
            stale_ids.add(item.id)
            continue
        last_reviewed = _parse_iso8601(item.last_reviewed_at)
        if any(
            (mtime := _path_mtime(ref)) is not None and datetime.fromtimestamp(mtime, tz=UTC) > last_reviewed
            for ref in refs
        ):
            stale_ids.add(item.id)
    return stale_ids


def compute_debt_metrics(items: tuple[DebtItem, ...], now: str, repo_root: Path | None = None) -> DebtMetrics:
    current = _parse_iso8601(now)
    open_items = [item for item in items if item.lifecycle_state not in TERMINAL_STATES]
    overdue = [item for item in open_items if item.next_review_at and _parse_iso8601(item.next_review_at) < current]
    vague = [item for item in open_items if item.dimension in {"other", "unknown"}]
    missing_pointers = [
        item
        for item in open_items
        if not item.owner or not item.evidence_refs or not item.last_reviewed_at or not item.next_review_at
    ]
    repo_root = repo_root or Path(__file__).resolve().parents[1]
    stale_ids = collect_stale_evidence_item_ids(tuple(open_items), repo_root=repo_root)
    stale_evidence = [item for item in open_items if item.id in stale_ids]
    long_running = [
        item for item in open_items if item.lifecycle_state in {"classified", "scheduled", "in_progress", "mitigated"}
    ]
    watchlist = [item.id for item in open_items if item.gate_level == "watchlist"]
    gate = [item.id for item in open_items if item.gate_level == "gate"]
    denominator = max(len(open_items), 1)
    health = max(
        0.0,
        100.0
        - (12.5 * len(overdue))
        - (10.0 * len(gate))
        - (7.5 * len(missing_pointers))
        - (5.0 * len(stale_evidence)),
    )

    return DebtMetrics(
        debt_health=round(health, 2),
        classification_entropy=round(len(vague) / denominator, 2),
        state_entropy=round(len(long_running) / denominator, 2),
        pointer_entropy=round((len(missing_pointers) + len(stale_evidence)) / denominator, 2),
        time_entropy=round(len(overdue) / denominator, 2),
        backlog_pressure=round(sum(item.weight for item in open_items), 2),
        coupling_load=round(sum(len(item.affected_roots) for item in open_items) / denominator, 2),
        debt_watchlist_count=len(watchlist),
        debt_gate_count=len(gate),
        watchlist_item_ids=tuple(watchlist),
        gate_item_ids=tuple(gate),
        closed_item_ids=tuple(item.id for item in items if item.lifecycle_state in TERMINAL_STATES),
    )
