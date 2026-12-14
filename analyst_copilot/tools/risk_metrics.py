import math
from typing import Any

import pandas as pd

from analyst_copilot.mcp_tools.metric_tool import (
    bad_debt_recovery_rate,
    ks_statistic,
    migration_matrix,
    population_stability_index,
)
from analyst_copilot.tool_audit import audited_tool


def _require_columns(dataframe: pd.DataFrame, required: set[str]) -> None:
    missing = required.difference(dataframe.columns)
    if missing:
        raise ValueError(f"dataframe is missing required columns: {', '.join(sorted(missing))}")
    if dataframe.empty:
        raise ValueError("dataframe must not be empty")


@audited_tool("risk_metrics.calculate_m1_bad_rate")
def calculate_m1_bad_rate(dataframe: pd.DataFrame) -> list[dict[str, Any]]:
    """Calculate monthly M1 bad-debt rates from monthly aggregate query results.

    Args:
        dataframe: Non-empty results with ``period``, ``account_count``, and
            ``m1_bad_accounts`` columns. Counts represent fictional Singapore
            credit-card observation cohorts; no real portfolio data is expected.

    Returns:
        Rows in input order with the original fields and ``m1_bad_rate`` replaced
        by ``m1_bad_accounts / account_count`` as a fraction in [0, 1].

    Business definition:
        For each monthly cohort, M1 rate is the number of synthetic accounts
        reaching the demo's M1 delinquency status divided by the cohort's
        observed account count. This is a demo definition, not an institution's
        production delinquency policy.
    """
    _require_columns(dataframe, {"period", "account_count", "m1_bad_accounts"})
    result: list[dict[str, Any]] = []
    for row in dataframe.to_dict(orient="records"):
        account_count = float(row["account_count"])
        bad_accounts = float(row["m1_bad_accounts"])
        if not math.isfinite(account_count) or not math.isfinite(bad_accounts):
            raise ValueError("account_count and m1_bad_accounts must be finite")
        if account_count <= 0 or not 0 <= bad_accounts <= account_count:
            raise ValueError("counts must satisfy account_count > 0 and 0 <= m1_bad_accounts <= account_count")
        result.append({**row, "m1_bad_rate": bad_accounts / account_count})
    return result


@audited_tool("risk_metrics.calculate_psi")
def calculate_psi(dataframe: pd.DataFrame) -> float:
    """Calculate score-distribution PSI between the earliest and latest periods.

    Args:
        dataframe: Non-empty query results with ``period`` and ``score`` columns
            for the baseline and comparison periods. This is intended for
            fictional Singapore credit-card risk-score monitoring data.

    Returns:
        Non-negative population stability index as a float.

    Business definition:
        Uses the earliest period as the expected population and the latest
        period as actual. Baseline quantiles define 10 bins; empty proportions
        are clipped to 1e-6. This is a distribution-shift indicator, not proof
        of causation or a decision threshold.
    """
    _require_columns(dataframe, {"period", "score"})
    periods = sorted(dataframe["period"].dropna().unique())
    if len(periods) < 2:
        raise ValueError("PSI requires at least two distinct non-null periods")
    baseline = dataframe.loc[dataframe["period"] == periods[0], "score"]
    comparison = dataframe.loc[dataframe["period"] == periods[-1], "score"]
    return population_stability_index(
        baseline.tolist(),
        comparison.tolist(),
        bins=10,
        epsilon=1e-6,
    )


@audited_tool("risk_metrics.calculate_ks")
def calculate_ks(dataframe: pd.DataFrame) -> float:
    """Calculate the KS statistic for the latest period's score and M1 labels.

    Args:
        dataframe: Non-empty results with ``period``, ``score``, and binary
            ``m1_bad`` columns from fictional Singapore credit-card observations.

    Returns:
        Maximum absolute gap between the positive and negative score empirical
        cumulative distributions, in [0, 1].

    Business definition:
        Uses only the latest period and treats ``m1_bad=1`` as the positive M1
        outcome. KS describes separation in this synthetic sample; it is not a
        lending decision or production model approval criterion.
    """
    _require_columns(dataframe, {"period", "score", "m1_bad"})
    periods = dataframe["period"].dropna()
    if periods.empty:
        raise ValueError("period must contain at least one non-null value")
    latest = dataframe.loc[dataframe["period"] == periods.max()]
    return ks_statistic(
        latest["m1_bad"].astype(int).tolist(),
        latest["score"].astype(float).tolist(),
    )


@audited_tool("risk_metrics.calculate_score_migration_matrix")
def calculate_score_migration_matrix(dataframe: pd.DataFrame) -> dict[str, dict[str, int]]:
    """Count score-band transitions for matched accounts across two periods.

    Args:
        dataframe: Non-empty rows with ``account_id``, ``period``, and
            ``score_band`` for the earliest and latest periods. Account IDs and
            bands must be synthetic.

    Returns:
        A nested mapping ``{previous_band: {current_band: account_count}}``.

    Business definition:
        For each account observed in the earliest and latest periods, count the
        transition from its earliest-period score band to its latest-period
        score band. Accounts missing either comparison period are excluded.
        This descriptive matrix is not a recommendation to change strategy.
    """
    _require_columns(dataframe, {"account_id", "period", "score_band"})
    periods = sorted(dataframe["period"].dropna().unique())
    if len(periods) < 2:
        raise ValueError("score migration requires at least two distinct non-null periods")

    comparison = dataframe.loc[dataframe["period"].isin([periods[0], periods[-1]])]
    period_counts = comparison.groupby("account_id")["period"].nunique()
    matched_ids = period_counts[period_counts == 2].index
    comparison = comparison.loc[comparison["account_id"].isin(matched_ids)].sort_values(
        ["period"]
    )
    grouped = comparison.groupby("account_id", sort=True)
    first = grouped.first()
    last = grouped.last()
    if first.empty:
        raise ValueError("no accounts are available in both comparison periods")
    return migration_matrix(first["score_band"].tolist(), last["score_band"].tolist())


@audited_tool("risk_metrics.calculate_simulated_recovery_rate")
def calculate_simulated_recovery_rate(dataframe: pd.DataFrame) -> float:
    """Calculate recovery rate from the latest-period aggregate amounts.

    Args:
        dataframe: Non-empty results with ``recovered_amount`` and
            ``bad_debt_amount`` columns, filtered to the latest observation
            period and aggregated over fictional Singapore card accounts.

    Returns:
        Recovered amount divided by bad-debt amount as a fraction in [0, 1].

    Business definition:
        Recovery rate is total simulated recovered amount / total simulated
        bad-debt amount. It is an illustrative portfolio measure and does not
        imply collection effectiveness or a production target.
    """
    _require_columns(dataframe, {"recovered_amount", "bad_debt_amount"})
    if len(dataframe) != 1:
        raise ValueError("recovery-rate input must contain exactly one aggregate row")
    row = dataframe.iloc[0]
    return bad_debt_recovery_rate(
        float(row["recovered_amount"]),
        float(row["bad_debt_amount"]),
    )
