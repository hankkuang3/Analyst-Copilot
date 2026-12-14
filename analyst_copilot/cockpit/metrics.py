"""Metric computation over the simulated warehouse.

All SQL goes through :class:`CockpitWarehouse.execute_select` so every metric is
reproducible and read-only. Rate definitions follow ``configs/metrics/*.yaml``.
"""

from __future__ import annotations

import math
from collections import Counter
from typing import Any, Sequence

import numpy as np
import pandas as pd

from analyst_copilot.cockpit.catalog import Catalog, RiskBucket
from analyst_copilot.cockpit.attribution import roll_rate_summary, vintage_summary
from analyst_copilot.cockpit.warehouse import (
    CockpitWarehouse,
    DPD_BANDS,
    PRICING_BUCKETS,
    RISK_GRADES,
    month_add,
)
from analyst_copilot.mcp_tools.metric_tool import (
    bad_debt_recovery_rate,
    migration_matrix,
    population_stability_index,
)

DIMENSION_COLUMNS = {
    "product": "product_name",
    "channel": "channel_name",
    "segment": "segment",
    "region": "region",
    "customer_type": "customer_type",
    "new_vs_existing": "new_vs_existing",
    "tenor": "term",
    "pricing_bucket": "pricing_bucket",
    "ticket_bucket": "ticket_bucket",
    "risk_grade": "risk_grade",
}

#: Human labels for the structure dimensions (shown by the cockpit).
STRUCTURE_DIMENSIONS = (
    "customer_type",
    "new_vs_existing",
    "tenor",
    "ticket_bucket",
    "pricing_bucket",
    "risk_grade",
    "channel",
)
DIMENSION_VALUE_LABELS = {
    "customer_type": {
        "new": "新客",
        "in_loan": "在贷",
        "settled_0_3": "结清0-3月",
        "settled_3_6": "结清3-6月",
        "settled_6p": "结清6月以上",
    },
    "new_vs_existing": {"new": "新客", "existing": "老客"},
    "channel": {"branch": "线下网点", "digital": "线上直营", "partner": "合作渠道"},
    "product": {"cash_installment": "现金分期", "card_installment": "账单分期"},
    "ticket_bucket": {
        "<5k": "5千以下",
        "5-10k": "5千-1万",
        "10-20k": "1-2万",
        "20-50k": "2-5万",
        "≥50k": "5万以上",
        "未放款": "未放款",
    },
    "pricing_bucket": {
        "<8%": "8%以下",
        "8-12%": "8-12%",
        "12-18%": "12-18%",
        "18-24%": "18-24%",
        "≥24%": "24%以上",
    },
    "risk_grade": {
        "A": "A档（优）",
        "B": "B档（良）",
        "C": "C档（关注）",
        "D": "D档（高风险）",
    },
}


def dimension_value_label(dimension: str, value: Any) -> str:
    """Return a Chinese display label for one dimension value."""

    text = str(value)
    return DIMENSION_VALUE_LABELS.get(dimension, {}).get(text, text)



# Score bands used by the drill-down "评分分档" breakdown. Kept in sync with
# the report's 口径说明 so analysts see exactly how ``score`` was binned.
SCORE_BANDS = ("<600", "600-650", "650-700", "700-750", "750-800", "≥800")
DRILLDOWN_RISK_LOOKBACK = 24

# Dimensions available for horizontal drill-down (catalog dims + score band).
DRILLDOWN_DIMENSIONS = (*DIMENSION_COLUMNS.keys(), "score_band")

#: Weight (denominator) used by shift-share attribution, per metric code.
#: ``None`` means the metric is a level (count / amount) and is attributed
#: additively instead of with mix/rate effects.
OPERATIONAL_WEIGHT_KEYS = {
    "order_pass_rate": "order_apply_cnt",
    "order_disburse_rate": "order_pass_cnt",
    "person_pass_rate": "person_apply_cnt",
    "person_disburse_rate": "person_pass_cnt",
    "avg_ticket_order": "order_disburse_cnt",
    "avg_ticket_person": "person_disburse_cnt",
}
RISK_WEIGHT_KEYS = {
    "order_rate": "order_base",
    "person_rate": "person_base",
    "amount_rate": "principal_base",
}

#: Default minimum cohort size before a vintage cell is treated as reliable.
VINTAGE_MIN_BASE = 30


def score_band_case(column: str = "score") -> str:
    """SQL ``CASE`` expression that bins a numeric score into SCORE_BANDS."""

    return (
        f"CASE WHEN {column} < 600 THEN '<600'"
        f" WHEN {column} < 650 THEN '600-650'"
        f" WHEN {column} < 700 THEN '650-700'"
        f" WHEN {column} < 750 THEN '700-750'"
        f" WHEN {column} < 800 THEN '750-800'"
        f" ELSE '≥800' END"
    )


OPERATIONAL_SELECT = """
    SELECT COUNT(*) AS order_apply_cnt,
           COALESCE(SUM(approved), 0) AS order_pass_cnt,
           COALESCE(SUM(disbursed), 0) AS order_disburse_cnt,
           COUNT(DISTINCT person_id) AS person_apply_cnt,
           COUNT(DISTINCT CASE WHEN approved = 1 THEN person_id END) AS person_pass_cnt,
           COUNT(DISTINCT CASE WHEN disbursed = 1 THEN person_id END) AS person_disburse_cnt,
           COALESCE(SUM(CASE WHEN disbursed = 1 THEN loan_amount ELSE 0 END), 0) AS disburse_amount,
           COALESCE(SUM(CASE WHEN approved = 1 THEN credit_limit ELSE 0 END), 0) AS credit_limit_total,
           COALESCE(AVG(pricing), 0) AS avg_pricing,
           COALESCE(AVG(CASE WHEN disbursed = 1 THEN term END), 0) AS avg_term
    FROM fact_application
"""


def dimension_column(dimension: str | None) -> str | None:
    if dimension in (None, ""):
        return None
    try:
        return DIMENSION_COLUMNS[dimension]
    except KeyError as exc:
        raise ValueError(
            f"unsupported dimension {dimension!r}; expected one of {sorted(DIMENSION_COLUMNS)}"
        ) from exc


def sql_filter(dimension: str | None, value: Any) -> tuple[str, list[Any]]:
    column = dimension_column(dimension)
    if column is None or value is None or value == "":
        return "", []
    return f" AND {column} = ?", [value]


def safe_ratio(numerator: Any, denominator: Any) -> float | None:
    try:
        num = float(numerator)
        den = float(denominator)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(num) or not math.isfinite(den) or den == 0:
        return None
    return num / den


def _int(value: Any) -> int:
    return int(value) if value is not None and not pd.isna(value) else 0


def _float(value: Any) -> float:
    return float(value) if value is not None and not pd.isna(value) else 0.0


def operational_metrics(row: dict[str, Any]) -> dict[str, float | int | None]:
    apply_cnt = _int(row.get("order_apply_cnt"))
    pass_cnt = _int(row.get("order_pass_cnt"))
    disburse_cnt = _int(row.get("order_disburse_cnt"))
    person_apply = _int(row.get("person_apply_cnt"))
    person_pass = _int(row.get("person_pass_cnt"))
    person_disburse = _int(row.get("person_disburse_cnt"))
    amount = _float(row.get("disburse_amount"))
    credit_limit = _float(row.get("credit_limit_total"))
    return {
        "order_apply_cnt": apply_cnt,
        "order_pass_cnt": pass_cnt,
        "order_disburse_cnt": disburse_cnt,
        "order_pass_rate": safe_ratio(pass_cnt, apply_cnt),
        "order_disburse_rate": safe_ratio(disburse_cnt, pass_cnt),
        "person_apply_cnt": person_apply,
        "person_pass_cnt": person_pass,
        "person_disburse_cnt": person_disburse,
        "person_pass_rate": safe_ratio(person_pass, person_apply),
        "person_disburse_rate": safe_ratio(person_disburse, person_pass),
        "disburse_amount": amount,
        "avg_ticket_order": safe_ratio(amount, disburse_cnt),
        "avg_ticket_person": safe_ratio(amount, person_disburse),
        "credit_limit_total": credit_limit,
        "avg_credit_limit_order": safe_ratio(credit_limit, pass_cnt),
        "credit_utilization_rate": safe_ratio(amount, credit_limit),
        "avg_pricing": _float(row.get("avg_pricing")),
        "avg_term": _float(row.get("avg_term")),
    }



def operational_snapshot(
    warehouse: CockpitWarehouse,
    period: str,
    dimension: str | None = None,
    value: Any = None,
) -> dict[str, Any]:
    where, params = sql_filter(dimension, value)
    frame = warehouse.query_df(
        f"{OPERATIONAL_SELECT} WHERE apply_month = ?{where}",
        [period, *params],
    )
    row = frame.iloc[0].to_dict() if not frame.empty else {}
    return {
        "period": period,
        "base": {key: _float(value) for key, value in row.items()},
        "metrics": operational_metrics(row),
    }


def operational_series(
    warehouse: CockpitWarehouse,
    start_period: str,
    end_period: str,
    dimension: str | None = None,
    value: Any = None,
    group_by: str | None = None,
) -> list[dict[str, Any]]:
    where, params = sql_filter(dimension, value)
    group_column = dimension_column(group_by)
    group_select = f", {group_column} AS group_value" if group_column else ""
    group_clause = f", {group_column}" if group_column else ""
    group_order = f", {group_column}" if group_column else ""
    frame = warehouse.query_df(
        f"""
        SELECT apply_month AS period{group_select},
               COUNT(*) AS order_apply_cnt,
               COALESCE(SUM(approved), 0) AS order_pass_cnt,
               COALESCE(SUM(disbursed), 0) AS order_disburse_cnt,
               COUNT(DISTINCT person_id) AS person_apply_cnt,
               COUNT(DISTINCT CASE WHEN approved = 1 THEN person_id END) AS person_pass_cnt,
               COUNT(DISTINCT CASE WHEN disbursed = 1 THEN person_id END) AS person_disburse_cnt,
               COALESCE(SUM(CASE WHEN disbursed = 1 THEN loan_amount ELSE 0 END), 0) AS disburse_amount,
               COALESCE(SUM(CASE WHEN approved = 1 THEN credit_limit ELSE 0 END), 0) AS credit_limit_total,
               COALESCE(AVG(pricing), 0) AS avg_pricing,
               COALESCE(AVG(CASE WHEN disbursed = 1 THEN term END), 0) AS avg_term
        FROM fact_application
        WHERE apply_month BETWEEN ? AND ?{where}
        GROUP BY apply_month{group_clause}
        ORDER BY apply_month{group_order}
        """,
        [start_period, end_period, *params],
    )
    records: list[dict[str, Any]] = []
    for row in frame.to_dict(orient="records"):
        payload = {"period": row["period"]}
        if group_column:
            payload["group"] = row.pop("group_value")
        else:
            row.pop("group_value", None)
        payload.update(operational_metrics(row))
        records.append(payload)
    return records


def operational_series_by_score_band(
    warehouse: CockpitWarehouse,
    start_period: str,
    end_period: str,
    dimension: str | None = None,
    value: Any = None,
) -> list[dict[str, Any]]:
    """Operational series grouped by numeric score band (``score_band``)."""

    where, params = sql_filter(dimension, value)
    band_expr = score_band_case()
    frame = warehouse.query_df(
        f"""
        SELECT apply_month AS period,
               {band_expr} AS group_value,
               COUNT(*) AS order_apply_cnt,
               COALESCE(SUM(approved), 0) AS order_pass_cnt,
               COALESCE(SUM(disbursed), 0) AS order_disburse_cnt,
               COUNT(DISTINCT person_id) AS person_apply_cnt,
               COUNT(DISTINCT CASE WHEN approved = 1 THEN person_id END) AS person_pass_cnt,
               COUNT(DISTINCT CASE WHEN disbursed = 1 THEN person_id END) AS person_disburse_cnt,
               COALESCE(SUM(CASE WHEN disbursed = 1 THEN loan_amount ELSE 0 END), 0) AS disburse_amount,
               COALESCE(SUM(CASE WHEN approved = 1 THEN credit_limit ELSE 0 END), 0) AS credit_limit_total,
               COALESCE(AVG(pricing), 0) AS avg_pricing,
               COALESCE(AVG(CASE WHEN disbursed = 1 THEN term END), 0) AS avg_term
        FROM fact_application
        WHERE apply_month BETWEEN ? AND ?{where}
        GROUP BY apply_month, {band_expr}
        ORDER BY apply_month, group_value
        """,
        [start_period, end_period, *params],
    )
    records: list[dict[str, Any]] = []
    for row in frame.to_dict(orient="records"):
        payload = {"period": row["period"], "group": row.pop("group_value")}
        payload.update(operational_metrics(row))
        records.append(payload)
    return records


#: 定额/定价域：分层标签（与 configs/metrics/pricing.yaml 的 layers 对齐）。
PRICING_LAYERS = (
    {"code": "L0", "label": "准入覆盖"},
    {"code": "L1", "label": "额度授信"},
    {"code": "L2", "label": "定价区分"},
    {"code": "L4", "label": "收益近似"},
    {"code": "L5", "label": "结构分布"},
)
#: 定额/定价比率指标的权重（分母）列，用于下钻/归因展示。
PRICING_WEIGHT_KEYS = {
    "preapproval_coverage": "order_apply_cnt",
    "preapproval_pass_rate": "preapproval_cnt",
    "bti_within_cap_rate": "order_apply_cnt",
    "avg_limit_granted": "pass_cnt",
    "avg_limit_to_income": "pass_cnt",
    "cap_hit_rate": "pass_cnt",
    "avg_utilization_pre": "order_apply_cnt",
    "cd_utilization_over_rate": "order_apply_cnt",
    "avg_pricing_disbursed": "disburse_cnt",
    "nim_proxy": "disburse_cnt",
    "risk_adjusted_return_proxy": "disburse_cnt",
    "cd_share": "order_apply_cnt",
}
EVENT_TYPE_LABELS = {
    "limit_up": "提额",
    "limit_down": "降额",
    "price_up": "提价",
    "price_down": "降价",
}
EVENT_REASON_LABELS = {
    "utilization_high": "额度使用率高",
    "score_migration": "评分迁徙",
    "income_change": "收入变化",
    "risk_migration": "风险迁徙",
    "competition": "竞争",
}
PRICING_FUNDING_COST = 0.035


def pricing_metrics(row: dict[str, Any]) -> dict[str, float | int | None]:
    """Derive the 定额定价 domain metrics from one aggregated SQL row."""

    apply_cnt = _int(row.get("order_apply_cnt"))
    preapproval_cnt = _int(row.get("preapproval_cnt"))
    preapproval_pass_cnt = _int(row.get("preapproval_pass_cnt"))
    pass_cnt = _int(row.get("pass_cnt"))
    disburse_cnt = _int(row.get("disburse_cnt"))
    bti_over_cnt = _int(row.get("bti_over_cap_cnt"))
    credit_limit_total = _float(row.get("credit_limit_total"))
    limit_to_income_sum = _float(row.get("limit_to_income_sum"))
    cap_hit_cnt = _int(row.get("cap_hit_cnt"))
    cd_over_util_cnt = _int(row.get("cd_over_util_cnt"))
    pricing_sum = _float(row.get("pricing_sum"))
    cd_cnt = _int(row.get("cd_cnt"))
    avg_pricing = safe_ratio(pricing_sum, disburse_cnt)
    pricing_a = safe_ratio(_float(row.get("pricing_sum_a")), _int(row.get("pricing_cnt_a")))
    pricing_d = safe_ratio(_float(row.get("pricing_sum_d")), _int(row.get("pricing_cnt_d")))
    spread = None if pricing_a is None or pricing_d is None else pricing_d - pricing_a
    profit_proxy = safe_ratio(_float(row.get("profit_proxy_sum")), disburse_cnt)
    return {
        "preapproval_coverage": safe_ratio(preapproval_cnt, apply_cnt),
        "preapproval_pass_rate": safe_ratio(preapproval_pass_cnt, preapproval_cnt),
        "bti_within_cap_rate": safe_ratio(apply_cnt - bti_over_cnt, apply_cnt),
        "avg_limit_granted": safe_ratio(credit_limit_total, pass_cnt),
        "avg_limit_to_income": safe_ratio(limit_to_income_sum, pass_cnt),
        "cap_hit_rate": safe_ratio(cap_hit_cnt, pass_cnt),
        "avg_utilization_pre": _float(row.get("avg_utilization_pre")) if apply_cnt else None,
        "cd_utilization_over_rate": safe_ratio(cd_over_util_cnt, apply_cnt),
        "avg_pricing_disbursed": avg_pricing,
        "pricing_spread_da": spread,
        "nim_proxy": None if avg_pricing is None else avg_pricing - PRICING_FUNDING_COST,
        "risk_adjusted_return_proxy": profit_proxy,
        "cd_share": safe_ratio(cd_cnt, apply_cnt),
    }


_PRICING_AGGREGATES = """
               COUNT(*) AS order_apply_cnt,
               COALESCE(SUM(preapproval_flag), 0) AS preapproval_cnt,
               COALESCE(SUM(CASE WHEN preapproval_flag = 1 AND approved = 1 THEN 1 ELSE 0 END), 0) AS preapproval_pass_cnt,
               COALESCE(SUM(CASE WHEN bti > bti_cap THEN 1 ELSE 0 END), 0) AS bti_over_cap_cnt,
               COALESCE(SUM(CASE WHEN approved = 1 THEN 1 ELSE 0 END), 0) AS pass_cnt,
               COALESCE(SUM(CASE WHEN disbursed = 1 THEN 1 ELSE 0 END), 0) AS disburse_cnt,
               COALESCE(SUM(CASE WHEN approved = 1 THEN credit_limit ELSE 0 END), 0) AS credit_limit_total,
               COALESCE(SUM(CASE WHEN approved = 1 THEN credit_limit / NULLIF(income, 0) ELSE 0 END), 0) AS limit_to_income_sum,
               COALESCE(SUM(cap_hit), 0) AS cap_hit_cnt,
               COALESCE(AVG(utilization_pre), 0) AS avg_utilization_pre,
               COALESCE(SUM(CASE WHEN risk_grade IN ('C', 'D') AND utilization_pre > 0.8 THEN 1 ELSE 0 END), 0) AS cd_over_util_cnt,
               COALESCE(SUM(CASE WHEN disbursed = 1 THEN pricing ELSE 0 END), 0) AS pricing_sum,
               COALESCE(SUM(CASE WHEN disbursed = 1 AND risk_grade = 'A' THEN pricing ELSE 0 END), 0) AS pricing_sum_a,
               COALESCE(SUM(CASE WHEN disbursed = 1 AND risk_grade = 'A' THEN 1 ELSE 0 END), 0) AS pricing_cnt_a,
               COALESCE(SUM(CASE WHEN disbursed = 1 AND risk_grade = 'D' THEN pricing ELSE 0 END), 0) AS pricing_sum_d,
               COALESCE(SUM(CASE WHEN disbursed = 1 AND risk_grade = 'D' THEN 1 ELSE 0 END), 0) AS pricing_cnt_d,
               COALESCE(SUM(CASE WHEN disbursed = 1 THEN pricing - 0.035 - CASE risk_grade WHEN 'A' THEN 0.010 WHEN 'B' THEN 0.020 WHEN 'C' THEN 0.045 ELSE 0.080 END ELSE 0 END), 0) AS profit_proxy_sum,
               COALESCE(SUM(CASE WHEN risk_grade IN ('C', 'D') THEN 1 ELSE 0 END), 0) AS cd_cnt
"""


def _pricing_frame(
    warehouse: CockpitWarehouse,
    start_period: str,
    end_period: str,
    dimension: str | None = None,
    value: Any = None,
    group_by: str | None = None,
) -> tuple[pd.DataFrame, str | None]:
    where, params = sql_filter(dimension, value)
    group_column = dimension_column(group_by)
    group_select = f", {group_column} AS group_value" if group_column else ""
    group_clause = f", {group_column}" if group_column else ""
    group_order = f", {group_column}" if group_column else ""
    frame = warehouse.query_df(
        f"""
        SELECT apply_month AS period{group_select},{_PRICING_AGGREGATES}
        FROM fact_application
        WHERE apply_month BETWEEN ? AND ?{where}
        GROUP BY apply_month{group_clause}
        ORDER BY apply_month{group_order}
        """,
        [start_period, end_period, *params],
    )
    return frame, group_column


def pricing_snapshot(
    warehouse: CockpitWarehouse,
    period: str,
    dimension: str | None = None,
    value: Any = None,
) -> dict[str, Any]:
    frame, _ = _pricing_frame(warehouse, period, period, dimension, value)
    row = frame.iloc[0].to_dict() if not frame.empty else {}
    row.pop("period", None)
    row.pop("group_value", None)
    return {
        "period": period,
        "base": {key: _float(value) for key, value in row.items()},
        "metrics": pricing_metrics(row),
    }


def pricing_series(
    warehouse: CockpitWarehouse,
    start_period: str,
    end_period: str,
    dimension: str | None = None,
    value: Any = None,
    group_by: str | None = None,
) -> list[dict[str, Any]]:
    frame, group_column = _pricing_frame(
        warehouse, start_period, end_period, dimension, value, group_by
    )
    records: list[dict[str, Any]] = []
    for row in frame.to_dict(orient="records"):
        payload: dict[str, Any] = {"period": row["period"]}
        if group_column:
            payload["group"] = row.pop("group_value")
        else:
            row.pop("group_value", None)
        payload["order_apply_cnt"] = _int(row.get("order_apply_cnt"))
        payload["preapproval_cnt"] = _int(row.get("preapproval_cnt"))
        payload["pass_cnt"] = _int(row.get("pass_cnt"))
        payload["disburse_cnt"] = _int(row.get("disburse_cnt"))
        payload.update(pricing_metrics(row))
        records.append(payload)
    return records


def limit_price_matrix(
    warehouse: CockpitWarehouse,
    as_of: str,
    lookback: int = 3,
    filter_dimension: str | None = None,
    filter_value: Any = None,
) -> dict[str, Any]:
    """Cross-tab of 风险分档 (row) x 定价分档 (col) with limit/pricing levels."""

    where, params = sql_filter(filter_dimension, filter_value)
    start = month_add(as_of, -(max(1, lookback) - 1))
    frame = warehouse.query_df(
        f"""
        SELECT risk_grade AS row_value,
               pricing_bucket AS col_value,
               COUNT(*) AS apply_cnt,
               COALESCE(SUM(approved), 0) AS pass_cnt,
               COALESCE(SUM(disbursed), 0) AS disburse_cnt,
               COALESCE(AVG(CASE WHEN approved = 1 THEN credit_limit END), 0) AS avg_limit,
               COALESCE(AVG(CASE WHEN disbursed = 1 THEN pricing END), 0) AS avg_pricing
        FROM fact_application
        WHERE apply_month BETWEEN ? AND ?{where}
        GROUP BY risk_grade, pricing_bucket
        """,
        [start, as_of, *params],
    )
    records = frame.to_dict(orient="records")
    present_rows = {str(record["row_value"]) for record in records}
    present_cols = {str(record["col_value"]) for record in records}
    row_values = [code for code in RISK_GRADES if code in present_rows]
    row_values += sorted(present_rows - set(row_values))
    column_order = [label for label, _low, _high in PRICING_BUCKETS]
    col_values = [label for label in column_order if label in present_cols]
    col_values += sorted(present_cols - set(col_values))
    row_index = {value: index for index, value in enumerate(row_values)}
    col_index = {value: index for index, value in enumerate(col_values)}
    counts = [[0] * len(col_values) for _ in row_values]
    disburse_counts = [[0] * len(col_values) for _ in row_values]
    avg_limit = [[0.0] * len(col_values) for _ in row_values]
    avg_pricing = [[0.0] * len(col_values) for _ in row_values]
    for record in records:
        row = row_index[str(record["row_value"])]
        col = col_index[str(record["col_value"])]
        counts[row][col] = _int(record.get("apply_cnt"))
        disburse_counts[row][col] = _int(record.get("disburse_cnt"))
        avg_limit[row][col] = round(_float(record.get("avg_limit")), 2)
        avg_pricing[row][col] = round(_float(record.get("avg_pricing")), 4)

    summary_frame = warehouse.query_df(
        f"""
        SELECT risk_grade AS row_value,
               COUNT(*) AS apply_cnt,
               COALESCE(SUM(approved), 0) AS pass_cnt,
               COALESCE(SUM(disbursed), 0) AS disburse_cnt,
               COALESCE(SUM(CASE WHEN approved = 1 THEN credit_limit ELSE 0 END), 0) AS credit_limit_total,
               COALESCE(SUM(CASE WHEN disbursed = 1 THEN pricing ELSE 0 END), 0) AS pricing_sum,
               COALESCE(SUM(cap_hit), 0) AS cap_hit_cnt,
               COALESCE(SUM(preapproval_flag), 0) AS preapproval_cnt
        FROM fact_application
        WHERE apply_month BETWEEN ? AND ?{where}
        GROUP BY risk_grade
        """,
        [start, as_of, *params],
    )
    summary = {str(row["row_value"]): row for row in summary_frame.to_dict(orient="records")}
    row_summary: list[dict[str, Any]] = []
    for grade in row_values:
        item = summary.get(grade, {})
        apply_cnt = _int(item.get("apply_cnt"))
        pass_cnt = _int(item.get("pass_cnt"))
        disburse_cnt = _int(item.get("disburse_cnt"))
        row_summary.append(
            {
                "grade": grade,
                "label": dimension_value_label("risk_grade", grade),
                "apply_cnt": apply_cnt,
                "pass_rate": safe_ratio(pass_cnt, apply_cnt),
                "disburse_rate": safe_ratio(disburse_cnt, pass_cnt),
                "avg_limit": safe_ratio(_float(item.get("credit_limit_total")), pass_cnt),
                "avg_pricing": safe_ratio(_float(item.get("pricing_sum")), disburse_cnt),
                "cap_hit_rate": safe_ratio(_int(item.get("cap_hit_cnt")), pass_cnt),
                "preapproval_coverage": safe_ratio(_int(item.get("preapproval_cnt")), apply_cnt),
            }
        )
    return {
        "as_of": as_of,
        "window": {"start": start, "end": as_of},
        "filters": {"dimension": filter_dimension, "value": filter_value},
        "rows": row_values,
        "row_labels": [dimension_value_label("risk_grade", value) for value in row_values],
        "cols": col_values,
        "col_labels": [dimension_value_label("pricing_bucket", value) for value in col_values],
        "counts": counts,
        "disburse_counts": disburse_counts,
        "avg_limit": avg_limit,
        "avg_pricing": avg_pricing,
        "row_summary": row_summary,
        "empty": not records,
    }


def adjustment_snapshot(
    warehouse: CockpitWarehouse,
    as_of: str,
    lookback: int = 6,
    filter_dimension: str | None = None,
    filter_value: Any = None,
) -> dict[str, Any]:
    """调额/调价事件（fact_limit_price_event）监控与 L7 回溯摘要。"""

    start = month_add(as_of, -(max(1, lookback) - 1))
    column = dimension_column(filter_dimension)
    if column and filter_value not in (None, ""):
        where = f" AND a.{column} = ?"
        params: list[Any] = [filter_value]
    else:
        where, params = "", []
    base_from = (
        "FROM fact_limit_price_event e"
        " JOIN fact_application a ON e.application_id = a.application_id"
    )

    series_frame = warehouse.query_df(
        f"""
        SELECT e.event_month AS period,
               e.event_type AS event_type,
               COUNT(*) AS event_cnt,
               COALESCE(AVG(e.delta_pct), 0) AS avg_delta_pct,
               COALESCE(AVG(e.outcome_bad), 0) AS outcome_bad_rate,
               COALESCE(AVG(e.outcome_draw), 0) AS outcome_draw_rate
        {base_from}
        WHERE e.event_month BETWEEN ? AND ?{where}
        GROUP BY e.event_month, e.event_type
        ORDER BY e.event_month, e.event_type
        """,
        [start, as_of, *params],
    )
    series = [
        {
            "period": row["period"],
            "event_type": row["event_type"],
            "event_type_label": EVENT_TYPE_LABELS.get(
                str(row["event_type"]), str(row["event_type"])
            ),
            "event_cnt": _int(row.get("event_cnt")),
            "avg_delta_pct": round(_float(row.get("avg_delta_pct")), 4),
            "outcome_bad_rate": round(_float(row.get("outcome_bad_rate")), 4),
            "outcome_draw_rate": round(_float(row.get("outcome_draw_rate")), 4),
        }
        for row in series_frame.to_dict(orient="records")
    ]

    def _grouped(column_name: str, labels: dict[str, str] | None) -> list[dict[str, Any]]:
        frame = warehouse.query_df(
            f"""
            SELECT e.{column_name} AS group_value,
                   COUNT(*) AS event_cnt,
                   COALESCE(AVG(e.delta_pct), 0) AS avg_delta_pct,
                   COALESCE(AVG(e.outcome_bad), 0) AS outcome_bad_rate,
                   COALESCE(AVG(e.outcome_draw), 0) AS outcome_draw_rate
            {base_from}
            WHERE e.event_month BETWEEN ? AND ?{where}
            GROUP BY e.{column_name}
            ORDER BY event_cnt DESC
            """,
            [start, as_of, *params],
        )
        rows = []
        for row in frame.to_dict(orient="records"):
            key = str(row["group_value"])
            rows.append(
                {
                    "group": key,
                    "label": (labels or {}).get(key, key),
                    "event_cnt": _int(row.get("event_cnt")),
                    "avg_delta_pct": round(_float(row.get("avg_delta_pct")), 4),
                    "outcome_bad_rate": round(_float(row.get("outcome_bad_rate")), 4),
                    "outcome_draw_rate": round(_float(row.get("outcome_draw_rate")), 4),
                }
            )
        return rows

    recent_frame = warehouse.query_df(
        f"""
        SELECT e.event_id, e.event_month, e.event_type, e.reason_code,
               e.risk_grade, e.before_value, e.after_value, e.delta_pct,
               e.outcome_bad, e.outcome_draw
        {base_from}
        WHERE e.event_month BETWEEN ? AND ?{where}
        ORDER BY e.event_month DESC, e.event_id DESC
        LIMIT 20
        """,
        [start, as_of, *params],
    )
    recent = []
    for row in recent_frame.to_dict(orient="records"):
        recent.append(
            {
                "event_id": row["event_id"],
                "event_month": row["event_month"],
                "event_type": row["event_type"],
                "event_type_label": EVENT_TYPE_LABELS.get(
                    str(row["event_type"]), str(row["event_type"])
                ),
                "reason_code": row["reason_code"],
                "reason_label": EVENT_REASON_LABELS.get(
                    str(row["reason_code"]), str(row["reason_code"])
                ),
                "risk_grade": row["risk_grade"],
                "before_value": _float(row.get("before_value")),
                "after_value": _float(row.get("after_value")),
                "delta_pct": round(_float(row.get("delta_pct")), 4),
                "outcome_bad": _int(row.get("outcome_bad")),
                "outcome_draw": _int(row.get("outcome_draw")),
            }
        )

    by_type = _grouped("event_type", EVENT_TYPE_LABELS)
    for item in by_type:
        item["group_label"] = item.pop("label")
    return {
        "as_of": as_of,
        "window": {"start": start, "end": as_of},
        "filters": {"dimension": filter_dimension, "value": filter_value},
        "total_events": sum(item["event_cnt"] for item in by_type),
        "by_type": by_type,
        "by_reason": _grouped("reason_code", EVENT_REASON_LABELS),
        "by_grade": _grouped("risk_grade", DIMENSION_VALUE_LABELS["risk_grade"]),
        "series": series,
        "recent": recent,
        "event_types": list(EVENT_TYPE_LABELS),
    }


def risk_cohort_window(
    as_of: str, bucket: RiskBucket, window: int
) -> tuple[str, str, str]:
    """Return (latest_eligible_cohort, cohort_start, cohort_end)."""

    latest = month_add(as_of, -bucket.mob)
    earliest = month_add(latest, -(max(1, window) - 1))
    return latest, earliest, latest


def risk_snapshot(
    warehouse: CockpitWarehouse,
    bucket: RiskBucket,
    as_of: str,
    window: int = 3,
    dimension: str | None = None,
    value: Any = None,
) -> dict[str, Any]:
    latest, cohort_start, cohort_end = risk_cohort_window(as_of, bucket, window)
    where, params = sql_filter(dimension, value)
    base_frame = warehouse.query_df(
        f"""
        SELECT COUNT(*) AS order_base,
               COUNT(DISTINCT person_id) AS person_base,
               COALESCE(SUM(principal), 0) AS principal_base
        FROM fact_repayment
        WHERE mob = ? AND cohort BETWEEN ? AND ?{where}
        """,
        [bucket.mob, cohort_start, cohort_end, *params],
    )
    bucket_frame = warehouse.query_df(
        f"""
        SELECT COUNT(*) AS order_cnt,
               COUNT(DISTINCT person_id) AS person_cnt,
               COALESCE(SUM(balance), 0) AS amount,
               COALESCE(SUM(principal), 0) AS principal
        FROM fact_repayment
        WHERE mob = ? AND dpd >= ? AND cohort BETWEEN ? AND ?{where}
        """,
        [bucket.mob, bucket.dpd_min, cohort_start, cohort_end, *params],
    )
    base = base_frame.iloc[0].to_dict() if not base_frame.empty else {}
    bucket_row = bucket_frame.iloc[0].to_dict() if not bucket_frame.empty else {}
    order_base = _int(base.get("order_base"))
    person_base = _int(base.get("person_base"))
    principal_base = _float(base.get("principal_base"))
    order_cnt = _int(bucket_row.get("order_cnt"))
    person_cnt = _int(bucket_row.get("person_cnt"))
    amount = _float(bucket_row.get("amount"))
    bucket_principal = _float(bucket_row.get("principal"))
    metrics = {
        f"risk_{bucket.code}_order_cnt": order_cnt,
        f"risk_{bucket.code}_person_cnt": person_cnt,
        f"risk_{bucket.code}_amount": amount,
        f"risk_{bucket.code}_order_rate": safe_ratio(order_cnt, order_base),
        f"risk_{bucket.code}_person_rate": safe_ratio(person_cnt, person_base),
        f"risk_{bucket.code}_amount_rate": safe_ratio(amount, principal_base),
    }
    return {
        "bucket": bucket.code,
        "mob": bucket.mob,
        "dpd_min": bucket.dpd_min,
        "latest_cohort": latest,
        "cohort_start": cohort_start,
        "cohort_end": cohort_end,
        "base": {
            "order_base": order_base,
            "person_base": person_base,
            "principal_base": principal_base,
            "principal": bucket_principal,
        },
        "metrics": metrics,
    }


def risk_series(
    warehouse: CockpitWarehouse,
    bucket: RiskBucket,
    end_as_of: str,
    lookback: int = 12,
    dimension: str | None = None,
    value: Any = None,
    group_by: str | None = None,
) -> list[dict[str, Any]]:
    """Cohort-level series for one risk bucket (only observed cohorts)."""

    latest = month_add(end_as_of, -bucket.mob)
    start = month_add(latest, -(max(1, lookback) - 1))
    where, params = sql_filter(dimension, value)
    group_column = dimension_column(group_by)
    group_select = f", {group_column} AS group_value" if group_column else ""
    group_clause = f", {group_column}" if group_column else ""
    group_order = f", {group_column}" if group_column else ""
    frame = warehouse.query_df(
        f"""
        SELECT cohort AS period{group_select},
               COUNT(*) AS order_base,
               COUNT(DISTINCT person_id) AS person_base,
               COALESCE(SUM(principal), 0) AS principal_base,
               SUM(CASE WHEN dpd >= ? THEN 1 ELSE 0 END) AS order_cnt,
               COUNT(DISTINCT CASE WHEN dpd >= ? THEN person_id END) AS person_cnt,
               COALESCE(SUM(CASE WHEN dpd >= ? THEN balance ELSE 0 END), 0) AS amount,
               COALESCE(SUM(CASE WHEN dpd >= ? THEN principal ELSE 0 END), 0) AS principal
        FROM fact_repayment
        WHERE mob = ? AND cohort BETWEEN ? AND ?{where}
        GROUP BY cohort{group_clause}
        ORDER BY cohort{group_order}
        """,
        [
            bucket.dpd_min,
            bucket.dpd_min,
            bucket.dpd_min,
            bucket.dpd_min,
            bucket.mob,
            start,
            latest,
            *params,
        ],
    )
    records: list[dict[str, Any]] = []
    for row in frame.to_dict(orient="records"):
        payload = {"period": row["period"]}
        if group_column:
            payload["group"] = row.pop("group_value")
        order_base = _int(row.get("order_base"))
        person_base = _int(row.get("person_base"))
        principal_base = _float(row.get("principal_base"))
        order_cnt = _int(row.get("order_cnt"))
        person_cnt = _int(row.get("person_cnt"))
        amount = _float(row.get("amount"))
        bucket_principal = _float(row.get("principal"))
        payload.update(
            {
                f"risk_{bucket.code}_order_cnt": order_cnt,
                f"risk_{bucket.code}_person_cnt": person_cnt,
                f"risk_{bucket.code}_amount": amount,
                f"risk_{bucket.code}_order_rate": safe_ratio(order_cnt, order_base),
                f"risk_{bucket.code}_person_rate": safe_ratio(person_cnt, person_base),
                f"risk_{bucket.code}_amount_rate": safe_ratio(amount, principal_base),
                "base": {
                    "order_base": order_base,
                    "person_base": person_base,
                    "principal_base": principal_base,
                    "principal": bucket_principal,
                },
            }
        )
        records.append(payload)
    return records



def categorical_stability_index(
    expected: Sequence[Any], actual: Sequence[Any], epsilon: float = 1e-6
) -> float:
    expected_counts = Counter(str(value) for value in expected)
    actual_counts = Counter(str(value) for value in actual)
    expected_total = sum(expected_counts.values())
    actual_total = sum(actual_counts.values())
    if expected_total == 0 or actual_total == 0:
        raise ValueError("expected and actual must be non-empty")
    categories = set(expected_counts) | set(actual_counts)
    index = 0.0
    for category in categories:
        expected_share = max(expected_counts.get(category, 0) / expected_total, epsilon)
        actual_share = max(actual_counts.get(category, 0) / actual_total, epsilon)
        index += (actual_share - expected_share) * math.log(actual_share / expected_share)
    return float(index)


#: Variable-monitoring feature -> (table, column, fixed MOB or ``None``).
#: Application features are read at ``apply_month``; behaviour features are read
#: at ``period`` for the fixed MOB stored on ``fact_repayment``.
FEATURE_SPECS: dict[str, tuple[str, str, int | None]] = {
    "score": ("fact_application", "score", None),
    "income": ("fact_application", "income", None),
    "debt_ratio": ("fact_application", "debt_ratio", None),
    "multi_head": ("fact_application", "multi_head", None),
    "consumption": ("fact_application", "consumption", None),
    "occupation": ("fact_application", "occupation", None),
    "customer_type": ("fact_application", "customer_type", None),
    "prev_draw_gap_months": ("fact_application", "prev_draw_gap_months", None),
    "prev_settle_gap_months": ("fact_application", "prev_settle_gap_months", None),
    "history_reject_cnt": ("fact_application", "history_reject_cnt", None),
    "ever_rejected": ("fact_application", "ever_rejected", None),
    "anti_fraud_score": ("fact_application", "anti_fraud_score", None),
    "credit_score": ("fact_application", "credit_score", None),
    "limit_score": ("fact_application", "limit_score", None),
    "pricing_score": ("fact_application", "pricing_score", None),
    "inlife_score": ("fact_repayment", "inlife_score", 3),
    "postloan_score": ("fact_repayment", "postloan_score", 6),
}


def _feature_values(
    warehouse: CockpitWarehouse,
    month: str,
    feature: str,
    dimension: str | None,
    value: Any,
) -> list[Any]:
    try:
        table, column, mob = FEATURE_SPECS[feature]
    except KeyError as exc:
        raise ValueError(f"unsupported stability feature: {feature}") from exc
    where, params = sql_filter(dimension, value)
    if mob is None:
        frame = warehouse.query_df(
            f"SELECT {column} FROM {table} WHERE apply_month = ?{where}",
            [month, *params],
        )
    else:
        frame = warehouse.query_df(
            f"SELECT {column} FROM {table} WHERE period = ? AND mob = ?{where}",
            [month, mob, *params],
        )
    return frame[column].dropna().tolist()



def variable_snapshot(
    warehouse: CockpitWarehouse,
    catalog: Catalog,
    current_month: str,
    lag_months: int | None = None,
    dimension: str | None = None,
    value: Any = None,
) -> dict[str, Any]:
    lag = lag_months if lag_months is not None else catalog.baseline_lag_months
    baseline_month = month_add(current_month, -lag)
    metrics: dict[str, float | None] = {}
    cache: dict[tuple[str, str], list[Any]] = {}
    for metric in catalog.by_domain("variables"):
        feature = metric.extra.get("feature")
        kind = metric.extra.get("kind", "numeric")
        key_baseline = (baseline_month, feature)
        key_current = (current_month, feature)
        if key_baseline not in cache:
            cache[key_baseline] = _feature_values(
                warehouse, baseline_month, feature, dimension, value
            )
        if key_current not in cache:
            cache[key_current] = _feature_values(
                warehouse, current_month, feature, dimension, value
            )
        expected = cache[key_baseline]
        actual = cache[key_current]
        if not expected or not actual:
            metrics[metric.code] = None
            continue
        if kind == "categorical":
            metrics[metric.code] = categorical_stability_index(expected, actual)
        else:
            metrics[metric.code] = population_stability_index(expected, actual)
    return {
        "current_month": current_month,
        "baseline_month": baseline_month,
        "lag_months": lag,
        "metrics": metrics,
    }


def variable_series(
    warehouse: CockpitWarehouse,
    catalog: Catalog,
    start_month: str,
    end_month: str,
    baseline_month: str | None = None,
) -> list[dict[str, Any]]:
    baseline = baseline_month or month_add(start_month, -catalog.baseline_lag_months)
    available = warehouse.months
    if available and baseline not in available:
        baseline = available[0]
    months = [
        str(period)
        for period in pd.period_range(
            pd.Period(start_month, freq="M"), pd.Period(end_month, freq="M"), freq="M"
        )
    ]
    records: list[dict[str, Any]] = []
    cache: dict[tuple[str, str], list[Any]] = {}

    def feature_values(month: str, feature: str) -> list[Any]:
        key = (month, feature)
        if key not in cache:
            cache[key] = _feature_values(warehouse, month, feature, None, None)
        return cache[key]

    for metric in catalog.by_domain("variables"):
        feature = metric.extra.get("feature")
        kind = metric.extra.get("kind", "numeric")
        expected = feature_values(baseline, feature)
        # Behaviour features (MOB3 / MOB6) only exist once a cohort seasons, so
        # fall back to the first month that actually has data for this feature.
        if not expected:
            for candidate in months:
                probe = feature_values(candidate, feature)
                if probe:
                    expected = probe
                    break
        for month in months:
            actual = feature_values(month, feature)
            if not expected or not actual:
                value = None
            elif kind == "categorical":
                value = categorical_stability_index(expected, actual)
            else:
                value = population_stability_index(expected, actual)
            records.append({"period": month, "metric": metric.code, "value": value})
    return records



def migration_snapshot(
    warehouse: CockpitWarehouse,
    period_from: str,
    period_to: str,
    dimension: str | None = None,
    value: Any = None,
) -> dict[str, Any]:
    where, params = sql_filter(dimension, value)
    frame = warehouse.query_df(
        f"""
        SELECT application_id, period, dpd_band
        FROM fact_repayment
        WHERE period IN (?, ?){where}
        """,
        [period_from, period_to, *params],
    )
    if frame.empty:
        return {
            "period_from": period_from,
            "period_to": period_to,
            "labels": list(DPD_BANDS),
            "counts": [],
            "percent": [],
            "n": 0,
            "stayed_rate": None,
        }
    pivot = frame.pivot_table(
        index="application_id", columns="period", values="dpd_band", aggfunc="first"
    )
    if period_from not in pivot.columns or period_to not in pivot.columns:
        matched = pd.DataFrame(columns=[period_from, period_to])
    else:
        matched = pivot[[period_from, period_to]].dropna()
    previous = matched[period_from].tolist() if not matched.empty else []
    current = matched[period_to].tolist() if not matched.empty else []
    if previous:
        counts_map = migration_matrix(previous, current)
        labels = [label for label in DPD_BANDS if label in counts_map] + sorted(
            set(counts_map) - set(DPD_BANDS)
        )
        counts = [
            [int(counts_map[source].get(target, 0)) for target in labels] for source in labels
        ]
        totals = [sum(row) for row in counts]
        percent = [
            [round(cell / total * 100.0, 4) if total else 0.0 for cell in row]
            for row, total in zip(counts, totals)
        ]
        matched_n = sum(totals)
        stayed = sum(counts[index][index] for index in range(len(labels)))
        stayed_rate = safe_ratio(stayed, matched_n)
    else:
        labels = list(DPD_BANDS)
        counts = []
        percent = []
        matched_n = 0
        stayed_rate = None
    return {
        "period_from": period_from,
        "period_to": period_to,
        "labels": labels,
        "counts": counts,
        "percent": percent,
        "n": matched_n,
        "stayed_rate": stayed_rate,
    }


def recovery_snapshot(
    warehouse: CockpitWarehouse,
    period_start: str,
    period_end: str,
    dimension: str | None = None,
    value: Any = None,
    min_bad_debt_amount: float = 0.0,
) -> dict[str, Any]:
    where, params = sql_filter(dimension, value)
    frame = warehouse.query_df(
        f"""
        SELECT COALESCE(SUM(bad_debt_amount), 0) AS bad_debt_amount,
               COALESCE(SUM(recovered_amount), 0) AS recovered_amount
        FROM fact_repayment
        WHERE period BETWEEN ? AND ?{where}
        """,
        [period_start, period_end, *params],
    )
    row = frame.iloc[0].to_dict() if not frame.empty else {}
    bad = _float(row.get("bad_debt_amount"))
    recovered = _float(row.get("recovered_amount"))
    rate = None
    if bad >= max(min_bad_debt_amount, 1e-9) and recovered <= bad * 1.000001:
        rate = bad_debt_recovery_rate(recovered, bad)
    return {
        "period_start": period_start,
        "period_end": period_end,
        "bad_debt_amount": bad,
        "recovered_amount": recovered,
        "rate": rate,
        "sufficient_sample": bad >= max(min_bad_debt_amount, 1e-9),
    }



def resolve_bucket(catalog: Catalog, bucket_code: str) -> RiskBucket:
    for bucket in catalog.risk_buckets:
        if bucket.code == bucket_code:
            return bucket
    raise ValueError(f"unknown risk bucket: {bucket_code}")


def recovery_series(
    warehouse: CockpitWarehouse,
    start_period: str,
    end_period: str,
    dimension: str | None = None,
    value: Any = None,
) -> list[dict[str, Any]]:
    where, params = sql_filter(dimension, value)
    frame = warehouse.query_df(
        f"""
        SELECT period,
               COALESCE(SUM(bad_debt_amount), 0) AS bad_debt_amount,
               COALESCE(SUM(recovered_amount), 0) AS recovered_amount
        FROM fact_repayment
        WHERE period BETWEEN ? AND ?{where}
        GROUP BY period
        ORDER BY period
        """,
        [start_period, end_period, *params],
    )
    records: list[dict[str, Any]] = []
    for row in frame.to_dict(orient="records"):
        bad = _float(row.get("bad_debt_amount"))
        recovered = _float(row.get("recovered_amount"))
        rate = None
        if bad > 0 and recovered <= bad * 1.000001:
            rate = bad_debt_recovery_rate(recovered, bad)
        records.append(
            {
                "period": row["period"],
                "bad_debt_amount": bad,
                "recovered_amount": recovered,
                "rate": rate,
            }
        )
    return records


def metric_series(
    warehouse: CockpitWarehouse,
    catalog: Catalog,
    code: str,
    start_period: str,
    end_period: str,
    dimension: str | None = None,
    value: Any = None,
    group_by: str | None = None,
) -> list[dict[str, Any]]:
    """Return ``[{period, group, value}]`` for one catalog metric."""

    metric = catalog.metric(code)
    if metric.domain == "operational":
        rows = operational_series(
            warehouse, start_period, end_period, dimension, value, group_by
        )
        return [
            {"period": row["period"], "group": row.get("group"), "value": row.get(code)}
            for row in rows
        ]

    if metric.domain == "risk":
        bucket_code = metric.extra.get("bucket")
        if bucket_code:
            bucket = resolve_bucket(catalog, bucket_code)
            rows = risk_series(
                warehouse, bucket, end_period, lookback=500, dimension=dimension,
                value=value, group_by=group_by,
            )
            return [
                {
                    "period": row["period"],
                    "group": row.get("group"),
                    "value": row.get(code),
                    "base": row.get("base"),
                }
                for row in rows
                if row["period"] >= start_period
            ]
        if code == "recovery_rate":
            rows = recovery_series(warehouse, start_period, end_period, dimension, value)
            return [
                {"period": row["period"], "group": None, "value": row["rate"]}
                for row in rows
            ]
        raise ValueError(f"metric {code} cannot be plotted as a scalar series")

    # variables
    if metric.domain == "variables":
        rows = variable_series(warehouse, catalog, start_period, end_period)
        return [
            {"period": row["period"], "group": None, "value": row["value"]}
            for row in rows
            if row["metric"] == code
        ]

    if metric.domain == "pricing":
        rows = pricing_series(
            warehouse, start_period, end_period, dimension, value, group_by
        )
        return [
            {"period": row["period"], "group": row.get("group"), "value": row.get(code)}
            for row in rows
        ]

    raise ValueError(f"unsupported metric domain: {metric.domain}")


def drilldown_series(
    warehouse: CockpitWarehouse,
    catalog: Catalog,
    code: str,
    start_period: str,
    end_period: str,
    dimension: str | None = None,
    value: Any = None,
    breakdown: str | None = None,
) -> list[dict[str, Any]]:
    """Return ``[{period, group, value, base}]`` for one drill-down breakdown.

    Supports the four catalog dimensions for every metric domain, plus the
    ``score_band`` breakdown for operational metrics. ``base`` is the volume
    behind each value (申请单量或风险样本量), used only for display.
    """

    metric = catalog.metric(code)
    weight_key = OPERATIONAL_WEIGHT_KEYS.get(code)
    pricing_weight_key = PRICING_WEIGHT_KEYS.get(code)
    risk_weight_key = next(
        (key for measure, key in RISK_WEIGHT_KEYS.items() if code.endswith(f"_{measure}")),
        None,
    )
    if breakdown in (None, ""):
        breakdown = None
    if breakdown is not None and breakdown not in DRILLDOWN_DIMENSIONS:
        raise ValueError(f"unsupported breakdown dimension: {breakdown}")

    if breakdown == "score_band":
        if metric.domain != "operational":
            raise ValueError("score_band breakdown is only supported for operational metrics")
        rows = operational_series_by_score_band(
            warehouse, start_period, end_period, dimension, value
        )
        return [
            {
                "period": row["period"],
                "group": row.get("group"),
                "value": row.get(code),
                "base": row.get("order_apply_cnt"),
                "weight": row.get(weight_key) if weight_key else None,
            }
            for row in rows
        ]

    if metric.domain == "operational":
        rows = operational_series(
            warehouse, start_period, end_period, dimension, value, breakdown
        )
        return [
            {
                "period": row["period"],
                "group": row.get("group"),
                "value": row.get(code),
                "base": row.get("order_apply_cnt"),
                "weight": row.get(weight_key) if weight_key else None,
            }
            for row in rows
        ]

    if metric.domain == "pricing":
        rows = pricing_series(
            warehouse, start_period, end_period, dimension, value, breakdown
        )
        return [
            {
                "period": row["period"],
                "group": row.get("group"),
                "value": row.get(code),
                "base": row.get("order_apply_cnt"),
                "weight": row.get(pricing_weight_key) if pricing_weight_key else None,
            }
            for row in rows
        ]

    if code == "recovery_rate":
        if breakdown is not None:
            raise ValueError("recovery_rate does not support breakdown")
        rows = recovery_series(warehouse, start_period, end_period, dimension, value)
        return [
            {
                "period": row["period"],
                "group": None,
                "value": row["rate"],
                "base": row.get("bad_debt_amount"),
                "weight": row.get("bad_debt_amount"),
            }
            for row in rows
        ]

    bucket_code = metric.extra.get("bucket")
    if bucket_code:
        bucket = resolve_bucket(catalog, bucket_code)
        rows = risk_series(
            warehouse,
            bucket,
            end_period,
            lookback=DRILLDOWN_RISK_LOOKBACK,
            dimension=dimension,
            value=value,
            group_by=breakdown,
        )
        return [
            {
                "period": row["period"],
                "group": row.get("group"),
                "value": row.get(code),
                "base": (row.get("base") or {}).get("order_base"),
                "weight": (
                    (row.get("base") or {}).get(risk_weight_key)
                    if risk_weight_key
                    else None
                ),
            }
            for row in rows
            if row["period"] >= start_period
        ]

    raise ValueError(f"metric {code} cannot be drilled down")



def _literal(value: Any) -> str:
    """Render a value as an inline SQL literal (report transparency only)."""

    if value is None:
        return "NULL"
    if isinstance(value, bool):
        return "1" if value else "0"
    if isinstance(value, (int, float)):
        return repr(value)
    return "'" + str(value).replace("'", "''") + "'"


def vintage_snapshot(
    warehouse: CockpitWarehouse,
    as_of: str,
    dpd_min: int = 30,
    max_mob: int = 12,
    dimension: str | None = None,
    value: Any = None,
    min_base: int = VINTAGE_MIN_BASE,
) -> dict[str, Any]:
    """Cohort x MOB vintage curve for one DPD threshold.

    Only observed cells are returned (no synthetic fill); each cell carries the
    cohort size so the report can flag small cohorts instead of hiding them.
    """

    dpd_min = int(dpd_min)
    if dpd_min < 1:
        raise ValueError("dpd_min must be >= 1")
    max_mob = max(1, min(int(max_mob), 24))
    min_base = max(0, int(min_base))
    where, params = sql_filter(dimension, value)
    start_cohort = warehouse.months[0]
    end_cohort = month_add(as_of, -1)
    sql = (
        "SELECT cohort, mob,\n"
        "       COUNT(*) AS order_base,\n"
        "       SUM(CASE WHEN dpd >= {d} THEN 1 ELSE 0 END) AS order_cnt,\n"
        "       COALESCE(SUM(CASE WHEN dpd >= {d} THEN balance ELSE 0 END), 0) AS amount,\n"
        "       COALESCE(SUM(CASE WHEN dpd >= {d} THEN principal ELSE 0 END), 0) AS principal\n"
        "FROM fact_repayment\n"
        "WHERE mob BETWEEN 1 AND {mob} AND cohort BETWEEN {start} AND {end}{where}\n"
        "GROUP BY cohort, mob\n"
        "ORDER BY cohort, mob"
    ).format(
        d=dpd_min,
        mob=max_mob,
        start=_literal(start_cohort),
        end=_literal(end_cohort),
        where=f" AND {DIMENSION_COLUMNS[dimension]} = {_literal(value)}"
        if dimension and value not in (None, "")
        else "",
    )
    frame = warehouse.query_df(
        """
        SELECT cohort, mob,
               COUNT(*) AS order_base,
               SUM(CASE WHEN dpd >= ? THEN 1 ELSE 0 END) AS order_cnt,
               COALESCE(SUM(CASE WHEN dpd >= ? THEN balance ELSE 0 END), 0) AS amount,
               COALESCE(SUM(CASE WHEN dpd >= ? THEN principal ELSE 0 END), 0) AS principal,
               COALESCE(SUM(principal), 0) AS principal_base
        FROM fact_repayment
        WHERE mob BETWEEN 1 AND ? AND cohort BETWEEN ? AND ?{where}
        GROUP BY cohort, mob
        ORDER BY cohort, mob
        """.format(where=where),
        [dpd_min, dpd_min, dpd_min, max_mob, start_cohort, end_cohort, *params],
    )
    rows: list[dict[str, Any]] = []
    for record in frame.to_dict(orient="records"):
        base = _int(record.get("order_base"))
        count = _int(record.get("order_cnt"))
        amount = _float(record.get("amount"))
        principal_base = _float(record.get("principal_base"))
        rows.append(
            {
                "cohort": str(record["cohort"]),
                "mob": int(record["mob"]),
                "base": base,
                "count": count,
                "rate": safe_ratio(count, base),
                "amount": amount,
                "amount_rate": safe_ratio(amount, principal_base),
                "principal_base": principal_base,
                "reliable": base >= max(min_base, 1),
            }
        )
    summary = vintage_summary(rows, mob=min(3, max_mob))
    return {
        "as_of": as_of,
        "dpd_min": dpd_min,
        "max_mob": max_mob,
        "min_base": min_base,
        "cohorts": summary["matrix"]["cohorts"],
        "mobs": summary["matrix"]["mobs"],
        "rows": rows,
        "summary": summary,
        "filters": {"dimension": dimension, "value": value},
        "sql": sql,
    }



def roll_rate_snapshot(
    warehouse: CockpitWarehouse,
    as_of: str,
    mob_from: int = 1,
    mob_to: int | None = None,
    dimension: str | None = None,
    value: Any = None,
) -> dict[str, Any]:
    """DPD band roll-rate between MOB ``m`` and ``m + 1`` (same loan).

    Unlike the calendar-month migration view this joins each loan to its own
    next instalment, so a cohort sees a consistent amount of seasoning.
    """

    mob_from = max(1, int(mob_from))
    mob_to = mob_from if mob_to is None else max(1, int(mob_to))
    if mob_to < mob_from:
        raise ValueError("mob_to must be greater than or equal to mob_from")
    column = dimension_column(dimension)
    where = ""
    params: list[Any] = []
    if column and value not in (None, ""):
        where = f" AND a.{column} = ?"
        params.append(value)
    sql = (
        "SELECT a.dpd_band AS band_from,\n"
        "       b.dpd_band AS band_to,\n"
        "       COUNT(*) AS cnt\n"
        "FROM fact_repayment a\n"
        "JOIN fact_repayment b\n"
        "  ON a.application_id = b.application_id\n"
        " AND b.mob = a.mob + 1\n"
        "WHERE a.mob BETWEEN {start} AND {end} AND b.period <= {as_of}{where}\n"
        "GROUP BY band_from, band_to"
    ).format(
        start=mob_from,
        end=mob_to,
        as_of=_literal(as_of),
        where=f" AND a.{column} = {_literal(value)}" if where else "",
    )
    frame = warehouse.query_df(
        """
        SELECT a.dpd_band AS band_from,
               b.dpd_band AS band_to,
               COUNT(*) AS cnt
        FROM fact_repayment a
        JOIN fact_repayment b
          ON a.application_id = b.application_id
         AND b.mob = a.mob + 1
        WHERE a.mob BETWEEN ? AND ? AND b.period <= ?{where}
        GROUP BY band_from, band_to
        """.format(where=where),
        [mob_from, mob_to, as_of, *params],
    )
    records = frame.to_dict(orient="records")
    labels = list(DPD_BANDS)
    index = {label: position for position, label in enumerate(labels)}
    counts = [[0] * len(labels) for _ in labels]
    for record in records:
        source = str(record["band_from"])
        target = str(record["band_to"])
        if source in index and target in index:
            counts[index[source]][index[target]] = int(record["cnt"])
    summary = roll_rate_summary(labels, counts)
    totals = [sum(row) for row in counts]
    percent = [
        [round(cell / total * 100.0, 4) if total else 0.0 for cell in row]
        for row, total in zip(counts, totals)
    ]
    return {
        "as_of": as_of,
        "mob_from": mob_from,
        "mob_to": mob_to,
        "labels": labels,
        "counts": counts,
        "percent": percent,
        "n": summary["n"],
        "rows": summary["rows"],
        "cure_rate_90plus": summary["cure_rate_90plus"],
        "roll_rate_1_30": summary["roll_rate_1_30"],
        "filters": {"dimension": dimension, "value": value},
        "sql": sql,
    }



#: Dimensions used by the metric-detail "总-分" breakdown (客户类型 / 渠道).
DEFAULT_METRIC_BREAKDOWNS = ("customer_type", "channel")

#: Labels for the breakdown dimensions exposed by the metric detail endpoint.
_BREAKDOWN_LABELS = {
    "customer_type": "新老客（五档）",
    "new_vs_existing": "新老客",
    "channel": "渠道",
    "product": "产品",
    "segment": "客群",
    "region": "区域",
    "tenor": "期限",
    "pricing_bucket": "定价",
    "ticket_bucket": "件均",
    "risk_grade": "风险分档",
}

#: Public alias so glossary cards can reuse the same Chinese labels.
DIMENSION_LABELS = _BREAKDOWN_LABELS

#: Stability metrics shown next to a business metric as drift context.
VARIABILITY_CONTEXT_METRICS = (
    "psi_score",
    "csi_income",
    "csi_debt_ratio",
    "csi_multi_head",
)


def _bin_label(low: float, high: float) -> str:
    left = "-∞" if not np.isfinite(low) else f"{low:.4g}"
    right = "+∞" if not np.isfinite(high) else f"{high:.4g}"
    return f"({left}, {right}]"


def _stability_bucket_rows(
    expected: Sequence[Any],
    actual: Sequence[Any],
    kind: str,
    labels: dict[str, str] | None = None,
    bins: int = 10,
    epsilon: float = 1e-6,
) -> list[dict[str, Any]]:
    """Per-bucket contributions that add up to the PSI/CSI of the same window."""

    labels = labels or {}
    rows: list[dict[str, Any]] = []
    if kind == "categorical":
        expected_counts = Counter(str(value) for value in expected)
        actual_counts = Counter(str(value) for value in actual)
        expected_total = sum(expected_counts.values())
        actual_total = sum(actual_counts.values())
        if expected_total == 0 or actual_total == 0:
            return rows
        for bucket in sorted(set(expected_counts) | set(actual_counts)):
            expected_share = max(expected_counts.get(bucket, 0) / expected_total, epsilon)
            actual_share = max(actual_counts.get(bucket, 0) / actual_total, epsilon)
            rows.append(
                {
                    "bucket": bucket,
                    "label": labels.get(bucket, bucket),
                    "expected_share": expected_share,
                    "actual_share": actual_share,
                    "share_delta": actual_share - expected_share,
                    "contribution": (actual_share - expected_share)
                    * math.log(actual_share / expected_share),
                }
            )
        return rows

    baseline = np.asarray(expected, dtype=float)
    comparison = np.asarray(actual, dtype=float)
    baseline = baseline[np.isfinite(baseline)]
    comparison = comparison[np.isfinite(comparison)]
    if baseline.size == 0 or comparison.size == 0:
        return rows
    edges = np.unique(np.quantile(baseline, np.linspace(0, 1, bins + 1)))
    if edges.size < 2:
        edges = np.array([-np.inf, np.inf])
    else:
        edges[0], edges[-1] = -np.inf, np.inf
    expected_counts = np.histogram(baseline, bins=edges)[0].astype(float)
    actual_counts = np.histogram(comparison, bins=edges)[0].astype(float)
    expected_share = np.clip(expected_counts / baseline.size, epsilon, None)
    actual_share = np.clip(actual_counts / comparison.size, epsilon, None)
    for index in range(len(edges) - 1):
        delta = float(actual_share[index] - expected_share[index])
        rows.append(
            {
                "bucket": _bin_label(float(edges[index]), float(edges[index + 1])),
                "label": _bin_label(float(edges[index]), float(edges[index + 1])),
                "expected_share": float(expected_share[index]),
                "actual_share": float(actual_share[index]),
                "share_delta": delta,
                "contribution": delta
                * math.log(float(actual_share[index]) / float(expected_share[index])),
            }
        )
    return rows


def variable_contribution(
    warehouse: CockpitWarehouse,
    catalog: Catalog,
    code: str,
    current_month: str,
    lag_months: int | None = None,
    dimension: str | None = None,
    value: Any = None,
) -> dict[str, Any]:
    """Decompose one PSI/CSI into per-bucket distribution contributions."""

    metric = catalog.metric(code)
    if metric.domain != "variables":
        raise ValueError(f"metric {code} is not a stability metric")
    feature = metric.extra.get("feature")
    kind = metric.extra.get("kind", "numeric")
    lag = lag_months if lag_months is not None else catalog.baseline_lag_months
    baseline_month = month_add(current_month, -lag)
    expected = _feature_values(warehouse, baseline_month, feature, dimension, value)
    actual = _feature_values(warehouse, current_month, feature, dimension, value)
    labels = DIMENSION_VALUE_LABELS.get(feature, {})
    rows = (
        _stability_bucket_rows(expected, actual, kind, labels)
        if expected and actual
        else []
    )
    rows.sort(key=lambda row: abs(row["contribution"]), reverse=True)
    total = sum(row["contribution"] for row in rows) if rows else None
    return {
        "metric_code": metric.code,
        "metric_name": metric.name,
        "feature": feature,
        "feature_label": metric.extra.get("feature_label"),
        "kind": kind,
        "current_month": current_month,
        "baseline_month": baseline_month,
        "lag_months": lag,
        "filters": {"dimension": dimension, "value": value},
        "total": total,
        "rows": rows,
        "top": rows[0] if rows else None,
        "note": (
            "各分箱贡献 = (当期占比 − 基线占比) × ln(当期占比 / 基线占比)，"
            "加总等于同口径 PSI/CSI（占比按 epsilon 裁剪）。"
        ),
    }



def _latest_per_group(
    points: Sequence[dict[str, Any]],
) -> list[dict[str, Any]]:
    """Keep the most recent non-null point per group."""

    latest: dict[Any, dict[str, Any]] = {}
    for point in points:
        if point.get("value") is None:
            continue
        key = point.get("group")
        previous = latest.get(key)
        if previous is None or str(point["period"]) > str(previous["period"]):
            latest[key] = point
    return list(latest.values())


def metric_breakdowns(
    warehouse: CockpitWarehouse,
    catalog: Catalog,
    code: str,
    as_of: str,
    lookback: int = 3,
    dimensions: Sequence[str] | None = None,
) -> dict[str, Any]:
    """Metric detail "总-分" view: latest total, per-dimension split, drift context.

    * business metrics (operational/risk) are split by customer type & channel;
    * stability metrics are decomposed into per-bucket distribution contributions.
    """

    metric = catalog.metric(code)
    dims = [
        dimension
        for dimension in (dimensions or DEFAULT_METRIC_BREAKDOWNS)
        if dimension in DIMENSION_COLUMNS
    ]
    start = month_add(as_of, -(max(1, lookback) - 1))
    payload: dict[str, Any] = {
        "metric": metric.to_dict(),
        "as_of": as_of,
        "window": {"start": start, "end": as_of},
        "dimensions": [],
        "breakdowns": [],
        "stability": None,
        "variables": [],
    }
    if metric.domain == "variables":
        payload["stability"] = variable_contribution(
            warehouse, catalog, code, as_of
        )
        return payload

    total_points = metric_series(warehouse, catalog, code, start, as_of)
    total = _latest_per_group(total_points)
    payload["total"] = {
        "period": total[0]["period"] if total else None,
        "value": total[0]["value"] if total else None,
    }
    for dimension in dims:
        try:
            points = drilldown_series(
                warehouse, catalog, code, start, as_of, breakdown=dimension
            )
        except (ValueError, KeyError):
            try:
                points = metric_series(
                    warehouse, catalog, code, start, as_of, group_by=dimension
                )
            except ValueError:
                continue
        if not points or all(point.get("group") is None for point in points):
            continue
        latest = _latest_per_group(points)
        if not latest:
            continue
        rows = [
            {
                "group": str(point.get("group")),
                "label": dimension_value_label(dimension, point.get("group")),
                "value": point.get("value"),
                "period": point.get("period"),
                "base": point.get("base"),
                "weight": point.get("weight"),
            }
            for point in latest
        ]
        rows.sort(
            key=lambda row: (row["value"] is None, -abs(float(row["value"] or 0.0)))
        )
        payload["breakdowns"].append(
            {
                "dimension": dimension,
                "label": _BREAKDOWN_LABELS.get(dimension, dimension),
                "rows": rows,
            }
        )

    snapshot = variable_snapshot(warehouse, catalog, as_of)
    payload["variables"] = [
        {
            "code": item.code,
            "name": item.name,
            "value": snapshot["metrics"].get(item.code),
        }
        for item in catalog.by_domain("variables")
        if item.code in VARIABILITY_CONTEXT_METRICS
    ]
    payload["variables_window"] = {
        "current_month": snapshot["current_month"],
        "baseline_month": snapshot["baseline_month"],
        "lag_months": snapshot["lag_months"],
    }
    payload["dimensions"] = [
        item["dimension"] for item in payload["breakdowns"]
    ]
    return payload

