"""HITL bridge for the cockpit (stage 5).

Reuses :class:`analyst_copilot.hitl_interceptor.HITLInterceptor` and adds:

* a stateless (de)serialisation layer so the browser can round-trip a pending
  interaction through ``POST /api/hitl/resolve``;
* a unified status for data-quality signals (low attribution coverage, unreliable
  vintage cells, missing knowledge) so the UI can pause or restrict conclusions
  instead of silently imputing values.

Status mapping
--------------
``continue``            all checks passed; conclusions are generated.
``restricted``          report is generated but flagged (e.g. knowledge miss).
``needs_clarification`` data gap / low sample; conclusions are paused.
``blocked_conflict``    conflicting definitions across documents; paused.
"""

from __future__ import annotations

from typing import Any, Sequence

from analyst_copilot.hitl_interceptor import (
    ConflictDocument,
    HITLDecision,
    HITLInterceptor,
)
from analyst_copilot.session_memory import PendingInteraction

from analyst_copilot.cockpit.knowledge import chunk_to_dict, dict_to_chunk

BLOCKING_STATUSES = ("blocked_conflict", "needs_clarification")
LOW_COVERAGE_CODE = "attribution_low_coverage"
VINTAGE_CODE = "vintage_min_sample"
KNOWLEDGE_CODE = "knowledge_hit"
AFFIRMATIVE = ("受限", "继续", "展示", "确认", "按现有", "已知", "接受")


def blocks_conclusions(status: str | None) -> bool:
    return status in BLOCKING_STATUSES


def _conflict_to_dict(conflict: ConflictDocument) -> dict[str, Any]:
    return {
        "metric": conflict.metric,
        "title": conflict.title,
        "source": conflict.source,
        "citation": conflict.citation,
        "excerpt": conflict.excerpt,
    }


def _dict_to_conflict(payload: dict[str, Any]) -> ConflictDocument:
    return ConflictDocument(
        metric=str(payload.get("metric") or ""),
        title=str(payload.get("title") or ""),
        source=str(payload.get("source") or ""),
        citation=str(payload.get("citation") or ""),
        excerpt=str(payload.get("excerpt") or ""),
    )


def pending_payload(pending: PendingInteraction | None) -> dict[str, Any] | None:
    """Serialise a pending interaction so it can survive a stateless round-trip."""

    if pending is None:
        return None
    detail = dict(pending.detail or {})
    conflicts = detail.get("conflicts")
    if conflicts:
        detail["conflicts"] = [_conflict_to_dict(item) for item in conflicts]
    return {
        "kind": pending.kind,
        "question": pending.question,
        "request": pending.request,
        "intent": pending.intent,
        "references": [chunk_to_dict(chunk) for chunk in pending.references],
        "detail": detail,
    }


def pending_from_payload(payload: dict[str, Any]) -> PendingInteraction:
    detail = dict(payload.get("detail") or {})
    conflicts = detail.get("conflicts")
    if conflicts:
        detail["conflicts"] = [_dict_to_conflict(item) for item in conflicts]
    return PendingInteraction(
        kind=str(payload.get("kind") or ""),
        request=str(payload.get("request") or ""),
        intent=str(payload.get("intent") or ""),
        question=str(payload.get("question") or ""),
        references=[dict_to_chunk(item) for item in payload.get("references") or []],
        detail=detail,
    )


def decision_payload(
    decision: HITLDecision, checks: Sequence[dict[str, Any]] = ()
) -> dict[str, Any]:
    return {
        "status": decision.status,
        "message": decision.message,
        "human_note": decision.human_note,
        "checks": list(checks),
        "pending": pending_payload(decision.pending),
        "references": [chunk_to_dict(chunk) for chunk in decision.references],
        "blocking": blocks_conclusions(decision.status),
    }


def data_checks(payload: dict[str, Any]) -> list[dict[str, Any]]:
    """Fold existing data-quality signals into one uniform check list."""

    checks: list[dict[str, Any]] = []

    low: list[dict[str, Any]] = []
    for dimension, block in (payload.get("attribution") or {}).items():
        if block.get("low_coverage"):
            low.append({"dimension": dimension, "coverage": block.get("coverage")})
    checks.append(
        {
            "code": LOW_COVERAGE_CODE,
            "status": "restricted" if low else "ok",
            "label": "横向归因基线覆盖率",
            "detail": low,
        }
    )

    vintage = payload.get("vintage")
    if vintage:
        rows = vintage.get("rows") or []
        unreliable = sum(1 for row in rows if row.get("reliable") is False)
        checks.append(
            {
                "code": VINTAGE_CODE,
                "status": "restricted" if unreliable else "ok",
                "label": "Vintage 单元格最小样本",
                "detail": {
                    "unreliable_cells": unreliable,
                    "total_cells": len(rows),
                    "min_base": vintage.get("min_base"),
                },
            }
        )

    knowledge = payload.get("knowledge") or {}
    checks.append(
        {
            "code": KNOWLEDGE_CODE,
            "status": "ok" if knowledge.get("hit") else "restricted",
            "label": "知识库口径命中",
            "detail": {"count": knowledge.get("count", 0)},
        }
    )
    return checks


def evaluate(
    payload: dict[str, Any],
    *,
    intent: str,
    request: str,
    references: Sequence[Any],
) -> tuple[HITLDecision, list[dict[str, Any]]]:
    """Run the interceptor, then fold in cockpit-specific data-quality checks."""

    interceptor = HITLInterceptor()
    decision = interceptor.inspect(
        request=request, intent=intent, references=list(references)
    )
    checks = data_checks(payload)
    if decision.status != "continue":
        return decision, checks

    low = [
        check
        for check in checks
        if check["code"] == LOW_COVERAGE_CODE and check["status"] == "restricted"
    ]
    if low:
        question = (
            "横向归因基线覆盖不足（部分分组缺少基线样本或分母），已暂停结论。"
            "请补充缺失分组的样本/口径，或确认「按现有分组受限展示」。"
        )
        pending = PendingInteraction(
            kind="low_sample",
            request=request,
            intent=intent,
            question=question,
            references=list(references),
            detail={"checks": low},
        )
        return (
            HITLDecision(
                "needs_clarification", question, tuple(references), pending=pending
            ),
            checks,
        )

    knowledge = payload.get("knowledge") or {}
    if not knowledge.get("hit"):
        question = (
            "知识库未命中本次指标的计算口径。请补充应采用的指标定义/公式，"
            "或确认「按现有报告口径受限展示」。"
        )
        pending = PendingInteraction(
            kind="missing_definition",
            request=request,
            intent=intent,
            question=question,
            references=list(references),
            detail={"metrics": knowledge.get("metrics") or []},
        )
        return (
            HITLDecision("restricted", question, tuple(references), pending=pending),
            checks,
        )

    return HITLDecision("continue", "人工拦截检查通过。", tuple(references)), checks


def resolve_pending(payload: dict[str, Any]) -> dict[str, Any]:
    """Resolve a browser round-tripped pending interaction."""

    response = str(payload.get("response") or "").strip()
    if not response:
        raise ValueError("response must not be empty")
    pending = pending_from_payload(payload)
    if pending.kind == "low_sample":
        decision = _resolve_low_sample(pending, response)
    else:
        decision = HITLInterceptor().resolve(pending, response)
    return decision_payload(decision)


def _resolve_low_sample(pending: PendingInteraction, response: str) -> HITLDecision:
    if any(token in response for token in AFFIRMATIVE):
        note = "用户确认按现有分组受限展示；缺失样本不做插补，结论需人工复核。"
        return HITLDecision(
            "continue",
            "已按用户确认进入受限展示。",
            tuple(pending.references),
            human_note=note,
        )
    question = (
        "未识别到明确的「受限展示」确认。请补充缺失样本，或回复「按现有分组受限展示」。"
    )
    return HITLDecision(
        "needs_clarification", question, tuple(pending.references), pending=pending
    )
