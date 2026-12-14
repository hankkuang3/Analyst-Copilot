"""Statistical drift detection and data-quality gates for monitoring alerts.

Everything in this module is a pure function over already-fetched metric
series, so the logic can be unit-tested without a warehouse and reused by the
alert center, the drill-down report and future report templates.

Design notes
------------
* **Robust z-score** uses median / MAD instead of mean / std so a single prior
  spike cannot inflate the scale and hide the next anomaly.
* **Rolling percentile** (P1/P99) catches regime shifts that a fixed relative
  threshold misses.
* **Benjamini-Hochberg FDR** controls false discoveries when many metrics are
  scanned at once (8 business metrics x ~12 months).
* **Data-quality gate** (`series_quality`) blocks alerts whose denominator is
  too small or whose series is missing / null / negative, so the cockpit never
  quotes a number that the underlying data cannot support.
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from statistics import NormalDist, median
from typing import Any, Iterable, Sequence

#: Cap applied to the robust z-score when a flat history (MAD = 0) moves.
Z_CAP = 10.0

#: MAD -> standard deviation consistency factor for normally distributed data.
_MAD_TO_SIGMA = 1.4826

QUALITY_LABELS = {
    "missing_period": "缺少月度数据",
    "null_value": "指标空值",
    "negative_value": "指标为负",
    "insufficient_sample": "样本量不足",
}

BLOCK = "block"
WARN = "warn"


def _as_floats(values: Iterable[float]) -> list[float]:
    return [float(value) for value in values]


def median_absolute_deviation(
    values: Sequence[float], center: float | None = None
) -> float:
    """Median absolute deviation from ``center`` (defaults to the median)."""

    if not values:
        return 0.0
    pivot = median(values) if center is None else float(center)
    return median([abs(value - pivot) for value in values])


def robust_zscore(value: float, history: Sequence[float]) -> float | None:
    """Robust z-score ``(value - median) / (1.4826 * MAD)``.

    Returns ``None`` when there is not enough history (fewer than three
    points). A constant history (MAD = 0) yields ``0.0`` for an unchanged
    value and a capped ``+-Z_CAP`` when the value moves, because any move off
    a flat baseline is a genuine surprise.
    """

    history = _as_floats(history)
    if len(history) < 3:
        return None
    center = median(history)
    scale = _MAD_TO_SIGMA * median_absolute_deviation(history, center)
    if scale <= 0:
        return 0.0 if value == center else math.copysign(Z_CAP, value - center)
    return (float(value) - center) / scale


def ewma(values: Sequence[float], alpha: float = 0.3) -> list[float]:
    """Exponentially weighted moving average, seeded with the first value."""

    values = _as_floats(values)
    if not values:
        return []
    if not 0 < alpha <= 1:
        raise ValueError("alpha must be in (0, 1]")
    result = [values[0]]
    for value in values[1:]:
        result.append(alpha * value + (1 - alpha) * result[-1])
    return result


def ewma_last(values: Sequence[float], alpha: float = 0.3) -> float | None:
    """Last EWMA value of the series (``None`` for an empty series)."""

    series = ewma(values, alpha)
    return series[-1] if series else None


def percentile(values: Sequence[float], q: float) -> float | None:
    """Linear-interpolated percentile for ``q`` in ``[0, 1]``."""

    values = sorted(_as_floats(values))
    if not values:
        return None
    if not 0 <= q <= 1:
        raise ValueError("q must be in [0, 1]")
    if len(values) == 1:
        return values[0]
    position = q * (len(values) - 1)
    lower = math.floor(position)
    upper = math.ceil(position)
    if lower == upper:
        return values[lower]
    weight = position - lower
    return values[lower] * (1 - weight) + values[upper] * weight


def empirical_percentile(values: Sequence[float], value: float) -> float:
    """Fraction of ``values`` at or below ``value`` (midpoint for ties)."""

    values = _as_floats(values)
    if not values:
        return 0.0
    below = sum(1 for item in values if item < value)
    equal = sum(1 for item in values if item == value)
    return (below + 0.5 * equal) / len(values)


def two_sided_p_value(zscore: float) -> float:
    """Normal-approximation two-sided p-value for a (robust) z-score."""

    normal = NormalDist()
    return max(0.0, min(1.0, 2 * (1 - normal.cdf(abs(float(zscore))))))


def benjamini_hochberg(p_values: Sequence[float], q: float = 0.1) -> list[bool]:
    """Benjamini-Hochberg step-up FDR control.

    Returns a boolean mask aligned with ``p_values`` where ``True`` marks a
    rejected null hypothesis (the signal survives FDR control at level
    ``q``).
    """

    total = len(p_values)
    if total == 0:
        return []
    if not 0 < q < 1:
        raise ValueError("q must be in (0, 1)")
    ordered = sorted(range(total), key=lambda index: p_values[index])
    cutoff = 0
    for rank, index in enumerate(ordered, start=1):
        if p_values[index] <= q * rank / total:
            cutoff = rank
    rejected = [False] * total
    for rank, index in enumerate(ordered, start=1):
        if rank <= cutoff:
            rejected[index] = True
    return rejected


@dataclass(frozen=True)
class StatEvidence:
    """Robust statistics for one observation against its trailing window."""

    zscore: float
    p_value: float
    percentile: float
    ewma: float
    median: float
    mad: float
    p_low: float
    p_high: float
    window: int

    def as_dict(self) -> dict[str, Any]:
        return {
            "zscore": round(self.zscore, 4),
            "p_value": round(self.p_value, 6),
            "percentile": round(self.percentile, 4),
            "ewma": round(self.ewma, 6),
            "median": round(self.median, 6),
            "mad": round(self.mad, 6),
            "p_low": round(self.p_low, 6),
            "p_high": round(self.p_high, 6),
            "window": self.window,
        }


def statistical_evidence(
    values: Sequence[float],
    index: int,
    *,
    window: int = 6,
    alpha: float = 0.3,
    low_q: float = 0.01,
    high_q: float = 0.99,
    min_history: int = 3,
) -> StatEvidence | None:
    """Robust evidence for ``values[index]`` versus the prior ``window`` points.

    ``None`` when the point is outside the series or lacks enough history.
    """

    if index <= 0 or index >= len(values):
        return None
    history = _as_floats(values[max(0, index - max(1, window)) : index])
    required = max(3, int(min_history))
    if len(history) < required:
        return None
    current = float(values[index])
    zscore = robust_zscore(current, history)
    if zscore is None:
        return None
    center = median(history)
    smoothed = ewma_last(history, alpha)
    low = percentile(history, low_q)
    high = percentile(history, high_q)
    return StatEvidence(
        zscore=zscore,
        p_value=two_sided_p_value(zscore),
        percentile=empirical_percentile(history, current),
        ewma=center if smoothed is None else smoothed,
        median=center,
        mad=median_absolute_deviation(history, center),
        p_low=center if low is None else low,
        p_high=center if high is None else high,
        window=len(history),
    )
@dataclass(frozen=True)
class QualityIssue:
    """One data-quality finding for a metric series (or the raw warehouse)."""

    metric_code: str
    metric_name: str
    period: str | None
    issue: str
    severity: str
    detail: str

    @property
    def label(self) -> str:
        return QUALITY_LABELS.get(self.issue, self.issue)

    def as_dict(self) -> dict[str, Any]:
        return {
            "metric_code": self.metric_code,
            "metric_name": self.metric_name,
            "period": self.period,
            "issue": self.issue,
            "label": self.label,
            "severity": self.severity,
            "detail": self.detail,
        }


def series_quality(
    *,
    metric_code: str,
    metric_name: str,
    expected_periods: Sequence[str],
    points: Sequence[tuple[str, float | None, float | None]],
    min_sample: float | None = None,
) -> list[QualityIssue]:
    """Validate one metric series before it is allowed to raise alerts.

    ``points`` are ``(period, value, sample)`` triples. A ``block`` issue means
    that period must not produce an alert; a ``warn`` issue is reported but
    keeps the period eligible (e.g. a gap far back in the baseline).
    """

    issues: list[QualityIssue] = []
    observed = {period: (value, sample) for period, value, sample in points}
    latest = expected_periods[-1] if expected_periods else None

    for period in expected_periods:
        if period in observed:
            continue
        issues.append(
            QualityIssue(
                metric_code=metric_code,
                metric_name=metric_name,
                period=period,
                issue="missing_period",
                severity=BLOCK if period == latest else WARN,
                detail=f"{period} 无数据，无法计算{metric_name}",
            )
        )

    for period, value, sample in points:
        if value is None:
            issues.append(
                QualityIssue(
                    metric_code=metric_code,
                    metric_name=metric_name,
                    period=period,
                    issue="null_value",
                    severity=BLOCK,
                    detail=f"{period} {metric_name} 为空值，跳过该期告警",
                )
            )
            continue
        if value < 0:
            issues.append(
                QualityIssue(
                    metric_code=metric_code,
                    metric_name=metric_name,
                    period=period,
                    issue="negative_value",
                    severity=BLOCK,
                    detail=f"{period} {metric_name} 为负数（{value:g}），疑似数据错误",
                )
            )
        if min_sample is not None and sample is not None and sample < min_sample:
            issues.append(
                QualityIssue(
                    metric_code=metric_code,
                    metric_name=metric_name,
                    period=period,
                    issue="insufficient_sample",
                    severity=BLOCK,
                    detail=(
                        f"{period} 分母/样本 {sample:g} < 最小样本 {min_sample:g}，"
                        "抑制该期告警"
                    ),
                )
            )
    return issues


def blocked_periods(issues: Iterable[QualityIssue]) -> set[str]:
    """Periods that must not raise alerts because of a ``block`` issue."""

    return {
        issue.period
        for issue in issues
        if issue.severity == BLOCK and issue.period is not None
    }


def worst_severity(issues: Iterable[QualityIssue]) -> str:
    """``block`` if any blocking issue exists, else ``warn``, else ``ok``."""

    severities = {issue.severity for issue in issues}
    if BLOCK in severities:
        return BLOCK
    if WARN in severities:
        return WARN
    return "ok"


def auc_score(
    scores: Sequence[float], labels: Sequence[int]
) -> float | None:
    """Rank-based AUC (probability that a positive outranks a negative).

    ``labels`` must be 0/1; ``1`` is the positive (bad) class. The function is
    direction-agnostic: pass ``-model_score`` when a higher model score means
    lower risk, and an AUC above 0.5 then indicates correct risk ordering.
    Returns ``None`` when either class is empty.
    """

    pairs: list[tuple[float, int]] = []
    for score, label in zip(scores, labels):
        try:
            value = float(score)
        except (TypeError, ValueError):
            continue
        if not math.isfinite(value) or label not in (0, 1):
            continue
        pairs.append((value, int(label)))
    positives = sum(1 for _score, label in pairs if label == 1)
    negatives = len(pairs) - positives
    if positives == 0 or negatives == 0:
        return None
    order = sorted(range(len(pairs)), key=lambda index: pairs[index][0])
    rank_sum = 0.0
    position = 0
    while position < len(order):
        end = position
        while (
            end + 1 < len(order)
            and pairs[order[end + 1]][0] == pairs[order[position]][0]
        ):
            end += 1
        average_rank = (position + end) / 2.0 + 1.0
        for cursor in range(position, end + 1):
            if pairs[order[cursor]][1] == 1:
                rank_sum += average_rank
        position = end + 1
    return (rank_sum - positives * (positives + 1) / 2.0) / (positives * negatives)


def ks_statistic(
    scores: Sequence[float], labels: Sequence[int]
) -> float | None:
    """Kolmogorov–Smirnov statistic between positive and negative scores."""

    pairs: list[tuple[float, int]] = []
    for score, label in zip(scores, labels):
        try:
            value = float(score)
        except (TypeError, ValueError):
            continue
        if not math.isfinite(value) or label not in (0, 1):
            continue
        pairs.append((value, int(label)))
    positives = sum(1 for _score, label in pairs if label == 1)
    negatives = len(pairs) - positives
    if positives == 0 or negatives == 0:
        return None
    pairs.sort(key=lambda item: item[0])
    cum_pos = 0
    cum_neg = 0
    gap = 0.0
    for _score, label in pairs:
        if label == 1:
            cum_pos += 1
        else:
            cum_neg += 1
        gap = max(gap, abs(cum_pos / positives - cum_neg / negatives))
    return gap


def rank_inversion_pairs(
    bins: Sequence[str],
    bad_rates: Sequence[float],
    tolerance: float = 0.0,
) -> list[dict[str, Any]]:
    """Find adjacent score bins whose bad rate moves the wrong way.

    ``bins`` must be ordered from low score to high score. For a model where a
    higher score means lower risk, the bad rate should be non-increasing; a
    higher bin with a higher bad rate than the bin below it is an inversion.
    """

    inversions: list[dict[str, Any]] = []
    for index in range(len(bins) - 1):
        lower = float(bad_rates[index])
        higher = float(bad_rates[index + 1])
        gap = higher - lower
        if gap > tolerance:
            inversions.append(
                {
                    "lower_bin": str(bins[index]),
                    "higher_bin": str(bins[index + 1]),
                    "lower_bad_rate": lower,
                    "higher_bad_rate": higher,
                    "gap": gap,
                }
            )
    return inversions


