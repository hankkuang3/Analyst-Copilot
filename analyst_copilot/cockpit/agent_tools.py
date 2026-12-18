"""Whitelisted read-only tool layer for the controlled cockpit agent (Phase C).

Mirrors the read-only endpoints ``/api/attribution``, ``/api/vintage`` and
``/api/rollrate`` (``/api/analysis`` stays on the deterministic slot pipeline).
Every argument is validated against the catalog and warehouse, and every number
is computed by the existing deterministic engines — the LLM only chooses a tool
and its arguments, never computes or invents a result.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from analyst_copilot.cockpit.analysis import (
    AnalysisRequestError,
    DRILLDOWN_DIMENSIONS,
    build_attribution_view,
)
from analyst_copilot.cockpit.catalog import Catalog
from analyst_copilot.cockpit.metrics import (
    DIMENSION_COLUMNS,
    resolve_bucket,
    roll_rate_snapshot,
    vintage_snapshot,
)
from analyst_copilot.cockpit.warehouse import CockpitWarehouse
from analyst_copilot.tools.report_renderer import REPORT_WARNING

#: Tool names the planner may pick (``analysis`` is routed by the orchestrator).
ALLOWED_TOOLS = ("analysis", "attribution", "vintage", "rollrate")


class ToolArgumentError(ValueError):
    """Raised when planner-supplied arguments fail whitelist validation."""


@dataclass
class ToolOutcome:
    """Deterministic tool result plus a short observation for the agent loop."""

    tool: str
    args: dict[str, Any]
    payload: dict[str, Any]
    markdown: str
    observation: str


def _period(warehouse: CockpitWarehouse, value: Any) -> str:
    months = warehouse.months
    if value in (None, ""):
        return str(months[-1])
    if str(value) not in months:
        raise ToolArgumentError(
            f"未知期间 {value!r}，可用范围：{months[0]} ~ {months[-1]}"
        )
    return str(value)


def _dimension_value(
    warehouse: CockpitWarehouse, dimension: Any, value: Any
) -> tuple[str | None, Any]:
    if dimension in (None, ""):
        return None, None
    name = str(dimension)
    if name not in DIMENSION_COLUMNS:
        raise ToolArgumentError(f"未知维度 {name!r}")
    if value in (None, ""):
        return name, None
    column = DIMENSION_COLUMNS[name]
    frame = warehouse.query_df(
        f"SELECT DISTINCT {column} AS candidate FROM fact_application WHERE {column} = ?",
        [value],
    )
    if frame.empty:
        raise ToolArgumentError(f"维度 {name} 下不存在取值 {value!r}")
    return name, value


def _mob(value: Any, *, field: str) -> int:
    try:
        number = int(value)
    except (TypeError, ValueError) as exc:
        raise ToolArgumentError(f"{field} 需为 1-24 的整数") from exc
    if not 1 <= number <= 24:
        raise ToolArgumentError(f"{field} 需在 1 ~ 24 之间")
    return number


def _fmt(value: Any, *, rate: bool) -> str:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return "—"
    if number != number:
        return "—"
    return f"{number * 100:.2f}%" if rate else f"{number:,.2f}"


def _fmt_change(value: Any, *, rate: bool) -> str:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return "—"
    if number != number:
        return "—"
    return f"{number * 100:+.2f} pp" if rate else f"{number:+,.2f}"


def _metric(catalog: Catalog, args: dict[str, Any]) -> str:
    code = str(args.get("metric") or args.get("metric_code") or "").strip()
    if not code:
        raise ToolArgumentError("缺少 metric（指标 code）")
    if not catalog.has_metric(code):
        raise ToolArgumentError(f"指标 {code!r} 不在指标目录内")
    return code


def run_attribution(
    warehouse: CockpitWarehouse, catalog: Catalog, args: dict[str, Any]
) -> ToolOutcome:
    """Shift-share attribution view for one metric x one breakdown."""

    metric_code = _metric(catalog, args)
    period = _period(warehouse, args.get("as_of"))
    current = _period(warehouse, args.get("current_period") or period)
    breakdown = str(args.get("breakdown") or "channel")
    if breakdown not in DRILLDOWN_DIMENSIONS:
        raise ToolArgumentError(f"未知拆解维度 {breakdown!r}")
    dimension, value = _dimension_value(
        warehouse, args.get("dimension"), args.get("value")
    )
    try:
        payload = build_attribution_view(
            warehouse,
            catalog,
            metric_code,
            period,
            current,
            breakdown,
            dimension,
            value,
        )
    except AnalysisRequestError as exc:
        raise ToolArgumentError(str(exc)) from exc
    payload["disclaimers"] = {"ai": REPORT_WARNING}
    block = payload.get("attribution") or {}
    is_rate = bool(payload.get("is_rate"))
    top = block.get("top") if isinstance(block, dict) else None
    baseline = ", ".join(block.get("baseline_periods") or []) or "—"
    lines = [
        f"### 横向归因：{payload.get('metric_name')}（`{metric_code}` · 按 {payload.get('label')}）",
        "",
        f"- 观察月末：`{period}`；归因当期：`{current}`；基线：{baseline}",
        f"- 总变化：{_fmt_change(block.get('total_change'), rate=is_rate)}；"
        f"结构效应：{_fmt_change(block.get('mix_effect'), rate=is_rate)}；"
        f"表现效应：{_fmt_change(block.get('rate_effect'), rate=is_rate)}；"
        f"残差：{_fmt_change(block.get('residual'), rate=is_rate)}",
        f"- 基线覆盖：{_fmt(block.get('coverage'), rate=True)}"
        + ("（覆盖不足，需人工复核）" if block.get("low_coverage") else ""),
    ]
    if top:
        lines.append(
            f"- 最大贡献分组：`{top.get('group')}`"
            f"（贡献 {_fmt_change(top.get('contribution'), rate=is_rate)}，"
            f"主导因素：{top.get('driver') or '—'}）"
        )
    lines.extend(["", f"> {REPORT_WARNING}"])
    observation = (
        f"attribution ok: metric={metric_code}, breakdown={breakdown}, "
        f"total_change={block.get('total_change')}, "
        f"top={top.get('group') if top else None}"
    )
    return ToolOutcome(
        tool="attribution",
        args={
            "metric": metric_code,
            "as_of": period,
            "current_period": current,
            "breakdown": breakdown,
        },
        payload=payload,
        markdown="\n".join(lines),
        observation=observation,
    )


def run_vintage(
    warehouse: CockpitWarehouse, catalog: Catalog, args: dict[str, Any]
) -> ToolOutcome:
    """Cohort x MOB vintage curve for one risk bucket."""

    bucket_code = str(args.get("bucket") or "fpd30")
    try:
        risk_bucket = resolve_bucket(catalog, bucket_code)
    except ValueError as exc:
        raise ToolArgumentError(str(exc)) from exc
    period = _period(warehouse, args.get("as_of"))
    max_mob = _mob(args.get("max_mob") or 12, field="max_mob")
    try:
        min_base = max(0, int(args.get("min_base") or 30))
    except (TypeError, ValueError) as exc:
        raise ToolArgumentError("min_base 需为非负整数") from exc
    dimension, value = _dimension_value(
        warehouse, args.get("dimension"), args.get("value")
    )
    payload = vintage_snapshot(
        warehouse,
        period,
        dpd_min=risk_bucket.dpd_min,
        max_mob=max_mob,
        dimension=dimension,
        value=value,
        min_base=min_base,
    )
    payload["bucket"] = risk_bucket.to_dict()
    payload["disclaimers"] = {"ai": REPORT_WARNING}
    summary = payload.get("summary") or {}
    trend = summary.get("trend") or []
    lines = [
        f"### 账龄曲线（Vintage）：{risk_bucket.name}（DPD ≥ {risk_bucket.dpd_min}）",
        "",
        f"- 观察月末：`{period}`；MOB 1–{max_mob}；最小样本：{min_base}；"
        f"cohort 数：{len(payload.get('cohorts') or [])}",
    ]
    if trend:
        lines.append(
            "- 最近 3 个 cohort 的 MOB 趋势："
            + "、".join(f"{item['cohort']}={_fmt(item['rate'], rate=True)}" for item in trend)
        )
        lines.append(
            f"- 趋势变化：{_fmt_change(summary.get('trend_change'), rate=True)}"
        )
        latest = trend[-1]
        lines.append(
            f"- 最新观测：`{latest['cohort']}` @ MOB{latest['mob'] if 'mob' in latest else '?'}"
            f" = {_fmt(latest['rate'], rate=True)}"
            if "mob" in latest
            else f"- 最新观测：`{latest['cohort']}` = {_fmt(latest['rate'], rate=True)}"
        )
    else:
        lines.append("- 指定 MOB 尚无可用 cohort 观测（右删失或样本不足）。")
    lines.extend(
        [
            "",
            "> 仅展示观察到的 cohort×MOB 单元，样本低于阈值的单元需人工复核。",
            f"> {REPORT_WARNING}",
        ]
    )
    observation = (
        f"vintage ok: bucket={risk_bucket.code}, as_of={period}, max_mob={max_mob}, "
        f"trend_change={summary.get('trend_change')}, "
        f"cohorts={len(payload.get('cohorts') or [])}"
    )
    return ToolOutcome(
        tool="vintage",
        args={"bucket": risk_bucket.code, "as_of": period, "max_mob": max_mob},
        payload=payload,
        markdown="\n".join(lines),
        observation=observation,
    )


def run_rollrate(
    warehouse: CockpitWarehouse, catalog: Catalog, args: dict[str, Any]
) -> ToolOutcome:
    """Same-loan DPD band roll-rate between two adjacent MOBs."""

    bucket_code = str(args.get("bucket") or "mob3_30")
    try:
        risk_bucket = resolve_bucket(catalog, bucket_code)
    except ValueError as exc:
        raise ToolArgumentError(str(exc)) from exc
    period = _period(warehouse, args.get("as_of"))
    start_mob = _mob(args.get("mob_from") or risk_bucket.mob, field="mob_from")
    end_mob = _mob(args.get("mob_to") or start_mob, field="mob_to")
    if end_mob < start_mob:
        raise ToolArgumentError("mob_to 必须不小于 mob_from")
    dimension, value = _dimension_value(
        warehouse, args.get("dimension"), args.get("value")
    )
    try:
        payload = roll_rate_snapshot(
            warehouse, period, start_mob, end_mob, dimension, value
        )
    except ValueError as exc:
        raise ToolArgumentError(str(exc)) from exc
    payload["bucket"] = risk_bucket.to_dict()
    payload["disclaimers"] = {"ai": REPORT_WARNING}
    lines = [
        f"### 档位迁移（Roll-rate）：{risk_bucket.name} · MOB {start_mob}→{end_mob}",
        "",
        f"- 观察月末：`{period}`；样本笔数：{payload.get('n')}",
        f"- 90+ 档治愈率：{_fmt(payload.get('cure_rate_90plus'), rate=True)}；"
        f"1-30 档上迁率：{_fmt(payload.get('roll_rate_1_30'), rate=True)}",
    ]
    for row in payload.get("rows") or []:
        lines.append(
            f"- 从 `{row['from']}`（n={row['n']}）：停留 {_fmt(row.get('stay'), rate=True)}，"
            f"治愈 {_fmt(row.get('cure'), rate=True)}，"
            f"上迁 {_fmt(row.get('roll_forward'), rate=True)}"
        )
    lines.extend(
        [
            "",
            "> 同一笔贷款相邻账龄自连接口径；样本不足的档位不做推断。",
            f"> {REPORT_WARNING}",
        ]
    )
    observation = (
        f"rollrate ok: bucket={risk_bucket.code}, as_of={period}, "
        f"mobs={start_mob}->{end_mob}, n={payload.get('n')}, "
        f"cure_rate_90plus={payload.get('cure_rate_90plus')}"
    )
    return ToolOutcome(
        tool="rollrate",
        args={
            "bucket": risk_bucket.code,
            "as_of": period,
            "mob_from": start_mob,
            "mob_to": end_mob,
        },
        payload=payload,
        markdown="\n".join(lines),
        observation=observation,
    )


TOOL_RUNNERS = {
    "attribution": run_attribution,
    "vintage": run_vintage,
    "rollrate": run_rollrate,
}


def run_tool(
    tool: str,
    args: dict[str, Any],
    *,
    warehouse: CockpitWarehouse,
    catalog: Catalog,
) -> ToolOutcome:
    """Dispatch a whitelisted tool; unknown tools/args raise ``ToolArgumentError``."""

    runner = TOOL_RUNNERS.get(tool)
    if runner is None:
        raise ToolArgumentError(
            f"工具 {tool!r} 不在白名单内（可用：{', '.join(sorted(TOOL_RUNNERS))}）"
        )
    if not isinstance(args, dict):
        raise ToolArgumentError("工具参数必须是 JSON 对象")
    return runner(warehouse, catalog, args)



