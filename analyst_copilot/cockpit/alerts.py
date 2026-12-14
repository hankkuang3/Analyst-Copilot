"""Threshold + statistical monitoring alerts (display only, no auto action)."""

from __future__ import annotations

from typing import Any, Sequence

from analyst_copilot.cockpit.catalog import Catalog, Metric
from analyst_copilot.cockpit.detection import (
    QualityIssue,
    StatEvidence,
    benjamini_hochberg,
    blocked_periods,
    series_quality,
    statistical_evidence,
    worst_severity,
)
from analyst_copilot.cockpit.metrics import (
    EVENT_TYPE_LABELS,
    PRICING_WEIGHT_KEYS,
    adjustment_snapshot,
    operational_series,
    pricing_series,
    recovery_series,
    resolve_bucket,
    risk_series,
    variable_series,
)
from analyst_copilot.cockpit.model_monitor import (
    model_ordering_drift,
    rank_inversion_snapshot,
)
from analyst_copilot.cockpit.warehouse import CockpitWarehouse, month_add

SEVERITY_LABELS = {"high": "高", "warn": "中", "info": "低"}

#: Operational metric -> column holding the denominator (sample size).
_OPERATIONAL_SAMPLES = {
    "order_pass_rate": "order_apply_cnt",
    "person_pass_rate": "person_apply_cnt",
    "order_disburse_rate": "order_pass_cnt",
    "person_disburse_rate": "person_pass_cnt",
    "disburse_amount": "order_disburse_cnt",
}


def _sample_for(code: str, row: dict[str, Any]) -> float | None:
    """Return the denominator / sample size behind one series point."""

    base = row.get("base")
    if isinstance(base, dict):  # risk buckets expose cohort bases
        sample = base.get("person_base" if "_person_" in code else "order_base")
    elif code == "recovery_rate":
        sample = row.get("bad_debt_amount")
    elif code in _OPERATIONAL_SAMPLES:
        sample = row.get(_OPERATIONAL_SAMPLES[code])
    else:
        sample = row.get(code)
    return float(sample) if sample is not None else None


def _series_points(
    warehouse: CockpitWarehouse,
    catalog: Catalog,
    code: str,
    as_of: str,
    dimension: str | None,
    value: Any,
) -> list[tuple[str, float | None, float | None]]:
    """``(period, value, sample)`` triples for one metric (sample = denominator)."""

    metric = catalog.metric(code)
    start = month_add(as_of, -12)
    if metric.domain == "operational":
        rows = operational_series(warehouse, start, as_of, dimension, value)
        return [(row["period"], row.get(code), _sample_for(code, row)) for row in rows]
    if metric.domain == "pricing":
        rows = pricing_series(warehouse, start, as_of, dimension, value)
        weight_key = PRICING_WEIGHT_KEYS.get(code)
        return [
            (
                row["period"],
                row.get(code),
                row.get(weight_key) if weight_key else None,
            )
            for row in rows
        ]
    if code == "recovery_rate":
        rows = recovery_series(warehouse, start, as_of, dimension, value)
        return [(row["period"], row["rate"], _sample_for(code, row)) for row in rows]
    bucket_code = metric.extra.get("bucket")
    if bucket_code:
        bucket = resolve_bucket(catalog, bucket_code)
        rows = risk_series(
            warehouse, bucket, as_of, lookback=13, dimension=dimension, value=value
        )
        return [(row["period"], row.get(code), _sample_for(code, row)) for row in rows]
    return []


def _expected_periods(
    triples: Sequence[tuple[str, float | None, float | None]],
) -> list[str]:
    """Contiguous months from the first to the last observed period (gap check)."""

    periods = sorted(period for period, _value, _sample in triples)
    if not periods:
        return []
    expected = [periods[0]]
    while expected[-1] < periods[-1]:
        expected.append(month_add(expected[-1], 1))
    return expected


def _is_rate(metric: Metric) -> bool:
    return metric.entity in {"ratio"} or metric.unit == "%"


def _min_sample(config: dict[str, Any], code: str) -> float | None:
    """Resolve the min-sample gate for one metric from ``alerts.yaml``."""

    payload = config.get("min_sample")
    if isinstance(payload, (int, float)):
        return float(payload)
    if not isinstance(payload, dict):
        return None
    metrics = payload.get("metrics") or {}
    value = metrics.get(code, payload.get("default"))
    return float(value) if value is not None else None


def _statistics_config(config: dict[str, Any]) -> dict[str, Any]:
    """Normalise the ``statistics`` block, with conservative defaults."""

    payload = config.get("statistics") or {}
    return {
        "enabled": bool(payload.get("enabled", True)),
        "window": max(3, int(payload.get("window", 6))),
        "zscore_threshold": float(payload.get("zscore_threshold", 3.0)),
        "ewma_alpha": float(payload.get("ewma_alpha", 0.3)),
        "fdr_q": float(payload.get("fdr_q", 0.1)),
        "percentile_high": float(payload.get("percentile_high", 0.99)),
        "percentile_low": float(payload.get("percentile_low", 0.01)),
        "min_history": max(3, int(payload.get("min_history", 3))),
    }


def _warehouse_quality(warehouse: CockpitWarehouse) -> list[dict[str, Any]]:
    """Raw-table sanity checks surfaced in ``payload['quality']['warehouse']``."""

    checks = (
        (
            "duplicate_key",
            "SELECT COUNT(*) AS c FROM ("
            "SELECT application_id FROM fact_application "
            "GROUP BY application_id HAVING COUNT(*) > 1) dup",
            "申请号存在重复",
        ),
        (
            "null_key",
            "SELECT COUNT(*) AS c FROM fact_application "
            "WHERE application_id IS NULL OR person_id IS NULL OR apply_month IS NULL",
            "关键字段为空",
        ),
        (
            "negative_amount",
            "SELECT COUNT(*) AS c FROM fact_application WHERE loan_amount < 0",
            "放款金额为负",
        ),
    )
    issues: list[dict[str, Any]] = []
    for issue, sql, label in checks:
        try:
            frame = warehouse.query_df(sql)
        except Exception:  # noqa: BLE001 - the quality gate must never break alerts
            continue
        count = int(frame.iloc[0]["c"]) if not frame.empty else 0
        if count:
            issues.append(
                {
                    "metric_code": "fact_application",
                    "metric_name": "申请事实表",
                    "period": None,
                    "issue": issue,
                    "label": label,
                    "severity": "block",
                    "detail": f"{label}：{count} 条",
                }
            )
    return issues


def _format_number(value: float) -> str:
    if abs(value) >= 10000:
        return f"{value / 10000:,.2f} 万"
    return f"{value:,.0f}"


def _format_metric_value(metric: Metric, value: float) -> str:
    if _is_rate(metric):
        return f"{value * 100:.2f}%"
    return _format_number(value)


def _build_message(metric: Metric, previous: float, current: float, change: float) -> str:
    direction = "上升" if change > 0 else "下降"
    if _is_rate(metric):
        return (
            f"{metric.name} 环比{direction} {abs(change) * 100:.2f} 个百分点"
            f"（{_format_metric_value(metric, previous)} → {_format_metric_value(metric, current)}）"
        )
    return (
        f"{metric.name} 环比{direction} {abs(change) * 100:.1f}%"
        f"（{_format_metric_value(metric, previous)} → {_format_metric_value(metric, current)}）"
    )


def rolling3_baseline(
    points: Sequence[tuple[str, float]], index: int
) -> tuple[float, str]:
    """Return (mean of the 3 periods before ``index``, "first~last" label).

    This is the single source of truth for the alert baseline; drill-down
    analysis reuses it so its conclusions cannot contradict the alert center.
    """

    baseline_slice = points[index - 3 : index]
    previous = sum(value_ for _period, value_ in baseline_slice) / len(baseline_slice)
    previous_period = f"{baseline_slice[0][0]}~{baseline_slice[-1][0]}"
    return previous, previous_period


def alert_caliber(
    warehouse: CockpitWarehouse,
    catalog: Catalog,
    code: str,
    as_of: str,
    current_period: str,
    dimension: str | None = None,
    value: Any = None,
) -> dict[str, Any] | None:
    """Recompute one metric's alert-caliber comparison for a given period.

    Mirrors :func:`detect_alerts` exactly (same rolling-3-month baseline, same
    slicing and thresholds) so the drill-down report quotes identical numbers.
    Returns ``None`` when the period is outside the scan window or lacks the
    three preceding months.
    """

    config = catalog.alert_config or {}
    business_config = config.get("business", {})
    relative_threshold = float(business_config.get("relative_change_threshold", 0.15))
    absolute_threshold = float(business_config.get("absolute_rate_change_threshold", 0.02))
    multiplier = float(business_config.get("high_severity_multiplier", 2.0))
    scan_periods = max(2, int(business_config.get("scan_periods", 6)))

    metric = catalog.metric(code)
    points = [
        (period, value_)
        for period, value_, _sample in _series_points(
            warehouse, catalog, code, as_of, dimension, value
        )
        if value_ is not None
    ][-(scan_periods + 1) :]
    periods = [period for period, _period_value in points]
    if current_period not in periods:
        return None
    index = periods.index(current_period)
    if index < 3:
        return None

    previous, previous_period = rolling3_baseline(points, index)
    current = float(points[index][1])
    if _is_rate(metric):
        change = current - previous
        threshold = absolute_threshold
    else:
        if not previous:
            return None
        change = (current - previous) / abs(previous)
        threshold = relative_threshold

    magnitude = abs(change)
    is_worse = change > 0 if metric.higher_is_worse else change < 0
    severity = (
        "high" if magnitude >= threshold * multiplier else "warn"
    ) if is_worse else "info"
    return {
        "metric_code": code,
        "metric_name": metric.name,
        "previous": previous,
        "previous_period": previous_period,
        "current": current,
        "current_period": current_period,
        "change": change,
        "threshold": threshold,
        "direction": "up" if change > 0 else ("down" if change < 0 else "flat"),
        "is_rate": _is_rate(metric),
        "is_worse": is_worse,
        "higher_is_worse": metric.higher_is_worse,
        "severity": severity,
    }


def detect_alerts(
    warehouse: CockpitWarehouse,
    catalog: Catalog,
    as_of: str,
    dimension: str | None = None,
    value: Any = None,
) -> dict[str, Any]:
    config = catalog.alert_config or {}
    business_config = config.get("business", {})
    variable_config = config.get("variable", {})
    relative_threshold = float(business_config.get("relative_change_threshold", 0.15))
    absolute_threshold = float(business_config.get("absolute_rate_change_threshold", 0.02))
    multiplier = float(business_config.get("high_severity_multiplier", 2.0))
    scan_periods = max(2, int(business_config.get("scan_periods", 6)))

    alerts: list[dict[str, Any]] = []
    quality: list[QualityIssue] = []
    stat_tests: list[dict[str, Any]] = []
    rule_index: dict[tuple[str, str], dict[str, Any]] = {}
    suppressed = {"low_sample": 0, "quality": 0, "stat_filtered": 0}
    stats_config = _statistics_config(business_config)

    for code in business_config.get("metrics", []):
        if not catalog.has_metric(code):
            continue
        metric = catalog.metric(code)
        min_sample = _min_sample(business_config, code)
        if min_sample is None and code == "recovery_rate":
            min_sample = float(config.get("recovery", {}).get("min_bad_debt_amount", 0))
        triples = _series_points(warehouse, catalog, code, as_of, dimension, value)
        metric_issues = series_quality(
            metric_code=code,
            metric_name=metric.name,
            expected_periods=_expected_periods(triples),
            points=triples,
            min_sample=min_sample,
        )
        quality.extend(metric_issues)
        blocked = blocked_periods(metric_issues)

        points = [
            (period, value_, sample)
            for period, value_, sample in triples
            if value_ is not None
        ][-(scan_periods + 1):]
        if len(points) < 4:
            continue
        pairs = [(period, value_) for period, value_, _sample in points]
        values = [value_ for _period, value_, _sample in points]

        for index in range(3, len(points)):
            current_period, current, sample = points[index]
            if current_period in blocked:
                codes = {
                    issue.issue
                    for issue in metric_issues
                    if issue.period == current_period
                }
                if "insufficient_sample" in codes:
                    suppressed["low_sample"] += 1
                else:
                    suppressed["quality"] += 1
                continue
            previous, previous_period = rolling3_baseline(pairs, index)
            if _is_rate(metric):
                change = current - previous
                threshold = absolute_threshold
            else:
                if not previous:
                    continue
                change = (current - previous) / abs(previous)
                threshold = relative_threshold
            magnitude = abs(change)
            is_worse = change > 0 if metric.higher_is_worse else change < 0

            evidence = (
                statistical_evidence(
                    values,
                    index,
                    window=stats_config["window"],
                    alpha=stats_config["ewma_alpha"],
                    low_q=stats_config["percentile_low"],
                    high_q=stats_config["percentile_high"],
                    min_history=stats_config["min_history"],
                )
                if stats_config["enabled"]
                else None
            )
            if evidence is not None:
                stat_tests.append(
                    {
                        "metric": metric,
                        "metric_code": code,
                        "metric_name": metric.name,
                        "domain": metric.domain,
                        "period": current_period,
                        "previous": previous,
                        "previous_period": previous_period,
                        "current": current,
                        "change": change,
                        "threshold": threshold,
                        "sample": sample,
                        "is_worse": is_worse,
                        "higher_is_worse": metric.higher_is_worse,
                        "evidence": evidence,
                    }
                )

            if not is_worse or magnitude < threshold:
                continue
            severity = "high" if magnitude >= threshold * multiplier else "warn"
            alert = {
                "kind": "business",
                "detector": "rule",
                "code": f"alert_{code}_{current_period}",
                "metric_code": code,
                "metric_name": metric.name,
                "domain": metric.domain,
                "severity": severity,
                "severity_label": SEVERITY_LABELS[severity],
                "period": current_period,
                "previous_period": previous_period,
                "current_period": current_period,
                "previous": previous,
                "current": current,
                "change": change,
                "threshold": threshold,
                "sample": sample,
                "unit": "%" if _is_rate(metric) else metric.unit,
                "message": _build_message(metric, previous, current, change),
            }
            if evidence is not None:
                alert["evidence"] = evidence.as_dict()
            alerts.append(alert)
            rule_index[(code, current_period)] = alert

    if stats_config["enabled"] and stat_tests:
        rejected = benjamini_hochberg(
            [test["evidence"].p_value for test in stat_tests], stats_config["fdr_q"]
        )
        for test, survives in zip(stat_tests, rejected):
            if not test["is_worse"]:
                continue
            key = (test["metric_code"], test["period"])
            existing = rule_index.get(key)
            if existing is not None:
                if survives:
                    existing["detector"] = "rule+stat"
                continue
            evidence: StatEvidence = test["evidence"]
            strong = abs(evidence.zscore) >= stats_config["zscore_threshold"]
            beyond = (
                test["current"] >= evidence.p_high
                if test["higher_is_worse"]
                else test["current"] <= evidence.p_low
            )
            if not survives or not (strong or beyond):
                suppressed["stat_filtered"] += 1
                continue
            metric = test["metric"]
            severity = (
                "high"
                if abs(evidence.zscore) >= stats_config["zscore_threshold"] * 1.5
                else "warn"
            )
            alerts.append(
                {
                    "kind": "business",
                    "detector": "stat",
                    "code": f"stat_{test['metric_code']}_{test['period']}",
                    "metric_code": test["metric_code"],
                    "metric_name": test["metric_name"],
                    "domain": test["domain"],
                    "severity": severity,
                    "severity_label": SEVERITY_LABELS[severity],
                    "period": test["period"],
                    "previous_period": test["previous_period"],
                    "current_period": test["period"],
                    "previous": test["previous"],
                    "current": test["current"],
                    "change": test["change"],
                    "threshold": test["threshold"],
                    "sample": test["sample"],
                    "unit": "%" if _is_rate(metric) else metric.unit,
                    "message": (
                        f"{test['metric_name']} 统计漂移：稳健 z={evidence.zscore:.2f}"
                        f"（阈值 {stats_config['zscore_threshold']:.1f}），"
                        f"历史分位 {evidence.percentile * 100:.0f}%，"
                        f"经 FDR q={stats_config['fdr_q']:.2f} 校正后仍显著"
                    ),
                    "evidence": evidence.as_dict(),
                }
            )


    psi_threshold = float(variable_config.get("psi_threshold", 0.1))
    csi_threshold = float(variable_config.get("csi_threshold", 0.1))
    variable_multiplier = float(variable_config.get("high_severity_multiplier", 2.0))
    variable_scan = max(1, int(variable_config.get("scan_periods", 6)))
    variable_rows = variable_series(
        warehouse, catalog, month_add(as_of, -(variable_scan - 1)), as_of
    )
    for metric in catalog.by_domain("variables"):
        threshold = psi_threshold if metric.code == "psi_score" else csi_threshold
        for row in variable_rows:
            if row["metric"] != metric.code or row["value"] is None:
                continue
            if row["value"] < threshold:
                continue
            severity = "high" if row["value"] >= threshold * variable_multiplier else "warn"
            baseline = month_add(row["period"], -catalog.baseline_lag_months)
            alerts.append(
                {
                    "kind": "variable",
                    "detector": "variable",
                    "code": f"alert_{metric.code}_{row['period']}",
                    "metric_code": metric.code,
                    "metric_name": metric.name,
                    "domain": metric.domain,
                    "severity": severity,
                    "severity_label": SEVERITY_LABELS[severity],
                    "period": row["period"],
                    "previous_period": baseline,
                    "current_period": row["period"],
                    "previous": None,
                    "current": row["value"],
                    "change": row["value"],
                    "threshold": threshold,
                    "unit": "",
                    "message": (
                        f"{metric.name} 达到 {row['value']:.4f}，超过阈值 {threshold:.2f}"
                        f"（基线 {baseline} → 当期 {row['period']}）"
                    ),
                }
            )


    ranking_config = config.get("ranking") or {}
    if ranking_config:
        model = str(ranking_config.get("model", "credit"))
        lookback = max(1, int(ranking_config.get("lookback", 3)))
        mob = int(ranking_config.get("mob", 3))
        inversion = rank_inversion_snapshot(
            warehouse,
            as_of,
            model=model,
            mob=mob,
            bins=int(ranking_config.get("bins", 10)),
            lookback=lookback,
            min_sample=int(ranking_config.get("min_sample", 200)),
            tolerance=float(ranking_config.get("tolerance", 0.01)),
            dimension=dimension,
            value=value,
        )
        rate_threshold = float(ranking_config.get("inversion_rate_threshold", 0.34))
        gap_threshold = float(ranking_config.get("max_gap_threshold", 0.05))
        inversion_rate = inversion["inversion_rate"] or 0.0
        max_gap = inversion["max_gap"] or 0.0
        if inversion["sufficient_sample"] and (
            inversion_rate >= rate_threshold or max_gap >= gap_threshold
        ):
            severity = (
                "high"
                if inversion_rate >= rate_threshold * 1.5 or max_gap >= gap_threshold * 2
                else "warn"
            )
            label = inversion["model_label"]
            alerts.append(
                {
                    "kind": "rank_inversion",
                    "detector": "ranking",
                    "code": f"alert_rank_inversion_{model}_{as_of}",
                    "metric_code": f"rank_inversion_{model}",
                    "metric_name": f"{label} 排序倒挂",
                    "domain": "model",
                    "severity": severity,
                    "severity_label": SEVERITY_LABELS[severity],
                    "period": as_of,
                    "previous_period": inversion["window"]["start"],
                    "current_period": as_of,
                    "previous": None,
                    "current": inversion_rate,
                    "change": max_gap,
                    "threshold": rate_threshold,
                    "unit": "",
                    "message": (
                        f"{label} 在 MOB{mob} 出现 {len(inversion['inversions'])} 处"
                        f"排序倒挂（倒挂率 {inversion_rate:.1%}，最大倒挂 {max_gap:.2%}），"
                        "仅提示，不触发自动处置。"
                    ),
                }
            )

        ordering = model_ordering_drift(
            warehouse,
            as_of,
            model=model,
            mob=mob,
            lookback=max(1, int(ranking_config.get("ordering_lookback", 12))),
            min_sample=int(ranking_config.get("min_sample", 100)),
            dimension=dimension,
            value=value,
        )
        latest = ordering.get("latest")
        if latest and latest["reliable"] and latest["auc"] is not None:
            auc_min = float(ranking_config.get("auc_min", 0.55))
            auc_drop = float(ranking_config.get("auc_drop_threshold", 0.05))
            auc_change = ordering.get("auc_change")
            if latest["auc"] < auc_min or (
                auc_change is not None and auc_change <= -auc_drop
            ):
                severity = "high" if latest["auc"] < auc_min - 0.05 else "warn"
                label = ordering["model_label"]
                previous_period = (
                    ordering["series"][-2]["period"]
                    if len(ordering["series"]) > 1
                    else ordering["window"]["start"]
                )
                alerts.append(
                    {
                        "kind": "model_drift",
                        "detector": "model_drift",
                        "code": f"alert_model_drift_{model}_{as_of}",
                        "metric_code": f"model_drift_{model}",
                        "metric_name": f"{label} 排序能力",
                        "domain": "model",
                        "severity": severity,
                        "severity_label": SEVERITY_LABELS[severity],
                        "period": as_of,
                        "previous_period": previous_period,
                        "current_period": as_of,
                        "previous": (
                            latest["auc"] - auc_change
                            if auc_change is not None
                            else auc_min
                        ),
                        "current": latest["auc"],
                        "change": auc_change or 0.0,
                        "threshold": auc_min,
                        "unit": "",
                        "message": (
                            f"{label} MOB{mob} 排序能力 AUC={latest['auc']:.3f}"
                            f"（阈值 {auc_min:.2f}），环比变化 "
                            f"{(auc_change or 0.0):+.3f}，仅提示。"
                        ),
                    }
                )



    # ---- 定额定价调整事件监控（仅展示与提示，不自动调额/调价） ----------
    adjustment_config = config.get("adjustment", {}) or {}
    if adjustment_config.get("enabled", True):
        adj_lookback = max(2, int(adjustment_config.get("lookback_months", 6)))
        adj_baseline = max(1, int(adjustment_config.get("baseline_months", 3)))
        adj_threshold = float(adjustment_config.get("relative_change_threshold", 0.5))
        adj_min_sample = float(adjustment_config.get("min_sample", 20))
        adj_bad_threshold = float(adjustment_config.get("outcome_bad_threshold", 0.04))
        adj_bad_min_sample = float(adjustment_config.get("outcome_min_sample", 30))
        adjustment = adjustment_snapshot(
            warehouse,
            as_of,
            lookback=adj_lookback + adj_baseline,
            filter_dimension=dimension,
            filter_value=value,
        )
        scan_periods = [
            month_add(as_of, -offset) for offset in range(adj_lookback - 1, -1, -1)
        ]
        by_type_series: dict[str, dict[str, dict[str, Any]]] = {}
        for row in adjustment["series"]:
            by_type_series.setdefault(str(row["event_type"]), {})[
                str(row["period"])
            ] = row
        for event_type, label in EVENT_TYPE_LABELS.items():
            points = by_type_series.get(event_type, {})
            for period in scan_periods:
                current_cnt = float(points.get(period, {}).get("event_cnt", 0))
                baseline_periods = [
                    month_add(period, -offset)
                    for offset in range(1, adj_baseline + 1)
                ]
                baseline_values = [
                    float(points[item]["event_cnt"])
                    for item in baseline_periods
                    if item in points
                ]
                if len(baseline_values) < adj_baseline:
                    continue
                previous = sum(baseline_values) / len(baseline_values)
                if previous <= 0:
                    continue
                change = (current_cnt - previous) / previous
                if abs(change) < adj_threshold or current_cnt < adj_min_sample:
                    continue
                severity = "high" if abs(change) >= adj_threshold * 1.5 else "warn"
                alert = {
                    "kind": "adjustment",
                    "detector": "rule",
                    "code": f"adjustment_{event_type}_{period}",
                    "metric_code": f"adjustment_{event_type}",
                    "metric_name": f"调额调价事件 · {label}",
                    "domain": "pricing",
                    "severity": severity,
                    "severity_label": SEVERITY_LABELS[severity],
                    "period": period,
                    "previous_period": f"{baseline_periods[-1]}~{baseline_periods[0]} 均值",
                    "current_period": period,
                    "previous": previous,
                    "current": current_cnt,
                    "change": change,
                    "threshold": adj_threshold,
                    "sample": current_cnt,
                    "unit": "笔",
                    "message": (
                        f"定额定价事件：{label}事件量 {previous:.0f} → {current_cnt:.0f}"
                        f"（{change * 100:+.0f}%），阈值 ±{adj_threshold * 100:.0f}%，"
                        "仅提示、不自动调额/调价。"
                    ),
                }
                if stats_config["enabled"]:
                    variance = (
                        sum((item - previous) ** 2 for item in baseline_values)
                        / len(baseline_values)
                        if len(baseline_values) > 1
                        else 0.0
                    )
                    zscore = (current_cnt - previous) / (variance ** 0.5 or 1.0)
                    alert["evidence"] = {
                        "zscore": round(zscore, 3),
                        "method": "adjustment_baseline_z",
                    }
                alerts.append(alert)
        bad_by_period: dict[str, dict[str, float]] = {}
        for row in adjustment["series"]:
            item = bad_by_period.setdefault(
                str(row["period"]), {"cnt": 0.0, "bad": 0.0}
            )
            item["cnt"] += float(row["event_cnt"])
            item["bad"] += float(row["event_cnt"]) * float(row["outcome_bad_rate"])
        for period in scan_periods:
            window_periods = [
                month_add(period, -offset) for offset in range(0, adj_baseline)
            ]
            recent_cnt = sum(
                bad_by_period.get(item, {}).get("cnt", 0.0)
                for item in window_periods
            )
            if recent_cnt < adj_bad_min_sample:
                continue
            bad_rate = (
                sum(
                    bad_by_period.get(item, {}).get("bad", 0.0)
                    for item in window_periods
                )
                / recent_cnt
            )
            if bad_rate < adj_bad_threshold:
                continue
            severity = "high" if bad_rate >= adj_bad_threshold * 1.5 else "warn"
            alert = {
                "kind": "adjustment",
                "detector": "rule",
                "code": f"adjustment_outcome_{period}",
                "metric_code": "adjustment_outcome",
                "metric_name": "调额调价事件 · 风险回溯",
                "domain": "pricing",
                "severity": severity,
                "severity_label": SEVERITY_LABELS[severity],
                "period": period,
                "previous_period": f"阈值 {adj_bad_threshold * 100:.1f}%",
                "current_period": period,
                "previous": adj_bad_threshold,
                "current": bad_rate,
                "change": bad_rate - adj_bad_threshold,
                "threshold": adj_bad_threshold,
                "sample": recent_cnt,
                "unit": "%",
                "message": (
                    f"调额调价事件风险回溯：截至 {period} 近 {adj_baseline} 个月事件样本 "
                    f"{recent_cnt:.0f} 笔，MOB1~3 逾期≥30 天占比 {bad_rate * 100:.2f}%"
                    f"（阈值 {adj_bad_threshold * 100:.1f}%），仅提示。"
                ),
            }
            if stats_config["enabled"]:
                alert["evidence"] = {
                    "zscore": round(
                        (bad_rate - adj_bad_threshold) / adj_bad_threshold, 3
                    ),
                    "method": "threshold_ratio",
                }
            alerts.append(alert)

    order = {"high": 0, "warn": 1, "info": 2}
    alerts.sort(key=lambda item: item["current_period"], reverse=True)
    alerts.sort(key=lambda item: order.get(item["severity"], 9))
    summary = {
        "high": sum(1 for item in alerts if item["severity"] == "high"),
        "warn": sum(1 for item in alerts if item["severity"] == "warn"),
        "total": len(alerts),
        "stat": sum(
            1 for item in alerts if item.get("detector") in {"stat", "rule+stat"}
        ),
        "stat_only": sum(1 for item in alerts if item.get("detector") == "stat"),
        "suppressed": suppressed["low_sample"] + suppressed["quality"],
    }
    warehouse_quality = _warehouse_quality(warehouse)
    quality_status = worst_severity(quality)
    if warehouse_quality:
        quality_status = "block"
    return {
        "as_of": as_of,
        "filters": {"dimension": dimension, "value": value},
        "summary": summary,
        "alerts": alerts,
        "thresholds": {
            "relative_change": relative_threshold,
            "absolute_rate_change": absolute_threshold,
            "psi": psi_threshold,
            "csi": csi_threshold,
        },
        "statistics": stats_config,
        "gate": {
            "min_sample": {
                code: _min_sample(business_config, code)
                for code in business_config.get("metrics", [])
                if catalog.has_metric(code)
            },
            "suppressed": suppressed,
        },
        "quality": {
            "status": quality_status,
            "blocked": sorted(
                f"{issue.metric_code}@{issue.period}"
                for issue in quality
                if issue.severity == "block"
            ),
            "issues": [issue.as_dict() for issue in quality],
            "warehouse": warehouse_quality,
        },
    }

