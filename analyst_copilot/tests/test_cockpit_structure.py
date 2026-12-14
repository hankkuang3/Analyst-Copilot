"""Tests for the structure / model-monitoring extension (P0 → P1 → P2)."""

from __future__ import annotations

import copy
import unittest
from dataclasses import replace

from fastapi.testclient import TestClient

from analyst_copilot.cockpit import load_catalog
from analyst_copilot.cockpit.alerts import detect_alerts
from analyst_copilot.cockpit.api import app
from analyst_copilot.cockpit.detection import (
    auc_score,
    ks_statistic,
    rank_inversion_pairs,
)
from analyst_copilot.cockpit.metrics import (
    DIMENSION_COLUMNS,
    FEATURE_SPECS,
    operational_snapshot,
    variable_snapshot,
)
from analyst_copilot.cockpit.model_monitor import (
    model_ordering_drift,
    rank_inversion_snapshot,
)
from analyst_copilot.cockpit.structure import drawdown_matrix, structure_snapshot
from analyst_copilot.cockpit.warehouse import (
    CUSTOMER_TYPES,
    TERM_CHOICES,
    CockpitWarehouse,
)


class WarehouseExtensionTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.warehouse = CockpitWarehouse.build()
        cls.applications = cls.warehouse.tables["fact_application"]
        cls.repayment = cls.warehouse.tables["fact_repayment"]

    @classmethod
    def tearDownClass(cls) -> None:
        cls.warehouse.close()

    def test_person_dimension_has_consumption_and_occupation(self) -> None:
        person = self.warehouse.tables["dim_person"]
        self.assertIn("consumption", person.columns)
        self.assertIn("occupation", person.columns)
        self.assertGreater(person["consumption"].min(), 0)

    def test_application_extension_columns(self) -> None:
        expected = {
            "term",
            "pricing",
            "credit_limit",
            "loan_amount",
            "is_first_borrow",
            "prev_draw_gap_months",
            "prev_settle_gap_months",
            "history_reject_cnt",
            "customer_type",
            "new_vs_existing",
            "ticket_bucket",
            "pricing_bucket",
            "anti_fraud_score",
            "credit_score",
            "limit_score",
            "pricing_score",
            "inlife_score",
            "postloan_score",
        }
        self.assertLessEqual(expected, set(self.applications.columns))

    def test_terms_and_limits_are_consistent(self) -> None:
        frame = self.applications
        self.assertLessEqual(set(frame["term"].unique()), set(TERM_CHOICES))
        self.assertTrue((frame["loan_amount"] <= frame["credit_limit"] + 1e-6).all())
        self.assertTrue((frame.loc[frame["approved"] == 0, "credit_limit"] == 0).all())
        self.assertTrue((frame.loc[frame["disbursed"] == 1, "loan_amount"] > 0).all())
        self.assertTrue((frame.loc[frame["disbursed"] == 0, "loan_amount"] == 0).all())

    def test_customer_type_state_machine(self) -> None:
        frame = self.applications
        self.assertLessEqual(set(frame["customer_type"].unique()), set(CUSTOMER_TYPES))
        new_flag = frame["customer_type"] == "new"
        self.assertTrue((frame.loc[new_flag, "is_first_borrow"] == 1).all())
        self.assertTrue((frame.loc[new_flag, "new_vs_existing"] == "new").all())
        self.assertTrue((frame.loc[~new_flag, "new_vs_existing"] == "existing").all())

    def test_buckets_are_populated(self) -> None:
        frame = self.applications
        undrawn = frame["disbursed"] == 0
        self.assertTrue((frame.loc[undrawn, "ticket_bucket"] == "未放款").all())
        self.assertFalse((frame.loc[~undrawn, "ticket_bucket"] == "未放款").any())
        self.assertTrue(
            frame["pricing_bucket"]
            .isin(["<8%", "8-12%", "12-18%", "18-24%", "≥24%"])
            .all()
        )

    def test_repayment_is_censored_at_term(self) -> None:
        grouped = self.repayment.groupby("term")["mob"].max().to_dict()
        for term, max_mob in grouped.items():
            self.assertLessEqual(max_mob, min(int(term), 12))
        self.assertEqual(grouped[3], 3)
        self.assertEqual(grouped[6], 6)

    def test_repayment_carries_structure_columns(self) -> None:
        for column in (
            "customer_type",
            "new_vs_existing",
            "term",
            "pricing",
            "pricing_bucket",
            "ticket_bucket",
            "credit_limit",
            "inlife_score",
            "postloan_score",
        ):
            self.assertIn(column, self.repayment.columns)


class StructureSnapshotTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.warehouse = CockpitWarehouse.build()
        cls.catalog = load_catalog()

    @classmethod
    def tearDownClass(cls) -> None:
        cls.warehouse.close()

    def test_dimension_columns_match_catalog(self) -> None:
        self.assertEqual(set(DIMENSION_COLUMNS), set(self.catalog.dimensions))

    def test_structure_totals_match_operational_snapshot(self) -> None:
        block = structure_snapshot(self.warehouse, "2026-11", "customer_type")
        op = operational_snapshot(self.warehouse, "2026-11")["metrics"]
        self.assertEqual(block["totals"]["apply_cnt"], op["order_apply_cnt"])
        self.assertEqual(block["totals"]["pass_cnt"], op["order_pass_cnt"])
        self.assertEqual(block["totals"]["disburse_cnt"], op["order_disburse_cnt"])
        self.assertEqual(len(block["funnel"]["stages"]), 3)

    def test_structure_rows_add_up(self) -> None:
        block = structure_snapshot(self.warehouse, "2026-11", "new_vs_existing")
        self.assertEqual(len(block["rows"]), 2)
        self.assertEqual(
            sum(row["apply_cnt"] for row in block["rows"]),
            block["totals"]["apply_cnt"],
        )
        self.assertAlmostEqual(
            sum(row["disburse_share"] for row in block["rows"]), 1.0, places=6
        )
        for row in block["rows"]:
            self.assertGreaterEqual(row["disburse_rate"], 0.0)
            self.assertLessEqual(row["disburse_rate"], 1.0)

    def test_structure_empty_slice_is_explicit(self) -> None:
        block = structure_snapshot(
            self.warehouse,
            "2026-11",
            "customer_type",
            filter_dimension="channel",
            filter_value="not-a-channel",
        )
        self.assertTrue(block["empty"])
        self.assertEqual(block["rows"], [])

    def test_drawdown_matrix_shapes(self) -> None:
        matrix = drawdown_matrix(self.warehouse, "2026-11", "new_vs_existing", "tenor")
        self.assertEqual(matrix["rows"], ["new", "existing"])
        self.assertEqual(matrix["cols"], ["3", "6", "12", "24"])
        self.assertEqual(len(matrix["counts"]), 2)
        self.assertEqual(len(matrix["counts"][0]), 4)
        for counts_row, percent_row in zip(matrix["counts"], matrix["percent"]):
            if sum(counts_row):
                self.assertAlmostEqual(sum(percent_row), 100.0, places=1)


class OperationalFunnelMetricTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.warehouse = CockpitWarehouse.build()

    @classmethod
    def tearDownClass(cls) -> None:
        cls.warehouse.close()

    def test_four_stage_metrics(self) -> None:
        metrics = operational_snapshot(self.warehouse, "2026-11")["metrics"]
        self.assertGreater(metrics["credit_limit_total"], 0)
        self.assertGreater(metrics["avg_credit_limit_order"], 0)
        self.assertGreater(metrics["credit_utilization_rate"], 0)
        self.assertLessEqual(metrics["credit_utilization_rate"], 1)
        self.assertGreater(metrics["avg_pricing"], 0)
        self.assertGreaterEqual(metrics["avg_term"], min(TERM_CHOICES))
        self.assertLessEqual(metrics["avg_term"], max(TERM_CHOICES))


class VariableFeatureTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.warehouse = CockpitWarehouse.build()
        cls.catalog = load_catalog()

    @classmethod
    def tearDownClass(cls) -> None:
        cls.warehouse.close()

    def test_feature_specs_cover_new_variables(self) -> None:
        for feature in (
            "consumption",
            "occupation",
            "customer_type",
            "prev_draw_gap_months",
            "prev_settle_gap_months",
            "history_reject_cnt",
            "ever_rejected",
            "anti_fraud_score",
            "credit_score",
            "limit_score",
            "pricing_score",
            "inlife_score",
            "postloan_score",
        ):
            self.assertIn(feature, FEATURE_SPECS)

    def test_variable_snapshot_includes_model_psi(self) -> None:
        snapshot = variable_snapshot(self.warehouse, self.catalog, "2026-11")
        for code in (
            "psi_anti_fraud",
            "psi_credit",
            "psi_limit",
            "psi_pricing",
            "psi_inlife",
            "psi_postloan",
            "csi_customer_type",
        ):
            self.assertIn(code, snapshot["metrics"])
        self.assertIsNotNone(snapshot["metrics"]["psi_inlife"])
        self.assertIsNotNone(snapshot["metrics"]["psi_postloan"])



class DetectionPureFunctionTests(unittest.TestCase):
    def test_auc_score_perfect_and_reversed(self) -> None:
        self.assertEqual(auc_score([0.1, 0.2, 0.8, 0.9], [0, 0, 1, 1]), 1.0)
        self.assertEqual(auc_score([0.9, 0.8, 0.2, 0.1], [0, 0, 1, 1]), 0.0)
        self.assertEqual(auc_score([0.5, 0.5], [0, 1]), 0.5)

    def test_auc_score_handles_missing_class(self) -> None:
        self.assertIsNone(auc_score([0.1, 0.2], [0, 0]))

    def test_ks_statistic_perfect_separation(self) -> None:
        self.assertEqual(ks_statistic([0.1, 0.2, 0.8, 0.9], [0, 0, 1, 1]), 1.0)

    def test_rank_inversion_pairs(self) -> None:
        pairs = rank_inversion_pairs(
            ["low", "mid", "high"], [0.10, 0.08, 0.12], tolerance=0.01
        )
        self.assertEqual(len(pairs), 1)
        self.assertEqual(pairs[0]["higher_bin"], "high")
        self.assertGreater(pairs[0]["gap"], 0.0)

    def test_rank_inversion_pairs_monotonic(self) -> None:
        self.assertEqual(
            rank_inversion_pairs(["low", "mid", "high"], [0.2, 0.1, 0.05]),
            [],
        )


class ModelMonitorTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.warehouse = CockpitWarehouse.build()

    @classmethod
    def tearDownClass(cls) -> None:
        cls.warehouse.close()

    def test_rank_inversion_snapshot(self) -> None:
        snapshot = rank_inversion_snapshot(
            self.warehouse, "2026-11", model="credit", mob=3, lookback=3
        )
        self.assertGreater(snapshot["n"], 0)
        self.assertTrue(snapshot["bins"])
        lows = [row["low"] for row in snapshot["bins"]]
        self.assertEqual(lows, sorted(lows))
        self.assertGreaterEqual(snapshot["inversion_rate"], 0.0)
        self.assertLessEqual(snapshot["inversion_rate"], 1.0)

    def test_model_ordering_drift(self) -> None:
        drift = model_ordering_drift(
            self.warehouse, "2026-11", model="credit", mob=3, lookback=12
        )
        self.assertTrue(drift["series"])
        periods = [row["period"] for row in drift["series"]]
        self.assertEqual(periods, sorted(periods))
        for row in drift["series"]:
            if row["auc"] is not None:
                self.assertGreaterEqual(row["auc"], 0.0)
                self.assertLessEqual(row["auc"], 1.0)
        self.assertIsNotNone(drift["latest"])

    def test_unknown_model_is_rejected(self) -> None:
        with self.assertRaises(ValueError):
            rank_inversion_snapshot(self.warehouse, "2026-11", model="nope")



class RankingAlertTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.warehouse = CockpitWarehouse.build()
        cls.catalog = load_catalog()

    @classmethod
    def tearDownClass(cls) -> None:
        cls.warehouse.close()

    def test_forced_ranking_alerts_are_display_only(self) -> None:
        config = copy.deepcopy(self.catalog.alert_config)
        config["ranking"].update(
            {
                "inversion_rate_threshold": 0.001,
                "max_gap_threshold": 0.001,
                "auc_min": 1.0,
                "min_sample": 1,
            }
        )
        catalog = replace(self.catalog, alert_config=config)
        payload = detect_alerts(self.warehouse, catalog, "2026-11")
        kinds = {alert["kind"] for alert in payload["alerts"]}
        self.assertIn("rank_inversion", kinds)
        self.assertIn("model_drift", kinds)
        for alert in payload["alerts"]:
            if alert["kind"] in {"rank_inversion", "model_drift"}:
                self.assertEqual(alert["domain"], "model")
                self.assertEqual(alert["detector"] in {"ranking", "model_drift"}, True)
                self.assertIn("仅提示", alert["message"])
                self.assertGreater(alert["threshold"], 0)


class ApiStructureTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.client = TestClient(app)

    @classmethod
    def tearDownClass(cls) -> None:
        cls.client.close()

    def test_structure_endpoint(self) -> None:
        response = self.client.get(
            "/api/structure", params={"dimension": "customer_type"}
        )
        self.assertEqual(response.status_code, 200)
        payload = response.json()
        self.assertEqual(payload["dimension"], "customer_type")
        self.assertTrue(payload["rows"])
        self.assertEqual(len(payload["funnel"]["stages"]), 3)
        self.assertIn("simulation", payload["disclaimers"])

    def test_structure_matrix(self) -> None:
        response = self.client.get(
            "/api/structure",
            params={
                "dimension": "new_vs_existing",
                "row": "new_vs_existing",
                "col": "tenor",
            },
        )
        self.assertEqual(response.status_code, 200)
        matrix = response.json()["matrix"]
        self.assertEqual(matrix["rows"], ["new", "existing"])
        self.assertEqual(matrix["cols"], ["3", "6", "12", "24"])

    def test_structure_rejects_unknown_dimension(self) -> None:
        response = self.client.get("/api/structure", params={"dimension": "nope"})
        self.assertEqual(response.status_code, 400)

    def test_overview_exposes_structure_and_models(self) -> None:
        response = self.client.get("/api/overview", params={"lookback": 6})
        self.assertEqual(response.status_code, 200)
        payload = response.json()
        self.assertIn("structure", payload)
        self.assertTrue(payload["structure"]["rows"])
        self.assertIn("rank_inversion", payload["models"])
        self.assertIn("ordering", payload["models"])


if __name__ == "__main__":
    unittest.main()

