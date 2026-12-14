"""Append-only audit trail for cockpit runs (stage 4).

Every analysis - successful or failed - is written as one JSON line so the parameters,
SQL, citations and HITL state can be replayed later. The location is overridable via
``COCKPIT_AUDIT_PATH`` so tests (and deployments) can redirect it away from the repo.
"""

from __future__ import annotations

import json
import math
import os
import threading
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from analyst_copilot.cockpit.reports import new_report_id

PROJECT_DIR = Path(__file__).resolve().parents[1]
DEFAULT_AUDIT_PATH = PROJECT_DIR / "logs" / "cockpit_audit.jsonl"
LOCK = threading.Lock()


def new_run_id() -> str:
    """Stable-ish identifier shared by the response payload and the audit line."""

    return new_report_id(prefix="run")


def audit_path() -> Path:
    override = os.environ.get("COCKPIT_AUDIT_PATH")
    path = Path(override).expanduser() if override else DEFAULT_AUDIT_PATH
    path.parent.mkdir(parents=True, exist_ok=True)
    return path


def _json_safe(value: Any) -> Any:
    if isinstance(value, dict):
        return {str(key): _json_safe(item) for key, item in value.items()}
    if isinstance(value, (list, tuple, set)):
        return [_json_safe(item) for item in value]
    if isinstance(value, float):
        return value if math.isfinite(value) else None
    if value is None or isinstance(value, (str, int, bool)):
        return value
    return str(value)


def record_run(record: dict[str, Any]) -> dict[str, Any]:
    """Append one audit entry and return the stored (normalised) record."""

    entry = {
        "timestamp": datetime.now(timezone.utc).isoformat(),
        **_json_safe(dict(record)),
    }
    line = json.dumps(entry, ensure_ascii=False, sort_keys=True)
    with LOCK:
        with audit_path().open("a", encoding="utf-8") as handle:
            handle.write(line + "\n")
    return entry


def _read_entries() -> list[dict[str, Any]]:
    path = audit_path()
    if not path.exists():
        return []
    entries: list[dict[str, Any]] = []
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            item = json.loads(line)
        except json.JSONDecodeError:
            continue
        if isinstance(item, dict):
            entries.append(item)
    return entries


def list_runs(limit: int = 50) -> list[dict[str, Any]]:
    """Most-recent-first slice of the audit trail."""

    entries = _read_entries()
    entries.reverse()
    if limit <= 0:
        return entries
    return entries[:limit]


def get_run(run_id: str) -> list[dict[str, Any]]:
    """All entries for one run (normally one analysis plus any HITL resolution)."""

    return [entry for entry in _read_entries() if entry.get("run_id") == run_id]
