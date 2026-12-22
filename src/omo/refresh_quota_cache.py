"""Refresh the local model-rate and quota cache.

This module is launched asynchronously by :mod:`omo.omo_quota`. External CLI
failures are treated as unavailable data, so a missing provider tool never
overwrites a previously valid cache with fabricated values.
"""

from __future__ import annotations

import fcntl
import json
import logging
import os
import subprocess
import tempfile
from contextlib import contextmanager
from pathlib import Path
from typing import Any

from omo.omo_paths import runtime_data_dir

_log = logging.getLogger(__name__)


def _cache_file() -> Path:
    return runtime_data_dir().parent / "cache" / "quota_rates.json"


@contextmanager
def _cache_lock(cache_file: Path):
    """Serialize refresh writers without locking readers."""
    lock_file = cache_file.with_name(f".{cache_file.name}.lock")
    with lock_file.open("a+", encoding="utf-8") as stream:
        fcntl.flock(stream.fileno(), fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(stream.fileno(), fcntl.LOCK_UN)


def _run_json(command: list[str], timeout: int) -> Any | None:
    try:
        result = subprocess.run(command, capture_output=True, text=True, timeout=timeout)
    except (OSError, subprocess.SubprocessError) as exc:
        _log.debug("quota provider unavailable: %s", exc)
        return None
    if result.returncode != 0:
        return None
    try:
        return json.loads(result.stdout)
    except json.JSONDecodeError:
        return None


def _collect_rates() -> dict[str, dict[str, float]] | None:
    payload = _run_json(["models", "list", "--json"], timeout=10)
    if not isinstance(payload, list):
        return None
    rates: dict[str, dict[str, float]] = {}
    for model in payload:
        if not isinstance(model, dict):
            continue
        model_id = model.get("id")
        if not isinstance(model_id, str) or not model_id:
            continue
        rates[model_id.lower()] = {
            "input": float(model.get("input_cost", 0.0) or 0.0),
            "output": float(model.get("output_cost", 0.0) or 0.0),
        }
    return rates


def _collect_quota() -> Any | None:
    payload = _run_json(["codexbar", "usage", "--format", "json"], timeout=20)
    return payload


def main() -> int:
    """Write a provider snapshot atomically and return a process status."""
    cache_file = _cache_file()
    cache_file.parent.mkdir(parents=True, exist_ok=True)
    with _cache_lock(cache_file):
        previous: dict[str, Any] = {}
        if cache_file.exists():
            try:
                loaded = json.loads(cache_file.read_text(encoding="utf-8"))
                if isinstance(loaded, dict):
                    previous = loaded
            except (OSError, json.JSONDecodeError):
                pass

        rates = _collect_rates()
        quota = _collect_quota()
        data = {
            "rates": rates if rates is not None else previous.get("rates", {}),
            "quota": quota if quota is not None else previous.get("quota", []),
        }
        temporary_path: str | None = None
        try:
            with tempfile.NamedTemporaryFile(
                mode="w",
                encoding="utf-8",
                dir=cache_file.parent,
                prefix=f".{cache_file.name}.",
                suffix=".tmp",
                delete=False,
            ) as temporary:
                temporary_path = temporary.name
                temporary.write(json.dumps(data, indent=2, ensure_ascii=False) + "\n")
                temporary.flush()
                os.fsync(temporary.fileno())
            os.replace(temporary_path, cache_file)
            temporary_path = None
            try:
                directory_fd = os.open(cache_file.parent, os.O_RDONLY)
            except OSError:
                directory_fd = None
            if directory_fd is not None:
                try:
                    os.fsync(directory_fd)
                finally:
                    os.close(directory_fd)
        except OSError as exc:
            if temporary_path:
                try:
                    Path(temporary_path).unlink()
                except OSError:
                    pass
            _log.debug("quota cache write failed: %s", exc)
            return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
