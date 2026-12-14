"""Tests for the simulated cockpit: warehouse, metrics, alerts, analysis, reports, API."""

from __future__ import annotations

import copy
import os
import tempfile
import unittest
from dataclasses import replace
from unittest.mock import patch

from fastapi.testclient import TestClient

from analyst_copilot.cockpit import load_catalog
from analyst_copilot.cockpit.alerts import alert_caliber, detect_alerts
from analyst_copilot.cockpit.detection import (
    benjamini_hochberg,
    blocked_periods,
    ewma_last,
    percentile,
    robust_zscore,
    series_quality,
    statistical_evidence,
    two_sided_p_value,
)
from analyst_copilot.cockpit.analysis import (
    AnalysisRequestError,
    is_rate_metric,
    metric_sql,
    run_analysis,
    summarize_series,
)
from analyst_copilot.cockpit.api import app
from analyst_copilot.cockpit.metrics import (
    DIMENSION_COLUMNS,
    metric_series,
    migration_snapshot,
    operational_snapshot,
    recovery_snapshot,
    resolve_bucket,
    risk_snapshot,
    variable_snapshot,
)
from analyst_copilot.cockpit.overview import build_overview
from analyst_copilot.cockpit.reports import (
    ReportNotFoundError,
    get_report,
    list_reports,
    save_report,
)
from analyst_copilot.cockpit.warehouse import CockpitWarehouse, month_add


class WarehouseTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.warehouse = CockpitWarehouse.build()

    @classmethod
    def tearDownClass(cls) -> None:
        cls.warehouse.close()

    def test_warehouse_shape_is_stable(self) -> None:
        self.assertEqual(self.warehouse.as_of, "2026-11")
        self.assertEqual(len(self.warehouse.months), 16)
        self.assertEqual(self.warehouse.months[0], "2025-08")
        counts = {
            table: int(
                self.warehouse.query_df(f"SELECT COUNT(*) AS n FROM {table}")["n"].iloc[0]
            )
            for table in ("fact_application", "fact_repayment", "dim_person")
        }
        self.assertGreater(counts["fact_application"], 10_000)
        self.assertGreater(counts["fact_repayment"], 50_000)
        self.assertEqual(counts["dim_person"], 12_000)

    def test_build_is_deterministic(self) -> None:
        again = CockpitWarehouse.build()
        try:
            first = self.warehouse.query_df(
                "SELECT application_id, score FROM fact_application "
                "ORDER BY application_id LIMIT 20"
            )
            second = again.query_df(
                "SELECT application_id, score FROM fact_application "
                "ORDER BY application_id LIMIT 20"
            )
            self.assertTrue(first.equals(second))
        finally:
            again.close()

    def test_from_tables_clone_is_independent(self) -> None:
        clone = CockpitWarehouse.from_tables(self.warehouse.tables, self.warehouse.as_of)
        try:
            clone_count = int(
                clone.query_df("SELECT COUNT(*) AS n FROM fact_application")["n"].iloc[0]
            )
            base_count = int(
                self.warehouse.query_df("SELECT COUNT(*) AS n FROM fact_application")[
                    "n"
                ].iloc[0]
            )
            self.assertEqual(clone_count, base_count)
        finally:
            clone.close()
        # closing the clone must leave the shared warehouse usable
        self.assertGreater(
            int(
                self.warehouse.query_df("SELECT COUNT(*) AS n FROM dim_person")["n"].iloc[0]
            ),
            0,
        )

    def test_read_only_sql_guard(self) -> None:
        for sql in (
            "DELETE FROM fact_application",
            "SELECT * FROM account_performance",
            "SELECT 1",
            "SELECT * FROM fact_application; SELECT 1",
        ):
            with self.subTest(sql=sql), self.assertRaises(ValueError):
                self.warehouse.execute_select(sql)

    def test_month_add_rolls_over_years(self) -> None:
        self.assertEqual(month_add("2026-01", -1), "2025-12")
        self.assertEqual(month_add("2026-12", 1), "2027-01")


class MetricTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.warehouse = CockpitWarehouse.build()
        cls.catalog = load_catalog()

    @classmethod
    def tearDownClass(cls) -> None:
        cls.warehouse.close()

    def test_operational_snapshot(self) -> None:
        snapshot = operational_snapshot(self.warehouse, "2026-11")
        metrics = snapshot["metrics"]
        self.assertEqual(snapshot["period"], "2026-11")
        self.assertGreater(metrics["order_apply_cnt"], 0)
        self.assertGreaterEqual(metrics["order_pass_cnt"], metrics["order_disburse_cnt"])
        for code in ("order_pass_rate", "order_disburse_rate"):
            self.assertGreater(metrics[code], 0)
            self.assertLessEqual(metrics[code], 1)

    def test_operational_snapshot_honours_dimension_filter(self) -> None:
        total = operational_snapshot(self.warehouse, "2026-11")["metrics"]
        parts = {
            value: operational_snapshot(self.warehouse, "2026-11", "channel", value)[
                "metrics"
            ]["order_apply_cnt"]
            for value in ("branch", "digital", "partner")
        }
        self.assertEqual(parts["digital"], max(parts.values()))
        self.assertEqual(sum(parts.values()), total["order_apply_cnt"])

    def test_risk_snapshot_and_buckets(self) -> None:
        bucket = resolve_bucket(self.catalog, "fpd30")
        snapshot = risk_snapshot(self.warehouse, bucket, "2026-11", 3)
        self.assertEqual(snapshot["bucket"], "fpd30")
        self.assertLessEqual(snapshot["latest_cohort"], "2026-11")
        self.assertGreater(snapshot["base"]["order_base"], 0)
        rate = snapshot["metrics"]["risk_fpd30_order_rate"]
        self.assertGreaterEqual(rate, 0)
        self.assertLessEqual(rate, 1)

    def test_variable_snapshot_uses_lagged_baseline(self) -> None:
        snapshot = variable_snapshot(self.warehouse, self.catalog, "2026-11")
        self.assertEqual(snapshot["current_month"], "2026-11")
        self.assertLess(snapshot["baseline_month"], snapshot["current_month"])
        self.assertIn("psi_score", snapshot["metrics"])
        self.assertIsNotNone(snapshot["metrics"]["psi_score"])

    def test_migration_and_recovery(self) -> None:
        migration = migration_snapshot(self.warehouse, "2026-10", "2026-11")
        self.assertEqual(migration["labels"], ["0", "1-30", "31-60", "61-90", "90+"])
        self.assertGreater(migration["n"], 0)
        self.assertGreaterEqual(migration["stayed_rate"], 0)
        self.assertLessEqual(migration["stayed_rate"], 1)
        for row in migration["percent"]:
            self.assertAlmostEqual(sum(row), 100.0, places=2)

        recovery = recovery_snapshot(self.warehouse, "2025-12", "2026-11")
        self.assertGreater(recovery["bad_debt_amount"], 0)
        self.assertGreater(recovery["rate"], 0)
        self.assertLessEqual(recovery["rate"], 1)

    def test_metric_series_supports_grouping(self) -> None:
        points = metric_series(
            self.warehouse,
            self.catalog,
            "order_pass_rate",
            "2026-06",
            "2026-11",
            group_by="channel",
        )
        self.assertTrue(points)
        self.assertEqual(
            {point["group"] for point in points}, {"branch", "digital", "partner"}
        )
        self.assertEqual(list(points[0]), ["period", "group", "value"])
        self.assertTrue(
            all(0 <= point["value"] <= 1 for point in points if point["value"] is not None)
        )

    def test_dimension_columns_are_catalog_dimensions(self) -> None:
        self.assertEqual(set(DIMENSION_COLUMNS), set(self.catalog.dimensions))



class AlertAndOverviewTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.warehouse = CockpitWarehouse.build()
        cls.catalog = load_catalog()

    @classmethod
    def tearDownClass(cls) -> None:
        cls.warehouse.close()

    def test_alert_payload_contract(self) -> None:
        payload = detect_alerts(self.warehouse, self.catalog, "2026-11")
        summary = payload["summary"]
        alerts = payload["alerts"]
        self.assertEqual(summary["total"], len(alerts))
        self.assertEqual(summary["total"], summary["high"] + summary["warn"])
        self.assertTrue(alerts, "the simulated anomaly months should trigger alerts")
        required = {
            "kind",
            "code",
            "metric_code",
            "metric_name",
            "domain",
            "severity",
            "severity_label",
            "period",
            "previous_period",
            "current_period",
            "previous",
            "current",
            "change",
            "threshold",
            "unit",
            "message",
        }
        for alert in alerts:
            self.assertLessEqual(required, set(alert))
            self.assertIn(alert["severity"], {"high", "warn"})
            self.assertIn(alert["kind"], {"business", "variable", "adjustment"})
            self.assertGreater(alert["threshold"], 0)
            self.assertIn(alert["current_period"], self.warehouse.months)
        severities = [alert["severity"] for alert in alerts]
        self.assertEqual(severities, sorted(severities, key={"high": 0, "warn": 1}.get))

    def test_alerts_respect_filters(self) -> None:
        total = detect_alerts(self.warehouse, self.catalog, "2026-11")
        filtered = detect_alerts(
            self.warehouse, self.catalog, "2026-11", "channel", "digital"
        )
        self.assertEqual(filtered["summary"]["total"], len(filtered["alerts"]))
        self.assertNotEqual(
            [(a["code"], a["change"]) for a in total["alerts"]],
            [(a["code"], a["change"]) for a in filtered["alerts"]],
        )

    def test_alert_payload_has_statistics_and_quality(self) -> None:
        payload = detect_alerts(self.warehouse, self.catalog, "2026-11")
        summary = payload["summary"]
        self.assertIn("stat", summary)
        self.assertIn("stat_only", summary)
        self.assertIn("suppressed", summary)
        self.assertEqual(
            summary["stat_only"],
            sum(1 for alert in payload["alerts"] if alert["detector"] == "stat"),
        )
        self.assertIn("statistics", payload)
        self.assertIn("gate", payload)
        self.assertIn("quality", payload)
        self.assertEqual(
            summary["total"], summary["high"] + summary["warn"]
        )
        self.assertIn(payload["quality"]["status"], {"ok", "warn", "block"})
        for alert in payload["alerts"]:
            self.assertIn(alert["detector"], {"rule", "rule+stat", "stat", "variable"})
            if alert["detector"] in {"rule", "rule+stat", "stat"}:
                self.assertIn("evidence", alert)
                self.assertIn("zscore", alert["evidence"])
                self.assertIn("sample", alert)
        self.assertGreaterEqual(summary["stat"], 1)

    def test_alert_config_covers_amount_and_mob12_metrics(self) -> None:
        business = self.catalog.alert_config["business"]
        expected = {
            "risk_fpd30_amount_rate",
            "risk_mob3_30_amount_rate",
            "risk_mob12_90_order_rate",
            "risk_mob12_90_amount_rate",
        }
        self.assertLessEqual(expected, set(business["metrics"]))
        for code in expected:
            self.assertIn(code, business["min_sample"]["metrics"])

    def test_amount_rate_alerts_share_ratio_threshold(self) -> None:
        # 口径：ratio 类指标一视同仁——金额率与笔数率共用绝对值(pp)阈值、笔数门槛抑制。
        payload = detect_alerts(self.warehouse, self.catalog, "2026-11")
        amount_alerts = [
            alert
            for alert in payload["alerts"]
            if alert["metric_code"].endswith("_amount_rate")
        ]
        self.assertTrue(
            amount_alerts, "金额率（FPD30/MOB3）应能在模拟数据上触发预警"
        )
        threshold = self.catalog.alert_config["business"][
            "absolute_rate_change_threshold"
        ]
        for alert in amount_alerts:
            self.assertAlmostEqual(alert["threshold"], threshold, places=12)
            caliber = alert_caliber(
                self.warehouse,
                self.catalog,
                alert["metric_code"],
                "2026-11",
                alert["current_period"],
            )
            self.assertIsNotNone(caliber)
            assert caliber is not None
            self.assertTrue(caliber["is_rate"])
            self.assertAlmostEqual(caliber["change"], alert["change"], places=12)

    def test_min_sample_gate_blocks_small_cohorts(self) -> None:
        config = copy.deepcopy(self.catalog.alert_config)
        config["business"]["min_sample"] = {
            "default": 10**9,
            "metrics": {"recovery_rate": 10**9},
        }
        catalog = replace(self.catalog, alert_config=config)
        payload = detect_alerts(self.warehouse, catalog, "2026-11")
        self.assertFalse(
            [alert for alert in payload["alerts"] if alert["kind"] == "business"]
        )
        self.assertGreater(payload["gate"]["suppressed"]["low_sample"], 0)
        self.assertEqual(payload["quality"]["status"], "block")
        self.assertTrue(
            [alert for alert in payload["alerts"] if alert["kind"] == "variable"],
            "variable stability alerts must not be gated by the business sample gate",
        )

    def test_statistics_can_be_disabled(self) -> None:
        config = copy.deepcopy(self.catalog.alert_config)
        config["business"]["statistics"]["enabled"] = False
        catalog = replace(self.catalog, alert_config=config)
        payload = detect_alerts(self.warehouse, catalog, "2026-11")
        self.assertEqual(payload["summary"]["stat"], 0)
        self.assertTrue(
            all(alert["detector"] in {"rule", "variable"} for alert in payload["alerts"])
        )
        self.assertFalse(any("evidence" in alert for alert in payload["alerts"]))

    def test_stat_only_alert_matches_rule_caliber(self) -> None:
        payload = detect_alerts(
            self.warehouse, self.catalog, "2026-11", "channel", "digital"
        )
        stat_alerts = [
            alert for alert in payload["alerts"] if alert["detector"] == "stat"
        ]
        self.assertTrue(stat_alerts, "the filtered view should expose drift-only signals")
        for alert in stat_alerts:
            caliber = alert_caliber(
                self.warehouse,
                self.catalog,
                alert["metric_code"],
                "2026-11",
                alert["current_period"],
                "channel",
                "digital",
            )
            self.assertIsNotNone(caliber)
            assert caliber is not None
            self.assertAlmostEqual(caliber["change"], alert["change"], places=12)
            self.assertAlmostEqual(caliber["previous"], alert["previous"], places=12)

    def test_overview_composition(self) -> None:
        overview = build_overview(self.warehouse, self.catalog, "2026-11", lookback=12)
        self.assertEqual(overview["as_of"], "2026-11")
        self.assertEqual(overview["window"], {"start": "2025-12", "end": "2026-11"})
        self.assertEqual(overview["operational"]["period"], "2026-11")
        self.assertEqual(
            set(overview["risk"]), {bucket.code for bucket in self.catalog.risk_buckets}
        )
        self.assertEqual(len(overview["series"]["operational"]), 12)
        self.assertEqual(len(overview["series"]["recovery"]), 12)
        self.assertGreater(overview["migration"]["n"], 0)
        self.assertIn("summary", overview["alerts"])
        self.assertGreater(overview["recovery"]["bad_debt_amount"], 0)


class SummaryAndSqlTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.catalog = load_catalog()

    def test_summarize_rate_series_uses_percentage_points(self) -> None:
        metric = self.catalog.metric("order_pass_rate")
        self.assertTrue(is_rate_metric(metric))
        points = [
            {"period": "2026-01", "group": None, "value": 0.50},
            {"period": "2026-02", "group": None, "value": 0.50},
            {"period": "2026-03", "group": None, "value": 0.50},
            {"period": "2026-04", "group": None, "value": 0.56},
        ]
        summary = summarize_series(points, metric)
        self.assertEqual(summary["latest_period"], "2026-04")
        self.assertAlmostEqual(summary["baseline"], 0.50)
        self.assertAlmostEqual(summary["change"], 0.06)
        self.assertIs(summary["is_rate"], True)

    def test_summarize_count_series_uses_relative_change(self) -> None:
        metric = self.catalog.metric("order_apply_cnt")
        points = [
            {"period": "2026-01", "group": None, "value": 100},
            {"period": "2026-02", "group": None, "value": 100},
            {"period": "2026-03", "group": None, "value": 100},
            {"period": "2026-04", "group": None, "value": 120},
        ]
        summary = summarize_series(points, metric)
        self.assertAlmostEqual(summary["change"], 0.20)
        self.assertIs(summary["is_rate"], False)

    def test_summarize_empty_series(self) -> None:
        summary = summarize_series([], self.catalog.metric("order_pass_rate"))
        self.assertIsNone(summary["latest"])
        self.assertIsNone(summary["change"])

    def test_metric_sql_renders_filters_and_grouping(self) -> None:
        sql = metric_sql(
            self.catalog,
            "order_pass_rate",
            "2026-06",
            "2026-11",
            "channel",
            "digital",
            "channel",
        )
        self.assertIn("SELECT", sql.upper())
        self.assertIn("fact_application", sql)
        self.assertIn("channel_name", sql)
        self.assertIn("2026-06", sql)
        self.assertIn("digital", sql)



class AnalysisTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.warehouse = CockpitWarehouse.build()
        cls.catalog = load_catalog()

    @classmethod
    def tearDownClass(cls) -> None:
        cls.warehouse.close()

    def test_trend_analysis_payload(self) -> None:
        payload = run_analysis(
            self.warehouse,
            self.catalog,
            {
                "scenario": "trend",
                "metrics": ["order_pass_rate", "risk_fpd30_order_rate"],
                "as_of": "2026-11",
                "lookback_months": 12,
            },
            persist=False,
        )
        self.assertEqual(payload["scenario"], "trend")
        self.assertEqual(payload["as_of"], "2026-11")
        self.assertEqual(payload["window"]["months"], 12)
        self.assertEqual(len(payload["blocks"]), 2)
        self.assertIsNone(payload["report"])
        self.assertIn("虚构模拟数据", payload["markdown"])
        self.assertIn("仅供分析师参考", payload["markdown"])
        self.assertTrue(payload["hypotheses"])
        self.assertTrue(payload["caveats"])

    def test_backtest_analysis_payload(self) -> None:
        payload = run_analysis(
            self.warehouse,
            self.catalog,
            {
                "scenario": "backtest",
                "as_of": "2026-11",
                "thresholds": [580, 620, 650],
            },
            persist=False,
        )
        self.assertEqual(payload["scenario"], "backtest")
        self.assertEqual(payload["thresholds"], [580, 620, 650])
        self.assertEqual(len(payload["table"]), 4)
        self.assertEqual(payload["table"][0]["rule"], "current_policy")
        self.assertGreater(payload["summary"]["applications"], 0)
        self.assertIn("虚构模拟数据", payload["markdown"])
        self.assertIn("580", payload["markdown"])

    def test_drilldown_matches_alert_caliber(self) -> None:
        alerts = detect_alerts(self.warehouse, self.catalog, "2026-11")["alerts"]
        alert = next(
            item
            for item in alerts
            if item["kind"] == "business"
            and item["metric_code"] == "order_pass_rate"
            and item["current_period"] == "2026-11"
        )
        payload = run_analysis(
            self.warehouse,
            self.catalog,
            {
                "scenario": "drilldown",
                "alert": alert,
                "dimensions": ["channel", "segment", "score_band"],
                "as_of": "2026-11",
                "lookback_months": 12,
            },
            persist=False,
        )
        self.assertEqual(payload["scenario"], "drilldown")
        self.assertAlmostEqual(payload["caliber"]["change"], alert["change"], places=12)
        self.assertAlmostEqual(payload["caliber"]["previous"], alert["previous"], places=12)
        self.assertEqual(payload["caliber"]["previous_period"], alert["previous_period"])
        self.assertEqual(
            [item["dimension"] for item in payload["breakdowns"]],
            ["channel", "segment", "score_band"],
        )
        self.assertTrue(all(item["rows"] for item in payload["breakdowns"]))
        self.assertEqual(len(payload["breakdowns"][-1]["rows"]), 6)
        self.assertIsNotNone(payload["top_driver"])
        attribution = payload["attribution"]
        self.assertEqual(set(attribution), {"channel", "segment", "score_band"})
        channel = attribution["channel"]
        self.assertEqual(channel["mode"], "rate")
        self.assertTrue(channel["rows"])
        self.assertAlmostEqual(
            channel["mix_effect"] + channel["rate_effect"] + channel["residual"],
            alert["change"],
            places=12,
        )
        self.assertAlmostEqual(channel["target_change"], channel["explained"], places=3)
        self.assertLess(abs(channel["residual"]), 0.01)
        self.assertIsNotNone(channel["top"])
        self.assertEqual(
            channel["rows"], sorted(channel["rows"], key=lambda row: abs(row["contribution"]), reverse=True)
        )
        self.assertIsNone(payload["vintage"])
        self.assertIsNone(payload["roll_rate"])
        for section in ("核心结论", "总体表现", "纵向深挖", "横向深挖", "横向归因（结构 vs 表现）", "口径说明"):
            self.assertIn(section, payload["markdown"])
        self.assertIn("滚动 3 月基线", payload["markdown"])
        self.assertGreaterEqual(payload["markdown"].count("```sql"), 2)
        self.assertIn("虚构模拟数据", payload["markdown"])

    def test_drilldown_risk_skips_score_band(self) -> None:
        alerts = detect_alerts(self.warehouse, self.catalog, "2026-11")["alerts"]
        alert = next(
            item for item in alerts if item["metric_code"] == "risk_fpd30_order_rate"
        )
        payload = run_analysis(
            self.warehouse,
            self.catalog,
            {
                "scenario": "drilldown",
                "alert": alert,
                "dimensions": ["channel", "segment", "score_band"],
                "as_of": "2026-11",
                "lookback_months": 12,
            },
            persist=False,
        )
        self.assertAlmostEqual(payload["caliber"]["change"], alert["change"], places=12)
        self.assertEqual(
            [item["dimension"] for item in payload["breakdowns"]],
            ["channel", "segment"],
        )
        self.assertEqual(set(payload["attribution"]), {"channel", "segment"})
        self.assertIsNotNone(payload["vintage"])
        self.assertEqual(payload["vintage"]["dpd_min"], 30)
        self.assertTrue(payload["vintage"]["rows"])
        self.assertTrue(all("reliable" in row for row in payload["vintage"]["rows"]))
        self.assertIsNotNone(payload["roll_rate"])
        self.assertGreater(payload["roll_rate"]["n"], 0)
        self.assertEqual(len(payload["roll_rate"]["labels"]), 5)
        self.assertEqual(len(payload["roll_rate"]["percent"]), 5)
        for counts_row, percent_row in zip(
            payload["roll_rate"]["counts"], payload["roll_rate"]["percent"]
        ):
            if sum(counts_row):
                self.assertAlmostEqual(sum(percent_row), 100.0, places=2)
            else:
                self.assertEqual(sum(percent_row), 0.0)
        self.assertIn("Vintage 账龄曲线（DPD ≥ 30 天）", payload["markdown"])
        self.assertIn("Roll-rate 档位迁移（MOB 1→2）", payload["markdown"])

    def test_drilldown_count_metric_extends_baseline_window(self) -> None:
        alerts = detect_alerts(self.warehouse, self.catalog, "2026-11")["alerts"]
        alert = next(
            item
            for item in alerts
            if item["metric_code"] == "order_apply_cnt"
            and item["current_period"] == "2026-02"
        )
        payload = run_analysis(
            self.warehouse,
            self.catalog,
            {
                "scenario": "drilldown",
                "alert": alert,
                "dimensions": ["channel"],
                "as_of": "2026-11",
                "lookback_months": 6,
            },
            persist=False,
        )
        self.assertAlmostEqual(payload["caliber"]["change"], alert["change"], places=12)
        self.assertFalse(payload["caliber"]["is_rate"])
        self.assertEqual(
            payload["baseline_periods"], ["2025-11", "2025-12", "2026-01"]
        )
        self.assertLessEqual(payload["window"]["start"], "2025-11")
        volume = payload["attribution"]["channel"]
        self.assertEqual(volume["mode"], "volume")
        self.assertNotEqual(volume["total_change"], 0)
        self.assertAlmostEqual(
            volume["explained"] + volume["residual"], volume["total_change"], places=6
        )

    def test_analysis_rejects_invalid_requests(self) -> None:
        invalid_requests = [
            {"scenario": "hindsight"},
            {"scenario": "trend", "metrics": ["not_a_metric"]},
            {"scenario": "trend", "metrics": ["migration_matrix"]},
            {"scenario": "trend", "lookback_months": 1},
            {"scenario": "trend", "filters": {"channel": "x", "region": "y"}},
            {"scenario": "trend", "filters": {"unknown": "x"}},
            {"scenario": "backtest", "thresholds": [100]},
            {"scenario": "backtest", "thresholds": ["abc"]},
            {"scenario": "drilldown"},
            {"scenario": "drilldown", "alert": {"metric_code": "not_a_metric"}},
            {
                "scenario": "drilldown",
                "alert": {"metric_code": "order_pass_rate", "current_period": "1999-01"},
            },
            {
                "scenario": "drilldown",
                "alert": {"metric_code": "psi_score", "current_period": "2026-09"},
            },
            {
                "scenario": "drilldown",
                "alert": {"metric_code": "order_pass_rate", "current_period": "2026-11"},
                "dimensions": ["unknown_dim"],
            },
        ]
        for request in invalid_requests:
            with self.subTest(request=request), self.assertRaises(AnalysisRequestError):
                run_analysis(self.warehouse, self.catalog, request, persist=False)


class ReportStoreTests(unittest.TestCase):
    def test_save_list_get_roundtrip(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir, patch.dict(
            os.environ, {"COCKPIT_REPORT_DIR": tmpdir}
        ):
            record = save_report(
                "测试报告",
                "# 测试\n\n仅供分析师参考\n",
                scenario="trend",
                as_of="2026-11",
                filters={"dimension": "channel", "value": "digital"},
                metadata={"metrics": ["order_pass_rate"]},
                report_id="cockpit_unit_test",
            )
            self.assertEqual(record["id"], "cockpit_unit_test")

            listed = list_reports(limit=10)
            self.assertEqual([item["id"] for item in listed], ["cockpit_unit_test"])

            fetched = get_report("cockpit_unit_test")
            self.assertEqual(fetched["title"], "测试报告")
            self.assertEqual(fetched["filters"]["value"], "digital")
            self.assertIn("仅供分析师参考", fetched["content"])

    def test_get_report_rejects_bad_ids(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir, patch.dict(
            os.environ, {"COCKPIT_REPORT_DIR": tmpdir}
        ):
            with self.assertRaises(ValueError):
                get_report("../../etc/passwd")
            with self.assertRaises(ReportNotFoundError):
                get_report("missing_report")



class ApiTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.tmpdir = tempfile.TemporaryDirectory()
        cls.env = patch.dict(
            os.environ,
            {
                "COCKPIT_REPORT_DIR": cls.tmpdir.name,
                "COCKPIT_AUDIT_PATH": os.path.join(cls.tmpdir.name, "audit.jsonl"),
            },
        )
        cls.env.start()
        cls.client = TestClient(app)

    @classmethod
    def tearDownClass(cls) -> None:
        cls.client.close()
        cls.env.stop()
        cls.tmpdir.cleanup()

    def test_health(self) -> None:
        response = self.client.get("/api/health")
        self.assertEqual(response.status_code, 200)
        payload = response.json()
        self.assertEqual(payload["status"], "ok")
        self.assertEqual(payload["months"], 16)
        self.assertGreater(payload["applications"], 10_000)
        self.assertIn("simulation", payload["disclaimers"])

    def test_meta(self) -> None:
        payload = self.client.get("/api/meta").json()
        self.assertEqual(payload["as_of"], "2026-11")
        self.assertEqual(len(payload["periods"]), 16)
        expected_dimensions = {
            "product",
            "channel",
            "segment",
            "region",
            "customer_type",
            "new_vs_existing",
            "tenor",
            "pricing_bucket",
            "ticket_bucket",
            "risk_grade",
        }
        self.assertEqual(set(payload["dimension_values"]), expected_dimensions)
        self.assertIn("new", payload["dimension_values"]["customer_type"])
        self.assertIn("24", payload["dimension_values"]["tenor"])
        self.assertIn("digital", payload["dimension_values"]["channel"])
        self.assertTrue(payload["metrics"])
        self.assertGreater(payload["alerts"]["variable"]["psi_threshold"], 0)

    def test_overview_and_filters(self) -> None:
        response = self.client.get("/api/overview", params={"lookback": 6})
        self.assertEqual(response.status_code, 200)
        payload = response.json()
        self.assertEqual(payload["as_of"], "2026-11")
        self.assertEqual(len(payload["series"]["operational"]), 6)
        self.assertIn("disclaimers", payload)

        filtered = self.client.get(
            "/api/overview",
            params={"dimension": "channel", "value": "digital", "lookback": 6},
        )
        self.assertEqual(filtered.status_code, 200)
        self.assertEqual(filtered.json()["filters"]["value"], "digital")
        self.assertLess(
            filtered.json()["operational"]["metrics"]["order_apply_cnt"],
            payload["operational"]["metrics"]["order_apply_cnt"],
        )
        cases = (
            ({"as_of": "1999-01"}, 400),
            ({"lookback": 1}, 422),
            ({"dimension": "unknown", "value": "x"}, 400),
            ({"dimension": "channel", "value": "nope"}, 400),
        )
        for params, expected in cases:
            with self.subTest(params=params):
                self.assertEqual(
                    self.client.get("/api/overview", params=params).status_code, expected
                )

    def test_metric_detail(self) -> None:
        payload = self.client.get("/api/metrics/order_pass_rate").json()
        self.assertEqual(payload["metric"]["code"], "order_pass_rate")
        self.assertEqual(payload["window"]["end"], "2026-11")
        self.assertTrue(payload["series"])
        self.assertIn("latest", payload["summary"])
        self.assertIn("fact_application", payload["sql"])

        grouped = self.client.get(
            "/api/metrics/order_pass_rate", params={"group_by": "channel"}
        )
        self.assertEqual(grouped.status_code, 200)
        self.assertEqual(len(grouped.json()["series"]), 12 * 3)

        unknown = self.client.get("/api/metrics/not_a_metric")
        self.assertEqual(unknown.status_code, 404)

    def test_alerts_and_migration_endpoints(self) -> None:
        alerts = self.client.get("/api/alerts").json()
        self.assertEqual(alerts["summary"]["total"], len(alerts["alerts"]))

        migration = self.client.get("/api/migration")
        self.assertEqual(migration.status_code, 200)
        body = migration.json()
        self.assertEqual(body["period_to"], "2026-11")
        self.assertEqual(body["period_from"], "2026-10")

        bad = self.client.get("/api/migration", params={"period_from": "2026-11"})
        self.assertEqual(bad.status_code, 400)
        unknown_period = self.client.get("/api/migration", params={"period_from": "1999-01"})
        self.assertEqual(unknown_period.status_code, 400)

    def test_attribution_endpoint(self) -> None:
        params = {
            "metric": "order_pass_rate",
            "current_period": "2026-11",
            "breakdown": "channel",
        }
        response = self.client.get("/api/attribution", params=params)
        self.assertEqual(response.status_code, 200)
        payload = response.json()
        self.assertEqual(payload["breakdown"], "channel")
        self.assertEqual(payload["label"], "渠道")
        self.assertEqual(payload["filters"], {"dimension": None, "value": None})
        self.assertIn("simulation", payload["disclaimers"])
        attribution = payload["attribution"]
        self.assertEqual(attribution["mode"], "rate")
        self.assertEqual(attribution["dimension"], "channel")
        self.assertTrue(attribution["rows"])
        self.assertLessEqual(attribution["coverage"], 1.0)
        self.assertAlmostEqual(
            attribution["mix_effect"] + attribution["rate_effect"] + attribution["residual"],
            payload["caliber"]["change"],
            places=12,
        )
        self.assertAlmostEqual(
            attribution["explained"], attribution["target_change"], places=3
        )
        self.assertLess(abs(attribution["residual"]), 0.01)
        self.assertIsNotNone(attribution["top"])
        self.assertTrue(payload["rows"])
        self.assertIn("fact_application", payload["sql"])

        volume = self.client.get(
            "/api/attribution",
            params={
                "metric": "order_apply_cnt",
                "current_period": "2026-11",
                "breakdown": "channel",
            },
        )
        self.assertEqual(volume.status_code, 200)
        self.assertEqual(volume.json()["attribution"]["mode"], "volume")

        filtered = self.client.get(
            "/api/attribution",
            params={**params, "dimension": "channel", "value": "digital"},
        )
        self.assertEqual(filtered.status_code, 200)
        self.assertEqual(filtered.json()["filters"]["value"], "digital")

        cases = (
            ({"metric": "not_a_metric"}, 400),
            ({**params, "breakdown": "unknown_dim"}, 400),
            (
                {
                    "metric": "risk_fpd30_order_rate",
                    "current_period": "2026-08",
                    "breakdown": "score_band",
                },
                400,
            ),
            ({"metric": "recovery_rate", "current_period": "2026-11"}, 400),
            ({**params, "current_period": "1999-01"}, 400),
            (
                {"metric": "risk_fpd30_order_rate", "current_period": "2026-11"},
                400,
            ),
            ({**params, "dimension": "channel", "value": "nope"}, 400),
        )
        for query, expected in cases:
            with self.subTest(query=query):
                self.assertEqual(
                    self.client.get("/api/attribution", params=query).status_code,
                    expected,
                )

    def test_vintage_and_rollrate_endpoints(self) -> None:
        vintage = self.client.get("/api/vintage", params={"as_of": "2026-11"})
        self.assertEqual(vintage.status_code, 200)
        body = vintage.json()
        self.assertEqual(body["dpd_min"], 30)
        self.assertEqual(body["bucket"]["code"], "fpd30")
        self.assertTrue(body["rows"])
        self.assertTrue(body["cohorts"])
        self.assertTrue(body["mobs"])
        self.assertEqual(len(body["summary"]["matrix"]["rates"]), len(body["cohorts"]))
        self.assertTrue(all(isinstance(row["reliable"], bool) for row in body["rows"]))
        self.assertTrue(all(row["mob"] <= body["max_mob"] for row in body["rows"]))
        self.assertIn("fact_repayment", body["sql"])

        strict = self.client.get(
            "/api/vintage", params={"as_of": "2026-11", "min_base": 100000}
        )
        self.assertEqual(strict.status_code, 200)
        self.assertFalse(any(row["reliable"] for row in strict.json()["rows"]))

        filtered = self.client.get(
            "/api/vintage",
            params={"as_of": "2026-11", "dimension": "channel", "value": "digital"},
        )
        self.assertEqual(filtered.status_code, 200)
        self.assertLess(
            sum(row["base"] for row in filtered.json()["rows"]),
            sum(row["base"] for row in body["rows"]),
        )

        roll = self.client.get("/api/rollrate", params={"as_of": "2026-11"})
        self.assertEqual(roll.status_code, 200)
        matrix = roll.json()
        self.assertEqual(matrix["mob_from"], 3)
        self.assertEqual(matrix["mob_to"], 3)
        self.assertEqual(len(matrix["labels"]), 5)
        self.assertEqual(len(matrix["counts"]), 5)
        self.assertEqual(sum(sum(row) for row in matrix["counts"]), matrix["n"])
        for counts_row, percent_row in zip(matrix["counts"], matrix["percent"]):
            if sum(counts_row):
                self.assertAlmostEqual(sum(percent_row), 100.0, places=2)
            else:
                self.assertEqual(sum(percent_row), 0.0)
        self.assertTrue(0.0 <= matrix["cure_rate_90plus"] <= 1.0)
        self.assertTrue(0.0 <= matrix["roll_rate_1_30"] <= 1.0)

        fpd = self.client.get(
            "/api/rollrate", params={"as_of": "2026-11", "bucket": "fpd30"}
        )
        self.assertEqual(fpd.status_code, 200)
        self.assertEqual(fpd.json()["mob_from"], 1)

        windowed = self.client.get(
            "/api/rollrate",
            params={"as_of": "2026-11", "mob_from": 5, "mob_to": 7},
        )
        self.assertEqual(windowed.status_code, 200)
        self.assertEqual(windowed.json()["mob_to"], 7)
        self.assertGreater(windowed.json()["n"], 0)

        cases = (
            ("/api/vintage", {"as_of": "1999-01"}, 400),
            ("/api/vintage", {"bucket": "nope"}, 400),
            ("/api/vintage", {"max_mob": 0}, 422),
            ("/api/vintage", {"dimension": "channel", "value": "nope"}, 400),
            ("/api/rollrate", {"as_of": "1999-01"}, 400),
            ("/api/rollrate", {"bucket": "nope"}, 400),
            ("/api/rollrate", {"mob_from": 5, "mob_to": 3}, 400),
        )
        for path, query, expected in cases:
            with self.subTest(path=path, query=query):
                self.assertEqual(
                    self.client.get(path, params=query).status_code, expected
                )


    def test_analysis_persists_report(self) -> None:
        response = self.client.post(
            "/api/analysis",
            json={
                "scenario": "trend",
                "metrics": ["order_pass_rate", "risk_fpd30_order_rate"],
                "lookback_months": 12,
                "filters": {"channel": "digital"},
            },
        )
        self.assertEqual(response.status_code, 200)
        payload = response.json()
        self.assertEqual(payload["scenario"], "trend")
        self.assertEqual(payload["filters"], {"dimension": "channel", "value": "digital"})
        self.assertIn("虚构模拟数据", payload["markdown"])
        self.assertIn("仅供分析师参考", payload["markdown"])
        report = payload["report"]
        self.assertTrue(report["id"])

        listing = self.client.get("/api/reports").json()
        self.assertGreaterEqual(listing["count"], 1)
        self.assertIn(report["id"], [item["id"] for item in listing["reports"]])

        detail = self.client.get(f"/api/reports/{report['id']}")
        self.assertEqual(detail.status_code, 200)
        self.assertEqual(detail.json()["title"], payload["title"])

        download = self.client.get(f"/api/reports/{report['id']}/download")
        self.assertEqual(download.status_code, 200)
        self.assertIn("text/markdown", download.headers["content-type"])
        self.assertIn(report["id"], download.headers["content-disposition"])
        self.assertIn("虚构模拟数据", download.text)

    def test_drilldown_analysis_persists_report(self) -> None:
        alerts = self.client.get("/api/alerts").json()["alerts"]
        alert = next(
            item
            for item in alerts
            if item["kind"] == "business"
            and item["metric_code"] == "order_pass_rate"
            and item["current_period"] == "2026-11"
        )
        response = self.client.post(
            "/api/analysis",
            json={
                "scenario": "drilldown",
                "alert": alert,
                "dimensions": ["channel", "score_band"],
                "lookback_months": 12,
            },
        )
        self.assertEqual(response.status_code, 200)
        payload = response.json()
        self.assertEqual(payload["scenario"], "drilldown")
        self.assertEqual(payload["caliber"]["previous_period"], alert["previous_period"])
        self.assertAlmostEqual(payload["caliber"]["change"], alert["change"], places=12)
        self.assertEqual(
            [item["dimension"] for item in payload["breakdowns"]],
            ["channel", "score_band"],
        )
        self.assertIn("口径说明", payload["markdown"])
        report = payload["report"]
        self.assertTrue(report["id"])
        detail = self.client.get(f"/api/reports/{report['id']}")
        self.assertEqual(detail.status_code, 200)
        self.assertIn("核心结论", detail.json()["content"])

    def test_analysis_rejects_bad_requests(self) -> None:
        invalid_bodies = [
            {"scenario": "hindsight"},
            {"scenario": "trend", "metrics": ["not_a_metric"]},
            {"scenario": "trend", "as_of": "1999-01"},
            {"scenario": "trend", "lookback_months": 1},
            {
                "scenario": "trend",
                "filters": {"channel": "digital", "region": "north"},
            },
            {"scenario": "backtest", "thresholds": [100]},
            {"scenario": "drilldown"},
            {"scenario": "drilldown", "alert": {"metric_code": "not_a_metric"}},
        ]
        for body in invalid_bodies:
            with self.subTest(body=body):
                response = self.client.post("/api/analysis", json=body)
                self.assertEqual(response.status_code, 400)

    def test_report_errors(self) -> None:
        self.assertEqual(self.client.get("/api/reports/missing_report").status_code, 404)

    def test_dashboard_assets_are_served(self) -> None:
        index = self.client.get("/")
        self.assertEqual(index.status_code, 200)
        self.assertIn("text/html", index.headers["content-type"])
        script = self.client.get("/app.js")
        self.assertEqual(script.status_code, 200)
        self.assertIn("text/javascript", script.headers["content-type"])



class DetectionTests(unittest.TestCase):
    def test_robust_zscore_resists_single_prior_spike(self) -> None:
        history = [0.50, 0.51, 0.49, 0.52, 0.50, 0.90]
        self.assertLess(abs(robust_zscore(0.505, history)), 1.0)
        self.assertGreater(robust_zscore(0.70, history), 3.0)
        self.assertIsNone(robust_zscore(0.5, [0.49, 0.51]))

    def test_flat_history_jump_is_capped(self) -> None:
        self.assertEqual(robust_zscore(0.10, [0.10, 0.10, 0.10]), 0.0)
        self.assertAlmostEqual(robust_zscore(0.20, [0.10, 0.10, 0.10]), 10.0)
        self.assertAlmostEqual(robust_zscore(0.05, [0.10, 0.10, 0.10]), -10.0)

    def test_ewma_and_percentile(self) -> None:
        self.assertAlmostEqual(ewma_last([1.0, 2.0, 3.0], alpha=0.5), 2.25)
        self.assertAlmostEqual(percentile([1, 2, 3, 4, 5], 0.5), 3.0)
        self.assertAlmostEqual(percentile([1, 2, 3, 4, 5], 0.0), 1.0)
        self.assertAlmostEqual(percentile([1, 2, 3, 4, 5], 1.0), 5.0)
        self.assertIsNone(percentile([], 0.5))
        with self.assertRaises(ValueError):
            percentile([1, 2, 3], 1.5)

    def test_two_sided_p_value(self) -> None:
        self.assertAlmostEqual(two_sided_p_value(0.0), 1.0)
        self.assertLess(two_sided_p_value(3.0), 0.01)
        self.assertGreater(two_sided_p_value(-3.0), 0.0)

    def test_benjamini_hochberg_step_up(self) -> None:
        mask = benjamini_hochberg([0.001, 0.004, 0.03, 0.2, 0.6], q=0.1)
        self.assertEqual(mask, [True, True, True, False, False])
        self.assertEqual(benjamini_hochberg([], q=0.1), [])
        self.assertEqual(benjamini_hochberg([0.5], q=0.1), [False])
        with self.assertRaises(ValueError):
            benjamini_hochberg([0.1], q=0)

    def test_statistical_evidence_window(self) -> None:
        values = [0.50, 0.51, 0.49, 0.52, 0.50, 0.51, 0.95]
        evidence = statistical_evidence(values, 6, window=6)
        self.assertIsNotNone(evidence)
        assert evidence is not None
        self.assertGreater(evidence.zscore, 2.0)
        self.assertGreaterEqual(evidence.percentile, 0.99)
        self.assertEqual(evidence.window, 6)
        self.assertIn("zscore", evidence.as_dict())
        self.assertIsNone(statistical_evidence(values, 1, window=6))
        self.assertIsNone(statistical_evidence(values, 99, window=6))

    def test_series_quality_blocks_bad_points(self) -> None:
        issues = series_quality(
            metric_code="order_pass_rate",
            metric_name="笔数通过率",
            expected_periods=["2026-01", "2026-02", "2026-03"],
            points=[
                ("2026-01", 0.55, 500),
                ("2026-02", None, 480),
                ("2026-03", -0.01, 30),
            ],
            min_sample=100,
        )
        kinds = {(issue.period, issue.issue) for issue in issues}
        self.assertIn(("2026-02", "null_value"), kinds)
        self.assertIn(("2026-03", "negative_value"), kinds)
        self.assertIn(("2026-03", "insufficient_sample"), kinds)
        self.assertEqual(blocked_periods(issues), {"2026-02", "2026-03"})
        self.assertEqual({issue.severity for issue in issues}, {"block"})

    def test_series_quality_missing_period(self) -> None:
        issues = series_quality(
            metric_code="x",
            metric_name="X",
            expected_periods=["2026-01", "2026-02", "2026-03"],
            points=[("2026-01", 1.0, None), ("2026-03", 2.0, None)],
        )
        self.assertEqual(
            [(issue.period, issue.issue, issue.severity) for issue in issues],
            [("2026-02", "missing_period", "warn")],
        )


if __name__ == "__main__":
    unittest.main()

