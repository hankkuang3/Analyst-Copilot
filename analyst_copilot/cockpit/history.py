"""Historical-caliber handling for the conversational entry (Phase B).

When a conversation asks about a past period the cockpit first looks for an
archived report produced for that exact caliber (scenario / as_of / metric /
filters). If one exists the archived conclusion is returned and labelled
「历史口径」; otherwise the deterministic engine recomputes at ``as_of`` and the
answer is labelled 「当前口径重算」. Recomputes are never archived and never enter
the report index, so history and recomputation never contaminate each other.
"""

from __future__ import annotations

from typing import Any, Sequence

from analyst_copilot.cockpit.reports import find_report

ARCHIVED_LABEL = "历史口径"
RECOMPUTED_LABEL = "当前口径重算"
#: Report origins that must never be served as historical conclusions.
EXCLUDED_ORIGINS = ("qa_recompute",)


def is_historical(as_of: str | None, months: Sequence[str]) -> bool:
    """True when ``as_of`` refers to an observed period before the latest month."""

    if not as_of or not months:
        return False
    return str(as_of) != str(months[-1])


def lookup_archived_report(
    *,
    scenario: str,
    as_of: str,
    metric_code: str | None = None,
    filters: dict[str, Any] | None = None,
) -> dict[str, Any] | None:
    """Newest archived report matching the asked caliber, if any."""

    return find_report(
        scenario=scenario,
        as_of=as_of,
        metric_code=metric_code,
        filters=filters,
        exclude_origins=EXCLUDED_ORIGINS,
    )


def history_payload(
    mode: str,
    as_of: str,
    *,
    report: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Serialisable caliber label attached to a dialogue result."""

    payload: dict[str, Any] = {
        "mode": mode,
        "label": ARCHIVED_LABEL if mode == "archived" else RECOMPUTED_LABEL,
        "as_of": as_of,
    }
    if report:
        payload["report_id"] = report.get("id")
        payload["created_at"] = report.get("created_at")
    return payload


def history_notice(
    mode: str,
    *,
    as_of: str,
    report: dict[str, Any] | None = None,
) -> str:
    """Markdown blockquote that states which caliber the answer reflects."""

    if mode == "archived":
        identifier = str((report or {}).get("id") or "")
        created = str((report or {}).get("created_at") or "")
        created_note = f"，归档于 {created}" if created else ""
        return (
            f"> **口径标识：{ARCHIVED_LABEL}（归档报告 `{identifier}`{created_note}）** — "
            "以下为该期间归档报告原文，**未按当前口径重算**；口径与数据口径可能已调整。"
        )
    return (
        f"> **口径标识：{RECOMPUTED_LABEL}（历史期间 `{as_of}`）** — "
        "未找到该期间归档报告，以下结论按**当前口径与当前数据**重算，不代表当时口径；"
        "本次重算不归档、不进入报告知识库索引。"
    )
