"""Shift-share attribution, vintage curves and roll-rate summaries.

Every helper here is pure (no warehouse access) so the maths can be unit-tested
and reused by the drill-down report and the standalone API views.

Shift-share (Bennet / symmetric) decomposition
----------------------------------------------
For a ratio metric ``R = Σ w_g r_g`` with weights ``w_g = base_g / Σ base``::

    ΔR = Σ (w1_g - w0_g) * r̄_g      # mix / structure effect
       + Σ w̄_g * (r1_g - r0_g)      # rate / performance effect

with ``r̄ = (r0 + r1) / 2`` and ``w̄ = (w0 + w1) / 2``.  The two terms add up
exactly to ``ΔR`` (no interaction term).  Groups that are only present on one
side are excluded and reported through ``coverage`` / ``residual`` instead of
being imputed, because the project forbids synthetic fills: missing cohorts go
to HITL, not to a silent zero.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Mapping, Sequence

MIX = "mix"
RATE = "rate"
VOLUME = "volume"

#: Coverage below this threshold is surfaced as a caveat by the report layer.
MIN_COVERAGE = 0.90


@dataclass(frozen=True)
class GroupEffect:
    """One group's contribution to the total change."""

    group: str
    current: float
    baseline: float
    current_weight: float
    baseline_weight: float
    mix_effect: float
    rate_effect: float

    @property
    def contribution(self) -> float:
        return self.mix_effect + self.rate_effect

    @property
    def driver(self) -> str:
        mix = abs(self.mix_effect)
        rate = abs(self.rate_effect)
        if mix > rate * 1.05:
            return MIX
        if rate > mix * 1.05:
            return RATE
        return "mixed"


def _finite(value: Any) -> float | None:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    if number != number or number in (float("inf"), float("-inf")):
        return None
    return number


def _share(value: float, total: float) -> float | None:
    if not total:
        return None
    return value / total


def _rank(rows: Sequence[dict[str, Any]], key: str) -> dict[str, Any] | None:
    if not rows:
        return None
    return max(rows, key=lambda row: abs(row.get(key) or 0.0))


def _empty_block(
    total_change: float | None,
    dropped: Sequence[Mapping[str, Any]] | None = None,
) -> dict[str, Any]:
    total = float(total_change or 0.0)
    return {
        "mode": "rate",
        "total_change": total,
        "target_current": None,
        "target_baseline": None,
        "target_change": 0.0,
        "caliber_gap": total,
        "mix_effect": 0.0,
        "rate_effect": 0.0,
        "explained": 0.0,
        "residual": total,
        "coverage": 0.0,
        "low_coverage": True,
        "rows": [],
        "dropped": [dict(item) for item in (dropped or ())],
        "top_mix": None,
        "top_rate": None,
        "top": None,
    }

def shift_share(
    rows: Sequence[Mapping[str, Any]],
    total_change: float | None = None,
) -> dict[str, Any]:
    """Decompose a ratio change into mix and performance effects.

    ``rows`` must provide ``group``, ``current``, ``baseline``,
    ``current_weight`` and ``baseline_weight`` (the metric denominator, e.g.
    application count for a pass rate).  Weights are normalised internally.
    """

    usable: list[tuple[str, float, float, float, float]] = []
    dropped: list[dict[str, Any]] = []
    baseline_weight_all = 0.0
    for row in rows:
        group = str(row.get("group") or "")
        current = _finite(row.get("current"))
        baseline = _finite(row.get("baseline"))
        current_weight = _finite(row.get("current_weight")) or 0.0
        baseline_weight = _finite(row.get("baseline_weight")) or 0.0
        baseline_weight_all += max(baseline_weight, 0.0)
        if current is None or baseline is None:
            dropped.append({"group": group, "reason": "missing_rate"})
            continue
        if current_weight <= 0 or baseline_weight <= 0:
            dropped.append({"group": group, "reason": "missing_base"})
            continue
        usable.append((group, current, baseline, current_weight, baseline_weight))

    if not usable:
        return _empty_block(total_change, dropped)

    current_total = sum(item[3] for item in usable)
    baseline_total = sum(item[4] for item in usable)
    if current_total <= 0 or baseline_total <= 0:
        return _empty_block(total_change, dropped)

    effects: list[dict[str, Any]] = []
    target_current = 0.0
    target_baseline = 0.0
    mix_total = 0.0
    rate_total = 0.0
    for group, current, baseline, current_weight, baseline_weight in usable:
        w1 = current_weight / current_total
        w0 = baseline_weight / baseline_total
        target_current += w1 * current
        target_baseline += w0 * baseline
        mix = (w1 - w0) * (baseline + current) / 2.0
        rate = ((w0 + w1) / 2.0) * (current - baseline)
        mix_total += mix
        rate_total += rate
        effects.append(
            {
                "group": group,
                "current": current,
                "baseline": baseline,
                "current_weight": w1,
                "baseline_weight": w0,
                # Raw denominators (before normalisation) so the report can show
                # how much sample/volume sits behind each group's contribution.
                "current_base": current_weight,
                "baseline_base": baseline_weight,
                "mix_effect": mix,
                "rate_effect": rate,
            }
        )

    target_change = target_current - target_baseline
    total = target_change if total_change is None else float(total_change)
    for item in effects:
        effect = GroupEffect(
            group=item["group"],
            current=item["current"],
            baseline=item["baseline"],
            current_weight=item["current_weight"],
            baseline_weight=item["baseline_weight"],
            mix_effect=item["mix_effect"],
            rate_effect=item["rate_effect"],
        )
        item["contribution"] = effect.contribution
        item["share"] = _share(effect.contribution, total)
        item["driver"] = effect.driver
    effects.sort(key=lambda item: abs(item["contribution"]), reverse=True)
    coverage = _share(baseline_total, baseline_weight_all) if baseline_weight_all else None
    return {
        "mode": "rate",
        "total_change": total,
        "target_current": target_current,
        "target_baseline": target_baseline,
        "target_change": target_change,
        "caliber_gap": total - target_change,
        "mix_effect": mix_total,
        "rate_effect": rate_total,
        "explained": mix_total + rate_total,
        "residual": total - (mix_total + rate_total),
        "coverage": coverage,
        "low_coverage": coverage is not None and coverage < MIN_COVERAGE,
        "rows": effects,
        "dropped": dropped,
        "top_mix": _rank(effects, "mix_effect"),
        "top_rate": _rank(effects, "rate_effect"),
        "top": effects[0] if effects else None,
    }

def volume_contribution(
    rows: Sequence[Mapping[str, Any]],
    total_change: float | None = None,
) -> dict[str, Any]:
    """Decompose a level change (counts, amounts) into additive group deltas."""

    effects: list[dict[str, Any]] = []
    current_total = 0.0
    baseline_total = 0.0
    for row in rows:
        group = str(row.get("group") or "")
        current = _finite(row.get("current"))
        baseline = _finite(row.get("baseline"))
        if current is None or baseline is None:
            continue
        current_total += current
        baseline_total += baseline
        effects.append(
            {
                "group": group,
                "current": current,
                "baseline": baseline,
                "current_weight": None,
                "baseline_weight": None,
                "current_base": None,
                "baseline_base": None,
                "mix_effect": None,
                "rate_effect": None,
                "contribution": current - baseline,
                "share": None,
                "driver": VOLUME,
            }
        )

    target_change = current_total - baseline_total
    total = target_change if total_change is None else float(total_change)
    for item in effects:
        item["share"] = _share(item["contribution"], total)
    effects.sort(key=lambda item: abs(item["contribution"]), reverse=True)
    return {
        "mode": VOLUME,
        "total_change": total,
        "target_current": current_total,
        "target_baseline": baseline_total,
        "target_change": target_change,
        "caliber_gap": total - target_change,
        "mix_effect": None,
        "rate_effect": None,
        "explained": target_change,
        "residual": total - target_change,
        "coverage": 1.0 if effects else 0.0,
        "low_coverage": False,
        "rows": effects,
        "dropped": [],
        "top_mix": None,
        "top_rate": None,
        "top": effects[0] if effects else None,
    }


def attribute(
    rows: Sequence[Mapping[str, Any]],
    *,
    rate: bool,
    total_change: float | None = None,
) -> dict[str, Any]:
    """Dispatch to :func:`shift_share` (rates) or :func:`volume_contribution`."""

    if rate:
        return shift_share(rows, total_change=total_change)
    return volume_contribution(rows, total_change=total_change)

def vintage_matrix(
    rows: Sequence[Mapping[str, Any]],
) -> dict[str, Any]:
    """Pivot ``[{cohort, mob, base, count, rate, amount_rate}]`` into a cohort x MOB grid.

    Two calibers are exported side by side so the renderer can pick one without
    recomputing: ``rates`` / ``bases`` / ``counts`` stay on the order-count
    caliber (逾期笔数 / 放款笔数), while ``amount_rates`` / ``principal_bases``
    carry the amount caliber (逾期未还本金 / 放款本金).
    """

    cohorts = sorted({str(row["cohort"]) for row in rows if row.get("cohort")})
    mobs = sorted({int(row["mob"]) for row in rows if row.get("mob") is not None})
    rates: dict[str, list[float | None]] = {}
    amount_rates: dict[str, list[float | None]] = {}
    bases: dict[str, list[int]] = {}
    counts: dict[str, list[int]] = {}
    principal_bases: dict[str, list[float]] = {}
    for cohort in cohorts:
        rates[cohort] = [None] * len(mobs)
        amount_rates[cohort] = [None] * len(mobs)
        bases[cohort] = [0] * len(mobs)
        counts[cohort] = [0] * len(mobs)
        principal_bases[cohort] = [0.0] * len(mobs)
    index = {mob: position for position, mob in enumerate(mobs)}
    for row in rows:
        cohort = str(row.get("cohort") or "")
        if cohort not in rates:
            continue
        position = index[int(row["mob"])]
        rates[cohort][position] = _finite(row.get("rate"))
        amount_rates[cohort][position] = _finite(row.get("amount_rate"))
        bases[cohort][position] = int(row.get("base") or 0)
        counts[cohort][position] = int(row.get("count") or 0)
        principal_bases[cohort][position] = float(row.get("principal_base") or 0.0)
    return {
        "cohorts": cohorts,
        "mobs": mobs,
        "rates": [rates[cohort] for cohort in cohorts],
        "amount_rates": [amount_rates[cohort] for cohort in cohorts],
        "bases": [bases[cohort] for cohort in cohorts],
        "counts": [counts[cohort] for cohort in cohorts],
        "principal_bases": [principal_bases[cohort] for cohort in cohorts],
    }


def vintage_summary(
    rows: Sequence[Mapping[str, Any]],
    mob: int | None = None,
) -> dict[str, Any]:
    """Latest observed MOB per cohort plus a 3-cohort trend at one MOB."""

    grid = vintage_matrix(rows)
    cohorts = grid["cohorts"]
    mobs = grid["mobs"]
    latest: list[dict[str, Any]] = []
    for cohort, values in zip(cohorts, grid["rates"]):
        observed = [
            (mob_value, value)
            for mob_value, value in zip(mobs, values)
            if value is not None
        ]
        if not observed:
            continue
        latest_mob, latest_rate = observed[-1]
        latest.append({"cohort": cohort, "mob": latest_mob, "rate": latest_rate})

    trend: list[dict[str, Any]] = []
    trend_change: float | None = None
    amount_trend: list[dict[str, Any]] = []
    amount_trend_change: float | None = None
    if mob is not None and mob in mobs:
        position = mobs.index(mob)
        trend = [
            {"cohort": cohort, "rate": grid["rates"][index][position]}
            for index, cohort in enumerate(cohorts)
            if grid["rates"][index][position] is not None
        ][-3:]
        if len(trend) >= 2:
            trend_change = trend[-1]["rate"] - trend[-2]["rate"]
        amount_trend = [
            {"cohort": cohort, "rate": grid["amount_rates"][index][position]}
            for index, cohort in enumerate(cohorts)
            if grid["amount_rates"][index][position] is not None
        ][-3:]
        if len(amount_trend) >= 2:
            amount_trend_change = amount_trend[-1]["rate"] - amount_trend[-2]["rate"]
    return {
        "latest": latest,
        "trend": trend,
        "trend_change": trend_change,
        "amount_trend": amount_trend,
        "amount_trend_change": amount_trend_change,
        "matrix": grid,
    }

def roll_rate_summary(
    labels: Sequence[str],
    counts: Sequence[Sequence[int]],
) -> dict[str, Any]:
    """Summarise a DPD band transition matrix into cure / roll metrics."""

    labels = [str(label) for label in labels]
    size = len(labels)
    matrix = [[int(counts[i][j]) for j in range(size)] for i in range(size)]
    totals = [sum(row) for row in matrix]
    forward = [sum(matrix[i][j] for j in range(i + 1, size)) for i in range(size)]
    backward = [sum(matrix[i][j] for j in range(0, i)) for i in range(size)]
    rows = [
        {
            "from": labels[i],
            "n": totals[i],
            "stay": _share(matrix[i][i], totals[i]),
            "cure": _share(backward[i], totals[i]),
            "roll_forward": _share(forward[i], totals[i]),
        }
        for i in range(size)
    ]
    cure_index = labels.index("90+") if "90+" in labels else size - 1
    roll_index = labels.index("1-30") if "1-30" in labels else min(1, size - 1)
    cure_n = sum(
        matrix[cure_index][j] for j in range(size) if labels[j] in {"0", "1-30"}
    )
    roll_n = sum(
        matrix[roll_index][j] for j in range(size) if labels[j] not in {"0", "1-30"}
    )
    return {
        "labels": labels,
        "counts": matrix,
        "n": sum(totals),
        "rows": rows,
        "cure_rate_90plus": _share(cure_n, totals[cure_index]),
        "roll_rate_1_30": _share(roll_n, totals[roll_index]),
    }
