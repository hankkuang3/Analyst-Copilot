"""Tests for the overview enhancement: portfolio amount rate, size KPIs, vintage.

Covers the P0/P1/P2 sub-plan:
- P0: portfolio-level amount-based risk rate + disburse size metrics.
- P1: cohort x MOB vintage block wired into ``build_overview``.
- P2: observation cohort maturity (right-censoring) bookkeeping.
"""

from __future__ import annotations

import os
import tempfile
import unittest
from unittest.mock import patch

from fastapi.testclient import TestClient

from analyst_copilot.cockpit import load_catalog
from analyst_copilot.cockpit.api import app
from analyst_copilot.cockpit.overview import build_overview
from analyst_copilot.cockpit.warehouse import CockpitWarehouse, month_add


class OverviewEnhancementTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.warehouse = CockpitWarehouse.build()
        cls.catalog = load_catalog()
        cls.overview = build_overview(cls.warehouse, cls.catalog, "2026-11", lookback=12)

    @classmethod
    def tearDownClass(cls) -> None:
        cls.warehouse.close()

    # ---- P0: size metrics that feed the new KPI cards ------------------- #

    def test_operational_size_metrics(self) -> None:
        metrics = self.overview["operational"]["metrics"]
        self.assertGreater(metrics["disburse_amount"], 0)
        self.assertGreater(metrics["order_disburse_cnt"], 0)
        self.assertGreater(metrics["avg_ticket_order"], 0)
        # the trend dropdown reads the same fields off the per-month series
        for row in self.overview["series"]["operational"]:
            self.assertIn("disburse_amount", row)
            self.assertIn("order_disburse_cnt", row)
            self.assertIn("avg_ticket_order", row)

    def test_risk_amount_rate_is_portfolio_ratio(self) -> None:
        for bucket in self.catalog.risk_buckets:
            snapshot = self.overview["risk"][bucket.code]
            metrics = snapshot["metrics"]
            rate = metrics[f"risk_{bucket.code}_amount_rate"]
            self.assertIsNotNone(rate)
            self.assertGreaterEqual(rate, 0.0)
            # a real amount delinquency rate is 0..1, not ~0.9x balance/principal
            self.assertLess(rate, 1.0)
            amount = metrics[f"risk_{bucket.code}_amount"]
            principal_base = snapshot["base"]["principal_base"]
            self.assertAlmostEqual(rate, amount / principal_base, places=12)

    def test_risk_series_amount_rate_bounds(self) -> None:
        for bucket_code in ("fpd30", "mob3_30"):
            for row in self.overview["series"]["risk"][bucket_code]:
                rate = row.get(f"risk_{bucket_code}_amount_rate")
                if rate is not None:
                    self.assertGreaterEqual(rate, 0.0)
                    self.assertLessEqual(rate, 1.0)

    # ---- P1: vintage block ------------------------------------------- #

    def test_vintage_block_present(self) -> None:
        vintage = self.overview["vintage"]
        self.assertEqual(vintage["as_of"], "2026-11")
        self.assertEqual(vintage["dpd_min"], 30)
        self.assertTrue(vintage["rows"])
        self.assertEqual(vintage["cohorts"], sorted(vintage["cohorts"]))
        self.assertEqual(vintage["mobs"], sorted(vintage["mobs"]))
        self.assertIn(1, vintage["mobs"])
        for row in vintage["rows"]:
            self.assertIn("reliable", row)
            self.assertGreaterEqual(row["rate"], 0.0)
            self.assertLessEqual(row["rate"], 1.0)
            self.assertGreaterEqual(row["amount_rate"], 0.0)
            self.assertLessEqual(row["amount_rate"], 1.0)

    def test_vintage_summary_has_trend(self) -> None:
        summary = self.overview["vintage"]["summary"]
        self.assertIn("matrix", summary)
        self.assertTrue(summary["latest"])
        self.assertIn("trend", summary)
        self.assertIn("trend_change", summary)

    def test_vintage_summary_has_amount_caliber(self) -> None:
        matrix = self.overview["vintage"]["summary"]["matrix"]
        self.assertIn("amount_rates", matrix)
        self.assertIn("principal_bases", matrix)
        self.assertEqual(len(matrix["amount_rates"]), len(matrix["cohorts"]))
        self.assertEqual(len(matrix["principal_bases"]), len(matrix["cohorts"]))
        summary = self.overview["vintage"]["summary"]
        self.assertIn("amount_trend", summary)
        self.assertIn("amount_trend_change", summary)

    def test_vintage_respects_filter(self) -> None:
        filtered = build_overview(
            self.warehouse, self.catalog, "2026-11", dimension="channel", value="digital"
        )
        self.assertEqual(
            filtered["vintage"]["filters"],
            {"dimension": "channel", "value": "digital"},
        )
        self.assertTrue(filtered["vintage"]["rows"])

    # ---- P2: maturity / right-censoring ------------------------------ #

    def test_risk_cohort_is_matured(self) -> None:
        as_of = self.overview["as_of"]
        for bucket in self.catalog.risk_buckets:
            snapshot = self.overview["risk"][bucket.code]
            through = month_add(snapshot["latest_cohort"], snapshot["mob"])
            self.assertLessEqual(through, as_of)


class OverviewApiTests(unittest.TestCase):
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

    def test_overview_exposes_new_fields(self) -> None:
        response = self.client.get("/api/overview", params={"lookback": 6})
        self.assertEqual(response.status_code, 200)
        payload = response.json()
        self.assertIn("vintage", payload)
        self.assertTrue(payload["vintage"]["rows"])
        metrics = payload["operational"]["metrics"]
        self.assertGreater(metrics["disburse_amount"], 0)
        self.assertIn("risk_fpd30_amount_rate", payload["risk"]["fpd30"]["metrics"])
        self.assertIsNotNone(payload["risk"]["fpd30"]["metrics"]["risk_fpd30_amount_rate"])


if __name__ == "__main__":
    unittest.main()
