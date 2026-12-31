#!/usr/bin/env python3
"""personal-signals-adapter — poll personal-signals dir and publish to the bus.

Watches a personal-signals directory (default ~/.codebuddy/personal-signals)
for new/updated files, publishes a `mesh:personal:signal` bus event per new
file, and tracks a processed watermark so unchanged files are not re-published.
The legacy watermark records attempted processing, not confirmed delivery.
Report source, watermark and publish outcomes separately.

Input channel (WP-D): 个人文件 → 事件中心 → resident agents 可订阅。
"""

from __future__ import annotations

import argparse
import hashlib
import json
import sys
import time
import uuid
from pathlib import Path
from typing import Any

from omo.resident import WORKSPACE, write_path

DEFAULT_SIGNALS_DIR = Path.home() / ".codebuddy" / "personal-signals"
WATERMARK_FILE = WORKSPACE / ".omo" / "_delivery" / "personal-signals" / "watermark.json"
TOPIC = "mesh:personal:signal"
# 个人信号事件进入 daemon 统一事件流 (workflow-mesh), 由 sediment 沉淀为知识
EVENTS_JSONL = WORKSPACE / ".omo" / "_knowledge" / "workflow-mesh" / "events.jsonl"
PERSONAL_SIGNAL_TYPE = "PersonalSignal"


def _load_watermark() -> tuple[dict[str, str], str]:
    """Distinguish an initial run from unreadable/corrupt persisted state."""
    try:
        data = json.loads(write_path(WATERMARK_FILE).read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}, "absent"
    except OSError:
        return {}, "unavailable"
    except (UnicodeError, json.JSONDecodeError):
        return {}, "invalid"
    if not isinstance(data, dict) or not all(isinstance(v, str) for v in data.values()):
        return {}, "invalid"
    return data, "available"


def _save_watermark(processed: dict[str, str]) -> None:
    write_path(WATERMARK_FILE).parent.mkdir(parents=True, exist_ok=True)
    write_path(WATERMARK_FILE).write_text(json.dumps(processed, indent=2), encoding="utf-8")


def _file_digest(path: Path) -> str | None:
    """文件摘要; **读不到时返回 None**, 由调用方跳过该文件 (见 `poll`)。

    与 `omo/resident/inbox.py::_file_digest` 是同一形状 (两份实现, 同一根因):
    瞬时 `OSError` (实测 EDEADLK) 不该让整轮处理失败。
    """
    try:
        return hashlib.sha256(path.read_bytes()).hexdigest()[:16]
    except OSError:
        return None


def _publish(topic: str, payload: dict[str, Any], trace_id: str) -> bool:
    try:
        from bus_foundation.facade import event as bus_event  # noqa: PLC0415

        bus_event.publish(
            topic=topic, payload=payload, source_uri="bos://capability/personal-signals", trace_id=trace_id
        )
        return True
    except Exception as exc:  # noqa: BLE001 - best-effort publish
        print(f"  publish_failed {topic}: {exc}", file=sys.stderr)
        return False


def _utc_now() -> str:
    """UTC 毫秒级 ISO 时间戳 (time.strftime 的 %f 为字面量, 不能用于微秒)."""
    from datetime import datetime, timezone

    # noqa: UP017 -- cron 环境 python3=3.9 无 datetime.UTC, 须保持 timezone.utc 兼容
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"  # noqa: UP017


def _append_to_events_jsonl(payload: dict[str, Any], trace_id: str) -> None:
    """将个人信号事件追加到 daemon 统一事件流 (workflow-mesh/events.jsonl)."""
    event = {
        "event_id": uuid.uuid4().hex,
        "event_type": PERSONAL_SIGNAL_TYPE,
        "idempotency_key": f"{trace_id}:PersonalSignal",
        "occurred_at": _utc_now(),
        "payload": payload,
        "producer": "personal-signals",
        "schema_version": "workflow-mesh/v1",
    }
    write_path(EVENTS_JSONL).parent.mkdir(parents=True, exist_ok=True)
    with write_path(EVENTS_JSONL).open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(event, ensure_ascii=False) + "\n")


def poll(*, signals_dir: Path, dry_run: bool = False) -> dict[str, Any]:
    watermark, watermark_status = _load_watermark()
    report: dict[str, Any] = {
        "status": "ok",
        "source_status": "available",
        "watermark_status": watermark_status,
        "dry_run": dry_run,
        "scanned": 0,
        "not_evaluated": 0,
        "new": 0,
        "unchanged": 0,
        "unreadable": 0,
        "unstable": 0,
        "published": 0,
        "publish_failed": 0,
        "publish_failed_watermarked": 0,
        "event_append_failed": 0,
        "watermark_saved": False,
        "watermark_write_status": "not_attempted",
    }
    try:
        files = sorted(p for p in signals_dir.iterdir() if p.name.endswith(".md"))
    except FileNotFoundError:
        report.update(status="unavailable", source_status="missing")
        return report
    except OSError:
        report.update(status="unavailable", source_status="unavailable")
        return report
    report["scanned"] = len(files)
    report["not_evaluated"] = len(files)
    # Never reinterpret corrupt persistent state as a new installation.
    if watermark_status in {"unavailable", "invalid"}:
        report["status"] = "unavailable"
        return report

    for path in files:
        report["not_evaluated"] -= 1
        try:
            before = path.stat()
            digest = _file_digest(path)
            st = path.stat()
        except OSError:
            report["unreadable"] += 1
            continue
        if digest is None:
            report["unreadable"] += 1
            continue
        if (before.st_dev, before.st_ino, before.st_size, before.st_mtime_ns) != (
            st.st_dev,
            st.st_ino,
            st.st_size,
            st.st_mtime_ns,
        ):
            report["unstable"] += 1
            continue
        if watermark.get(path.name) == digest:
            report["unchanged"] += 1
            continue
        report["new"] += 1
        payload = {
            "source": "personal-signals",
            "file": path.name,
            "content_digest": f"sha256:{digest}",
            "size_bytes": st.st_size,
            "modified_at": st.st_mtime,
        }
        trace_id = f"personal-signal:{path.stem}"
        if dry_run:
            print(f"  [dry-run] {path.name} → {TOPIC}")
            continue
        if _publish(TOPIC, payload, trace_id):
            report["published"] += 1
            try:
                _append_to_events_jsonl(payload, trace_id)
            except OSError:
                # The publish call returned, but the local event append did not.
                # Preserve the existing no-watermark-on-append-failure behavior.
                report["event_append_failed"] += 1
                report["status"] = "degraded"
                return report
        else:
            report["publish_failed"] += 1
        # Existing attempted-processing policy: failed publishes are watermarked
        # to avoid unbounded duplicate/retry traffic. Their failure stays visible.
        watermark[path.name] = digest
    if not dry_run:
        try:
            _save_watermark(watermark)
        except OSError:
            report.update(status="degraded", watermark_write_status="failed")
            return report
        report["watermark_saved"] = True
        report["watermark_write_status"] = "saved"
        report["publish_failed_watermarked"] = report["publish_failed"]
    if report["unreadable"] or report["unstable"] or report["publish_failed"]:
        report["status"] = "degraded"
    return report


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--signals-dir", type=Path, default=DEFAULT_SIGNALS_DIR)
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args(argv)
    report = poll(signals_dir=args.signals_dir, dry_run=args.dry_run)
    print(json.dumps(report, indent=2))
    return 0 if report["status"] == "ok" else 1


if __name__ == "__main__":
    sys.exit(main())
