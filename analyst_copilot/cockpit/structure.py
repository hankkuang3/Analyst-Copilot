"""Structure (客群结构) and drawdown-matrix computations.

Kept separate from :mod:`analyst_copilot.cockpit.metrics` so the homepage
structure card can evolve without touching the core metric pipeline. All SQL is
read-only and goes through the warehouse guard.
"""

from __future__ import annotations

from typing import Any, Iterable

from analyst_copilot.cockpit.metrics import (
    _float,
    _int,
    dimension_column,
    dimension_value_label,
    month_add,
    safe_ratio,
    sql_filter,
)
from analyst_copilot.cockpit.warehouse import CockpitWarehouse

#: Natural ordering for bucket dimensions; unknown values sort last.
_DIMENSION_ORDERS = {
    "customer_type": ["new", "in_loan", "settled_0_3", "settled_3_6", "settled_6p"],
    "new_vs_existing": ["new", "existing"],
    "tenor": ["3", "6", "12", "24"],
    "ticket_bucket": ["<5k", "5-10k", "10-20k", "20-50k", "≥50k", "未放款"],
    "pricing_bucket": ["<8%", "8-12%", "12-18%", "18-24%", "≥24%"],
    "risk_grade": ["A", "B", "C", "D"],
}

DIMENSION_LABELS = {
    "customer_type": "新老客（五档）",
    "new_vs_existing": "新老客",
    "tenor": "期限",
    "ticket_bucket": "件均",
    "pricing_bucket": "定价",
    "risk_grade": "风险分档",
    "channel": "渠道",
    "product": "产品",
    "segment": "客群",
    "region": "区域",
}


def _sort_dimension_values(dimension: str, values: Iterable[Any]) -> list[str]:
    order = _DIMENSION_ORDERS.get(dimension)
    present = {str(value) for value in values}
    if not order:
        return sorted(present)
    ranked = [value for value in order if value in present]
    return ranked + sorted(present - set(ranked))


def structure_snapshot(
    warehouse: CockpitWarehouse,
    as_of: str,
    dimension: str = "customer_type",
    lookback: int = 1,
    filter_dimension: str | None = None,
    filter_value: Any = None,
) -> dict[str, Any]:
    """Break the application funnel down by one structure dimension.

    Powers the homepage 客群结构 card: 规模 / 金额 / 件均 / 期限 / 定价 /
    转化 / 结构占比. Returns an empty row list when the filtered slice has no
    applications (no synthetic fill).
    """

    column = dimension_column(dimension)
    where, params = sql_filter(filter_dimension, filter_value)
    start = month_add(as_of, -(max(1, lookback) - 1))
    frame = warehouse.query_df(
        f"""
        SELECT {column} AS group_value,
               COUNT(*) AS apply_cnt,
               COALESCE(SUM(approved), 0) AS pass_cnt,
               COALESCE(SUM(disbursed), 0) AS disburse_cnt,
               COUNT(DISTINCT person_id) AS person_cnt,
               COALESCE(SUM(CASE WHEN disbursed = 1 THEN loan_amount ELSE 0 END), 0) AS disburse_amount,
               COALESCE(SUM(CASE WHEN approved = 1 THEN credit_limit ELSE 0 END), 0) AS credit_limit_total,
               COALESCE(AVG(CASE WHEN disbursed = 1 THEN loan_amount END), 0) AS avg_ticket,
               COALESCE(AVG(CASE WHEN disbursed = 1 THEN term END), 0) AS avg_term,
               COALESCE(AVG(pricing), 0) AS avg_pricing
        FROM fact_application
        WHERE apply_month BETWEEN ? AND ?{where}
        GROUP BY {column}
        """,
        [start, as_of, *params],
    )
    records = frame.to_dict(orient="records")
    order = _sort_dimension_values(dimension, (row["group_value"] for row in records))
    records.sort(key=lambda row: order.index(str(row["group_value"])))

    rows: list[dict[str, Any]] = []
    total_disburse = 0.0
    total_credit = 0.0
    for record in records:
        apply_cnt = _int(record.get("apply_cnt"))
        pass_cnt = _int(record.get("pass_cnt"))
        disburse_cnt = _int(record.get("disburse_cnt"))
        disburse_amount = _float(record.get("disburse_amount"))
        credit_total = _float(record.get("credit_limit_total"))
        total_disburse += disburse_amount
        total_credit += credit_total
        group = str(record.get("group_value"))
        rows.append(
            {
                "group": group,
                "label": dimension_value_label(dimension, group),
                "apply_cnt": apply_cnt,
                "pass_cnt": pass_cnt,
                "disburse_cnt": disburse_cnt,
                "person_cnt": _int(record.get("person_cnt")),
                "disburse_amount": disburse_amount,
                "credit_limit_total": credit_total,
                "avg_ticket": _float(record.get("avg_ticket")),
                "avg_term": _float(record.get("avg_term")),
                "avg_pricing": _float(record.get("avg_pricing")),
                "pass_rate": safe_ratio(pass_cnt, apply_cnt),
                "disburse_rate": safe_ratio(disburse_cnt, pass_cnt),
                "utilization": safe_ratio(disburse_amount, credit_total),
            }
        )
    for row in rows:
        row["disburse_share"] = safe_ratio(row["disburse_amount"], total_disburse)
        row["credit_share"] = safe_ratio(row["credit_limit_total"], total_credit)

    totals = {
        "apply_cnt": sum(row["apply_cnt"] for row in rows),
        "pass_cnt": sum(row["pass_cnt"] for row in rows),
        "disburse_cnt": sum(row["disburse_cnt"] for row in rows),
        "person_cnt": sum(row["person_cnt"] for row in rows),
        "disburse_amount": round(total_disburse, 2),
        "credit_limit_total": round(total_credit, 2),
    }
    totals["pass_rate"] = safe_ratio(totals["pass_cnt"], totals["apply_cnt"])
    totals["disburse_rate"] = safe_ratio(totals["disburse_cnt"], totals["pass_cnt"])
    totals["avg_ticket"] = safe_ratio(totals["disburse_amount"], totals["disburse_cnt"])
    totals["utilization"] = safe_ratio(
        totals["disburse_amount"], totals["credit_limit_total"]
    )
    totals["avg_term"] = (
        sum(row["avg_term"] * row["disburse_cnt"] for row in rows) / totals["disburse_cnt"]
        if totals["disburse_cnt"]
        else 0.0
    )
    totals["avg_pricing"] = (
        sum(row["avg_pricing"] * row["apply_cnt"] for row in rows) / totals["apply_cnt"]
        if totals["apply_cnt"]
        else 0.0
    )
    stages = [
        {"stage": "apply", "label": "申请", "value": totals["apply_cnt"], "rate": None},
        {
            "stage": "pass",
            "label": "审批通过",
            "value": totals["pass_cnt"],
            "rate": totals["pass_rate"],
        },
        {
            "stage": "disburse",
            "label": "放款",
            "value": totals["disburse_cnt"],
            "rate": totals["disburse_rate"],
        },
    ]
    return {
        "as_of": as_of,
        "window": {"start": start, "end": as_of},
        "dimension": dimension,
        "dimension_label": DIMENSION_LABELS.get(dimension, dimension),
        "filters": {"dimension": filter_dimension, "value": filter_value},
        "rows": rows,
        "totals": totals,
        "funnel": {"stages": stages, "credit": totals["credit_limit_total"]},
        "empty": not rows,
    }


def drawdown_matrix(
    warehouse: CockpitWarehouse,
    as_of: str,
    row_dimension: str = "customer_type",
    col_dimension: str = "tenor",
    lookback: int = 1,
    filter_dimension: str | None = None,
    filter_value: Any = None,
) -> dict[str, Any]:
    """Cross-tab (drawdown matrix) of applications / disbursements by two dims.

    Returns counts, disbursed amount and row-normalised amount shares. Empty
    cells are real zeros (no applications), not imputed values.
    """

    row_column = dimension_column(row_dimension)
    col_column = dimension_column(col_dimension)
    where, params = sql_filter(filter_dimension, filter_value)
    start = month_add(as_of, -(max(1, lookback) - 1))
    frame = warehouse.query_df(
        f"""
        SELECT {row_column} AS row_value,
               {col_column} AS col_value,
               COUNT(*) AS apply_cnt,
               COALESCE(SUM(disbursed), 0) AS disburse_cnt,
               COALESCE(SUM(CASE WHEN disbursed = 1 THEN loan_amount ELSE 0 END), 0) AS disburse_amount,
               COALESCE(SUM(CASE WHEN approved = 1 THEN credit_limit ELSE 0 END), 0) AS credit_limit_total
        FROM fact_application
        WHERE apply_month BETWEEN ? AND ?{where}
        GROUP BY {row_column}, {col_column}
        """,
        [start, as_of, *params],
    )
    records = frame.to_dict(orient="records")
    row_values = _sort_dimension_values(
        row_dimension, (record["row_value"] for record in records)
    )
    col_values = _sort_dimension_values(
        col_dimension, (record["col_value"] for record in records)
    )
    counts = [[0] * len(col_values) for _ in row_values]
    amounts = [[0.0] * len(col_values) for _ in row_values]
    row_index = {value: index for index, value in enumerate(row_values)}
    col_index = {value: index for index, value in enumerate(col_values)}
    for record in records:
        row = row_index[str(record["row_value"])]
        col = col_index[str(record["col_value"])]
        counts[row][col] = _int(record.get("apply_cnt"))
        amounts[row][col] = round(_float(record.get("disburse_amount")), 2)
    percent: list[list[float]] = []
    for amount_row in amounts:
        total = sum(amount_row)
        percent.append(
            [round(cell / total * 100.0, 2) if total else 0.0 for cell in amount_row]
        )
    return {
        "as_of": as_of,
        "window": {"start": start, "end": as_of},
        "row_dimension": row_dimension,
        "col_dimension": col_dimension,
        "row_label": DIMENSION_LABELS.get(row_dimension, row_dimension),
        "col_label": DIMENSION_LABELS.get(col_dimension, col_dimension),
        "rows": row_values,
        "row_labels": [dimension_value_label(row_dimension, value) for value in row_values],
        "cols": col_values,
        "col_labels": [dimension_value_label(col_dimension, value) for value in col_values],
        "counts": counts,
        "amount": amounts,
        "percent": percent,
    }


