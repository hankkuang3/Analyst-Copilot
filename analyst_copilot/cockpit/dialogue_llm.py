"""LLM-assisted slot extraction (Phase 2), strictly whitelisted.

The model only maps analyst wording onto slots; it never writes SQL and never
picks a caliber. Every enum slot is validated by pydantic and every metric code
is checked against the catalog. Anything invalid is rejected and the
deterministic regex extractor from Phase 0 is used instead - the LLM can add
interpretation, never authority.

Callers inject an ``llm`` callable ``(system, user) -> str | None``; the default
client reads ``ANALYST_LLM_PROVIDER`` and silently degrades to regex when LLM
access is not configured.
"""

from __future__ import annotations

import json
import re
from typing import Any, Callable, Literal, Sequence

from pydantic import BaseModel, ConfigDict, Field

from analyst_copilot.cockpit.analysis import (
    DRILLDOWN_DIMENSIONS,
    MAX_LOOKBACK,
    MIN_LOOKBACK,
    SUPPORTED_SCENARIOS,
)
from analyst_copilot.cockpit.audit import record_run
from analyst_copilot.cockpit.catalog import Catalog
from analyst_copilot.cockpit.dialogue import (
    DialogueSlots,
    MetricAliasIndex,
    extract_slots,
)

SLOT_EXTRACTION_PROMPT = """你是风控专题分析入口的槽位解析器。
只输出一个 JSON 对象，不要解释、不要写 SQL、不要创造或改写指标口径。

JSON 字段：
- scenario: "trend" | "backtest" | "drilldown" | null
- metric_code: 必须从用户提示中给出的可选指标 code 里选择，否则为 null
- dimension: "channel" | "segment" | "product" | "region" | "score_band" | null
- as_of: "YYYY-MM" | null
- lookback_months: 3 到 24 的整数 | null
- thresholds: 整数数组（例如 score >= 620 写成 [620]）
- filters: {"product|channel|segment|region": "值"} 形式的对象

规则：
1. 不确定的字段一律留 null，绝不猜测。
2. metric_code 不得使用提示之外的 code。
3. 只做槽位映射，不产出任何分析结论或策略建议。
"""

_FILTER_KEYS = frozenset(("product", "channel", "segment", "region"))
_PERIOD = re.compile(r"^20\d{2}-(?:0[1-9]|1[0-2])$")
_FENCE = re.compile(r"^```(?:json)?\s*|\s*```$", re.IGNORECASE)

SlotExtractor = Callable[[str, str], str | None]


class SlotExtraction(BaseModel):
    """Shape the model must return; unknown keys are ignored, enums are strict."""

    model_config = ConfigDict(extra="ignore")

    scenario: Literal["trend", "backtest", "drilldown"] | None = None
    metric_code: str | None = None
    dimension: Literal[
        "channel", "segment", "product", "region", "score_band"
    ] | None = None
    as_of: str | None = None
    lookback_months: int | None = None
    thresholds: list[int] | None = Field(default_factory=list)
    filters: dict[str, Any] | None = Field(default_factory=dict)


def _strip_fence(raw: str) -> str:
    text = raw.strip()
    if text.startswith("```"):
        text = _FENCE.sub("", text).strip()
    start, end = text.find("{"), text.rfind("}")
    if start != -1 and end > start:
        return text[start : end + 1]
    return text


def _valid_period(value: str, months: Sequence[str]) -> bool:
    if not _PERIOD.match(value):
        return False
    return not months or value in months


def _default_chat(system: str, user: str, *, timeout: float = 20.0) -> str | None:
    """Minimal chat call mirroring ``config.generate_narrative`` conventions."""

    from urllib.request import Request, urlopen

    from analyst_copilot.config import LLMConfig

    try:
        config = LLMConfig.from_env()
    except ValueError:
        return None
    if config.provider == "none" or not config.api_key:
        return None
    body = json.dumps(
        {
            "model": config.model,
            "temperature": 0.0,
            "messages": [
                {"role": "system", "content": system},
                {"role": "user", "content": user},
            ],
        }
    ).encode("utf-8")
    request = Request(
        config.base_url,
        data=body,
        headers={
            "Authorization": f"Bearer {config.api_key}",
            "Content-Type": "application/json",
        },
    )
    try:
        with urlopen(request, timeout=timeout) as response:
            payload = json.loads(response.read().decode("utf-8"))
    except Exception:  # noqa: BLE001 - network/LLM failure must degrade to regex
        return None
    choices = payload.get("choices") or []
    if not choices:
        return None
    message = choices[0].get("message") or {}
    content = message.get("content")
    return content if isinstance(content, str) else None


#: Public alias: the orchestrator's agent planner shares the same degrade-to-None
#: client (reads ANALYST_LLM_PROVIDER; never raises on network failure).
default_chat = _default_chat


def _merge(
    baseline: DialogueSlots,
    parsed: SlotExtraction,
    *,
    catalog: Catalog,
    months: Sequence[str],
) -> tuple[DialogueSlots, list[str]]:
    """Overlay validated LLM slots on the regex baseline, rejecting bad values."""

    rejected: list[str] = []

    scenario = baseline.scenario
    if parsed.scenario in SUPPORTED_SCENARIOS:
        scenario = parsed.scenario

    metric_codes = baseline.metric_codes
    if parsed.metric_code:
        if not catalog.has_metric(parsed.metric_code):
            rejected.append(f"metric_code={parsed.metric_code}")
        elif len(baseline.metric_codes) == 1 and baseline.metric_codes[0] != parsed.metric_code:
            # The regex extractor already resolved a single metric from an explicit
            # name/alias; the model may fill a missing metric or disambiguate several
            # candidates, but never override a deterministic match.
            rejected.append(f"metric_code={parsed.metric_code} (conflicts with regex)")
        else:
            metric_codes = (parsed.metric_code,)

    dimension = baseline.dimension
    if parsed.dimension in DRILLDOWN_DIMENSIONS:
        dimension = parsed.dimension

    as_of = baseline.as_of
    if parsed.as_of:
        candidate = parsed.as_of.strip()
        if not _valid_period(candidate, months):
            rejected.append(f"as_of={parsed.as_of}")
        elif baseline.as_of and candidate != baseline.as_of:
            # The regex extractor already resolved an explicit/relative period
            # (e.g. 上个月 / 三个月前 / 2026-03) deterministically; the model may
            # fill a missing period but never override that resolution.
            rejected.append(f"as_of={candidate} (conflicts with regex)")
        else:
            as_of = candidate

    lookback = baseline.lookback_months
    if parsed.lookback_months is not None:
        lookback = max(MIN_LOOKBACK, min(MAX_LOOKBACK, int(parsed.lookback_months)))

    thresholds = baseline.thresholds
    if parsed.thresholds:
        values = sorted(
            {int(item) for item in parsed.thresholds if 0 < int(item) <= 999}
        )
        if values:
            thresholds = tuple(values)
        else:
            rejected.append("thresholds")

    filters = dict(baseline.filters)
    for key, value in (parsed.filters or {}).items():
        if key in _FILTER_KEYS and value not in (None, ""):
            filters[str(key)] = value
        else:
            rejected.append(f"filters.{key}")

    dimension_value = filters.get(dimension) if dimension else None
    merged = DialogueSlots(
        raw_text=baseline.raw_text,
        scenario=scenario,
        metric_codes=metric_codes,
        matched_terms=tuple(dict.fromkeys((*baseline.matched_terms, "llm"))),
        dimension=dimension,
        dimension_value=dimension_value,
        as_of=as_of,
        lookback_months=lookback,
        thresholds=thresholds,
        filters=filters,
    )
    return merged, rejected


def _audit(text: str, meta: dict[str, Any], *, enabled: bool) -> None:
    if not enabled:
        return
    try:
        record_run(
            {
                "event": "dialogue_slot_extraction",
                "status": "ok" if meta.get("source") == "llm" else "fallback",
                "source": meta.get("source"),
                "reason": meta.get("reason"),
                "rejected": meta.get("rejected"),
                "utterance_length": len(text),
            }
        )
    except Exception:  # noqa: BLE001 - audit must never break the dialogue
        pass


def extract_slots_with_llm(
    text: str,
    *,
    catalog: Catalog,
    months: Sequence[str] = (),
    llm: SlotExtractor | None = None,
    index: MetricAliasIndex | None = None,
    audit: bool = True,
) -> tuple[DialogueSlots, dict[str, Any]]:
    """Extract slots with the LLM, validated against the catalog.

    ``meta["source"]`` is ``"llm"`` on success or ``"regex"`` when the LLM was
    unavailable/invalid (with a ``reason``) so callers can stay transparent.
    """

    baseline = extract_slots(text, catalog=catalog, months=months, index=index)
    call = llm or _default_chat
    allowed = ", ".join(sorted(catalog.metrics))
    user_prompt = (
        f"可选指标 code（只能从中选择）：{allowed}\n"
        f"可用期间：{', '.join(months) if months else '未提供，as_of 请留 null'}\n"
        f"用户原话：{text}"
    )
    raw = call(SLOT_EXTRACTION_PROMPT, user_prompt)
    if not raw:
        meta = {"source": "regex", "reason": "llm_unavailable"}
        _audit(text, meta, enabled=audit)
        return baseline, meta
    try:
        parsed = SlotExtraction.model_validate_json(_strip_fence(raw))
    except Exception as exc:  # noqa: BLE001 - invalid LLM output degrades to regex
        meta = {"source": "regex", "reason": f"invalid_payload:{type(exc).__name__}"}
        _audit(text, meta, enabled=audit)
        return baseline, meta

    merged, rejected = _merge(baseline, parsed, catalog=catalog, months=months)
    meta = {"source": "llm", "rejected": rejected}
    _audit(text, meta, enabled=audit)
    return merged, meta
