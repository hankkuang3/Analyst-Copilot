from collections.abc import Sequence
import math
from typing import TypeVar

import numpy as np

from analyst_copilot.tool_audit import audited_tool

T = TypeVar("T")


def _finite_values(values: Sequence[float], name: str) -> np.ndarray:
    array = np.asarray(values, dtype=float)
    if array.size == 0 or not np.isfinite(array).all():
        raise ValueError(f"{name} must contain at least one finite numeric value")
    return array


@audited_tool("metric_tool.population_stability_index")
def population_stability_index(
    expected: Sequence[float],
    actual: Sequence[float],
    bins: int = 10,
    epsilon: float = 1e-6,
) -> float:
    if bins < 2:
        raise ValueError("bins must be at least 2")
    if not 0 < epsilon < 0.1:
        raise ValueError("epsilon must be between 0 and 0.1")
    baseline = _finite_values(expected, "expected")
    comparison = _finite_values(actual, "actual")
    edges = np.unique(np.quantile(baseline, np.linspace(0, 1, bins + 1)))
    if edges.size < 2:
        edges = np.array([-np.inf, np.inf])
    else:
        edges[0], edges[-1] = -np.inf, np.inf

    baseline_counts = np.histogram(baseline, bins=edges)[0].astype(float)
    comparison_counts = np.histogram(comparison, bins=edges)[0].astype(float)
    expected_share = np.clip(baseline_counts / baseline.size, epsilon, None)
    actual_share = np.clip(comparison_counts / comparison.size, epsilon, None)
    return float(np.sum((actual_share - expected_share) * np.log(actual_share / expected_share)))


@audited_tool("metric_tool.ks_statistic")
def ks_statistic(labels: Sequence[int], scores: Sequence[float]) -> float:
    target = np.asarray(labels, dtype=int)
    values = _finite_values(scores, "scores")
    if target.size != values.size or not np.isin(target, [0, 1]).all():
        raise ValueError("labels must be a binary sequence matching scores in length")
    if not np.any(target == 0) or not np.any(target == 1):
        raise ValueError("KS requires at least one positive and one negative label")

    thresholds = np.sort(np.unique(values))
    positive = values[target == 1]
    negative = values[target == 0]
    positive_cdf = np.searchsorted(np.sort(positive), thresholds, side="right") / positive.size
    negative_cdf = np.searchsorted(np.sort(negative), thresholds, side="right") / negative.size
    return float(np.max(np.abs(positive_cdf - negative_cdf)))


@audited_tool("metric_tool.migration_matrix")
def migration_matrix(
    previous: Sequence[T],
    current: Sequence[T],
) -> dict[str, dict[str, int]]:
    if len(previous) != len(current) or not previous:
        raise ValueError("previous and current must be non-empty sequences of equal length")
    labels = sorted({str(value) for value in previous} | {str(value) for value in current})
    matrix = {source: {target: 0 for target in labels} for source in labels}
    for source, target in zip(previous, current, strict=True):
        matrix[str(source)][str(target)] += 1
    return matrix


@audited_tool("metric_tool.bad_debt_recovery_rate")
def bad_debt_recovery_rate(recovered_amount: float, bad_debt_amount: float) -> float:
    if not math.isfinite(recovered_amount) or not math.isfinite(bad_debt_amount):
        raise ValueError("amounts must be finite")
    if recovered_amount < 0 or bad_debt_amount <= 0 or recovered_amount > bad_debt_amount:
        raise ValueError("amounts must satisfy 0 <= recovered_amount <= bad_debt_amount")
    return recovered_amount / bad_debt_amount
