"""Model ordering drift and risk-rank inversion monitoring.

Display-only analytics over ``fact_repayment`` (which already carries the model
scores per loan). No automatic action is ever triggered: results feed the
cockpit's 模型监控 card and the alert centre.
"""

from __future__ import annotations

from typing import Any

import pandas as pd

from analyst_copilot.cockpit.detection import (
    auc_score,
    ks_statistic,
    rank_inversion_pairs,
)
from analyst_copilot.cockpit.warehouse import CockpitWarehouse, month_add

MODEL_COLUMNS = {
    "anti_fraud": "anti_fraud_score",
    "credit": "credit_score",
    "limit": "limit_score",
    "pricing": "pricing_score",
    "inlife": "inlife_score",
    "postloan": "postloan_score",
}
MODEL_LABELS = {
    "anti_fraud": "反欺诈模型",
    "credit": "信用模型",
    "limit": "额度模型",
    "pricing": "定价模型",
    "inlife": "贷中模型（MOB3）",
    "postloan": "贷后模型（MOB6）",
}
#: Fixed MOB the behaviour models are defined at.
MODEL_MOB = {"inlife": 3, "postloan": 6}


def resolve_model(model: str) -> tuple[str, int]:
    """Return ``(score column, default MOB)`` for a model code."""

    if model not in MODEL_COLUMNS:
        raise ValueError(
            f"unknown model {model!r}; expected one of {sorted(MODEL_COLUMNS)}"
        )
    return MODEL_COLUMNS[model], MODEL_MOB.get(model, 3)


def _load_scores(
    warehouse: CockpitWarehouse,
    column: str,
    mob: int,
    start: str,
    end: str,
    dimension: str | None = None,
    value: Any = None,
) -> pd.DataFrame:
    where = ""
    params: list[Any] = []
    if dimension and value not in (None, ""):
        from analyst_copilot.cockpit.metrics import DIMENSION_COLUMNS

        where = f" AND {DIMENSION_COLUMNS[dimension]} = ?"
        params.append(value)
    return warehouse.query_df(
        f"""
        SELECT {column} AS score, dpd, cohort, period
        FROM fact_repayment
        WHERE mob = ? AND period BETWEEN ? AND ? AND {column} IS NOT NULL{where}
        """,
        [mob, start, end, *params],
    )


def _empty_inversion(as_of: str, model: str, mob: int, lookback: int) -> dict[str, Any]:
    return {
        "as_of": as_of,
        "model": model,
        "model_label": MODEL_LABELS.get(model, model),
        "mob": mob,
        "window": {"start": month_add(as_of, -(max(1, lookback) - 1)), "end": as_of},
        "bins": [],
        "inversions": [],
        "inversion_rate": None,
        "max_gap": None,
        "monotonic": True,
        "n": 0,
        "bad_rate": None,
        "sufficient_sample": False,
    }


def rank_inversion_snapshot(
    warehouse: CockpitWarehouse,
    as_of: str,
    model: str = "credit",
    mob: int | None = None,
    bins: int = 10,
    lookback: int = 3,
    min_sample: int = 200,
    tolerance: float = 0.01,
    dimension: str | None = None,
    value: Any = None,
) -> dict[str, Any]:
    """Score-bin bad rates and any adjacent rank inversions.

    A model with correct risk ordering should show a **non-increasing** bad
    rate from the lowest score bin to the highest. Any adjacent pair that moves
    the wrong way by more than ``tolerance`` is reported.
    """

    column, default_mob = resolve_model(model)
    mob = default_mob if mob is None else int(mob)
    start = month_add(as_of, -(max(1, lookback) - 1))
    frame = _load_scores(warehouse, column, mob, start, as_of, dimension, value)
    if frame.empty:
        return _empty_inversion(as_of, model, mob, lookback)
    frame = frame.copy()
    frame["bad"] = (frame["dpd"] >= 30).astype(int)
    unique_scores = int(frame["score"].nunique())
    quantiles = max(2, min(int(bins), unique_scores))
    try:
        frame["score_bin"] = pd.qcut(frame["score"], q=quantiles, duplicates="drop")
    except ValueError:
        return _empty_inversion(as_of, model, mob, lookback)
    grouped = (
        frame.groupby("score_bin", observed=True)
        .agg(
            low=("score", "min"),
            high=("score", "max"),
            n=("score", "size"),
            bad_cnt=("bad", "sum"),
        )
        .reset_index()
    )
    grouped = grouped.sort_values("low")
    bin_rows: list[dict[str, Any]] = []
    for record in grouped.to_dict(orient="records"):
        count = int(record["n"])
        bad_cnt = int(record["bad_cnt"])
        bin_rows.append(
            {
                "label": f"{float(record['low']):.0f}-{float(record['high']):.0f}",
                "low": float(record["low"]),
                "high": float(record["high"]),
                "n": count,
                "bad_cnt": bad_cnt,
                "bad_rate": bad_cnt / count if count else None,
            }
        )
    labels = [row["label"] for row in bin_rows]
    bad_rates = [row["bad_rate"] or 0.0 for row in bin_rows]
    inversions = rank_inversion_pairs(labels, bad_rates, tolerance)
    total = int(sum(row["n"] for row in bin_rows))
    bad_total = int(sum(row["bad_cnt"] for row in bin_rows))
    return {
        "as_of": as_of,
        "model": model,
        "model_label": MODEL_LABELS.get(model, model),
        "mob": mob,
        "window": {"start": start, "end": as_of},
        "bins": bin_rows,
        "inversions": inversions,
        "inversion_rate": len(inversions) / max(1, len(bin_rows) - 1),
        "max_gap": max((item["gap"] for item in inversions), default=0.0),
        "monotonic": not inversions,
        "n": total,
        "bad_rate": bad_total / total if total else None,
        "sufficient_sample": total >= min_sample,
    }


def model_ordering_drift(
    warehouse: CockpitWarehouse,
    as_of: str,
    model: str = "credit",
    mob: int | None = None,
    lookback: int = 12,
    min_sample: int = 100,
    dimension: str | None = None,
    value: Any = None,
) -> dict[str, Any]:
    """Monthly AUC / KS of a model's risk ordering (cohort x fixed MOB).

    ``auc`` is computed on ``-score`` so a value above 0.5 means the model puts
    bad loans in the higher-risk (lower score) tail, i.e. orders risk correctly.
    """

    column, default_mob = resolve_model(model)
    mob = default_mob if mob is None else int(mob)
    start = month_add(as_of, -(max(1, lookback) - 1))
    frame = _load_scores(warehouse, column, mob, start, as_of, dimension, value)
    labels = MODEL_LABELS.get(model, model)
    if frame.empty:
        return {
            "as_of": as_of,
            "model": model,
            "model_label": labels,
            "mob": mob,
            "window": {"start": start, "end": as_of},
            "series": [],
            "latest": None,
            "auc_change": None,
            "ks_change": None,
            "n": 0,
        }
    series: list[dict[str, Any]] = []
    for cohort, part in frame.groupby("cohort", sort=True):
        scores = part["score"].to_numpy(dtype=float)
        bad = (part["dpd"] >= 30).to_numpy(dtype=int)
        auc = auc_score(-scores, bad)
        ks = ks_statistic(-scores, bad)
        series.append(
            {
                "period": str(cohort),
                "n": int(len(part)),
                "bad_cnt": int(bad.sum()),
                "bad_rate": float(bad.mean()) if len(bad) else None,
                "auc": auc,
                "ks": ks,
                "reliable": len(part) >= min_sample,
            }
        )
    latest = series[-1] if series else None
    previous = series[-2] if len(series) > 1 else None
    return {
        "as_of": as_of,
        "model": model,
        "model_label": labels,
        "mob": mob,
        "window": {"start": start, "end": as_of},
        "series": series,
        "latest": latest,
        "auc_change": (
            (latest["auc"] - previous["auc"])
            if latest and previous and latest["auc"] is not None and previous["auc"] is not None
            else None
        ),
        "ks_change": (
            (latest["ks"] - previous["ks"])
            if latest and previous and latest["ks"] is not None and previous["ks"] is not None
            else None
        ),
        "n": int(len(frame)),
    }

