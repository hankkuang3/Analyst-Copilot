"""Deterministic topic analysis and report generation for the cockpit.

The analysis is rule-based: every number comes from a read-only query, and the
text contains verifiable hypotheses plus their validation steps. No directive
or decision-ready language is produced.
"""

from __future__ import annotations

import json
import re
import time
from typing import Any, Callable, Sequence

import pandas as pd

from analyst_copilot.cockpit.alerts import alert_caliber
from analyst_copilot.cockpit.attribution import attribute
from analyst_copilot.cockpit.audit import new_run_id, record_run
from analyst_copilot.cockpit.catalog import Catalog, Metric
from analyst_copilot.cockpit.hitl import (
    blocks_conclusions,
    decision_payload,
    evaluate,
)
from analyst_copilot.cockpit.knowledge import (
    BACKTEST_QUERY,
    knowledge_block,
    metric_query,
    metric_references,
    references_for_queries,
    render_knowledge_lines,
)
from analyst_copilot.cockpit.metrics import (
    DIMENSION_COLUMNS,
    SCORE_BANDS,
    dimension_column,
    drilldown_series,
    metric_series,
    resolve_bucket,
    roll_rate_snapshot,
    safe_ratio,
    score_band_case,
    sql_filter,
    vintage_snapshot,
)
from analyst_copilot.cockpit.reports import save_report
from analyst_copilot.cockpit.warehouse import CockpitWarehouse, month_add
from analyst_copilot.config import LLMConfig, generate_narrative
from analyst_copilot.tools.report_renderer import REPORT_WARNING

SIMULATION_WARNING = (
    "【本报告全部基于虚构模拟数据（SIM-*），不包含任何真实客户信息；"
    "结果仅用于方法演示，不构成风险决策依据】"
)

#: Heading of the optional model-written section appended to a report.
LLM_SUMMARY_HEADING = "## AI 摘要与待验证猜想"
#: Mandatory disclosure that must accompany any model-written text.
AI_NARRATIVE_MARKER = (
    "【本结论由AI生成，仅供分析师参考，必须人工复核，不可直接上线】"
)
#: Deterministic caveat rewritten once a model summary is actually injected.
_STALE_LLM_CAVEAT = "报告由规则模板生成，未调用外部模型，"
_FRESH_LLM_CAVEAT = "报告由规则模板与AI摘要共同生成，"
#: Directive wording that disqualifies a model summary. It is intentionally
#: narrower than ``agent_core._UNSAFE_NARRATIVE``: that regex also flags words
#: like ``必须``/``建议`` which appear in the mandatory safety marker itself.
_UNSAFE_NARRATIVE = re.compile(
    r"建议上线|立即上线|(?<!不可)直接上线|上线策略|建议执行|执行策略|可直接执行|"
    r"应当采取|决定通过|批准申请|拒绝申请|放宽准入|收紧准入|"
    r"调高阈值|调低阈值|确定导致|证明因果"
)
SUPPORTED_SCENARIOS = ("trend", "backtest", "drilldown")
MAX_METRICS = 6
MIN_LOOKBACK = 3
MAX_LOOKBACK = 24
BACKTEST_FEATURE = "score"
DRILLDOWN_DIMENSIONS = (
    "channel",
    "segment",
    "product",
    "region",
    "customer_type",
    "new_vs_existing",
    "tenor",
    "ticket_bucket",
    "pricing_bucket",
    "score_band",
)
DEFAULT_DRILLDOWN_DIMENSIONS = ("channel", "segment", "customer_type", "score_band")
MIN_BREAKDOWN_SAMPLE = 30


class AnalysisRequestError(ValueError):
    """Raised for invalid analysis requests."""


def is_rate_metric(metric: Metric) -> bool:
    if metric.domain == "variables":
        return False
    return metric.entity in {"ratio"} or metric.unit == "%"


def month_span(start: str, end: str) -> int:
    start_year, start_month = int(start[:4]), int(start[5:7])
    end_year, end_month = int(end[:4]), int(end[5:7])
    return (end_year - start_year) * 12 + (end_month - start_month) + 1


def resolve_as_of(warehouse: CockpitWarehouse, requested: str | None) -> str:
    months = warehouse.months
    if not months:
        raise AnalysisRequestError("warehouse has no observed months")
    if requested in months:
        return str(requested)
    return months[-1]


def resolve_window(
    warehouse: CockpitWarehouse, as_of: str, lookback_months: int
) -> tuple[str, str]:
    months = warehouse.months
    if not months or as_of not in months:
        raise AnalysisRequestError(f"unknown period: {as_of}")
    lookback = int(lookback_months)
    if lookback < MIN_LOOKBACK or lookback > MAX_LOOKBACK:
        raise AnalysisRequestError(
            f"lookback_months must be between {MIN_LOOKBACK} and {MAX_LOOKBACK}"
        )
    start = month_add(as_of, -(lookback - 1))
    if start < months[0]:
        start = months[0]
    return start, as_of


def resolve_filters(request: dict[str, Any]) -> tuple[str | None, Any]:
    raw = request.get("filters") or {}
    if not isinstance(raw, dict):
        raise AnalysisRequestError("filters must be an object")
    pairs = [(key, value) for key, value in raw.items() if value not in (None, "")]
    if not pairs:
        dimension = request.get("dimension")
        value = request.get("dimension_value")
        if dimension and value not in (None, ""):
            pairs = [(dimension, value)]
    if len(pairs) > 1:
        raise AnalysisRequestError("only one filter dimension is supported")
    if not pairs:
        return None, None
    dimension, value = pairs[0]
    if dimension not in DIMENSION_COLUMNS:
        raise AnalysisRequestError(f"unknown filter dimension: {dimension}")
    return dimension, value


def resolve_group(request: dict[str, Any]) -> str | None:
    dimensions = request.get("dimensions") or []
    if isinstance(dimensions, str):
        dimensions = [dimensions]
    dimensions = [item for item in dimensions if item]
    if len(dimensions) > 1:
        raise AnalysisRequestError("only one breakdown dimension is supported")
    if not dimensions:
        return None
    if dimensions[0] not in DIMENSION_COLUMNS:
        raise AnalysisRequestError(f"unknown breakdown dimension: {dimensions[0]}")
    return dimensions[0]


def resolve_metrics(catalog: Catalog, request: dict[str, Any]) -> list[Metric]:
    codes = request.get("metrics") or ["order_pass_rate", "risk_fpd30_order_rate"]
    if isinstance(codes, str):
        codes = [codes]
    if not codes or len(codes) > MAX_METRICS:
        raise AnalysisRequestError(f"metrics must contain 1-{MAX_METRICS} codes")
    metrics: list[Metric] = []
    for code in codes:
        if not catalog.has_metric(code):
            raise AnalysisRequestError(f"unknown metric: {code}")
        metric = catalog.metric(code)
        if metric.domain == "risk" and metric.code == "migration_matrix":
            raise AnalysisRequestError("migration_matrix cannot be plotted as a trend")
        metrics.append(metric)
    return metrics


def resolve_drilldown_alert(
    catalog: Catalog, request: dict[str, Any]
) -> tuple[dict[str, Any], Metric, str]:
    """Validate the ``alert`` object carried by a drill-down request."""

    alert = request.get("alert")
    if not isinstance(alert, dict):
        raise AnalysisRequestError("drilldown 场景需要提供预警对象 alert")
    code = alert.get("metric_code")
    if not code:
        raise AnalysisRequestError("预警缺少 metric_code，无法确定下钻指标")
    if not catalog.has_metric(code):
        raise AnalysisRequestError(f"unknown metric: {code}")
    metric = catalog.metric(code)
    if metric.domain == "variables":
        raise AnalysisRequestError("变量稳定性指标不支持下钻分析")
    current_period = alert.get("current_period") or request.get("as_of")
    if not current_period:
        raise AnalysisRequestError("预警缺少 current_period，无法复算预警口径")
    return alert, metric, str(current_period)


def resolve_drilldown_dimensions(request: dict[str, Any], metric: Metric) -> list[str]:
    """Resolve and filter the horizontal drill-down dimensions for a metric."""

    raw = request.get("dimensions")
    if raw is None:
        candidates = list(DEFAULT_DRILLDOWN_DIMENSIONS)
    elif isinstance(raw, str):
        candidates = [raw]
    else:
        candidates = [str(item) for item in raw if item]
    if metric.domain == "variables" or metric.code == "recovery_rate":
        return []
    resolved: list[str] = []
    for dimension in candidates:
        if dimension not in DRILLDOWN_DIMENSIONS:
            raise AnalysisRequestError(f"unknown breakdown dimension: {dimension}")
        if dimension == "score_band" and metric.domain != "operational":
            continue
        if dimension not in resolved:
            resolved.append(dimension)
    return resolved


def summarize_series(points: Sequence[dict[str, Any]], metric: Metric) -> dict[str, Any]:
    values = [point for point in points if point.get("value") is not None]
    if not values:
        return {
            "latest_period": None,
            "latest": None,
            "baseline_period": None,
            "baseline": None,
            "change": None,
            "direction": "flat",
        }
    latest = values[-1]
    baseline_slice = values[: min(3, len(values))]
    baseline = sum(point["value"] for point in baseline_slice) / len(baseline_slice)
    latest_value = float(latest["value"])
    if is_rate_metric(metric):
        change = latest_value - baseline
    else:
        change = (latest_value - baseline) / baseline if baseline else None
    if change is None:
        direction = "flat"
    elif abs(change) < 1e-12:
        direction = "flat"
    else:
        direction = "up" if change > 0 else "down"
    return {
        "latest_period": latest["period"],
        "latest": latest_value,
        "baseline_period": baseline_slice[-1]["period"],
        "baseline": baseline,
        "change": change,
        "direction": direction,
        "is_rate": is_rate_metric(metric),
    }


DIMENSION_LABELS = {
    "product": "产品",
    "channel": "渠道",
    "segment": "客群",
    "region": "区域",
    "customer_type": "新老客（五档）",
    "new_vs_existing": "新老客",
    "tenor": "期限",
    "pricing_bucket": "定价",
    "ticket_bucket": "件均",
    "score_band": "评分分档",
}


def _sql_literal(value: Any) -> str:
    return "'" + str(value).replace("'", "''") + "'"


def _sql_where(filter_sql: str, params: Sequence[Any]) -> str:
    if not filter_sql:
        return ""
    rendered = filter_sql.replace("?", "%s")
    for param in params:
        rendered = rendered.replace("%s", _sql_literal(param), 1)
    return rendered


def metric_sql(
    catalog: Catalog,
    code: str,
    start_period: str,
    end_period: str,
    dimension: str | None,
    value: Any,
    group_by: str | None = None,
) -> str:
    """Human-readable SQL recorded in the report for reproducibility."""

    metric = catalog.metric(code)
    filter_sql, filter_params = sql_filter(dimension, value)
    where = _sql_where(filter_sql, filter_params)
    group_column = dimension_column(group_by)
    group_select = f", {group_column}" if group_column else ""
    group_clause = f", {group_column}" if group_column else ""
    if metric.domain == "operational":
        return (
            "SELECT apply_month AS period"
            f"{group_select}, COUNT(*) AS order_apply_cnt,"
            " SUM(approved) AS order_pass_cnt,"
            " SUM(disbursed) AS order_disburse_cnt,"
            " SUM(CASE WHEN disbursed = 1 THEN loan_amount ELSE 0 END) AS disburse_amount\n"
            "FROM fact_application\n"
            f"WHERE apply_month BETWEEN {_sql_literal(start_period)}"
            f" AND {_sql_literal(end_period)}{where}\n"
            f"GROUP BY apply_month{group_clause}\n"
            "ORDER BY apply_month"
        )
    if metric.domain == "risk" and code == "recovery_rate":
        return (
            "SELECT period, SUM(bad_debt_amount) AS bad_debt_amount,"
            " SUM(recovered_amount) AS recovered_amount\n"
            "FROM fact_repayment\n"
            f"WHERE period BETWEEN {_sql_literal(start_period)}"
            f" AND {_sql_literal(end_period)}{where}\n"
            "GROUP BY period\nORDER BY period"
        )
    if metric.domain == "risk":
        bucket = resolve_bucket(catalog, metric.extra.get("bucket", ""))
        latest = month_add(end_period, -bucket.mob)
        earliest = month_add(latest, -2)
        if code.endswith("_person_rate") or code.endswith("_person_cnt"):
            measure_select = (
                "COUNT(DISTINCT person_id) AS person_base,"
                " COUNT(DISTINCT CASE WHEN dpd >= "
                f"{bucket.dpd_min} THEN person_id END) AS person_cnt"
            )
        elif code.endswith("_amount_rate") or code.endswith("_amount"):
            measure_select = (
                "COALESCE(SUM(principal), 0) AS principal_base,"
                " COALESCE(SUM(CASE WHEN dpd >= "
                f"{bucket.dpd_min} THEN balance ELSE 0 END), 0) AS amount"
            )
        else:
            measure_select = (
                "COUNT(*) AS order_base,"
                " COALESCE(SUM(CASE WHEN dpd >= "
                f"{bucket.dpd_min} THEN 1 ELSE 0 END), 0) AS order_cnt"
            )
        return (
            "SELECT cohort AS period"
            f"{group_select}, {measure_select}\n"
            "FROM fact_repayment\n"
            f"WHERE mob = {bucket.mob} AND cohort BETWEEN {_sql_literal(earliest)}"
            f" AND {_sql_literal(latest)}{where}\n"
            f"GROUP BY cohort{group_clause}\nORDER BY cohort"
        )
    if metric.domain == "pricing":
        return (
            "SELECT apply_month AS period"
            f"{group_select}, COUNT(*) AS order_apply_cnt,"
            " COALESCE(SUM(preapproval_flag), 0) AS preapproval_cnt,"
            " COALESCE(SUM(CASE WHEN approved = 1 THEN 1 ELSE 0 END), 0) AS pass_cnt,"
            " COALESCE(SUM(CASE WHEN disbursed = 1 THEN 1 ELSE 0 END), 0) AS disburse_cnt,"
            " COALESCE(SUM(CASE WHEN approved = 1 THEN credit_limit ELSE 0 END), 0) AS credit_limit_total,"
            " COALESCE(SUM(cap_hit), 0) AS cap_hit_cnt,"
            " COALESCE(AVG(utilization_pre), 0) AS avg_utilization_pre,"
            " COALESCE(SUM(CASE WHEN approved = 1 THEN credit_limit / NULLIF(income, 0) ELSE 0 END), 0) AS limit_to_income_sum,"
            " COALESCE(SUM(CASE WHEN disbursed = 1 THEN pricing ELSE 0 END), 0) AS pricing_sum,"
            " COALESCE(SUM(CASE WHEN disbursed = 1 AND risk_grade = 'A' THEN pricing ELSE 0 END), 0) AS pricing_sum_a,"
            " COALESCE(SUM(CASE WHEN disbursed = 1 AND risk_grade = 'D' THEN pricing ELSE 0 END), 0) AS pricing_sum_d\n"
            "FROM fact_application\n"
            f"WHERE apply_month BETWEEN {_sql_literal(start_period)}"
            f" AND {_sql_literal(end_period)}{where}\n"
            f"GROUP BY apply_month{group_clause}\n"
            "ORDER BY apply_month"
        )
    if metric.domain == "variables":
        feature = metric.extra.get("feature", "score")
        return (
            f"SELECT {feature}, apply_month\n"
            "FROM fact_application\n"
            f"WHERE apply_month BETWEEN {_sql_literal(start_period)}"
            f" AND {_sql_literal(end_period)}{where}"
        )
    return f"-- unsupported metric domain: {metric.domain}"


def build_hypotheses(
    blocks: Sequence[dict[str, Any]], group: str | None
) -> list[str]:
    hypotheses: list[str] = []
    seen: set[str] = set()
    if group:
        label = DIMENSION_LABELS.get(group, group)
        text = (
            f"分{label}结构可能发生变化：指标整体变动可能由分{label}占比变化驱动；"
            f"验证方式：对比各{label}在基期与当期的进件占比及指标水平。"
        )
        hypotheses.append(f"假设 H1：{text}")
        seen.add(text)
    for block in blocks:
        domain = block["domain"]
        code = block["code"]
        name = block["name"]
        summary = block["summary"]
        change = summary.get("change")
        if change is None or summary.get("direction") == "flat":
            continue
        up = change > 0
        if domain == "risk":
            if up:
                text = (
                    f"{name}上行可能来自客群下移、渠道结构变化或入模变量漂移；"
                    "验证方式：维度下钻 + PSI/CSI + 账龄迁移矩阵交叉核对。"
                )
            else:
                text = (
                    f"{name}改善可能来自客群上移或贷后回收改善；"
                    "验证方式：排除最新 cohort 的右删失与口径变化后再确认。"
                )
        elif domain == "variables":
            text = (
                f"{name}超过稳定性关注区间，提示变量分布漂移或数据口径变化；"
                "验证方式：对比缺失率、分箱占比与上游数据版本。"
            )
        elif code == "recovery_rate":
            text = (
                f"{name}波动可能来自坏账认定口径、催收阶段结构或样本量变化；"
                "验证方式：按账龄与催收阶段拆分，并检查最小样本阈值。"
            )
        elif code.endswith("pass_rate"):
            text = (
                f"{name}{'上行' if up else '下行'}可能来自审批口径或客群结构变化；"
                "验证方式：核对规则版本、拒绝原因码分布与分数分布。"
            )
        elif code.endswith("disburse_rate"):
            text = (
                f"{name}{'上行' if up else '下行'}可能来自放款环节转化或额度/定价变化；"
                "验证方式：核对放款失败原因与额度分布。"
            )
        else:
            text = (
                f"{name}{'上行' if up else '下行'}可能来自进件流量或渠道结构变化；"
                "验证方式：分渠道/产品拆分进件量，并核对营销与流量记录。"
            )
        if text in seen:
            continue
        seen.add(text)
        hypotheses.append(f"假设 H{len(hypotheses) + 1}：{text}")
    if not hypotheses:
        hypotheses.append(
            "假设 H1：当前窗口内所选指标未见显著变动；验证方式：扩大窗口或补充维度拆分后再观察。"
        )
    return hypotheses


def build_caveats(group: str | None) -> list[str]:
    caveats = [
        "风险指标按放款月 cohort 观察，最新 cohort 的账龄尚未走完，存在右删失。",
        "变量稳定性指标依赖基线月选择，基线变化会改变 PSI/CSI 的绝对水平。",
        "指标间相关不代表因果关系，所有假设均需人工复核后才能使用。",
        "报告由规则模板生成，未调用外部模型，不构成风险决策依据。",
    ]
    if group:
        caveats.append(
            f"按{DIMENSION_LABELS.get(group, group)}拆分后单组样本量下降，比率类指标波动会放大。"
        )
    return caveats



def _fmt_value(block: dict[str, Any], value: float | None) -> str:
    if value is None:
        return "—"
    if block["is_rate"]:
        return f"{value * 100:.2f}%"
    if block["unit"] == "元":
        return f"{value:,.0f}"
    if block["domain"] == "variables":
        return f"{value:.4f}"
    return f"{value:,.0f}"


def _fmt_change(block: dict[str, Any], change: float | None) -> str:
    if change is None:
        return "—"
    if block["domain"] == "variables":
        return f"{change:+.4f}"
    if block["is_rate"]:
        return f"{change * 100:+.2f} pp"
    return f"{change * 100:+.1f}%"


def _evidence_number(
    block: dict[str, Any], value: Any, *, change: bool = False
) -> str:
    """Format a value for the model, matching the report when metadata exists."""

    if value is None:
        return "—"
    if "is_rate" not in block:
        return str(value)
    return _fmt_change(block, value) if change else _fmt_value(block, value)


def _llm_evidence(payload: dict[str, Any], *, limit: int = 4000) -> str:
    """Compact, deterministic digest of engine output handed to the model."""

    lines: list[str] = [
        f"场景：{payload.get('scenario_label') or payload.get('scenario')}",
        f"标题：{payload.get('title')}",
        f"观察月：{payload.get('as_of')}",
    ]
    window = payload.get("window") or {}
    if window:
        lines.append(f"窗口：{window.get('start')} ~ {window.get('end')}")
    filters = payload.get("filters") or {}
    if filters.get("dimension"):
        lines.append(f"筛选：{filters.get('dimension')} = {filters.get('value')}")

    for block in payload.get("blocks") or []:
        summary = block.get("summary") or {}
        lines.append(
            f"- 指标 {block.get('name')}（{block.get('code')}）："
            f"基线 {_evidence_number(block, summary.get('baseline'))} → "
            f"最新 {_evidence_number(block, summary.get('latest'))}，"
            f"变化 {_evidence_number(block, summary.get('change'), change=True)}，"
            f"方向 {summary.get('direction')}"
        )

    alert = payload.get("alert") or {}
    if alert:
        lines.append(
            f"- 预警指标：{alert.get('metric_name')}，"
            f"严重度 {alert.get('severity_label')}"
        )

    metric = payload.get("metric") or {}
    if metric and not payload.get("blocks"):
        summary = metric.get("summary") or {}
        lines.append(
            f"- 下钻指标：{metric.get('name')}（{metric.get('code')}），"
            f"基线 {_evidence_number(metric, summary.get('baseline'))} → "
            f"最新 {_evidence_number(metric, summary.get('latest'))}"
        )

    summary = payload.get("summary") or {}
    if summary and payload.get("scenario") == "backtest":
        lines.append(
            f"回测样本：申请 {summary.get('applications')}，"
            f"放款 {summary.get('disbursed')}，观察 {summary.get('observed')}，"
            f"FPD30 {summary.get('fpd30_cnt')}"
        )

    for key in ("top_driver", "top_contributor"):
        item = payload.get(key)
        if item:
            lines.append(f"- {key}: {json.dumps(item, ensure_ascii=False, default=str)}")

    hypotheses = payload.get("hypotheses") or []
    if hypotheses:
        lines.append("待验证猜想：")
        lines.extend(
            "- " + json.dumps(item, ensure_ascii=False, default=str)
            for item in hypotheses[:6]
        )

    caveats = payload.get("caveats") or []
    if caveats:
        lines.append("已知限制：")
        lines.extend(f"- {item}" for item in caveats[:6])
    return "\n".join(lines)[:limit]


def _insert_ai_section(markdown: str, section: str) -> str:
    """Insert ``section`` right before the report's first ``## `` heading."""

    lines = markdown.split("\n")
    for index, line in enumerate(lines):
        if line.startswith("## "):
            return "\n".join(
                [*lines[:index], section.rstrip(), "", *lines[index:]]
            )
    return markdown.rstrip() + "\n\n" + section.rstrip() + "\n"


def inject_llm_summary(
    payload: dict[str, Any],
    markdown: str,
    config: LLMConfig | None = None,
    *,
    narrative_fn: Callable[[LLMConfig, str], str | None] | None = None,
) -> str:
    """Append a model-written summary/guess section to a deterministic report.

    The model only interprets numbers the engine already produced; it never
    computes a metric, picks a caliber, or proposes launch actions. Missing
    configuration, network errors, empty replies, and directive wording all
    degrade silently to the original deterministic markdown.
    """

    if not markdown or config is None or config.provider == "none" or not config.api_key:
        return markdown
    call = narrative_fn or generate_narrative
    try:
        text = call(config, _llm_evidence(payload))
    except Exception:  # noqa: BLE001 - LLM failure must never break the report
        return markdown
    text = (text or "").strip()
    if not text or _UNSAFE_NARRATIVE.search(text):
        return markdown
    text = text.replace(_STALE_LLM_CAVEAT, _FRESH_LLM_CAVEAT)
    markdown = markdown.replace(_STALE_LLM_CAVEAT, _FRESH_LLM_CAVEAT)
    section = f"{AI_NARRATIVE_MARKER}\n\n{LLM_SUMMARY_HEADING}\n\n{text}"
    payload["llm_narrative"] = True
    return _insert_ai_section(markdown, section)


def render_trend_markdown(payload: dict[str, Any]) -> str:
    window = payload["window"]
    filters = payload["filters"]
    filter_text = (
        f"{DIMENSION_LABELS.get(filters['dimension'], filters['dimension'])} = {filters['value']}"
        if filters.get("dimension")
        else "全部样本"
    )
    group_text = (
        DIMENSION_LABELS.get(payload["group_by"], payload["group_by"])
        if payload.get("group_by")
        else "不拆分"
    )
    lines = [
        f"# 风控分析师专题报告：{payload['title']}",
        "",
        f"> {REPORT_WARNING}",
        f"> {SIMULATION_WARNING}",
        "",
        "## 一、分析任务",
        "",
        f"- 分析场景：{payload['scenario_label']}",
        f"- 观察窗口：{window['start']} ~ {window['end']}（{window['months']} 个月）",
        f"- 样本范围：{filter_text}",
        f"- 拆分维度：{group_text}",
        f"- 分析指标：{'、'.join(block['name'] for block in payload['blocks'])}",
        "",
        "## 二、指标结果与计算参数",
        "",
        "| 指标 | 口径（分子 / 分母） | 基期 | 最新 | 变化 |",
        "| --- | --- | --- | --- | --- |",
    ]
    for block in payload["blocks"]:
        metric = block["metric"]
        summary = block["summary"]
        definition = " / ".join(
            part for part in (metric.get("numerator"), metric.get("denominator")) if part
        ) or metric.get("description", "")
        lines.append(
            f"| {metric['name']} | {definition} | {_fmt_value(block, summary['baseline'])} "
            f"| {_fmt_value(block, summary['latest'])} "
            f"| {_fmt_change(block, summary['change'])} |"
        )
    lines.extend(["", "### 趋势明细", ""])
    for block in payload["blocks"]:
        lines.append(f"**{block['name']}**（{block['unit'] or '无量纲'}）")
        lines.append("")
        header = "| 期间 | 分组 | 数值 |" if payload.get("group_by") else "| 期间 | 数值 |"
        separator = "| --- | --- | --- |" if payload.get("group_by") else "| --- | --- |"
        lines.extend([header, separator])
        for row in block["series"]:
            if row.get("value") is None:
                continue
            if payload.get("group_by"):
                lines.append(
                    f"| {row['period']} | {row.get('group') or '—'} | {_fmt_value(block, row['value'])} |"
                )
            else:
                lines.append(f"| {row['period']} | {_fmt_value(block, row['value'])} |")
        lines.append("")
    lines.extend(["## 三、可验证假设与待核实事项", ""])
    lines.extend(f"- {hypothesis}" for hypothesis in payload["hypotheses"])
    lines.extend(["", "待核实事项：", ""])
    lines.extend(f"- {caveat}" for caveat in payload["caveats"])
    lines.extend(["", "## 四、执行的只读 SQL", ""])
    for query in payload["sql"]:
        lines.extend(["```sql", query, "```", ""])
    lines.extend(["## 五、知识库引用来源（检索）", ""])
    lines.extend(render_knowledge_lines(payload.get("knowledge")))
    lines.extend(
        [
            "",
            "## 六、免责声明",
            "",
            f"> {REPORT_WARNING}",
            f"> {SIMULATION_WARNING}",
            "",
        ]
    )
    return "\n".join(lines)



def run_trend_analysis(
    warehouse: CockpitWarehouse,
    catalog: Catalog,
    request: dict[str, Any],
    persist: bool = True,
    config: LLMConfig | None = None,
) -> dict[str, Any]:
    as_of = resolve_as_of(warehouse, request.get("as_of"))
    start, end = resolve_window(warehouse, as_of, request.get("lookback_months", 12))
    dimension, value = resolve_filters(request)
    group = resolve_group(request)
    metrics = resolve_metrics(catalog, request)

    blocks: list[dict[str, Any]] = []
    sql_queries: list[str] = []
    for metric in metrics:
        series = metric_series(
            warehouse, catalog, metric.code, start, end, dimension, value, group
        )
        overall = (
            metric_series(warehouse, catalog, metric.code, start, end, dimension, value, None)
            if group
            else series
        )
        summary = summarize_series(overall, metric)
        block = {
            "code": metric.code,
            "name": metric.name,
            "domain": metric.domain,
            "entity": metric.entity,
            "unit": metric.unit,
            "is_rate": is_rate_metric(metric),
            "description": metric.description,
            "numerator": metric.numerator,
            "denominator": metric.denominator,
            "higher_is_worse": metric.higher_is_worse,
            "metric": metric.to_dict(),
            "series": series,
            "summary": summary,
        }
        blocks.append(block)
        sql_queries.append(
            metric_sql(catalog, metric.code, start, end, dimension, value, group)
        )

    groups = sorted(
        {
            str(row["group"])
            for block in blocks
            for row in block["series"]
            if row.get("group") not in (None, "")
        }
    )
    title = request.get("title") or f"{'、'.join(block['name'] for block in blocks)} 趋势分析"
    payload: dict[str, Any] = {
        "scenario": "trend",
        "scenario_label": "趋势分析",
        "title": title,
        "as_of": as_of,
        "window": {
            "start": start,
            "end": end,
            "months": month_span(start, end),
        },
        "filters": {"dimension": dimension, "value": value},
        "group_by": group,
        "groups": groups,
        "blocks": blocks,
        "metrics": [
            {
                key: block[key]
                for key in (
                    "code",
                    "name",
                    "domain",
                    "unit",
                    "is_rate",
                    "series",
                    "summary",
                    "description",
                    "numerator",
                    "denominator",
                    "higher_is_worse",
                )
            }
            for block in blocks
        ],
        "sql": sql_queries,
        "hypotheses": build_hypotheses(blocks, group),
    }
    references = metric_references(metrics)
    payload["knowledge"] = knowledge_block(
        references,
        query=" / ".join(metric_query(metric) for metric in metrics),
        metrics=[metric.code for metric in metrics],
    )
    decision, checks = evaluate(
        payload, intent="trend", request=title, references=references
    )
    payload["hitl"] = decision_payload(decision, checks)
    run_id = request.get("run_id")
    if run_id:
        payload["run_id"] = run_id
    payload["caveats"] = build_caveats(group)
    if blocks_conclusions(decision.status):
        payload["markdown"] = _render_hitl_pause_markdown(payload, decision)
        payload["report"] = None
        return payload
    markdown = inject_llm_summary(payload, render_trend_markdown(payload), config)
    payload["markdown"] = markdown
    record = None
    if persist:
        metadata: dict[str, Any] = {
            "metrics": [metric.code for metric in metrics],
            "window": payload["window"],
            "knowledge_citations": payload["knowledge"]["count"],
            "hitl_status": decision.status,
            "origin": str(request.get("origin") or "analysis"),
        }
        if run_id:
            metadata["run_id"] = run_id
        record = save_report(
            title,
            markdown,
            scenario="trend",
            as_of=as_of,
            filters=payload["filters"],
            metadata=metadata,
        )
        payload["report"] = record
    else:
        payload["report"] = None
    return payload



DEFAULT_THRESHOLDS = (560, 580, 600, 620, 640, 660, 680, 700)
MIN_THRESHOLD = 300
MAX_THRESHOLD = 950


def _backtest_sql(dimension: str | None) -> str:
    condition = ""
    if dimension:
        condition = f" AND a.{DIMENSION_COLUMNS[dimension]} = ?"
    return (
        "SELECT a.application_id, a.apply_month, a.score, a.disbursed, a.loan_amount,\n"
        "       r.dpd AS fpd_dpd, r.balance AS fpd_balance\n"
        "FROM fact_application AS a\n"
        "LEFT JOIN fact_repayment AS r\n"
        "  ON a.application_id = r.application_id AND r.mob = 1\n"
        "WHERE a.apply_month BETWEEN ? AND ?"
        + condition
    )


def _rule_metrics(
    frame: pd.DataFrame, total_applications: int
) -> dict[str, Any]:
    applications = int(len(frame))
    disbursed = frame[frame["disbursed"] == 1]
    observed = disbursed[disbursed["fpd_dpd"].notna()]
    fpd30 = observed[observed["fpd_dpd"] >= 30]
    fpd0 = observed[observed["fpd_dpd"] >= 1]
    observed_cnt = int(len(observed))
    return {
        "applications": applications,
        "pass_rate": safe_ratio(applications, total_applications),
        "disbursed_cnt": int(len(disbursed)),
        "observed_cnt": observed_cnt,
        "fpd0_cnt": int(len(fpd0)),
        "fpd0_rate": safe_ratio(len(fpd0), observed_cnt),
        "fpd30_cnt": int(len(fpd30)),
        "fpd30_rate": safe_ratio(len(fpd30), observed_cnt),
        "fpd30_amount": float(fpd30["fpd_balance"].sum()) if observed_cnt else 0.0,
        "avg_score": float(frame["score"].mean()) if applications else None,
        "small_sample": observed_cnt < 100,
    }


def run_backtest_analysis(
    warehouse: CockpitWarehouse,
    catalog: Catalog,
    request: dict[str, Any],
    persist: bool = True,
    config: LLMConfig | None = None,
) -> dict[str, Any]:
    as_of = resolve_as_of(warehouse, request.get("as_of"))
    start, end = resolve_window(warehouse, as_of, request.get("lookback_months", 12))
    dimension, value = resolve_filters(request)
    raw_thresholds = request.get("thresholds") or list(DEFAULT_THRESHOLDS)
    if isinstance(raw_thresholds, (int, float)):
        raw_thresholds = [raw_thresholds]
    thresholds: list[int] = []
    for item in raw_thresholds:
        try:
            threshold = int(item)
        except (TypeError, ValueError) as exc:
            raise AnalysisRequestError("thresholds must be integers") from exc
        if threshold < MIN_THRESHOLD or threshold > MAX_THRESHOLD:
            raise AnalysisRequestError(
                f"score threshold must be between {MIN_THRESHOLD} and {MAX_THRESHOLD}"
            )
        thresholds.append(threshold)
    thresholds = sorted(set(thresholds))
    if not thresholds or len(thresholds) > 12:
        raise AnalysisRequestError("thresholds must contain 1-12 values")

    params: list[Any] = [start, end]
    if dimension:
        params.append(value)
    frame = warehouse.query_df(_backtest_sql(dimension), params)
    total_applications = int(len(frame))

    current = frame[frame["disbursed"] == 1]
    current_metrics = _rule_metrics(current, total_applications)
    table: list[dict[str, Any]] = [
        {
            "rule": "current_policy",
            "threshold": None,
            "label": "现行放款样本（参考）",
            **current_metrics,
        }
    ]
    for threshold in thresholds:
        passed = frame[frame["score"] >= threshold]
        table.append(
            {
                "rule": f"score >= {threshold}",
                "threshold": threshold,
                "label": f"评分 ≥ {threshold}",
                **_rule_metrics(passed, total_applications),
            }
        )

    hypotheses = [
        "假设 H1：评分阈值提高与 FPD30 下降存在相关性；验证方式：逐档观察通过率、观察样本量与 FPD30 的边际变化。",
        "假设 H2：历史已放款样本存在选择偏差，无法代表阈值变化后的新客群；验证方式：补充被拒样本的模拟表现或做拒绝推断。",
        "假设 H3：分数分布漂移月份会放大阈值敏感性；验证方式：分月对比阈值通过率与 PSI。",
    ]
    if dimension:
        hypotheses.append(
            f"假设 H4：阈值效果在{DIMENSION_LABELS.get(dimension, dimension)}之间存在差异；"
            "验证方式：分维度重复回测并检查样本量。"
        )
    caveats = [
        "回测仅使用历史已放款样本的观察结果，未模拟审批拒绝样本的假设表现，存在选择偏差。",
        "规则回测假设评分达标即通过审批，未模拟额度、定价与放款环节流失。",
        "最新放款 cohort 的首期表现可能尚未完全暴露，FPD30 存在右删失。",
        "观察样本量低于 100 的档位标注为小样本，比率波动较大。",
        "本报告不提供阈值推荐或决策结论，需人工复核。",
    ]
    title = request.get("title") or "准入规则回测（评分阈值扫描）"
    sql_query = _backtest_sql(dimension)
    payload: dict[str, Any] = {
        "scenario": "backtest",
        "scenario_label": "规则回测",
        "title": title,
        "as_of": as_of,
        "window": {
            "start": start,
            "end": end,
            "months": month_span(start, end),
        },
        "filters": {"dimension": dimension, "value": value},
        "feature": BACKTEST_FEATURE,
        "operator": ">=",
        "thresholds": thresholds,
        "summary": {
            "applications": total_applications,
            "disbursed": current_metrics["disbursed_cnt"],
            "observed": current_metrics["observed_cnt"],
            "fpd30_cnt": current_metrics["fpd30_cnt"],
        },
        "table": table,
        "hypotheses": hypotheses,
        "caveats": caveats,
        "sql": [sql_query],
    }
    references = references_for_queries([BACKTEST_QUERY])
    payload["knowledge"] = knowledge_block(references, query=BACKTEST_QUERY)
    decision, checks = evaluate(
        payload, intent="backtest", request=title, references=references
    )
    payload["hitl"] = decision_payload(decision, checks)
    run_id = request.get("run_id")
    if run_id:
        payload["run_id"] = run_id
    if blocks_conclusions(decision.status):
        payload["markdown"] = _render_hitl_pause_markdown(payload, decision)
        payload["report"] = None
        return payload
    markdown = inject_llm_summary(payload, render_backtest_markdown(payload), config)
    payload["markdown"] = markdown
    if persist:
        metadata: dict[str, Any] = {
            "thresholds": thresholds,
            "window": payload["window"],
            "knowledge_citations": payload["knowledge"]["count"],
            "hitl_status": decision.status,
            "origin": str(request.get("origin") or "analysis"),
        }
        if run_id:
            metadata["run_id"] = run_id
        payload["report"] = save_report(
            title,
            markdown,
            scenario="backtest",
            as_of=as_of,
            filters=payload["filters"],
            metadata=metadata,
        )
    else:
        payload["report"] = None
    return payload



def _fmt_ratio(value: float | None) -> str:
    return "—" if value is None else f"{value * 100:.2f}%"


def render_backtest_markdown(payload: dict[str, Any]) -> str:
    filters = payload["filters"]
    filter_text = (
        f"{DIMENSION_LABELS.get(filters['dimension'], filters['dimension'])} = {filters['value']}"
        if filters.get("dimension")
        else "全部样本"
    )
    lines = [
        f"# 风控分析师专题报告：{payload['title']}",
        "",
        f"> {REPORT_WARNING}",
        f"> {SIMULATION_WARNING}",
        "",
        "## 一、分析任务",
        "",
        f"- 分析场景：{payload['scenario_label']}",
        f"- 观察窗口：{payload['window']['start']} ~ {payload['window']['end']}"
        f"（{payload['window']['months']} 个月）",
        f"- 样本范围：{filter_text}",
        f"- 规则形式：{payload['feature']} {payload['operator']} 阈值",
        f"- 扫描阈值：{'、'.join(str(item) for item in payload['thresholds'])}",
        "",
        "## 二、指标结果与计算参数",
        "",
        "| 规则 | 申请数 | 申请口径占比 | 放款数 | 观察样本 | FPD0+ | FPD30+ | FPD30+ 未还金额 |",
        "| --- | --- | --- | --- | --- | --- | --- | --- |",
    ]
    for row in payload["table"]:
        marker = " *" if row.get("small_sample") else ""
        lines.append(
            f"| {row['label']} | {row['applications']:,} | {_fmt_ratio(row['pass_rate'])} "
            f"| {row['disbursed_cnt']:,} | {row['observed_cnt']:,}{marker} "
            f"| {_fmt_ratio(row['fpd0_rate'])} | {_fmt_ratio(row['fpd30_rate'])} "
            f"| {row['fpd30_amount']:,.0f} 元 |"
        )
    lines.extend(
        [
            "",
            "说明：`*` 表示观察样本量低于 100，比率波动较大；当前行为历史放款样本的参考表现，"
            "不是规则上线后的实测结果。",
            "",
            "## 三、可验证假设与待核实事项",
            "",
        ]
    )
    lines.extend(f"- {hypothesis}" for hypothesis in payload["hypotheses"])
    lines.extend(["", "待核实事项：", ""])
    lines.extend(f"- {caveat}" for caveat in payload["caveats"])
    lines.extend(["", "## 四、执行的只读 SQL", ""])
    for query in payload["sql"]:
        lines.extend(["```sql", query, "```", ""])
    lines.extend(["## 五、知识库引用来源（检索）", ""])
    lines.extend(render_knowledge_lines(payload.get("knowledge")))
    lines.extend(
        [
            "",
            "## 六、免责声明",
            "",
            f"> {REPORT_WARNING}",
            f"> {SIMULATION_WARNING}",
            "",
        ]
    )
    return "\n".join(lines)


def _drilldown_block(metric: Metric) -> dict[str, Any]:
    """Metric metadata formatted for the shared table helpers."""

    return {
        "code": metric.code,
        "name": metric.name,
        "domain": metric.domain,
        "entity": metric.entity,
        "unit": metric.unit,
        "is_rate": is_rate_metric(metric),
        "description": metric.description,
        "numerator": metric.numerator,
        "denominator": metric.denominator,
        "higher_is_worse": metric.higher_is_worse,
        "metric": metric.to_dict(),
    }


def _baseline_periods(caliber: dict[str, Any]) -> list[str]:
    """Expand the alert's ``"2026-08~2026-10"`` label into its 3 periods."""

    start, _sep, end = str(caliber["previous_period"]).partition("~")
    if not end:
        return [start]
    return [month_add(start, offset) for offset in range(month_span(start, end))]


def _breakdown_rows(
    rows: Sequence[dict[str, Any]],
    current_period: str,
    baseline_periods: Sequence[str],
    metric: Metric,
) -> list[dict[str, Any]]:
    """Compare each group's current-period value with the alert baseline."""

    grouped: dict[str, dict[str, dict[str, Any]]] = {}
    for row in rows:
        group = row.get("group")
        if group in (None, ""):
            continue
        grouped.setdefault(str(group), {})[row["period"]] = row

    table: list[dict[str, Any]] = []
    for group, series in grouped.items():
        current_row = series.get(current_period)
        if not current_row or current_row.get("value") is None:
            continue
        baseline_values = [
            series[period]["value"]
            for period in baseline_periods
            if period in series and series[period].get("value") is not None
        ]
        if not baseline_values:
            continue
        baseline = sum(baseline_values) / len(baseline_values)
        current = float(current_row["value"])
        if is_rate_metric(metric):
            change = current - baseline
        elif baseline:
            change = (current - baseline) / abs(baseline)
        else:
            change = None
        base = current_row.get("base")
        table.append(
            {
                "group": group,
                "current": current,
                "baseline": baseline,
                "change": change,
                "base": int(base) if base is not None else None,
            }
        )
    table.sort(key=lambda item: (item["change"] is None, -abs(item["change"] or 0.0)))
    return table


def _is_adverse(metric: Metric, change: float | None) -> bool:
    if change is None:
        return False
    return change > 0 if metric.higher_is_worse else change < 0


def _driver_note(
    label: str, rows: Sequence[dict[str, Any]], metric: Metric
) -> dict[str, Any] | None:
    """Pick the group that contributes the largest adverse move."""

    candidates = [row for row in rows if row["change"] is not None]
    if not candidates:
        return None
    reliable = [
        row
        for row in candidates
        if row["base"] is None or row["base"] >= MIN_BREAKDOWN_SAMPLE
    ]
    pool = reliable or candidates
    worsening = [row for row in pool if _is_adverse(metric, row["change"])]
    ranked = worsening or pool
    top = max(ranked, key=lambda row: abs(row["change"] or 0.0))
    return {
        "dimension": label,
        "group": top["group"],
        "current": top["current"],
        "baseline": top["baseline"],
        "change": top["change"],
        "base": top["base"],
        "is_worse": _is_adverse(metric, top["change"]),
        "reliable": top["base"] is None or top["base"] >= MIN_BREAKDOWN_SAMPLE,
    }

def _attribution_inputs(
    rows: Sequence[dict[str, Any]],
    current_period: str,
    baseline_periods: Sequence[str],
    metric: Metric,
) -> list[dict[str, Any]]:
    """Per-group current/baseline values with shift-share denominators.

    Rates use a pooled 3-month baseline (Σ numerator / Σ denominator), which is
    the only baseline for which the mix/rate split is exact. Levels keep the
    alert's simple 3-month mean so the decomposition matches the alert change.
    """

    grouped: dict[str, dict[str, dict[str, Any]]] = {}
    for row in rows:
        group = row.get("group")
        if group in (None, ""):
            continue
        grouped.setdefault(str(group), {})[row["period"]] = row

    rate_metric = is_rate_metric(metric)
    inputs: list[dict[str, Any]] = []
    for group, series in grouped.items():
        current_row = series.get(current_period)
        if not current_row or current_row.get("value") is None:
            continue
        baseline_rows = [
            series[period]
            for period in baseline_periods
            if period in series and series[period].get("value") is not None
        ]
        if not baseline_rows:
            continue
        current = float(current_row["value"])
        if rate_metric:
            pooled_base = sum(float(row.get("weight") or 0.0) for row in baseline_rows)
            if pooled_base <= 0:
                continue
            pooled_num = sum(
                float(row["value"]) * float(row.get("weight") or 0.0)
                for row in baseline_rows
            )
            inputs.append(
                {
                    "group": group,
                    "current": current,
                    "baseline": pooled_num / pooled_base,
                    "current_weight": float(current_row.get("weight") or 0.0),
                    "baseline_weight": pooled_base,
                }
            )
        else:
            inputs.append(
                {
                    "group": group,
                    "current": current,
                    "baseline": sum(float(row["value"]) for row in baseline_rows)
                    / len(baseline_rows),
                    "current_weight": None,
                    "baseline_weight": None,
                }
            )
    return inputs


def _attribution_block(
    dimension: str,
    label: str,
    rows: Sequence[dict[str, Any]],
    current_period: str,
    baseline_periods: Sequence[str],
    metric: Metric,
    caliber_change: float | None,
) -> dict[str, Any]:
    """Shift-share (rates) or additive (levels) attribution for one dimension."""

    rate_metric = is_rate_metric(metric)
    block = attribute(
        _attribution_inputs(rows, current_period, baseline_periods, metric),
        rate=rate_metric,
        total_change=caliber_change if rate_metric else None,
    )
    block["dimension"] = dimension
    block["label"] = label
    block["metric_code"] = metric.code
    block["metric_name"] = metric.name
    block["unit"] = metric.unit
    return block




def build_attribution_view(
    warehouse: CockpitWarehouse,
    catalog: Catalog,
    metric_code: str,
    as_of: str,
    current_period: str,
    breakdown: str,
    dimension: str | None = None,
    value: Any = None,
) -> dict[str, Any]:
    """Standalone attribution view: one metric x one dimension.

    Reuses the alert caliber so the decomposition total matches the alert's
    headline change instead of a hand-picked baseline.
    """

    if not catalog.has_metric(metric_code):
        raise AnalysisRequestError(f"unknown metric: {metric_code}")
    caliber = alert_caliber(
        warehouse, catalog, metric_code, as_of, current_period, dimension, value
    )
    if caliber is None:
        raise AnalysisRequestError(
            "该指标在该期间缺少可复算的预警口径（需当期前 3 个月），无法归因"
        )
    metric = catalog.metric(metric_code)
    if metric.domain == "variables" or metric_code == "recovery_rate":
        raise AnalysisRequestError("该指标不支持维度归因")
    if breakdown not in DRILLDOWN_DIMENSIONS:
        raise AnalysisRequestError(f"unknown breakdown dimension: {breakdown}")
    if breakdown == "score_band" and metric.domain != "operational":
        raise AnalysisRequestError("score_band 仅支持运营类指标")
    baseline_periods = _baseline_periods(caliber)
    start = min(baseline_periods[0], current_period)
    series = drilldown_series(
        warehouse,
        catalog,
        metric_code,
        start,
        current_period,
        dimension,
        value,
        breakdown,
    )
    label = DIMENSION_LABELS.get(breakdown, breakdown)
    return {
        "metric_code": metric_code,
        "metric_name": metric.name,
        "is_rate": is_rate_metric(metric),
        "unit": metric.unit,
        "as_of": as_of,
        "current_period": current_period,
        "baseline_periods": baseline_periods,
        "caliber": caliber,
        "breakdown": breakdown,
        "label": label,
        "filters": {"dimension": dimension, "value": value},
        "rows": _breakdown_rows(series, current_period, baseline_periods, metric),
        "attribution": _attribution_block(
            breakdown,
            label,
            series,
            current_period,
            baseline_periods,
            metric,
            caliber.get("change"),
        ),
        "sql": _breakdown_sql(
            catalog,
            metric_code,
            start,
            current_period,
            dimension,
            value,
            breakdown,
        ),
    }
def _breakdown_sql(



    catalog: Catalog,
    code: str,
    start_period: str,
    end_period: str,
    dimension: str | None,
    value: Any,
    breakdown: str,
) -> str:
    """Render reproducible SQL for a breakdown (score band needs a CASE)."""

    if breakdown != "score_band":
        return metric_sql(
            catalog, code, start_period, end_period, dimension, value, breakdown
        )
    filter_sql, filter_params = sql_filter(dimension, value)
    where = _sql_where(filter_sql, filter_params)
    band_expr = score_band_case()
    return (
        f"SELECT apply_month AS period, {band_expr} AS group_value,\n"
        "       COUNT(*) AS order_apply_cnt,\n"
        "       COALESCE(SUM(approved), 0) AS order_pass_cnt,\n"
        "       COALESCE(SUM(disbursed), 0) AS order_disburse_cnt,\n"
        "       COALESCE(SUM(CASE WHEN disbursed = 1 THEN loan_amount ELSE 0 END), 0) AS disburse_amount\n"
        "FROM fact_application\n"
        f"WHERE apply_month BETWEEN {_sql_literal(start_period)} AND {_sql_literal(end_period)}{where}\n"
        f"GROUP BY apply_month, {band_expr}\nORDER BY apply_month"
    )


def _render_longitudinal(
    payload: dict[str, Any], block: dict[str, Any], caliber: dict[str, Any]
) -> list[str]:
    """Rolling-3-month change for every period in the window."""

    values = [row for row in payload["trend"] if row.get("value") is not None]
    threshold = float(caliber.get("threshold") or 0.0)
    lines = [
        "逐期对比其前 3 个月均值，用于判断当期变动是单月冲击还是持续趋势（预警当期已标注）。",
        "",
        "| 期间 | 数值 | 前3月均值 | 滚动变化 | 判定 |",
        "| --- | --- | --- | --- | --- |",
    ]
    if len(values) <= 3:
        lines.append("窗口内有效月份不足 4 期，暂无法计算滚动变化。")
        return lines
    for index in range(3, len(values)):
        row = values[index]
        baseline_slice = values[index - 3 : index]
        baseline = sum(item["value"] for item in baseline_slice) / len(baseline_slice)
        current = float(row["value"])
        if block["is_rate"]:
            change = current - baseline
        elif baseline:
            change = (current - baseline) / abs(baseline)
        else:
            change = None
        magnitude = abs(change) if change is not None else 0.0
        verdict = "预警级波动" if magnitude >= threshold else "正常波动"
        marker = "（预警当期）" if row["period"] == caliber["current_period"] else ""
        lines.append(
            f"| {row['period']}{marker} | {_fmt_value(block, current)} "
            f"| {_fmt_value(block, baseline)} | {_fmt_change(block, change)} | {verdict} |"
        )
    return lines


def run_drilldown_analysis(
    warehouse: CockpitWarehouse,
    catalog: Catalog,
    request: dict[str, Any],
    persist: bool = True,
    config: LLMConfig | None = None,
) -> dict[str, Any]:
    """Conclusion-first drill-down that reuses the alert's exact baseline."""

    as_of = resolve_as_of(warehouse, request.get("as_of"))
    start, end = resolve_window(warehouse, as_of, request.get("lookback_months", 12))
    dimension, value = resolve_filters(request)
    alert, metric, current_period = resolve_drilldown_alert(catalog, request)
    if current_period not in warehouse.months:
        raise AnalysisRequestError(f"unknown alert period: {current_period}")
    caliber = alert_caliber(
        warehouse, catalog, metric.code, as_of, current_period, dimension, value
    )
    if caliber is None:
        raise AnalysisRequestError(
            "该预警缺少足够的历史数据以复算预警口径（需当期前 3 个月），无法下钻"
        )

    baseline_periods = _baseline_periods(caliber)
    if baseline_periods and baseline_periods[0] < start:
        start = max(baseline_periods[0], warehouse.months[0])
        if start > end:
            start = end

    block = _drilldown_block(metric)
    trend = [
        {"period": row["period"], "value": row.get("value")}
        for row in metric_series(
            warehouse, catalog, metric.code, start, end, dimension, value, None
        )
        if row.get("value") is not None
    ]

    breakdowns: list[dict[str, Any]] = []
    for breakdown in resolve_drilldown_dimensions(request, metric):
        series = drilldown_series(
            warehouse, catalog, metric.code, start, end, dimension, value, breakdown
        )
        rows = _breakdown_rows(series, current_period, baseline_periods, metric)
        label = DIMENSION_LABELS.get(breakdown, breakdown)
        breakdowns.append(
            {
                "dimension": breakdown,
                "label": label,
                "rows": rows,
                "driver": _driver_note(label, rows, metric),
                "attribution": _attribution_block(
                    breakdown,
                    label,
                    series,
                    current_period,
                    baseline_periods,
                    metric,
                    caliber.get("change"),
                ),
            }
        )
    drivers = [
        item["driver"]
        for item in breakdowns
        if item["driver"] and item["driver"]["is_worse"]
    ]
    top_driver = (
        max(drivers, key=lambda item: abs(item["change"] or 0.0)) if drivers else None
    )
    # ``top_driver`` ranks by |pp change| (largest within-group move), while the
    # shift-share table ranks by |contribution| (who actually moved the total).
    # They can point at different groups when a small group swings hard, so the
    # narrative keeps both and labels each explicitly.
    contributors: list[dict[str, Any]] = []
    for item in breakdowns:
        top = (item.get("attribution") or {}).get("top")
        if not top:
            continue
        contributors.append(
            {
                **top,
                "dimension": item["dimension"],
                "dimension_label": item["label"],
            }
        )
    top_contributor = (
        max(contributors, key=lambda item: abs(item.get("contribution") or 0.0))
        if contributors
        else None
    )

    vintage: dict[str, Any] | None = None
    roll_rate: dict[str, Any] | None = None
    bucket_code = metric.extra.get("bucket")
    if bucket_code:
        bucket = resolve_bucket(catalog, bucket_code)
        vintage = vintage_snapshot(
            warehouse,
            as_of,
            dpd_min=bucket.dpd_min,
            max_mob=12,
            dimension=dimension,
            value=value,
        )
        roll_rate = roll_rate_snapshot(
            warehouse,
            as_of,
            mob_from=bucket.mob,
            mob_to=bucket.mob,
            dimension=dimension,
            value=value,
        )

    title = request.get("title") or f"{metric.name} 预警下钻分析（{current_period}）"
    caveats = build_caveats(None) + [
        "下钻结论仅描述各分组相对预警基线的变化幅度，未做因果推断。",
        f"评分分档按 score 固定区间切分（{'、'.join(SCORE_BANDS)}），各档样本量差异较大。",
        f"横向归因优先采用当期样本 ≥{MIN_BREAKDOWN_SAMPLE} 的分组，样本不足时退回全部可用分组。",
        "归因采用 shift-share（Bennet）分解，结构效应与表现效应相加即为分组可解释变化；"
        "单侧缺失分组不插补，差额计入残差。",
        "Vintage 仅展示已观察到的 cohort×MOB 单元格，样本不足的单元格标记为不可靠，不做补值。",
    ]
    payload: dict[str, Any] = {
        "scenario": "drilldown",
        "scenario_label": "预警下钻分析",
        "title": title,
        "as_of": as_of,
        "window": {"start": start, "end": end, "months": month_span(start, end)},
        "filters": {"dimension": dimension, "value": value},
        "alert": {
            "code": alert.get("code"),
            "metric_code": metric.code,
            "metric_name": metric.name,
            "severity": alert.get("severity"),
            "severity_label": alert.get("severity_label"),
        },
        "caliber": caliber,
        "metric": block,
        "trend": trend,
        "baseline_periods": baseline_periods,
        "breakdowns": breakdowns,
        "attribution": {
            item["dimension"]: item["attribution"] for item in breakdowns
        },
        "vintage": vintage,
        "roll_rate": roll_rate,
        "top_driver": top_driver,
        "top_contributor": top_contributor,
        "sql": [
            metric_sql(catalog, metric.code, start, end, dimension, value, None),
            *[
                _breakdown_sql(
                    catalog, metric.code, start, end, dimension, value, item["dimension"]
                )
                for item in breakdowns
            ],
            *([vintage["sql"]] if vintage else []),
            *([roll_rate["sql"]] if roll_rate else []),
        ],
        "caveats": caveats,
    }
    references = metric_references([metric])
    payload["knowledge"] = knowledge_block(
        references, query=metric_query(metric), metrics=[metric.code]
    )
    decision, checks = evaluate(
        payload, intent="drilldown", request=title, references=references
    )
    payload["hitl"] = decision_payload(decision, checks)
    run_id = request.get("run_id")
    if run_id:
        payload["run_id"] = run_id
    if blocks_conclusions(decision.status):
        payload["markdown"] = _render_hitl_pause_markdown(payload, decision)
        payload["report"] = None
        return payload
    markdown = inject_llm_summary(payload, render_drilldown_markdown(payload), config)
    payload["markdown"] = markdown
    if persist:
        metadata: dict[str, Any] = {
            "metric": metric.code,
            "metrics": [metric.code],
            "current_period": current_period,
            "dimensions": [item["dimension"] for item in breakdowns],
            "knowledge_citations": payload["knowledge"]["count"],
            "hitl_status": decision.status,
            "origin": str(request.get("origin") or "analysis"),
        }
        if run_id:
            metadata["run_id"] = run_id
        payload["report"] = save_report(
            title,
            markdown,
            scenario="drilldown",
            as_of=as_of,
            filters=payload["filters"],
            metadata=metadata,
        )
    else:
        payload["report"] = None
    return payload


CN_NUMBERS = (
    "零",
    "一",
    "二",
    "三",
    "四",
    "五",
    "六",
    "七",
    "八",
    "九",
    "十",
    "十一",
    "十二",
)


def _cn(number: int) -> str:
    return CN_NUMBERS[number] if 0 <= number < len(CN_NUMBERS) else str(number)


def _fmt_effect(block: dict[str, Any], value: float | None) -> str:
    """Format an attribution effect (pp for rates, absolute units otherwise)."""

    if value is None:
        return "—"
    if block["is_rate"]:
        return f"{value * 100:+.2f} pp"
    if block["unit"] == "元":
        return f"{value:+,.0f} 元"
    return f"{value:+,.0f}"


def _fmt_share(value: float | None) -> str:
    return "—" if value is None else f"{value * 100:.1f}%"


#: Chinese labels for the shift-share ``driver`` classification.
_DRIVER_LABELS = {
    "mix": "结构（分组占比）",
    "rate": "表现（组内水平）",
    "mixed": "结构+表现",
    "volume": "量级",
}


def _fmt_group_change(block: dict[str, Any], change: float | None) -> str:
    """Group-level change: pp for rates, absolute units for levels/volumes."""

    if block["is_rate"]:
        return _fmt_change(block, change)
    return _fmt_effect(block, change)


def _render_attribution(
    payload: dict[str, Any], block: dict[str, Any], start: int
) -> tuple[list[str], int]:
    """Section: shift-share / additive attribution per breakdown dimension."""

    items = [item for item in payload["breakdowns"] if item.get("attribution")]
    lines = [f"## {_cn(start)}、横向归因（结构 vs 表现）", ""]
    if not items:
        lines.extend(["该指标暂无可用于归因的分组，结论仅基于时间序列。", ""])
        return lines, start + 1
    lines.append(
        "对每个分组维度，把预警口径的总变化拆成「结构效应（分组占比变化）」与"
        "「表现效应（组内水平变化）」；两者相加为分组可解释变化，差额为未解释残差。"
    )
    lines.append("")
    for index, item in enumerate(items, start=1):
        attribution = item["attribution"]
        lines.extend([f"### {_cn(start)}.{index} 按{item['label']}", ""])
        rows = attribution.get("rows") or []
        if not rows:
            lines.extend(["该维度缺少可匹配的两期分组，未做归因分解。", ""])
            continue
        if attribution["mode"] == "rate":
            lines.append(
                f"- 预警口径变化 **{_fmt_effect(block, attribution['total_change'])}** = "
                f"结构效应 {_fmt_effect(block, attribution['mix_effect'])} + "
                f"表现效应 {_fmt_effect(block, attribution['rate_effect'])} + "
                f"未解释残差 {_fmt_effect(block, attribution['residual'])}；"
                f"基线覆盖 {_fmt_share(attribution['coverage'])}。"
            )
            lines.extend(
                [
                    "",
                    "| 分组 | 当期 | 基线 | 当期占比 | 总贡献 | 结构效应 | 表现效应 | 贡献占比 | 主导 |",
                    "| --- | --- | --- | --- | --- | --- | --- | --- | --- |",
                ]
            )
            for row in rows:
                lines.append(
                    f"| {row['group']} | {_fmt_value(block, row['current'])} "
                    f"| {_fmt_value(block, row['baseline'])} "
                    f"| {_fmt_share(row.get('current_weight'))} "
                    f"| {_fmt_effect(block, row['contribution'])} "
                    f"| {_fmt_effect(block, row['mix_effect'])} "
                    f"| {_fmt_effect(block, row['rate_effect'])} "
                    f"| {_fmt_share(row['share'])} | {row['driver']} |"
                )
        else:
            lines.append(
                f"- 净变化 **{_fmt_effect(block, attribution['total_change'])}**，"
                f"各分组增量合计 {_fmt_effect(block, attribution['explained'])}，"
                f"未解释残差 {_fmt_effect(block, attribution['residual'])}。"
            )
            lines.extend(
                [
                    "",
                    "| 分组 | 当期 | 基线 | 增量 | 占比 |",
                    "| --- | --- | --- | --- | --- |",
                ]
            )
            for row in rows:
                lines.append(
                    f"| {row['group']} | {_fmt_value(block, row['current'])} "
                    f"| {_fmt_value(block, row['baseline'])} "
                    f"| {_fmt_effect(block, row['contribution'])} "
                    f"| {_fmt_share(row['share'])} |"
                )
        worst = attribution.get("top")
        if worst:
            lines.extend(
                [
                    "",
                    f"> 贡献最大的分组：`{worst['group']}`"
                    f"（{_fmt_effect(block, worst['contribution'])}，主导因素 {worst['driver']}）。",
                ]
            )
        if attribution.get("low_coverage"):
            lines.append("")
            lines.append(
                "> 注意：可匹配分组的基线覆盖不足 90%，残差偏大，归因结论需人工复核。"
            )
        lines.append("")
    return lines, start + 1



def _render_vintage(
    block: dict[str, Any], vintage: dict[str, Any], start: int
) -> list[str]:
    """Section: cohort x MOB vintage table for the alert's risk bucket.

    Amount-rate metrics (``*_amount_rate``) render the amount caliber
    (逾期未还本金 / 放款本金) so the drill-down matches the alert; all other
    risk metrics keep the order-count caliber (逾期笔数 / 放款笔数).
    """

    grid = vintage["summary"]["matrix"]
    amount = str(block.get("code", "")).endswith("_amount_rate")
    rates_key = "amount_rates" if amount else "rates"
    bases_key = "principal_bases" if amount else "bases"
    mobs = [mob for mob in grid["mobs"] if mob <= 6]
    cohorts = grid["cohorts"][-8:]
    position = {mob: index for index, mob in enumerate(grid["mobs"])}
    row_index = {cohort: index for index, cohort in enumerate(grid["cohorts"])}
    if amount:
        title = (
            f"Vintage 账龄曲线（金额口径，逾期未还本金 / 放款本金 · "
            f"DPD ≥ {vintage['dpd_min']} 天）"
        )
        intro = (
            "按放款月（cohort）追踪同一批贷款在各 MOB 月末的金额逾期率"
            "（逾期未还本金 / 放款本金）；空白表示尚未观察到，样本不足的 cohort 不做补值。"
        )
        sample_header = "放款本金(元)"
    else:
        title = f"Vintage 账龄曲线（DPD ≥ {vintage['dpd_min']} 天）"
        intro = (
            "按放款月（cohort）追踪同一批贷款在各 MOB 月末的逾期率；"
            "空白表示尚未观察到，样本不足的 cohort 不做补值。"
        )
        sample_header = "样本"
    lines = [
        f"## {_cn(start)}、{title}",
        "",
        intro,
        "",
        f"| cohort | {sample_header} | "
        + " | ".join(f"MOB{mob}" for mob in mobs)
        + " |",
        "| --- | --- | " + " | ".join("---" for _ in mobs) + " |",
    ]
    for cohort in cohorts:
        index = row_index[cohort]
        column = grid[bases_key][index]
        if amount:
            base_text = f"{(max(column) if column else 0.0):,.0f}"
        else:
            base_text = f"{(max(column) if column else 0):,}"
        cells = []
        for mob in mobs:
            value = grid[rates_key][index][position[mob]]
            cells.append("—" if value is None else f"{value * 100:.2f}%")
        lines.append(f"| {cohort} | {base_text} | " + " | ".join(cells) + " |")
    summary = vintage["summary"]
    trend = (summary.get("amount_trend") if amount else summary.get("trend")) or []
    if trend:
        change = (
            summary.get("amount_trend_change")
            if amount
            else summary.get("trend_change")
        )
        trend_text = "、".join(
            f"{point['cohort']} {point['rate'] * 100:.2f}%" for point in trend
        )
        suffix = (
            f"，最近两期变化 {change * 100:+.2f} pp" if change is not None else ""
        )
        if amount:
            lines.extend(["", f"- MOB3 最近 cohort 金额逾期率：{trend_text}{suffix}。"])
        else:
            lines.extend(["", f"- MOB3 最近 cohort：{trend_text}{suffix}。"])
    unreliable = sum(1 for row in vintage["rows"] if not row["reliable"])
    if unreliable:
        if amount:
            lines.append(
                f"- 另有 {unreliable} 个 cohort×MOB 单元格样本 < {vintage['min_base']} 笔，"
                "已在独立接口中标记为不可靠，本表保留但不据此下结论"
                "（样本门槛仍按笔数口径判定，与预警中心一致）。"
            )
        else:
            lines.append(
                f"- 另有 {unreliable} 个 cohort×MOB 单元格样本 < {vintage['min_base']} 笔，"
                "已在独立接口中标记为不可靠，本表保留但不据此下结论。"
            )
    lines.append("")
    return lines


def _render_roll_rate(roll: dict[str, Any], start: int) -> list[str]:
    """Section: MOB m -> m+1 DPD band roll-rate matrix and summary."""

    labels = roll["labels"]
    lines = [
        f"## {_cn(start)}、Roll-rate 档位迁移（MOB {roll['mob_from']}→{roll['mob_from'] + 1}）",
        "",
        f"同一笔贷款相邻账龄月末的 DPD 档位迁移占比（匹配样本 {roll['n']:,} 笔）。"
        "与自然月迁移不同，此口径消除了 cohort 账龄不一致的干扰。",
        "",
        "| 迁出 \\ 迁入 | " + " | ".join(labels) + " |",
        "| --- | " + " | ".join("---" for _ in labels) + " |",
    ]
    for index, label in enumerate(labels):
        cells = " | ".join(f"{value:.2f}%" for value in roll["percent"][index])
        lines.append(f"| {label} | {cells} |")
    lines.extend(
        [
            "",
            "| 档位 | 样本 | 停留 | 下迁（治愈） | 上迁（恶化） |",
            "| --- | --- | --- | --- | --- |",
        ]
    )
    for row in roll["rows"]:
        lines.append(
            f"| {row['from']} | {row['n']:,} | {_fmt_share(row['stay'])} "
            f"| {_fmt_share(row['cure'])} | {_fmt_share(row['roll_forward'])} |"
        )
    cure = roll.get("cure_rate_90plus")
    roll_up = roll.get("roll_rate_1_30")
    lines.extend(
        [
            "",
            f"- 90+ 治愈率（→0/1-30）：{_fmt_share(cure)}；"
            f"1-30 上迁率（→31+）：{_fmt_share(roll_up)}。",
        ]
    )
    lines.append("")
    return lines



def render_drilldown_markdown(payload: dict[str, Any]) -> str:
    block = payload["metric"]
    caliber = payload["caliber"]
    window = payload["window"]
    filters = payload["filters"]
    filter_text = (
        f"{DIMENSION_LABELS.get(filters['dimension'], filters['dimension'])} = {filters['value']}"
        if filters.get("dimension")
        else "全部样本"
    )
    current_text = _fmt_value(block, caliber["current"])
    baseline_text = _fmt_value(block, caliber["previous"])
    change_text = _fmt_change(block, caliber["change"])
    magnitude_text = change_text.lstrip("+-")
    change = float(caliber["change"] or 0.0)
    direction = "上升" if change > 0 else ("下降" if change < 0 else "持平")
    risk_word = "恶化" if caliber["is_worse"] else "改善"
    threshold_text = (
        f"{caliber['threshold'] * 100:.2f} pp"
        if block["is_rate"]
        else f"{caliber['threshold'] * 100:.1f}%"
    )
    reached = abs(change) >= float(caliber["threshold"] or 0.0)
    lines = [
        f"# 风控分析师专题报告：{payload['title']}",
        "",
        f"> {REPORT_WARNING}",
        f"> {SIMULATION_WARNING}",
    ]
    hitl = payload.get("hitl") or {}
    if hitl.get("status") == "restricted":
        lines.append(f"> ⚠️ 人工复核标记：{hitl.get('message')}")
    lines.extend(["", "## 一、核心结论（结论先行）", ""])
    lines.append(
        f"- **{block['name']}** 在 {caliber['current_period']} 为 **{current_text}**，"
        f"较预警基线（{caliber['previous_period']} 均值 {baseline_text}）{direction} "
        f"**{magnitude_text}**，判定为**{risk_word}**；"
        f"{'已达到' if reached else '未达到'}预警阈值 {threshold_text}。"
    )
    driver = payload.get("top_driver")
    contributor = payload.get("top_contributor")
    driver_key = (driver.get("dimension"), driver.get("group")) if driver else None
    contributor_key = (
        (contributor.get("dimension_label"), contributor.get("group"))
        if contributor
        else None
    )
    same_group = driver_key is not None and driver_key == contributor_key
    if driver:
        caution = "" if driver.get("reliable") else "（该组样本量偏低，需谨慎）"
        nuance = (
            ""
            if (contributor is None or same_group)
            else "；注意该组是组内水平变化幅度最大，不一定是总变化贡献最大的分组"
        )
        lines.append(
            f"- **幅度视角**：按{driver['dimension']}拆分，`{driver['group']}` 由 "
            f"{_fmt_value(block, driver['baseline'])} 变为 {_fmt_value(block, driver['current'])}"
            f"（{_fmt_change(block, driver['change'])}），是本次{risk_word}幅度最大的分组{caution}{nuance}。"
        )
    elif payload["breakdowns"]:
        lines.append("- **幅度视角**：横向各维度未见样本充足的明显恶化分组，建议结合业务事件排查。")
    else:
        lines.append("- **幅度视角**：该指标暂不支持维度下钻，结论仅基于时间序列。")
    if contributor:
        weight = contributor.get("current_weight")
        weight_text = f"，当期占比 {_fmt_share(weight)}" if weight is not None else ""
        share_text = _fmt_share(contributor.get("share"))
        driver_cn = _DRIVER_LABELS.get(
            str(contributor.get("driver")), str(contributor.get("driver") or "—")
        )
        group_change = float(contributor.get("current") or 0.0) - float(
            contributor.get("baseline") or 0.0
        )
        level_text = (
            f"组内水平 {_fmt_value(block, contributor['baseline'])}→"
            f"{_fmt_value(block, contributor['current'])}"
            f"（{_fmt_group_change(block, group_change)}）"
        )
        if same_group:
            lines.append(
                f"- **贡献视角**：与幅度最大分组一致，`{contributor['group']}` 贡献 "
                f"{_fmt_effect(block, contributor['contribution'])}"
                f"（占总变化 {share_text}{weight_text}，主导因素 {driver_cn}）。"
            )
        else:
            lines.append(
                f"- **贡献视角**：按{contributor['dimension_label']}做 shift-share，"
                f"`{contributor['group']}` 贡献 "
                f"{_fmt_effect(block, contributor['contribution'])}"
                f"（占总变化 {share_text}{weight_text}，主导因素 {driver_cn}）；{level_text}。"
            )
    lines.extend(
        [
            "",
            "## 二、总体表现（总）",
            "",
            f"- 观察窗口：{window['start']} ~ {window['end']}（{window['months']} 个月）",
            f"- 样本范围：{filter_text}",
            f"- 预警口径：当期 {caliber['current_period']} 对比前 3 个月均值"
            f"（{caliber['previous_period']}），与预警中心完全一致。",
            f"- 风险方向：{'指标越高越差' if block['higher_is_worse'] else '指标越高越好'}，"
            f"本次变动属于{risk_word}。",
            "",
            "| 期间 | 数值 |",
            "| --- | --- |",
        ]
    )
    for row in payload["trend"][-6:]:
        marker = " **（预警当期）**" if row["period"] == caliber["current_period"] else ""
        lines.append(f"| {row['period']}{marker} | {_fmt_value(block, row['value'])} |")
    lines.extend(["", "## 三、纵向深挖（时间）", ""])
    lines.extend(_render_longitudinal(payload, block, caliber))
    lines.extend(["", "## 四、横向深挖（维度）", ""])
    if payload["breakdowns"]:
        for index, item in enumerate(payload["breakdowns"], start=1):
            lines.extend([f"### 4.{index} 按{item['label']}", ""])
            if not item["rows"]:
                lines.extend(["该维度当期无可用分组数据。", ""])
                continue
            lines.extend(
                [
                    "| 分组 | 当期 | 前3月均值 | 变化 | 当期样本 |",
                    "| --- | --- | --- | --- | --- |",
                ]
            )
            for row in item["rows"]:
                sample = "—" if row["base"] is None else f"{row['base']:,}"
                lines.append(
                    f"| {row['group']} | {_fmt_value(block, row['current'])} "
                    f"| {_fmt_value(block, row['baseline'])} "
                    f"| {_fmt_change(block, row['change'])} | {sample} |"
                )
            if item.get("driver"):
                note = item["driver"]
                sample = "—" if note["base"] is None else f"{note['base']:,}"
                lines.extend(
                    [
                        "",
                        f"> 主要变动分组：{note['group']}"
                        f"（{_fmt_change(block, note['change'])}，当期样本 {sample}）。",
                    ]
                )
            lines.append("")
    else:
        lines.extend(["该指标暂不支持横向维度下钻（变量稳定性指标与回收率保持整体视角）。", ""])
    attribution_lines, next_section = _render_attribution(payload, block, 5)
    lines.extend(attribution_lines)
    if payload.get("vintage"):
        lines.extend(_render_vintage(block, payload["vintage"], next_section))
        next_section += 1
    if payload.get("roll_rate"):
        lines.extend(_render_roll_rate(payload["roll_rate"], next_section))
        next_section += 1
    lines.extend([f"## {_cn(next_section)}、口径说明", ""])
    definition = " / ".join(
        part for part in (block.get("numerator"), block.get("denominator")) if part
    ) or block.get("description", "")
    lines.extend(
        [
            f"- 指标定义：{definition or '见指标字典'}",
            f"- 预警口径：当期值对比前 3 个月均值（{caliber['previous_period']}），"
            "与预警中心「滚动 3 月基线」完全一致。",
            f"- 变化单位：{'百分点（pp）' if block['is_rate'] else '相对变化（%）'}。",
            f"- 预警阈值：{threshold_text}；判定方向："
            f"{'越高越差' if block['higher_is_worse'] else '越高越好'}。",
            "- 纵向深挖：逐期对比其前 3 个月均值，用于识别单月冲击与持续趋势。",
            "- 横向深挖字段：渠道=channel_name，客群=segment，产品=product_name，区域=region。",
            f"- 评分分档：按 score 固定区间切分为 {'、'.join(SCORE_BANDS)}。",
            f"- 横向归因：候选分组要求当期样本 ≥{MIN_BREAKDOWN_SAMPLE}，样本不足时退回全部分组。",
            "- 归因分解：速率类指标为 shift-share（结构效应 + 表现效应），"
            "量级指标为增量贡献；残差保留用于提示未匹配分组。",
            "- Vintage：按放款月 cohort 追踪各 MOB 的 DPD 阈值逾期率；"
            "Roll-rate：同一笔贷款 MOB m→m+1 的档位迁移。",
            "",
            "待核实事项：",
            "",
        ]
    )
    lines.extend(f"- {caveat}" for caveat in payload["caveats"])
    lines.extend(["", f"## {_cn(next_section + 1)}、执行的只读 SQL", ""])
    for query in payload["sql"]:
        lines.extend(["```sql", query, "```", ""])
    lines.extend([f"## {_cn(next_section + 2)}、知识库引用来源（检索）", ""])
    lines.extend(render_knowledge_lines(payload.get("knowledge")))
    lines.extend(
        [
            "",
            f"## {_cn(next_section + 3)}、免责声明",
            "",
            f"> {REPORT_WARNING}",
            f"> {SIMULATION_WARNING}",
            "",
        ]
    )
    return "\n".join(lines)


def _render_hitl_pause_markdown(payload: dict[str, Any], decision: Any) -> str:
    """Placeholder report used when HITL pauses conclusion generation."""

    lines = [
        f"# 风控分析师专题报告：{payload.get('title', '')}",
        "",
        f"> {REPORT_WARNING}",
        f"> {SIMULATION_WARNING}",
        "",
        "## 一、人工复核（HITL）状态",
        "",
        f"- 状态：`{decision.status}`",
        f"- 说明：{decision.message}",
    ]
    if decision.pending is not None:
        lines.append(f"- 待确认问题：{decision.pending.question}")
    citations = (payload.get("knowledge") or {}).get("citations") or []
    if citations:
        lines.extend(["", "已检索到的口径来源：", ""])
        lines.extend(f"- {item['title']} — {item['citation']}" for item in citations)
    lines.extend(
        [
            "",
            "> 为避免在口径或样本未确认前给出误导性结论，本报告暂停生成结论、归因明细与 SQL 解读。",
            "",
        ]
    )
    return "\n".join(lines)


def run_analysis(
    warehouse: CockpitWarehouse,
    catalog: Catalog,
    request: dict[str, Any],
    persist: bool = True,
    config: LLMConfig | None = None,
) -> dict[str, Any]:
    scenario = (request.get("scenario") or "trend").strip().lower()
    if scenario not in SUPPORTED_SCENARIOS:
        raise AnalysisRequestError(
            f"unsupported scenario {scenario!r}; expected one of {SUPPORTED_SCENARIOS}"
        )
    run_id = str(request.get("run_id") or new_run_id())
    enriched = dict(request)
    enriched["run_id"] = run_id
    started = time.perf_counter()
    payload: dict[str, Any] | None = None
    status = "success"
    error: str | None = None
    try:
        if scenario == "trend":
            payload = run_trend_analysis(
                warehouse, catalog, enriched, persist=persist, config=config
            )
        elif scenario == "drilldown":
            payload = run_drilldown_analysis(
                warehouse, catalog, enriched, persist=persist, config=config
            )
        else:
            payload = run_backtest_analysis(
                warehouse, catalog, enriched, persist=persist, config=config
            )
        return payload
    except Exception as exc:  # noqa: BLE001 - re-raised after being audited
        status = "error"
        error = f"{type(exc).__name__}: {exc}"
        raise
    finally:
        if persist:
            try:
                elapsed = round((time.perf_counter() - started) * 1000, 1)
                knowledge = (payload or {}).get("knowledge") or {}
                report = (payload or {}).get("report") or {}
                record_run(
                    {
                        "run_id": run_id,
                        "event": "analysis",
                        "status": status,
                        "error": error,
                        "scenario": scenario,
                        "as_of": enriched.get("as_of"),
                        "lookback_months": enriched.get("lookback_months"),
                        "filters": enriched.get("filters"),
                        "metrics": enriched.get("metrics"),
                        "thresholds": enriched.get("thresholds"),
                        "alert": enriched.get("alert"),
                        "sql": (payload or {}).get("sql"),
                        "citations": [
                            item.get("citation")
                            for item in knowledge.get("citations") or []
                        ],
                        "knowledge_count": knowledge.get("count"),
                        "hitl_status": ((payload or {}).get("hitl") or {}).get(
                            "status"
                        ),
                        "report_id": report.get("id"),
                        "elapsed_ms": elapsed,
                    }
                )
            except Exception:  # noqa: BLE001 - audit must never mask the real error
                pass

