"""omo_debt_cli — omo-debt CLI argparse + main() (P110 split from omo_debt.py).

P110 refactor: omo_debt.py 1085L → split off ~315L CLI 入口.
- omo_debt.py: business functions (write_dashboard / write_*_packet / helpers)
- omo_debt_cli.py: argparse setup + main() dispatcher
- omo-debt CLI 调用方不变 (入口 main() 行为一致).

P110 关联: TASK-F7114ABA (omo lint god-module 硬规则 800L, omo_debt 1085L
触发 lint-error 负债清单, 需治本拆分).
"""

from __future__ import annotations

import argparse
import hashlib
from collections.abc import Sequence
from datetime import UTC, datetime
from pathlib import Path

import yaml

from .omo_debt_receipt import record_broker_write


def _now_iso() -> str:
    return datetime.now(UTC).isoformat()


def _digest(value: str) -> str:
    return f"sha256:{hashlib.sha256(value.encode('utf-8')).hexdigest()}"


TERMINAL_LIFECYCLE_STATES = frozenset({"resolved", "closed"})


def read_debt_items(omo_dir: Path) -> list[tuple[str, str]] | None:
    """从 ``<omo_dir>/debt/items/*.yaml`` 读 (id, lifecycle_state)；目录缺席返回 None。

    该目录是债务台账的真实载体（130+ 条目）。`state/system.yaml::debt_weight_items`
    **没有任何生产方**且同步面主动拒写它（债条目
    OMO-DEBT-LIST-READS-UNPRODUCED-SYSTEM-STATE-FIELD），恒为空 —— 拿它当数据源
    会让 ``omo-debt list`` 恒报 “0 total”。目录不在时才回退旧口径。
    """
    items_dir = omo_dir / "debt" / "items"
    if not items_dir.is_dir():
        return None
    entries: list[tuple[str, str]] = []
    for path in sorted(items_dir.glob("*.yaml")):
        try:
            doc = yaml.safe_load(path.read_text(encoding="utf-8"))
        except (OSError, yaml.YAMLError):
            continue
        if not isinstance(doc, dict):
            continue
        item_id = str(doc.get("id") or path.stem)
        state = str(doc.get("lifecycle_state") or "").strip().lower()
        entries.append((item_id, state))
    return entries


def cmd_debt_list(omo_dir: Path) -> int:
    """列债务条目：优先读 debt/items 目录，缺席时回退 state/system.yaml。"""
    entries = read_debt_items(omo_dir)
    if entries is not None:
        resolved_count = sum(1 for _, state in entries if state in TERMINAL_LIFECYCLE_STATES)
        total = len(entries)
        print(f"{total} total: {total - resolved_count} open / {resolved_count} resolved")
        for item_id, state in entries:
            status = "resolved" if state in TERMINAL_LIFECYCLE_STATES else "open"
            print(f"  {item_id} [{status}] {state or 'unknown'}")
        return 0

    system_path = omo_dir / "state" / "system.yaml"
    if not system_path.exists():
        print("No debt state found.")
        return 0

    docs = list(yaml.safe_load_all(system_path.read_text(encoding="utf-8")))
    system = {}
    for doc in docs:
        if isinstance(doc, dict):
            system.update(doc)

    items = system.get("debt_weight_items", {})
    # resolved 标记集 (显示用): resolved_debt_items 历史 + items 内 resolved=True
    resolved_display = set(system.get("resolved_debt_items", []))
    # 计数集: 仅基于 debt_weight_items, 避免 resolved_debt_items 含外部历史项
    # 导致 open_count = total - resolved 出现负数 (P71 SSOT 口径不一致副作用)
    resolved_in_items = {debt_id for debt_id, info in items.items() if isinstance(info, dict) and info.get("resolved")}
    resolved_display.update(resolved_in_items)
    total = len(items)
    resolved_count = len(resolved_in_items)
    open_count = total - resolved_count

    print(f"{total} total: {open_count} open / {resolved_count} resolved")
    for debt_id, info in items.items():
        status = "resolved" if debt_id in resolved_display else "open"
        desc = info.get("desc", "") if isinstance(info, dict) else ""
        print(f"  {debt_id} [{status}] {desc}")
    return 0


def cmd_debt_close(
    omo_dir: Path,
    debt_id: str,
    *,
    dry_run: bool = False,
    confirm: bool = True,
    actor: str = "",
    close_reason: str = "",
    resolution_evidence: str = "",
    evidence_refs: Sequence[str] = (),
    mitigation_refs: Sequence[str] = (),
) -> int:
    """Close a canonical debt item."""
    from omo.omo_debt import _load_yaml, _write_yaml
    from omo.omo_debt_lifecycle import append_history, update_item, update_item_refs

    item_path, payload = update_item(omo_dir, debt_id, _load_yaml)
    if not item_path.exists():
        print(f"❌ 未知 debt_id: {debt_id} (不在 .omo/debt/items)")
        return 1

    # 保存关闭前的闸级快照 (防 close->reopen 环路静默去闸)
    cur_gate = payload.get("gate_level")
    if cur_gate and cur_gate != "none":
        payload["gate_level_before_close"] = cur_gate

    payload["lifecycle_state"] = "closed"
    payload["gate_level"] = "none"
    # 终态元数据只补不覆盖: 条目已带 closed_at / close_reason 时保留原值。
    # resolved 条目的 closed_at 是原始关单日期, 覆盖它即丢历史 (债条目
    # DEBT-CLOSE-OVERWRITES-RESOLVED-METADATA)。reopen 会 pop closed_at, 故
    # close -> reopen -> close 不受影响。
    if "closed_at" not in payload:
        payload["closed_at"] = _now_iso()
    if close_reason and "close_reason" not in payload:
        payload["close_reason"] = close_reason
    if resolution_evidence:
        payload["resolution_evidence"] = resolution_evidence
    if evidence_refs or mitigation_refs:
        update_item_refs(
            payload,
            add_evidence=evidence_refs,
            add_mitigation=mitigation_refs,
        )
    # 治本: 剥离越权的 legacy `status` 字段 (yaml-bypass lint 期望 lifecycle_state 唯一)
    if "status" in payload:
        payload.pop("status")
    note = close_reason or "Closed debt item."
    append_history(
        payload,
        "close",
        note,
        actor=actor,
        timestamp=_now_iso(),
    )
    if dry_run:
        print(f"[dry-run] would close {debt_id}")
        return 0

    if not confirm:
        print("❌ 操作已取消: confirm=False (--no-confirm)")
        return 1

    _write_yaml(item_path, payload)
    record_broker_write(omo_dir, item_path, command="close", debt_id=debt_id, actor=actor)
    print(f"closed {debt_id} (债务项已关闭)")
    return 0


def cmd_debt_refs(
    omo_dir: Path,
    debt_id: str,
    *,
    add_evidence: Sequence[str] = (),
    remove_evidence: Sequence[str] = (),
    add_mitigation: Sequence[str] = (),
    remove_mitigation: Sequence[str] = (),
    actor: str = "",
    dry_run: bool = False,
) -> int:
    """Add or remove evidence_refs / mitigation_refs on a canonical debt item."""
    from omo.omo_debt import _load_yaml, _write_yaml
    from omo.omo_debt_lifecycle import append_history, update_item, update_item_refs

    item_path, payload = update_item(omo_dir, debt_id, _load_yaml)
    if not item_path.exists():
        print(f"❌ 未知 debt_id: {debt_id} (不在 .omo/debt/items)")
        return 1

    updated = update_item_refs(
        payload,
        add_evidence=add_evidence,
        remove_evidence=remove_evidence,
        add_mitigation=add_mitigation,
        remove_mitigation=remove_mitigation,
    )
    append_history(
        payload,
        "update_refs",
        (f"Updated refs (evidence={len(updated['evidence_refs'])}, mitigation={len(updated['mitigation_refs'])})."),
        actor=actor,
        timestamp=_now_iso(),
    )
    if dry_run:
        print(f"[dry-run] would update refs for {debt_id}")
        return 0
    _write_yaml(item_path, payload)
    record_broker_write(omo_dir, item_path, command="refs", debt_id=debt_id, actor=actor)
    print(f"{debt_id} refs 已更新")
    return 0


def cmd_debt_desc(
    omo_dir: Path,
    debt_id: str,
    description: str,
    *,
    dry_run: bool = False,
    actor: str = "",
) -> int:
    """Update the description of a canonical debt item."""
    from omo.omo_debt import _load_yaml, _write_yaml
    from omo.omo_debt_lifecycle import append_history, update_item

    item_path, payload = update_item(omo_dir, debt_id, _load_yaml)
    if not item_path.exists():
        print(f"❌ 未知 debt_id: {debt_id} (不在 .omo/debt/items)")
        return 1

    old_desc = payload.get("description", "")
    payload["description"] = description
    append_history(
        payload,
        "update_description",
        f"Updated description ({len(old_desc)} -> {len(description)} chars; "
        f"{_digest(str(old_desc))} -> {_digest(description)}).",
        actor=actor,
        timestamp=_now_iso(),
    )
    if dry_run:
        print(f"[dry-run] would update description for {debt_id}")
        return 0
    _write_yaml(item_path, payload)
    record_broker_write(omo_dir, item_path, command="desc", debt_id=debt_id, actor=actor)
    print(f"{debt_id} description 已更新")
    return 0


def _nonempty(value: str) -> str:
    """拒绝空/纯空白的证据文本。

    债 OMO-DEBT-BROKER-WRITE-VERBS-ACCEPT-EMPTY-EVIDENCE-TEXT: `--title` / `--description`
    曾是 `required=True` —— 那只挡「缺参数」, 挡不住 `--title ""`/`--title "  "`,
    于是写动词以 rc=0 静默把审计正文覆盖成空 (含 6353→0 一手事故)。
    """
    if not value.strip():
        raise argparse.ArgumentTypeError("must not be empty or whitespace-only")
    return value


def main(argv: list[str] | None = None) -> int:
    """CLI 入口. 业务函数从 omo_debt 惰性导入 (避免循环)."""
    # 业务函数 imports (移到这里避免 omo_debt 顶层 re-export 时的循环)
    from omo.omo_debt import (
        _load_yaml,
        _positive_int,
        _write_yaml,
        approve_item,
        campaign_outputs,
        dispatch_outputs,
        refresh_outputs,
        reporting_diff_outputs,
        reporting_history_outputs,
        reporting_outputs,
        reporting_trend_outputs,
        require_dispatch_bound_revalidate,
        require_matching_revalidate_approval,
    )
    from omo.omo_debt_execution import build_execution_record, execution_record_path
    from omo.omo_debt_lifecycle import (
        append_history,
        append_registry_ref,
        register_item,
        schedule_item,
        update_item,
        update_item_refs,
    )

    parser = argparse.ArgumentParser(prog="omo-debt")
    subparsers = parser.add_subparsers(dest="command", required=True)

    register_parser = subparsers.add_parser("register")
    register_parser.add_argument("--omo-dir", default=".omo")
    register_parser.add_argument("--id", required=True)
    register_parser.add_argument("--title", required=True, type=_nonempty)
    register_parser.add_argument("--dimension", required=True)
    register_parser.add_argument("--subdimension", required=True)
    register_parser.add_argument("--severity", required=True)
    register_parser.add_argument("--owner", required=True)
    # 元数据 flag (2026-12-08): 此前 register_item 把 domain/scope/weight/
    # entropy_class/affected_roots/gate_level 全部硬编码, CLI 不暴露 ⇒ 经 broker
    # 登记的条目元数据永远不准, 与手写条目不可比, 合规登记也无从谈起。
    # 缺省值与原硬编码一致 ⇒ 老调用方行为不变。
    register_parser.add_argument("--domain", default="workspace")
    register_parser.add_argument("--scope", default="governance_kernel")
    register_parser.add_argument("--weight", type=float, default=0.05)
    register_parser.add_argument("--entropy-class", default="classification")
    register_parser.add_argument("--affected-root", action="append", default=[], help="受影响根 (可重复; 默认 .omo)")
    register_parser.add_argument("--gate-level", default="none")
    register_parser.add_argument("--actor", default="", help="Who performed this action (default: empty)")
    register_parser.add_argument("--x1-policy-ref", default="", help="X1 governance policy reference ID")
    register_parser.add_argument("--x2-freshness", default="", help="X2 freshness timestamp (ISO 8601)")
    register_parser.add_argument(
        "--x3-tier",
        default="",
        help="X3 value tier (Axiom/Principle/Theory/Framework/Knowledge/Skill/Tool)",
    )
    register_parser.add_argument(
        "--last-reviewed-at",
        default=None,
        help="Last review date (ISO 8601 date, defaults to today UTC)",
    )
    register_parser.add_argument(
        "--next-review-at",
        default=None,
        help="Next scheduled review date (ISO 8601 date, defaults to +14d)",
    )
    register_parser.add_argument(
        "--evidence-ref",
        action="append",
        default=[],
        help="Evidence reference path to attach (repeatable)",
    )
    register_parser.add_argument(
        "--mitigation-ref",
        action="append",
        default=[],
        help="Mitigation reference path to attach (repeatable)",
    )

    list_parser = subparsers.add_parser("list")
    list_parser.add_argument("--omo-dir", default=".omo")

    schedule_parser = subparsers.add_parser("schedule")
    schedule_parser.add_argument("--omo-dir", default=".omo")
    schedule_parser.add_argument("--id", required=True)
    schedule_parser.add_argument("--next-review-at", required=True)

    refresh_parser = subparsers.add_parser("refresh")
    refresh_parser.add_argument("--omo-dir", default=".omo")
    refresh_parser.add_argument("--now", required=True)

    dispatch_parser = subparsers.add_parser("dispatch")
    dispatch_parser.add_argument("--omo-dir", default=".omo")
    dispatch_parser.add_argument("--now", required=True)

    approve_parser = subparsers.add_parser("approve")
    approve_parser.add_argument("--omo-dir", default=".omo")
    approve_parser.add_argument("--id", required=True)
    approve_parser.add_argument("--approved-by", required=True)
    approve_parser.add_argument("--scope", required=True)
    approve_parser.add_argument("--approved-at", required=True)

    campaign_parser = subparsers.add_parser("campaign")
    campaign_parser.add_argument("--omo-dir", default=".omo")
    campaign_parser.add_argument("--run-ref")

    report_parser = subparsers.add_parser("report")
    report_parser.add_argument("--omo-dir", default=".omo")
    report_parser.add_argument("--run-ref")

    report_history_parser = subparsers.add_parser("report-history")
    report_history_parser.add_argument("--omo-dir", default=".omo")

    report_diff_parser = subparsers.add_parser("report-diff")
    report_diff_parser.add_argument("--omo-dir", default=".omo")

    report_trend_parser = subparsers.add_parser("report-trend")
    report_trend_parser.add_argument("--omo-dir", default=".omo")
    report_trend_parser.add_argument("--last", type=_positive_int)
    report_trend_parser.add_argument("--from-run-stamp")
    report_trend_parser.add_argument("--to-run-stamp")

    reclassify_parser = subparsers.add_parser("reclassify")
    reclassify_parser.add_argument("--omo-dir", default=".omo")
    reclassify_parser.add_argument("--id", required=True)
    reclassify_parser.add_argument("--dimension", required=True)
    reclassify_parser.add_argument("--subdimension", required=True)
    reclassify_parser.add_argument("--actor", default="", help="Who performed this action")

    escalate_parser = subparsers.add_parser("escalate")
    escalate_parser.add_argument("--omo-dir", default=".omo")
    escalate_parser.add_argument("--id", required=True)
    escalate_parser.add_argument("--gate-level", required=True)
    escalate_parser.add_argument("--actor", default="", help="Who performed this action")

    revalidate_parser = subparsers.add_parser("revalidate")
    revalidate_parser.add_argument("--omo-dir", default=".omo")
    revalidate_parser.add_argument("--id", required=True)
    revalidate_parser.add_argument("--reviewed-at", required=True)
    revalidate_parser.add_argument("--dispatch-run-ref")
    revalidate_parser.add_argument("--actor", default="", help="Who performed this action")

    close_parser = subparsers.add_parser("close")
    close_parser.add_argument("--omo-dir", default=".omo")
    close_parser.add_argument("--id", required=True)
    close_parser.add_argument("--actor", default="", help="Who performed this action")
    close_parser.add_argument(
        "--confirm",
        action="store_true",
        default=True,
        help="Confirm closing debt item (default: True)",
    )
    close_parser.add_argument(
        "--no-confirm",
        dest="confirm",
        action="store_false",
        help="Cancel closing debt item (refuse to write)",
    )
    close_parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Print what would be done without writing",
    )
    close_parser.add_argument(
        "--close-reason",
        default="",
        help="Reason for closing debt item",
    )
    close_parser.add_argument(
        "--resolution-evidence",
        default="",
        help="Resolution evidence string",
    )
    close_parser.add_argument(
        "--evidence-ref",
        action="append",
        default=[],
        help="Evidence reference path to attach (repeatable)",
    )
    close_parser.add_argument(
        "--mitigation-ref",
        action="append",
        default=[],
        help="Mitigation reference path to attach (repeatable)",
    )

    desc_parser = subparsers.add_parser("desc")
    desc_parser.add_argument("--omo-dir", default=".omo")
    desc_parser.add_argument("--id", required=True)
    desc_parser.add_argument("--description", required=True, type=_nonempty)
    desc_parser.add_argument("--actor", default="", help="Who performed this action")
    desc_parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Print what would be done without writing",
    )

    refs_parser = subparsers.add_parser("refs")
    refs_parser.add_argument("--omo-dir", default=".omo")
    refs_parser.add_argument("--id", required=True)
    refs_parser.add_argument("--add-evidence", action="append", default=[])
    refs_parser.add_argument("--remove-evidence", action="append", default=[])
    refs_parser.add_argument("--add-mitigation", action="append", default=[])
    refs_parser.add_argument("--remove-mitigation", action="append", default=[])
    refs_parser.add_argument("--actor", default="", help="Who performed this action")
    refs_parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Print what would be done without writing",
    )

    reopen_parser = subparsers.add_parser("reopen")
    reopen_parser.add_argument("--omo-dir", default=".omo")
    reopen_parser.add_argument("--id", required=True)
    reopen_parser.add_argument("--actor", default="", help="Who performed this action")

    args = parser.parse_args(argv)
    omo_dir = Path(args.omo_dir)

    if args.command == "register":
        timestamp = _now_iso()
        payload = register_item(args, timestamp=timestamp)
        if args.evidence_ref or args.mitigation_ref:
            update_item_refs(
                payload,
                add_evidence=args.evidence_ref,
                add_mitigation=args.mitigation_ref,
            )
        item_ref = f".omo/debt/items/{args.id}.yaml"
        item_path = omo_dir / "debt" / "items" / f"{args.id}.yaml"
        _write_yaml(item_path, payload)
        record_broker_write(omo_dir, item_path, command="register", debt_id=args.id, actor=args.actor)
        registry_path = append_registry_ref(omo_dir, item_ref, _load_yaml, _write_yaml)
        if registry_path.exists():
            record_broker_write(omo_dir, registry_path, command="register", debt_id=args.id, actor=args.actor)
        print(f"registered {args.id}")
        return 0

    if args.command == "list":
        return cmd_debt_list(omo_dir)

    if args.command == "schedule":
        try:
            schedule_item(
                omo_dir,
                args.id,
                args.next_review_at,
                _load_yaml,
                _write_yaml,
                _now_iso(),
            )
        except FileNotFoundError:
            print(f"❌ 未知 debt_id: {args.id} (不在 .omo/debt/items)")
            return 1
        record_broker_write(
            omo_dir,
            omo_dir / "debt" / "items" / f"{args.id}.yaml",
            command="schedule",
            debt_id=args.id,
        )
        print(f"scheduled {args.id}")
        return 0

    if args.command == "refresh":
        refresh_outputs(omo_dir, args.now)
        print("refreshed debt outputs")
        return 0

    if args.command == "dispatch":
        dispatch_outputs(omo_dir, args.now)
        print("dispatched debt outputs")
        return 0

    if args.command == "approve":
        approve_item(
            omo_dir,
            args.id,
            args.approved_by,
            args.scope,
            args.approved_at,
        )
        print(f"approved {args.id} ({args.scope})")
        return 0

    if args.command == "campaign":
        campaign_outputs(omo_dir, args.run_ref)
        print(f"campaigned {args.run_ref or 'latest'}")
        return 0

    if args.command == "report":
        reporting_outputs(omo_dir, args.run_ref)
        print(f"reported {args.run_ref or 'latest'}")
        return 0

    if args.command == "report-history":
        reporting_history_outputs(omo_dir)
        print("reported history")
        return 0

    if args.command == "report-diff":
        reporting_diff_outputs(omo_dir)
        print("reported diff")
        return 0

    if args.command == "report-trend":
        reporting_trend_outputs(omo_dir, args.last, args.from_run_stamp, args.to_run_stamp)
        print("reported trend")
        return 0

    if args.command == "reclassify":
        item_path, payload = update_item(omo_dir, args.id, _load_yaml)
        if not item_path.exists():
            print(f"❌ 未知 debt_id: {args.id} (不在 .omo/debt/items)")
            return 1
        payload["dimension"] = args.dimension
        payload["subdimension"] = args.subdimension
        append_history(
            payload,
            "reclassify",
            f"Reclassified to {args.dimension}/{args.subdimension}.",
            actor=getattr(args, "actor", ""),
            timestamp=_now_iso(),
        )
        _write_yaml(item_path, payload)
        record_broker_write(
            omo_dir,
            item_path,
            command="reclassify",
            debt_id=args.id,
            actor=getattr(args, "actor", ""),
        )
        print(f"reclassified {args.id}")
        return 0

    if args.command == "escalate":
        item_path, payload = update_item(omo_dir, args.id, _load_yaml)
        if not item_path.exists():
            print(f"❌ 未知 debt_id: {args.id} (不在 .omo/debt/items)")
            return 1
        payload["gate_level"] = args.gate_level
        append_history(
            payload,
            "escalate",
            f"Escalated to {args.gate_level}.",
            actor=getattr(args, "actor", ""),
            timestamp=_now_iso(),
        )
        _write_yaml(item_path, payload)
        record_broker_write(
            omo_dir,
            item_path,
            command="escalate",
            debt_id=args.id,
            actor=getattr(args, "actor", ""),
        )
        print(f"escalated {args.id}")
        return 0

    if args.command == "revalidate":
        bound_run_ref = require_dispatch_bound_revalidate(omo_dir, args.id, args.dispatch_run_ref)
        require_matching_revalidate_approval(omo_dir, args.id, bound_run_ref)
        item_path, payload = update_item(omo_dir, args.id, _load_yaml)
        payload["last_reviewed_at"] = args.reviewed_at
        append_history(
            payload,
            "revalidate",
            f"Reviewed at {args.reviewed_at}.",
            actor=getattr(args, "actor", ""),
            timestamp=_now_iso(),
        )
        _write_yaml(item_path, payload)
        record_broker_write(
            omo_dir,
            item_path,
            command="revalidate",
            debt_id=args.id,
            actor=getattr(args, "actor", ""),
        )
        if bound_run_ref:
            record_path = execution_record_path(omo_dir, bound_run_ref, args.id)
            if record_path.exists():
                raise FileExistsError(f"execution record already exists: {record_path}")
            _write_yaml(
                record_path,
                build_execution_record(
                    item_id=args.id,
                    dispatch_run_ref=bound_run_ref,
                    reviewed_at=args.reviewed_at,
                ),
            )
        print(f"revalidated {args.id}")
        return 0

    if args.command == "close":
        return cmd_debt_close(
            omo_dir,
            args.id,
            dry_run=args.dry_run,
            confirm=args.confirm,
            actor=getattr(args, "actor", ""),
            close_reason=getattr(args, "close_reason", ""),
            resolution_evidence=getattr(args, "resolution_evidence", ""),
            evidence_refs=getattr(args, "evidence_ref", ()),
            mitigation_refs=getattr(args, "mitigation_ref", ()),
        )

    if args.command == "desc":
        return cmd_debt_desc(
            omo_dir,
            args.id,
            args.description,
            dry_run=args.dry_run,
            actor=getattr(args, "actor", ""),
        )

    if args.command == "refs":
        return cmd_debt_refs(
            omo_dir,
            args.id,
            add_evidence=args.add_evidence,
            remove_evidence=args.remove_evidence,
            add_mitigation=args.add_mitigation,
            remove_mitigation=args.remove_mitigation,
            actor=getattr(args, "actor", ""),
            dry_run=args.dry_run,
        )

    if args.command == "reopen":
        item_path, payload = update_item(omo_dir, args.id, _load_yaml)
        if not item_path.exists():
            print(f"❌ 未知 debt_id: {args.id} (不在 .omo/debt/items)")
            return 1
        payload["lifecycle_state"] = "identified"
        # 恢复关闭前闸级快照并清空旧结案时间戳
        if "closed_at" in payload:
            payload.pop("closed_at")
        if "gate_level_before_close" in payload:
            payload["gate_level"] = payload.pop("gate_level_before_close")
        append_history(
            payload,
            "reopen",
            "Reopened debt item.",
            actor=getattr(args, "actor", ""),
            timestamp=_now_iso(),
        )
        _write_yaml(item_path, payload)
        record_broker_write(
            omo_dir,
            item_path,
            command="reopen",
            debt_id=args.id,
            actor=getattr(args, "actor", ""),
        )
        print(f"reopened {args.id}")
        return 0

    raise ValueError(f"unsupported command: {args.command}")


if __name__ == "__main__":
    raise SystemExit(main())
