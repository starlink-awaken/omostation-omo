import json
import logging
import os
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

from omo.omo_paths import runtime_data_dir

_log = logging.getLogger(__name__)

# Compatibility export for callers that imported the historical constant. Runtime
# operations use ``_cache_file`` so a long-lived process follows env changes.
CACHE_FILE = runtime_data_dir().parent / "cache" / "quota_rates.json"
TTL_SECONDS = 300  # 5 minutes


def _cache_file() -> Path:
    """Resolve the quota cache at call time under the active runtime root."""
    return runtime_data_dir().parent / "cache" / "quota_rates.json"


def get_cached_rates_and_quota() -> dict[str, Any]:
    """Reads the quota cache, triggering an async refresh if it's stale or missing."""
    _trigger_refresh_if_stale()

    cache_file = _cache_file()
    if cache_file.exists():
        try:
            return json.loads(cache_file.read_text())
        except (json.JSONDecodeError, OSError):
            pass
    return {"rates": {}, "quota": {}}


def _trigger_refresh_if_stale() -> None:
    cache_file = _cache_file()
    cache_file.parent.mkdir(parents=True, exist_ok=True)
    if cache_file.exists():
        mtime = cache_file.stat().st_mtime
        if time.time() - mtime < TTL_SECONDS:
            return

    # Touch file to prevent concurrent refreshes
    try:
        cache_file.touch()
        script_path = Path(__file__).parent / "refresh_quota_cache.py"
        source_root = Path(__file__).resolve().parents[1]
        env = os.environ.copy()
        pythonpath = env.get("PYTHONPATH")
        env["PYTHONPATH"] = (
            f"{source_root}{os.pathsep}{pythonpath}" if pythonpath else str(source_root)
        )
        subprocess.Popen(
            [sys.executable, str(script_path)],
            start_new_session=True,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            env=env,
        )
    except OSError:
        pass
