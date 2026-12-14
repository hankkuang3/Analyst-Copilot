"""Compose the cockpit overview payload from precomputed metric blocks."""

from __future__ import annotations

from typing import Any

from analyst_copilot.cockpit.alerts import detect_alerts
from analyst_copilot.cockpit.catalog import Catalog
from analyst_copilot.cockpit.metrics import (
    PRICING_LAYERS,
    STRUCTURE_DIMENSIONS,
    adjustment_snapshot,
    limit_price_matrix,
    migration_snapshot,
    operational_series,
    operational_snapshot,
    pricing_series,
    pricing_snapshot,
    recovery_series,
    recovery_snapshot,
    risk_series,
    risk_snapshot,
    variable_series,
    variable_snapshot,
    vintage_snapshot,
)
from analyst_copilot.cockpit.structure import structure_snapshot
from analyst_copilot.cockpit.model_monitor import (
    model_ordering_drift,
    rank_inversion_snapshot,
)
from analyst_copilot.cockpit.warehouse import CockpitWarehouse, month_add


def build_overview(
    warehouse: CockpitWarehouse,
    catalog: Catalog,
    as_of: str,
    dimension: str | None = None,
    value: Any = None,
    lookback: int = 12,
) -> dict[str, Any]:
    start = month_add(as_of, -(max(3, lookback) - 1))
    operational = operational_snapshot(warehouse, as_of, dimension, value)
    operational_rows = operational_series(warehouse, start, as_of, dimension, value)

    risk: dict[str, Any] = {}
    risk_rows: dict[str, list[dict[str, Any]]] = {}
    for bucket in catalog.risk_buckets:
        risk[bucket.code] = risk_snapshot(
            warehouse, bucket, as_of, catalog.risk_cohort_window, dimension, value
        )
        risk_rows[bucket.code] = risk_series(
            warehouse, bucket, as_of, lookback, dimension, value
        )

    variables = variable_snapshot(warehouse, catalog, as_of, dimension=dimension, value=value)
    variable_rows = variable_series(warehouse, catalog, start, as_of)

    recovery_config = (catalog.alert_config or {}).get("recovery", {})
    min_bad = float(recovery_config.get("min_bad_debt_amount", 0))
    recovery = recovery_snapshot(
        warehouse, start, as_of, dimension, value, min_bad_debt_amount=min_bad
    )
    recovery_rows = recovery_series(warehouse, start, as_of, dimension, value)

    migration = migration_snapshot(
        warehouse, month_add(as_of, -1), as_of, dimension, value
    )
    # Reuse the existing vintage pipeline (cohort x MOB, DPD>=30) so the overview
    # shows seasoning instead of only point-in-time rates.
    vintage = vintage_snapshot(
        warehouse,
        as_of,
        dpd_min=30,
        max_mob=12,
        dimension=dimension,
        value=value,
    )
    alerts = detect_alerts(warehouse, catalog, as_of, dimension, value)
    structure = structure_snapshot(
        warehouse,
        as_of,
        dimension="customer_type",
        lookback=1,
        filter_dimension=dimension,
        filter_value=value,
    )
    ranking_config = (catalog.alert_config or {}).get("ranking", {}) or {}
    ranking_model = str(ranking_config.get("model", "credit"))
    ranking_mob = int(ranking_config.get("mob", 3))
    rank_inversion = rank_inversion_snapshot(
        warehouse,
        as_of,
        model=ranking_model,
        mob=ranking_mob,
        bins=int(ranking_config.get("bins", 10)),
        lookback=max(1, int(ranking_config.get("lookback", 3))),
        min_sample=int(ranking_config.get("min_sample", 200)),
        tolerance=float(ranking_config.get("tolerance", 0.01)),
        dimension=dimension,
        value=value,
    )
    ordering = model_ordering_drift(
        warehouse,
        as_of,
        model=ranking_model,
        mob=ranking_mob,
        lookback=max(1, int(ranking_config.get("ordering_lookback", 12))),
        min_sample=int(ranking_config.get("min_sample", 100)),
        dimension=dimension,
        value=value,
    )

    pricing = pricing_snapshot(warehouse, as_of, dimension, value)
    pricing["layers"] = [dict(layer) for layer in PRICING_LAYERS]
    pricing["matrix"] = limit_price_matrix(
        warehouse,
        as_of,
        lookback=3,
        filter_dimension=dimension,
        filter_value=value,
    )
    pricing["adjustments"] = adjustment_snapshot(
        warehouse,
        as_of,
        lookback=max(3, min(lookback, 12)),
        filter_dimension=dimension,
        filter_value=value,
    )
    pricing_rows = pricing_series(warehouse, start, as_of, dimension, value)

    return {
        "as_of": as_of,
        "window": {"start": start, "end": as_of},
        "filters": {"dimension": dimension, "value": value},
        "operational": operational,
        "risk": risk,
        "variables": variables,
        "pricing": pricing,
        "recovery": recovery,
        "migration": migration,
        "vintage": vintage,
        "structure": structure,
        "structure_dimensions": list(STRUCTURE_DIMENSIONS),
        "models": {"rank_inversion": rank_inversion, "ordering": ordering},
        "alerts": alerts,
        "series": {
            "operational": operational_rows,
            "risk": risk_rows,
            "variables": variable_rows,
            "recovery": recovery_rows,
            "pricing": pricing_rows,
        },
    }
