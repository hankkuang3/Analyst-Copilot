"""Machine-readable metric catalog loaded from ``configs/metrics/*.yaml``.

The YAML files are the single source of truth for metric definitions shown in
the cockpit. Computation lives in :mod:`analyst_copilot.cockpit.metrics`; this
module only parses, expands (risk bucket x measure) and exposes metadata.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml

DEFAULT_CONFIG_DIR = Path(__file__).resolve().parents[2] / "configs"
METRIC_FILES = ("operational.yaml", "risk.yaml", "variables.yaml", "pricing.yaml")

DOMAIN_LABELS = {
    "operational": "运营漏斗",
    "risk": "风险表现",
    "variables": "变量稳定性",
    "pricing": "定额定价",
}


@dataclass(frozen=True)
class Metric:
    code: str
    name: str
    domain: str
    entity: str
    unit: str
    description: str = ""
    numerator: str | None = None
    denominator: str | None = None
    dimensions: tuple[str, ...] = ()
    higher_is_worse: bool = False
    extra: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        payload = {
            "code": self.code,
            "name": self.name,
            "domain": self.domain,
            "entity": self.entity,
            "unit": self.unit,
            "description": self.description,
            "numerator": self.numerator,
            "denominator": self.denominator,
            "dimensions": list(self.dimensions),
            "higher_is_worse": self.higher_is_worse,
        }
        payload.update(
            {key: value for key, value in self.extra.items() if key not in payload}
        )
        return payload


@dataclass(frozen=True)
class RiskBucket:
    code: str
    name: str
    mob: int
    dpd_min: int
    description: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "code": self.code,
            "name": self.name,
            "mob": self.mob,
            "dpd_min": self.dpd_min,
            "description": self.description,
        }


@dataclass
class Catalog:
    metrics: dict[str, Metric]
    risk_buckets: list[RiskBucket]
    dimensions: list[str]
    domains: list[dict[str, str]]
    alert_config: dict[str, Any]
    risk_cohort_window: int = 3
    baseline_lag_months: int = 6

    def metric(self, code: str) -> Metric:
        try:
            return self.metrics[code]
        except KeyError as exc:
            raise KeyError(f"unknown metric code: {code}") from exc

    def has_metric(self, code: str) -> bool:
        return code in self.metrics

    def by_domain(self, domain: str) -> list[Metric]:
        return [metric for metric in self.metrics.values() if metric.domain == domain]

    def public(self) -> dict[str, Any]:
        return {
            "metrics": [metric.to_dict() for metric in self.metrics.values()],
            "risk_buckets": [bucket.to_dict() for bucket in self.risk_buckets],
            "dimensions": list(self.dimensions),
            "domains": list(self.domains),
            "risk_cohort_window": self.risk_cohort_window,
            "baseline_lag_months": self.baseline_lag_months,
        }


def _read_yaml(path: Path) -> dict[str, Any]:
    with path.open("r", encoding="utf-8") as handle:
        payload = yaml.safe_load(handle) or {}
    if not isinstance(payload, dict):
        raise ValueError(f"{path} must contain a YAML mapping")
    return payload


def _expand_operational(payload: dict[str, Any]) -> list[Metric]:
    dimensions = tuple(payload.get("dimensions", ()))
    metrics: list[Metric] = []
    for item in payload.get("metrics", []):
        metrics.append(
            Metric(
                code=item["code"],
                name=item["name"],
                domain="operational",
                entity=item.get("entity", "order"),
                unit=item.get("unit", ""),
                description=item.get("description", ""),
                numerator=item.get("numerator"),
                denominator=item.get("denominator"),
                dimensions=dimensions,
                higher_is_worse=bool(item.get("higher_is_worse", False)),
            )
        )
    return metrics



def _expand_risk(payload: dict[str, Any]) -> tuple[list[Metric], list[RiskBucket]]:
    dimensions = tuple(payload.get("dimensions", ()))
    buckets = [
        RiskBucket(
            code=item["code"],
            name=item["name"],
            mob=int(item["mob"]),
            dpd_min=int(item["dpd_min"]),
            description=item.get("description", ""),
        )
        for item in payload.get("buckets", [])
    ]
    measures = payload.get("measures", [])
    metrics: list[Metric] = []
    for bucket in buckets:
        for measure in measures:
            metrics.append(
                Metric(
                    code=f"risk_{bucket.code}_{measure['code']}",
                    name=f"{bucket.name} {measure['name']}",
                    domain="risk",
                    entity=measure.get("entity", "order"),
                    unit=measure.get("unit", ""),
                    description=(
                        f"{bucket.description} {measure.get('description', '')}"
                    ).strip(),
                    numerator=measure.get("numerator"),
                    denominator=measure.get("denominator"),
                    dimensions=dimensions,
                    higher_is_worse=True,
                    extra={"bucket": bucket.code},
                )
            )
    for item in payload.get("special_metrics", []):
        metrics.append(
            Metric(
                code=item["code"],
                name=item["name"],
                domain="risk",
                entity=item.get("entity", "ratio"),
                unit=item.get("unit", ""),
                description=item.get("description", ""),
                numerator=item.get("numerator"),
                denominator=item.get("denominator"),
                dimensions=dimensions,
                higher_is_worse=False,
                extra={"special": True},
            )
        )
    return metrics, buckets


def _expand_pricing(payload: dict[str, Any]) -> list[Metric]:
    dimensions = tuple(payload.get("dimensions", ()))
    metrics: list[Metric] = []
    for item in payload.get("metrics", []):
        extra: dict[str, Any] = {}
        if item.get("layer"):
            extra["layer"] = item["layer"]
        if item.get("layer_label"):
            extra["layer_label"] = item["layer_label"]
        metrics.append(
            Metric(
                code=item["code"],
                name=item["name"],
                domain="pricing",
                entity=item.get("entity", "ratio"),
                unit=item.get("unit", ""),
                description=item.get("description", ""),
                numerator=item.get("numerator"),
                denominator=item.get("denominator"),
                dimensions=dimensions,
                higher_is_worse=bool(item.get("higher_is_worse", False)),
                extra=extra,
            )
        )
    return metrics


def _expand_variables(payload: dict[str, Any]) -> list[Metric]:
    dimensions = tuple(payload.get("dimensions", ()))
    metrics: list[Metric] = []
    for item in payload.get("metrics", []):
        metrics.append(
            Metric(
                code=item["code"],
                name=item["name"],
                domain="variables",
                entity="ratio",
                unit=item.get("unit", ""),
                description=item.get("description", ""),
                numerator=item.get("numerator"),
                denominator=item.get("denominator"),
                dimensions=dimensions,
                higher_is_worse=bool(item.get("higher_is_worse", True)),
                extra={
                    "kind": item.get("kind", "numeric"),
                    "feature": item.get("feature"),
                    "feature_label": item.get("feature_label"),
                },
            )
        )
    return metrics




def load_catalog(config_dir: Path | str | None = None) -> Catalog:
    """Load and validate the metric catalog from ``configs/metrics``."""

    root = Path(config_dir) if config_dir is not None else DEFAULT_CONFIG_DIR
    payloads = {name: _read_yaml(root / "metrics" / name) for name in METRIC_FILES}
    alerts_path = root / "alerts.yaml"
    alert_config = _read_yaml(alerts_path) if alerts_path.exists() else {}

    metrics: list[Metric] = []
    metrics.extend(_expand_operational(payloads["operational.yaml"]))
    risk_metrics, buckets = _expand_risk(payloads["risk.yaml"])
    metrics.extend(risk_metrics)
    metrics.extend(_expand_variables(payloads["variables.yaml"]))
    metrics.extend(_expand_pricing(payloads["pricing.yaml"]))

    registry: dict[str, Metric] = {}
    for metric in metrics:
        if metric.code in registry:
            raise ValueError(f"duplicate metric code in catalog: {metric.code}")
        registry[metric.code] = metric

    dimensions: list[str] = []
    for payload in payloads.values():
        for dimension in payload.get("dimensions", []):
            if dimension not in dimensions:
                dimensions.append(dimension)

    domains = [
        {"code": code, "label": label}
        for code, label in DOMAIN_LABELS.items()
        if any(metric.domain == code for metric in registry.values())
    ]
    return Catalog(
        metrics=registry,
        risk_buckets=buckets,
        dimensions=dimensions,
        domains=domains,
        alert_config=alert_config,
        risk_cohort_window=int(payloads["risk.yaml"].get("cohort_window", 3)),
        baseline_lag_months=int(payloads["variables.yaml"].get("baseline_lag_months", 6)),
    )
