"""Persist generated cockpit reports as Markdown plus a JSON sidecar."""

from __future__ import annotations

import json
import os
import re
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

PROJECT_DIR = Path(__file__).resolve().parents[1]
DEFAULT_REPORT_DIR = PROJECT_DIR / "reports" / "cockpit"
_REPORT_ID = re.compile(r"^[A-Za-z0-9_-]{4,80}$")


class ReportNotFoundError(FileNotFoundError):
    """Raised when a report id does not exist on disk."""


def report_dir() -> Path:
    override = os.environ.get("COCKPIT_REPORT_DIR")
    directory = Path(override).expanduser() if override else DEFAULT_REPORT_DIR
    directory.mkdir(parents=True, exist_ok=True)
    return directory


def new_report_id(prefix: str = "cockpit") -> str:
    stamp = datetime.now(timezone.utc).strftime("%Y%m%d_%H%M%S")
    return f"{prefix}_{stamp}_{uuid.uuid4().hex[:6]}"


def _validate_id(report_id: str) -> str:
    if not _REPORT_ID.match(report_id):
        raise ValueError(f"invalid report id: {report_id!r}")
    return report_id


def save_report(
    title: str,
    content: str,
    *,
    scenario: str,
    as_of: str,
    filters: dict[str, Any] | None = None,
    metadata: dict[str, Any] | None = None,
    report_id: str | None = None,
) -> dict[str, Any]:
    directory = report_dir()
    identifier = _validate_id(report_id) if report_id else new_report_id()
    created_at = datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")
    record: dict[str, Any] = {
        "id": identifier,
        "title": title,
        "scenario": scenario,
        "as_of": as_of,
        "filters": filters or {},
        "created_at": created_at,
        "report_path": str(directory / f"{identifier}.md"),
        "metadata": metadata or {},
    }
    (directory / f"{identifier}.md").write_text(content, encoding="utf-8")
    (directory / f"{identifier}.json").write_text(
        json.dumps(record, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    return record


def _load_all() -> list[dict[str, Any]]:
    directory = report_dir()
    records: list[dict[str, Any]] = []
    for path in directory.glob("*.json"):
        try:
            records.append(json.loads(path.read_text(encoding="utf-8")))
        except (json.JSONDecodeError, OSError):
            continue
    records.sort(key=lambda item: item.get("created_at", ""), reverse=True)
    return records


def _matches(record: dict[str, Any], needle: str) -> bool:
    """Case-insensitive substring match over the searchable report fields."""

    haystack = " ".join(
        [
            str(record.get("id", "")),
            str(record.get("title", "")),
            str(record.get("scenario", "")),
            str(record.get("as_of", "")),
            json.dumps(record.get("filters") or {}, ensure_ascii=False),
            json.dumps(record.get("metadata") or {}, ensure_ascii=False),
        ]
    ).lower()
    return needle in haystack


def list_reports(limit: int = 50) -> list[dict[str, Any]]:
    return _load_all()[: max(1, limit)]


def search_reports(
    q: str | None = None,
    page: int = 1,
    page_size: int = 20,
    limit: int | None = None,
) -> dict[str, Any]:
    """Filter by keyword and return one page plus pagination metadata.

    ``limit`` is kept for backward compatibility with :func:`list_reports`
    callers; when provided it caps ``page_size``.
    """

    records = _load_all()
    needle = (q or "").strip().lower()
    if needle:
        records = [record for record in records if _matches(record, needle)]
    total = len(records)
    size = page_size if limit is None else min(page_size, limit)
    size = max(1, min(int(size), 100))
    pages = max(1, (total + size - 1) // size)
    current = max(1, min(int(page), pages))
    start = (current - 1) * size
    return {
        "total": total,
        "page": current,
        "page_size": size,
        "pages": pages,
        "reports": records[start : start + size],
    }


def _normalized_filters(record: dict[str, Any]) -> dict[str, str]:
    """Normalise a report's filter block to ``{dimension: value}``."""

    raw = record.get("filters") or {}
    if not isinstance(raw, dict):
        return {}
    if "dimension" in raw or "value" in raw:
        dimension = str(raw.get("dimension") or "").strip().lower()
        value = str(raw.get("value") or "").strip().lower()
        return {dimension: value} if dimension and value else {}
    return {
        str(key).strip().lower(): str(value).strip().lower()
        for key, value in raw.items()
        if str(value).strip()
    }


def find_report(
    *,
    scenario: str,
    as_of: str,
    metric_code: str | None = None,
    filters: dict[str, Any] | None = None,
    exclude_origins: tuple[str, ...] = ("qa_recompute",),
) -> dict[str, Any] | None:
    """Return the newest archived report whose caliber matches the request.

    Matching is exact on ``scenario`` / ``as_of`` / filter pairs, and (when
    ``metric_code`` is given) on the report's saved metric list. QA recomputes
    and other excluded origins are never returned as historical conclusions.
    """

    wanted_filters = {
        str(key).strip().lower(): str(value).strip().lower()
        for key, value in (filters or {}).items()
        if str(value).strip()
    }
    for record in _load_all():
        if str(record.get("scenario") or "") != scenario:
            continue
        if str(record.get("as_of") or "") != as_of:
            continue
        metadata = record.get("metadata") or {}
        if not isinstance(metadata, dict):
            metadata = {}
        if str(metadata.get("origin") or "") in exclude_origins:
            continue
        if metric_code:
            metrics = metadata.get("metrics")
            if metrics is None:
                single = metadata.get("metric")
                metrics = [single] if single else []
            if metric_code not in [str(item) for item in (metrics or [])]:
                continue
        if _normalized_filters(record) != wanted_filters:
            continue
        return record
    return None


def get_report(report_id: str) -> dict[str, Any]:
    directory = report_dir()
    identifier = _validate_id(report_id)
    meta_path = directory / f"{identifier}.json"
    body_path = directory / f"{identifier}.md"
    if not meta_path.exists() or not body_path.exists():
        raise ReportNotFoundError(report_id)
    record = json.loads(meta_path.read_text(encoding="utf-8"))
    record["content"] = body_path.read_text(encoding="utf-8")
    return record
