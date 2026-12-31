"""Unit tests for omo.resident.signals — personal-signals poll + idempotent watermark.

M2.1b: 验证个人文件渠道:
- 新文件发布 + 水位记录 (content-digest 幂等)
- 二次运行不重复发布
- 文件内容变化 → 重新发布
- dry-run 不写水位
"""

from __future__ import annotations

from pathlib import Path

import pytest

from omo.resident import signals


@pytest.fixture(autouse=True)
def _isolate_paths(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(signals, "WATERMARK_FILE", tmp_path / "personal-signals" / "watermark.json")
    monkeypatch.setattr(signals, "EVENTS_JSONL", tmp_path / "workflow-mesh" / "events.jsonl")


@pytest.fixture
def signals_dir(tmp_path: Path) -> Path:
    d = tmp_path / "signals"
    d.mkdir()
    return d


def test_poll_new_file_dry_run(signals_dir: Path) -> None:
    (signals_dir / "idea.md").write_text("# idea", encoding="utf-8")
    report = signals.poll(signals_dir=signals_dir, dry_run=True)
    assert report["scanned"] == 1
    assert report["new"] == 1
    assert report["published"] == 0
    # dry-run 不写水位 → 下次仍视为新
    assert not signals.WATERMARK_FILE.exists()


def test_poll_publish_and_watermark(signals_dir: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    (signals_dir / "idea.md").write_text("# idea", encoding="utf-8")
    published: list[tuple] = []

    def fake_publish(topic: str, payload: dict, trace_id: str) -> bool:
        published.append((topic, payload, trace_id))
        return True

    monkeypatch.setattr(signals, "_publish", fake_publish)
    report = signals.poll(signals_dir=signals_dir, dry_run=False)
    assert report["published"] == 1
    assert len(published) == 1
    topic, payload, trace_id = published[0]
    assert topic == "mesh:personal:signal"
    assert payload["source"] == "personal-signals"
    assert payload["content_digest"].startswith("sha256:")
    assert trace_id == "personal-signal:idea"
    # 水位已写
    assert signals.WATERMARK_FILE.is_file()


def test_poll_appends_personal_signal_event_to_events_jsonl(
    signals_dir: Path, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """个人信号发布后追加到统一事件流 (PersonalSignal 事件)."""
    import json as _json
    from datetime import datetime as _datetime

    (signals_dir / "idea.md").write_text("# idea", encoding="utf-8")
    monkeypatch.setattr(signals, "_publish", lambda topic, payload, trace_id: True)
    signals.poll(signals_dir=signals_dir, dry_run=False)

    assert signals.EVENTS_JSONL.is_file()
    lines = signals.EVENTS_JSONL.read_text(encoding="utf-8").splitlines()
    assert len(lines) == 1
    event = _json.loads(lines[0])
    assert event["event_type"] == "PersonalSignal"
    assert event["producer"] == "personal-signals"
    assert event["payload"]["file"] == "idea.md"
    assert event["idempotency_key"] == "personal-signal:idea:PersonalSignal"
    # occurred_at 必须是可解析的 ISO8601 (time.strftime %f 为字面量, 回归 guard)
    _datetime.fromisoformat(event["occurred_at"].replace("Z", "+00:00"))
    assert "%f" not in event["occurred_at"]


def test_poll_idempotent_second_run(signals_dir: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    (signals_dir / "idea.md").write_text("# idea", encoding="utf-8")
    monkeypatch.setattr(signals, "_publish", lambda topic, payload, trace_id: True)
    signals.poll(signals_dir=signals_dir, dry_run=False)
    second = signals.poll(signals_dir=signals_dir, dry_run=False)
    assert second["new"] == 0
    assert second["published"] == 0


def test_poll_content_change_republishes(signals_dir: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    f = signals_dir / "idea.md"
    f.write_text("# idea", encoding="utf-8")
    monkeypatch.setattr(signals, "_publish", lambda topic, payload, trace_id: True)
    signals.poll(signals_dir=signals_dir, dry_run=False)
    f.write_text("# idea v2 — content changed", encoding="utf-8")
    second = signals.poll(signals_dir=signals_dir, dry_run=False)
    assert second["new"] == 1
    assert second["published"] == 1


def test_poll_publish_failure_still_watermarks(signals_dir: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    (signals_dir / "idea.md").write_text("# idea", encoding="utf-8")
    monkeypatch.setattr(signals, "_publish", lambda topic, payload, trace_id: False)
    report = signals.poll(signals_dir=signals_dir, dry_run=False)
    assert report["published"] == 0
    # 失败也记录水位 (避免无限重试同文件; 内容变化会重新触发)
    assert signals.WATERMARK_FILE.is_file()


def test_poll_skips_transiently_unreadable_file(signals_dir: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """瞬时读不到的文件被跳过 —— 与 inbox 同一形状 (两份实现, 同一根因)."""
    (signals_dir / "good.md").write_text("# 好", encoding="utf-8")
    (signals_dir / "bad.md").write_text("# 坏", encoding="utf-8")

    real_read_bytes = Path.read_bytes

    def flaky(self: Path) -> bytes:
        if self.name == "bad.md":
            raise OSError(11, "Resource deadlock avoided")
        return real_read_bytes(self)

    monkeypatch.setattr(Path, "read_bytes", flaky)
    report = signals.poll(signals_dir=signals_dir, dry_run=True)
    assert report["scanned"] == 2
    assert report["new"] == 1


def test_poll_does_not_watermark_unreadable_file(signals_dir: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """被跳过的文件不写水位 —— 否则永远不会被重试."""
    (signals_dir / "good.md").write_text("# 好", encoding="utf-8")
    (signals_dir / "bad.md").write_text("# 坏", encoding="utf-8")
    monkeypatch.setattr(signals, "_publish", lambda topic, payload, trace_id: True)

    real_read_bytes = Path.read_bytes

    def flaky(self: Path) -> bytes:
        if self.name == "bad.md":
            raise OSError(11, "Resource deadlock avoided")
        return real_read_bytes(self)

    monkeypatch.setattr(Path, "read_bytes", flaky)
    signals.poll(signals_dir=signals_dir, dry_run=False)
    import json

    watermark = json.loads(signals.WATERMARK_FILE.read_text(encoding="utf-8"))
    assert "good.md" in watermark
    assert "bad.md" not in watermark


def test_missing_source_is_not_empty(signals_dir, monkeypatch):
    missing = signals_dir / "missing"
    monkeypatch.setattr(signals, "_publish", lambda *args: pytest.fail("unexpected publish"))
    report = signals.poll(signals_dir=missing)
    assert report["status"] == "unavailable"
    assert report["source_status"] == "missing"
    assert report["watermark_saved"] is False
    assert signals.main(["--signals-dir", str(missing)]) == 1


def test_empty_source_is_observed_empty(signals_dir):
    report = signals.poll(signals_dir=signals_dir, dry_run=True)
    assert report["status"] == "ok"
    assert report["source_status"] == "available"
    assert report["scanned"] == report["not_evaluated"] == 0
    assert report["watermark_status"] == "absent"
    assert not signals.WATERMARK_FILE.exists()


@pytest.mark.parametrize("raw", ["{broken", "[]", '{"idea.md": 1}'])
def test_corrupt_watermark_preserved_without_replay(signals_dir, monkeypatch, raw):
    (signals_dir / "idea.md").write_text("# idea", encoding="utf-8")
    signals.WATERMARK_FILE.parent.mkdir(parents=True)
    signals.WATERMARK_FILE.write_text(raw)
    monkeypatch.setattr(signals, "_publish", lambda *args: pytest.fail("unexpected publish"))
    report = signals.poll(signals_dir=signals_dir)
    assert report["status"] == "unavailable"
    assert report["watermark_status"] == "invalid"
    assert report["not_evaluated"] == report["scanned"] == 1
    assert signals.WATERMARK_FILE.read_text() == raw


def test_failed_publish_is_explicitly_watermarked(signals_dir, monkeypatch):
    (signals_dir / "idea.md").write_text("# idea", encoding="utf-8")
    monkeypatch.setattr(signals, "_publish", lambda *args: False)
    report = signals.poll(signals_dir=signals_dir)
    assert report["status"] == "degraded"
    assert report["publish_failed"] == report["publish_failed_watermarked"] == 1
    assert report["watermark_write_status"] == "saved"
    assert report["published"] == 0
    assert signals.poll(signals_dir=signals_dir)["unchanged"] == 1


def test_event_append_failure_leaves_remaining_unmeasured(signals_dir, monkeypatch):
    for name in ("a.md", "b.md"):
        (signals_dir / name).write_text("# fixture", encoding="utf-8")
    monkeypatch.setattr(signals, "_publish", lambda *args: True)

    def fail(*args):
        raise OSError("fixture append failure")

    monkeypatch.setattr(signals, "_append_to_events_jsonl", fail)
    report = signals.poll(signals_dir=signals_dir)
    assert report["status"] == "degraded"
    assert report["published"] == report["event_append_failed"] == 1
    assert report["not_evaluated"] == 1
    assert not report["watermark_saved"]
    assert not signals.WATERMARK_FILE.exists()


def test_watermark_write_failure_distinguished_from_publish(signals_dir, monkeypatch):
    (signals_dir / "idea.md").write_text("# idea", encoding="utf-8")
    monkeypatch.setattr(signals, "_publish", lambda *args: False)

    def fail(*args):
        raise OSError("fixture save failure")

    monkeypatch.setattr(signals, "_save_watermark", fail)
    report = signals.poll(signals_dir=signals_dir)
    assert report["status"] == "degraded"
    assert report["watermark_write_status"] == "failed"
    assert report["publish_failed"] == 1 and report["publish_failed_watermarked"] == 0


def test_file_changed_during_read_not_processed(signals_dir, monkeypatch):
    signal = signals_dir / "idea.md"
    signal.write_text("# idea", encoding="utf-8")
    read = signals._file_digest

    def change_file(path):
        result = read(path)
        path.write_text("# different size fixture", encoding="utf-8")
        return result

    monkeypatch.setattr(signals, "_file_digest", change_file)
    monkeypatch.setattr(signals, "_publish", lambda *args: pytest.fail("unstable fixture"))
    report = signals.poll(signals_dir=signals_dir, dry_run=True)
    assert report["unstable"] == 1 and report["status"] == "degraded"
    assert report["new"] == 0 and not report["watermark_saved"]
