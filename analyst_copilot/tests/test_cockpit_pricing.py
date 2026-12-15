"""Tests for the 定额定价 (credit-limit / pricing) domain extension."""

from __future__ import annotations

import copy
import os
import tempfile
import unittest
from dataclasses import replace

from fastapi.testclient import TestClient

from analyst_copilot.cockpit import load_catalog
from analyst_copilot.cockpit.alerts import detect_alerts
from analyst_copilot.cockpit.analysis import metric_sql
from analyst_copilot.cockpit.api import app
from analyst_copilot.cockpit.glossary import build_field_card, build_metric_card, resolve_metric
from analyst_copilot.cockpit.metrics import (
    DIMENSION_COLUMNS,
    adjustment_snapshot,
    drilldown_series,
    limit_price_matrix,
    metric_breakdowns,
    metric_series,
    pricing_series,
    pricing_snapshot,
)
from analyst_copilot.cockpit.overview import build_overview
from analyst_copilot.cockpit.structure import structure_snapshot
from analyst_copilot.cockpit.warehouse import (
    ALLOWED_TABLES,
    RISK_GRADES,
    CockpitWarehouse,
)

PRICING_METRICS = {
    "preapproval_coverage",
    "preapproval_pass_rate",
    "bti_within_cap_rate",
    "avg_limit_granted",
    "avg_limit_to_income",
    "cap_hit_rate",
    "avg_utilization_pre",
    "cd_utilization_over_rate",
    "avg_pricing_disbursed",
    "pricing_spread_da",
    "nim_proxy",
    "risk_adjusted_return_proxy",
    "cd_share",
}


class PricingWarehouseTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.warehouse = CockpitWarehouse.build()
        cls.applications = cls.warehouse.tables["fact_application"]
        cls.repayment = cls.warehouse.tables["fact_repayment"]
        cls.events = cls.warehouse.tables["fact_limit_price_event"]

    @classmethod
    def tearDownClass(cls) -> None:
        cls.warehouse.close()

    def test_extension_columns_present(self) -> None:
        for column in (
            "risk_grade",
            "bti",
            "bti_cap",
            "preapproval_flag",
            "limit_cap",
            "cap_hit",
            "utilization_pre",
        ):
            self.assertIn(column, self.applications.columns, column)
        self.assertIn("risk_grade", self.repayment.columns)
        self.assertIn("fact_limit_price_event", ALLOWED_TABLES)
        self.assertIn("fact_limit_price_event", self.warehouse.tables)

    def test_legacy_generation_unchanged(self) -> None:
        # New fields use an independent RNG stream: the legacy draws stay put.
        self.assertEqual(len(self.applications), 19969)
        self.assertEqual(len(self.events), 1607)

    def test_risk_grade_distribution_and_dual_write(self) -> None:
        shares = self.applications["risk_grade"].value_counts(normalize=True)
        self.assertEqual(set(shares.index), set(RISK_GRADES))
        for grade in RISK_GRADES:
            self.assertGreater(shares[grade], 0.12, grade)
            self.assertLess(shares[grade], 0.40, grade)
        self.assertTrue(self.repayment["risk_grade"].notna().all())
        disbursed = self.applications.loc[self.applications["disbursed"] == 1]
        mapped = disbursed.set_index("application_id")["risk_grade"]
        merged = self.repayment[["application_id", "risk_grade"]].merge(
            mapped.rename("expected"), left_on="application_id", right_index=True
        )
        self.assertTrue((merged["risk_grade"] == merged["expected"]).all())

    def test_limit_fields_contract(self) -> None:
        frame = self.applications
        self.assertTrue(frame["bti"].between(0.2, 30.0).all())
        self.assertTrue(frame["utilization_pre"].between(0.0, 1.0).all())
        self.assertTrue(set(frame["preapproval_flag"].unique()) <= {0, 1})
        self.assertTrue(set(frame["cap_hit"].unique()) <= {0, 1})
        approved = frame.loc[frame["approved"] == 1]
        expected = approved["credit_limit"] > approved["limit_cap"]
        self.assertTrue((approved["cap_hit"].astype(bool) == expected).all())
        rejected = frame.loc[frame["approved"] == 0]
        self.assertEqual(int(rejected["cap_hit"].sum()), 0)
        newcomers = frame.loc[frame["new_vs_existing"] == "new"]
        self.assertEqual(float(newcomers["utilization_pre"].max()), 0.0)

    def test_event_table_contract(self) -> None:
        events = self.events
        self.assertGreater(len(events), 500)
        self.assertTrue(events["event_id"].str.startswith("SIM-E").all())
        self.assertEqual(
            set(events["event_type"].unique()),
            {"limit_up", "limit_down", "price_up", "price_down"},
        )
        months = set(self.warehouse.months)
        self.assertTrue(set(events["event_month"].unique()) <= months)
        increasing = events["event_type"].isin(["limit_up", "price_up"])
        self.assertTrue(
            (
                events.loc[increasing, "after_value"]
                > events.loc[increasing, "before_value"]
            ).all()
        )
        self.assertTrue(
            (
                events.loc[~increasing, "after_value"]
                < events.loc[~increasing, "before_value"]
            ).all()
        )
        self.assertTrue(set(events["outcome_bad"].unique()) <= {0, 1})
        self.assertTrue(set(events["outcome_draw"].unique()) <= {0, 1})
        price_events = events["event_type"].isin(["price_up", "price_down"])
        self.assertTrue(
            events.loc[price_events, "after_value"].between(0.055, 0.30).all()
        )

    def test_event_table_is_queryable_behind_guard(self) -> None:
        frame = self.warehouse.query_df(
            "SELECT event_type, COUNT(*) AS n FROM fact_limit_price_event"
            " GROUP BY event_type"
        )
        self.assertEqual(len(frame), 4)


class PricingCatalogAndMetricsTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.warehouse = CockpitWarehouse.build()
        cls.catalog = load_catalog()

    @classmethod
    def tearDownClass(cls) -> None:
        cls.warehouse.close()

    def test_domain_and_dimension_registered(self) -> None:
        self.assertEqual(
            {metric.code for metric in self.catalog.by_domain("pricing")},
            PRICING_METRICS,
        )
        self.assertIn("pricing", {domain["code"] for domain in self.catalog.domains})
        self.assertIn("risk_grade", self.catalog.dimensions)
        self.assertIn("risk_grade", DIMENSION_COLUMNS)
        self.assertEqual(set(DIMENSION_COLUMNS), set(self.catalog.dimensions))
        self.assertEqual(self.catalog.metric("cap_hit_rate").extra.get("layer"), "L1")

    def test_pricing_snapshot_bounds(self) -> None:
        metrics = pricing_snapshot(self.warehouse, "2026-11")["metrics"]
        self.assertEqual(set(metrics), PRICING_METRICS)
        for code in (
            "preapproval_coverage",
            "preapproval_pass_rate",
            "bti_within_cap_rate",
            "cap_hit_rate",
            "avg_utilization_pre",
            "cd_utilization_over_rate",
            "cd_share",
        ):
            value = metrics[code]
            self.assertIsNotNone(value, code)
            self.assertGreaterEqual(value, 0.0, code)
            self.assertLessEqual(value, 1.0, code)
        self.assertGreater(metrics["avg_limit_granted"], 0)
        self.assertGreater(metrics["avg_pricing_disbursed"], 0.055)
        self.assertLess(metrics["avg_pricing_disbursed"], 0.30)
        self.assertAlmostEqual(
            metrics["nim_proxy"], metrics["avg_pricing_disbursed"] - 0.035, places=12
        )
        self.assertLess(metrics["risk_adjusted_return_proxy"], metrics["nim_proxy"])

    def test_pricing_series_and_group_by(self) -> None:
        rows = pricing_series(self.warehouse, "2025-12", "2026-11")
        self.assertEqual(len(rows), 12)
        for row in rows:
            self.assertIn("cap_hit_rate", row)
            self.assertIn("order_apply_cnt", row)
        grouped = pricing_series(
            self.warehouse, "2026-11", "2026-11", group_by="risk_grade"
        )
        self.assertEqual([row["group"] for row in grouped], list(RISK_GRADES))
        for row in grouped:
            self.assertGreater(row["order_apply_cnt"], 0)
            self.assertLessEqual(row["avg_pricing_disbursed"], 0.30)

    def test_metric_series_dispatch(self) -> None:
        points = metric_series(
            self.warehouse, self.catalog, "cap_hit_rate", "2025-12", "2026-11"
        )
        self.assertEqual(len(points), 12)
        self.assertTrue(all(point["value"] is not None for point in points))
        drilldown = drilldown_series(
            self.warehouse,
            self.catalog,
            "avg_pricing_disbursed",
            "2026-09",
            "2026-11",
            breakdown="risk_grade",
        )
        self.assertEqual({point["group"] for point in drilldown}, set(RISK_GRADES))
        payload = metric_breakdowns(
            self.warehouse, self.catalog, "cap_hit_rate", "2026-11", 3
        )
        self.assertIsNotNone(payload["total"]["value"])
        sql = metric_sql(
            self.catalog, "cap_hit_rate", "2026-08", "2026-11", None, None, "risk_grade"
        )
        self.assertIn("fact_application", sql)
        self.assertIn("cap_hit", sql)
        self.assertIn("risk_grade", sql)

    def test_limit_price_matrix_contract(self) -> None:
        matrix = limit_price_matrix(self.warehouse, "2026-11", lookback=3)
        self.assertFalse(matrix["empty"])
        self.assertEqual(matrix["rows"], list(RISK_GRADES))
        self.assertGreaterEqual(len(matrix["cols"]), 3)
        self.assertEqual(len(matrix["counts"]), len(matrix["rows"]))
        self.assertTrue(all(count > 0 for count in matrix["counts"][0]))
        summary = {item["grade"]: item for item in matrix["row_summary"]}
        self.assertEqual(set(summary), set(RISK_GRADES))
        self.assertGreater(summary["D"]["cap_hit_rate"], summary["A"]["cap_hit_rate"])
        for item in summary.values():
            self.assertGreater(item["avg_limit"], 0)
            self.assertGreater(item["avg_pricing"], 0.055)
            self.assertGreater(item["apply_cnt"], 0)

    def test_adjustment_snapshot_and_filter(self) -> None:
        snapshot = adjustment_snapshot(self.warehouse, "2026-11", lookback=6)
        self.assertGreater(snapshot["total_events"], 0)
        self.assertEqual(len(snapshot["by_type"]), 4)
        self.assertTrue(snapshot["by_reason"])
        self.assertTrue(snapshot["by_grade"])
        self.assertTrue(snapshot["series"])
        self.assertLessEqual(len(snapshot["recent"]), 20)
        for row in snapshot["by_type"]:
            self.assertGreaterEqual(row["outcome_bad_rate"], 0.0)
            self.assertLessEqual(row["outcome_bad_rate"], 1.0)
            self.assertGreater(row["event_cnt"], 0)
        filtered = adjustment_snapshot(
            self.warehouse,
            "2026-11",
            lookback=6,
            filter_dimension="channel",
            filter_value="digital",
        )
        self.assertGreater(filtered["total_events"], 0)
        self.assertLess(filtered["total_events"], snapshot["total_events"])

    def test_risk_grade_dimension_in_structure_and_pricing(self) -> None:
        block = structure_snapshot(
            self.warehouse, "2026-11", dimension="risk_grade", lookback=1
        )
        self.assertEqual([row["group"] for row in block["rows"]], list(RISK_GRADES))
        filtered = pricing_snapshot(
            self.warehouse, "2026-11", dimension="risk_grade", value="D"
        )
        overall = pricing_snapshot(self.warehouse, "2026-11")
        self.assertGreater(
            filtered["metrics"]["cap_hit_rate"], overall["metrics"]["cap_hit_rate"]
        )


class PricingOverviewTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.warehouse = CockpitWarehouse.build()
        cls.catalog = load_catalog()
        cls.overview = build_overview(cls.warehouse, cls.catalog, "2026-11", lookback=6)

    @classmethod
    def tearDownClass(cls) -> None:
        cls.warehouse.close()

    def test_pricing_block_and_series(self) -> None:
        pricing = self.overview["pricing"]
        self.assertEqual(set(pricing["metrics"]), PRICING_METRICS)
        self.assertEqual(
            [layer["code"] for layer in pricing["layers"]],
            ["L0", "L1", "L2", "L4", "L5"],
        )
        self.assertEqual(pricing["matrix"]["rows"], list(RISK_GRADES))
        self.assertGreater(pricing["adjustments"]["total_events"], 0)
        self.assertEqual(len(self.overview["series"]["pricing"]), 6)

    def test_pricing_block_respects_filter(self) -> None:
        filtered = build_overview(
            self.warehouse,
            self.catalog,
            "2026-11",
            dimension="channel",
            value="digital",
            lookback=6,
        )
        self.assertEqual(filtered["filters"]["value"], "digital")
        self.assertEqual(filtered["pricing"]["matrix"]["filters"]["value"], "digital")
        self.assertEqual(
            filtered["pricing"]["adjustments"]["filters"]["value"], "digital"
        )


class PricingApiTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls._old_env = {
            key: os.environ.get(key)
            for key in ("COCKPIT_REPORT_DIR", "COCKPIT_AUDIT_PATH")
        }
        cls.tmp = tempfile.TemporaryDirectory(prefix="cockpit-pricing-")
        os.environ["COCKPIT_REPORT_DIR"] = os.path.join(cls.tmp.name, "reports")
        os.environ["COCKPIT_AUDIT_PATH"] = os.path.join(cls.tmp.name, "audit.jsonl")
        cls.client = TestClient(app)

    @classmethod
    def tearDownClass(cls) -> None:
        for key, value in cls._old_env.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value
        cls.tmp.cleanup()

    def test_health_and_meta_expose_pricing(self) -> None:
        health = self.client.get("/api/health").json()
        self.assertGreater(health["limit_price_events"], 0)
        meta = self.client.get("/api/meta").json()
        self.assertIn("pricing", {domain["code"] for domain in meta["domains"]})
        self.assertEqual(meta["domain_labels"]["pricing"], "定额定价")
        self.assertEqual(meta["dimension_values"]["risk_grade"], list(RISK_GRADES))
        self.assertEqual(meta["dimension_labels"]["risk_grade"], "风险分档")
        pricing_metric = next(
            metric for metric in meta["metrics"] if metric["code"] == "cap_hit_rate"
        )
        self.assertEqual(pricing_metric["domain"], "pricing")
        self.assertEqual(pricing_metric["layer"], "L1")
        self.assertEqual(pricing_metric["layer_label"], "额度授信")

    def test_dashboard_exposes_pricing_layer_badge(self) -> None:
        index = self.client.get("/").text
        script = self.client.get("/app.js").text
        self.assertIn('id="pricing-layer-legend"', index)
        self.assertIn("pricing-layer-legend", script)
        self.assertIn("layerBadge", script)

    def test_pricing_endpoint(self) -> None:
        payload = self.client.get("/api/pricing", params={"lookback": 6}).json()
        self.assertEqual(set(payload["metrics"]), PRICING_METRICS)
        self.assertEqual(len(payload["series"]), 6)
        self.assertEqual(
            [row["group"] for row in payload["by_grade"]], list(RISK_GRADES)
        )
        self.assertEqual(payload["matrix"]["rows"], list(RISK_GRADES))
        self.assertGreater(payload["adjustments"]["total_events"], 0)
        self.assertIn("ai", payload["disclaimers"])
        filtered = self.client.get(
            "/api/pricing", params={"dimension": "risk_grade", "value": "D"}
        ).json()
        self.assertGreater(
            filtered["metrics"]["cap_hit_rate"], payload["metrics"]["cap_hit_rate"]
        )
        self.assertEqual(filtered["filters"]["value"], "D")

    def test_limit_price_matrix_endpoint(self) -> None:
        payload = self.client.get("/api/limit-price-matrix").json()
        self.assertEqual(payload["rows"], list(RISK_GRADES))
        self.assertFalse(payload["empty"])
        self.assertIn("disclaimers", payload)

    def test_metric_detail_and_breakdowns_work_for_pricing(self) -> None:
        detail = self.client.get("/api/metrics/cap_hit_rate").json()
        self.assertEqual(detail["metric"]["domain"], "pricing")
        self.assertTrue(detail["series"])
        self.assertIn("fact_application", detail["sql"])
        self.assertIn("cap_hit", detail["sql"])
        breakdowns = self.client.get(
            "/api/metrics/cap_hit_rate/breakdowns",
            params={"dimensions": "risk_grade,channel"},
        ).json()
        self.assertIn(
            "risk_grade", [item["dimension"] for item in breakdowns["breakdowns"]]
        )

    def test_structure_accepts_risk_grade(self) -> None:
        payload = self.client.get(
            "/api/structure", params={"dimension": "risk_grade"}
        ).json()
        self.assertEqual([row["group"] for row in payload["rows"]], list(RISK_GRADES))

    def test_invalid_filters_return_400(self) -> None:
        for path, params in (
            ("/api/pricing", {"dimension": "channel", "value": "nope"}),
            ("/api/limit-price-matrix", {"dimension": "unknown", "value": "x"}),
        ):
            with self.subTest(path=path):
                response = self.client.get(path, params=params)
                self.assertEqual(response.status_code, 400)


class PricingAlertTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.warehouse = CockpitWarehouse.build()
        cls.catalog = load_catalog()

    @classmethod
    def tearDownClass(cls) -> None:
        cls.warehouse.close()

    def test_pricing_metrics_configured_for_alerts(self) -> None:
        business = self.catalog.alert_config["business"]
        expected = {
            "preapproval_coverage",
            "preapproval_pass_rate",
            "cap_hit_rate",
            "avg_pricing_disbursed",
            "pricing_spread_da",
            "cd_share",
        }
        self.assertLessEqual(expected, set(business["metrics"]))
        for code in expected:
            self.assertIn(code, business["min_sample"]["metrics"])
        adjustment = self.catalog.alert_config["adjustment"]
        self.assertTrue(adjustment["enabled"])
        self.assertGreater(adjustment["outcome_bad_threshold"], 0)

    def test_pricing_business_alerts(self) -> None:
        alerts = detect_alerts(self.warehouse, self.catalog, "2026-11")["alerts"]
        pricing_alerts = [
            alert
            for alert in alerts
            if alert["kind"] == "business" and alert.get("domain") == "pricing"
        ]
        self.assertTrue(pricing_alerts)
        for alert in pricing_alerts:
            self.assertIn(alert["metric_code"], PRICING_METRICS)

    def test_adjustment_alerts_contract(self) -> None:
        alerts = detect_alerts(self.warehouse, self.catalog, "2026-11")["alerts"]
        adjustment_alerts = [
            alert for alert in alerts if alert["kind"] == "adjustment"
        ]
        self.assertTrue(adjustment_alerts)
        for alert in adjustment_alerts:
            self.assertEqual(alert["domain"], "pricing")
            self.assertEqual(alert["detector"], "rule")
            self.assertTrue(str(alert["metric_code"]).startswith("adjustment_"))
            self.assertIn("仅提示", alert["message"])
            self.assertIn("evidence", alert)
            self.assertIn("zscore", alert["evidence"])

    def test_adjustment_alerts_can_be_disabled(self) -> None:
        config = copy.deepcopy(self.catalog.alert_config)
        config["adjustment"]["enabled"] = False
        catalog = replace(self.catalog, alert_config=config)
        alerts = detect_alerts(self.warehouse, catalog, "2026-11")["alerts"]
        self.assertFalse([alert for alert in alerts if alert["kind"] == "adjustment"])


class PricingGlossaryTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.catalog = load_catalog()

    def test_metric_card_for_pricing(self) -> None:
        card = build_metric_card(
            self.catalog.metric("cap_hit_rate"), self.catalog, "2026-11"
        )
        self.assertEqual(card["domain"], "pricing")
        self.assertIn("fact_application", card["tables"])
        self.assertIn("cap_hit", card["sql"])

    def test_field_cards_for_new_fields(self) -> None:
        for key in ("risk_grade", "bti", "limit_cap", "event_type", "outcome_bad"):
            card = build_field_card(key, self.catalog, "2026-11")
            self.assertEqual(card["kind"], "field", key)
            self.assertTrue(card["table"], key)
        risk_grade_card = build_field_card("risk_grade", self.catalog, "2026-11")
        used_by = {item["code"] for item in risk_grade_card["used_by"]}
        self.assertIn("cap_hit_rate", used_by)

    def test_resolve_pricing_metric_by_chinese_name(self) -> None:
        metric = resolve_metric("盖帽命中率怎么算", self.catalog)
        self.assertIsNotNone(metric)
        self.assertEqual(metric.code, "cap_hit_rate")



