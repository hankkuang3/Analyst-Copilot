"""Unit tests for the pure attribution / vintage / roll-rate helpers."""

from __future__ import annotations

import unittest

from analyst_copilot.cockpit.attribution import (
    attribute,
    roll_rate_summary,
    shift_share,
    vintage_matrix,
    vintage_summary,
    volume_contribution,
)


class ShiftShareTests(unittest.TestCase):
    def setUp(self) -> None:
        self.rows = [
            {
                "group": "a",
                "current": 0.6,
                "baseline": 0.5,
                "current_weight": 100,
                "baseline_weight": 100,
            },
            {
                "group": "b",
                "current": 0.2,
                "baseline": 0.2,
                "current_weight": 300,
                "baseline_weight": 100,
            },
        ]

    def test_decomposition_is_exact(self) -> None:
        block = shift_share(self.rows)
        self.assertEqual(block["mode"], "rate")
        self.assertAlmostEqual(block["target_current"], 0.3, places=12)
        self.assertAlmostEqual(block["target_baseline"], 0.35, places=12)
        self.assertAlmostEqual(block["target_change"], -0.05, places=12)
        self.assertAlmostEqual(block["mix_effect"], -0.0875, places=12)
        self.assertAlmostEqual(block["rate_effect"], 0.0375, places=12)
        self.assertAlmostEqual(block["explained"], -0.05, places=12)
        self.assertAlmostEqual(block["residual"], 0.0, places=12)
        self.assertAlmostEqual(block["coverage"], 1.0, places=12)
        self.assertFalse(block["low_coverage"])

    def test_rows_are_ranked_and_labelled(self) -> None:
        block = shift_share(self.rows)
        self.assertEqual([row["group"] for row in block["rows"]], ["a", "b"])
        top = block["top"]
        self.assertIsNotNone(top)
        self.assertAlmostEqual(top["contribution"], -0.1, places=12)
        self.assertAlmostEqual(top["share"], 2.0, places=12)
        self.assertEqual(top["driver"], "mix")
        self.assertEqual(block["top_mix"]["group"], "a")
        self.assertEqual(block["top_rate"]["group"], "a")

    def test_missing_weight_group_is_dropped_and_flagged(self) -> None:
        rows = [
            *self.rows,
            {
                "group": "c",
                "current": 0.4,
                "baseline": 0.3,
                "current_weight": 0,
                "baseline_weight": 50,
            },
        ]
        block = shift_share(rows)
        self.assertEqual([item["group"] for item in block["dropped"]], ["c"])
        self.assertEqual(block["dropped"][0]["reason"], "missing_base")
        self.assertAlmostEqual(block["coverage"], 200 / 250, places=12)
        self.assertTrue(block["low_coverage"])

    def test_missing_rate_group_is_dropped(self) -> None:
        rows = [
            {
                "group": "a",
                "current": 0.6,
                "baseline": None,
                "current_weight": 100,
                "baseline_weight": 100,
            }
        ]
        block = shift_share(rows)
        self.assertEqual(block["rows"], [])
        self.assertEqual(block["dropped"][0]["reason"], "missing_rate")
        self.assertEqual(block["total_change"], 0.0)

    def test_caliber_total_override_becomes_residual(self) -> None:
        block = shift_share(self.rows, total_change=-0.02)
        self.assertAlmostEqual(block["total_change"], -0.02, places=12)
        self.assertAlmostEqual(block["explained"], -0.05, places=12)
        self.assertAlmostEqual(block["residual"], 0.03, places=12)
        self.assertAlmostEqual(block["target_change"], -0.05, places=12)

    def test_unnormalised_weights_are_rescaled(self) -> None:
        rows = [
            {
                "group": "a",
                "current": 0.6,
                "baseline": 0.5,
                "current_weight": 1000,
                "baseline_weight": 1000,
            },
            {
                "group": "b",
                "current": 0.2,
                "baseline": 0.2,
                "current_weight": 3000,
                "baseline_weight": 1000,
            },
        ]
        block = shift_share(rows)
        self.assertAlmostEqual(block["rows"][1]["current_weight"], 0.75, places=12)


class VolumeContributionTests(unittest.TestCase):
    def test_additive_decomposition(self) -> None:
        rows = [
            {"group": "x", "current": 120, "baseline": 100},
            {"group": "y", "current": 80, "baseline": 100},
        ]
        block = volume_contribution(rows, total_change=10)
        self.assertEqual(block["mode"], "volume")
        self.assertAlmostEqual(block["total_change"], 10, places=12)
        self.assertAlmostEqual(block["explained"], 0.0, places=12)
        self.assertAlmostEqual(block["residual"], 10.0, places=12)
        self.assertAlmostEqual(block["rows"][0]["contribution"], 20.0, places=12)
        self.assertAlmostEqual(block["rows"][0]["share"], 2.0, places=12)
        self.assertAlmostEqual(block["rows"][1]["share"], -2.0, places=12)
        self.assertEqual(block["rows"][0]["driver"], "volume")

    def test_attribute_dispatch(self) -> None:
        rows = [{"group": "x", "current": 120, "baseline": 100}]
        self.assertEqual(attribute(rows, rate=False)["mode"], "volume")
        rate_rows = [
            {
                "group": "x",
                "current": 0.6,
                "baseline": 0.5,
                "current_weight": 10,
                "baseline_weight": 10,
            }
        ]
        self.assertEqual(attribute(rate_rows, rate=True)["mode"], "rate")


class VintageTests(unittest.TestCase):
    def setUp(self) -> None:
        self.rows = [
            {"cohort": "2026-01", "mob": 1, "base": 100, "count": 2, "rate": 0.02},
            {"cohort": "2026-01", "mob": 3, "base": 90, "count": 3, "rate": 3 / 90},
            {"cohort": "2026-02", "mob": 1, "base": 100, "count": 4, "rate": 0.04},
            {"cohort": "2026-02", "mob": 3, "base": 95, "count": 5, "rate": 5 / 95},
            {"cohort": "2026-03", "mob": 3, "base": 96, "count": 6, "rate": 6 / 96},
        ]

    def test_matrix_pivots_without_filling_gaps(self) -> None:
        grid = vintage_matrix(self.rows)
        self.assertEqual(grid["cohorts"], ["2026-01", "2026-02", "2026-03"])
        self.assertEqual(grid["mobs"], [1, 3])
        self.assertAlmostEqual(grid["rates"][0][1], 3 / 90, places=12)
        self.assertIsNone(grid["rates"][2][0])
        self.assertEqual(grid["bases"][2][1], 96)

    def test_summary_latest_and_trend(self) -> None:
        summary = vintage_summary(self.rows, mob=3)
        self.assertEqual(
            [item["cohort"] for item in summary["latest"]],
            ["2026-01", "2026-02", "2026-03"],
        )
        self.assertEqual(summary["latest"][0]["mob"], 3)
        self.assertEqual(len(summary["trend"]), 3)
        self.assertAlmostEqual(summary["trend_change"], 6 / 96 - 5 / 95, places=12)

    def test_trend_requires_target_mob(self) -> None:
        summary = vintage_summary(self.rows, mob=6)
        self.assertEqual(summary["trend"], [])
        self.assertIsNone(summary["trend_change"])

    def test_matrix_exposes_amount_caliber(self) -> None:
        rows = [
            {"cohort": "2026-01", "mob": 1, "base": 100, "count": 2, "rate": 0.02,
             "amount_rate": 0.03, "principal_base": 500000.0},
            {"cohort": "2026-02", "mob": 1, "base": 120, "count": 3, "rate": 0.025,
             "amount_rate": 0.05, "principal_base": 600000.0},
            {"cohort": "2026-02", "mob": 3, "base": 110, "count": 5, "rate": 5 / 110,
             "amount_rate": 0.06, "principal_base": 580000.0},
        ]
        grid = vintage_matrix(rows)
        self.assertEqual(grid["amount_rates"][0][0], 0.03)
        self.assertEqual(grid["principal_bases"][1][1], 580000.0)
        self.assertIsNone(grid["amount_rates"][0][1])

    def test_summary_amount_trend(self) -> None:
        rows = [
            {"cohort": "2026-01", "mob": 3, "base": 100, "count": 2, "rate": 0.02,
             "amount_rate": 0.04, "principal_base": 500000.0},
            {"cohort": "2026-02", "mob": 3, "base": 100, "count": 3, "rate": 0.03,
             "amount_rate": 0.05, "principal_base": 500000.0},
            {"cohort": "2026-03", "mob": 3, "base": 100, "count": 4, "rate": 0.04,
             "amount_rate": 0.07, "principal_base": 500000.0},
        ]
        summary = vintage_summary(rows, mob=3)
        self.assertEqual(len(summary["amount_trend"]), 3)
        self.assertAlmostEqual(summary["amount_trend_change"], 0.07 - 0.05, places=12)

    def test_amount_caliber_defaults_when_absent(self) -> None:
        # Legacy rows without amount fields must not break the pivot.
        grid = vintage_matrix(self.rows)
        self.assertTrue(
            all(value is None for row in grid["amount_rates"] for value in row)
        )
        self.assertTrue(
            all(value == 0.0 for row in grid["principal_bases"] for value in row)
        )
        summary = vintage_summary(self.rows, mob=6)
        self.assertEqual(summary["amount_trend"], [])
        self.assertIsNone(summary["amount_trend_change"])


class RollRateTests(unittest.TestCase):
    def setUp(self) -> None:
        self.labels = ["0", "1-30", "31-60", "61-90", "90+"]
        self.counts = [
            [90, 10, 0, 0, 0],
            [5, 80, 10, 5, 0],
            [0, 5, 85, 10, 0],
            [0, 0, 5, 90, 5],
            [0, 4, 6, 0, 90],
        ]

    def test_rows_and_headline_rates(self) -> None:
        summary = roll_rate_summary(self.labels, self.counts)
        self.assertEqual(summary["n"], 500)
        first = summary["rows"][0]
        self.assertAlmostEqual(first["stay"], 0.9, places=12)
        self.assertAlmostEqual(first["cure"], 0.0, places=12)
        self.assertAlmostEqual(first["roll_forward"], 0.1, places=12)
        self.assertAlmostEqual(summary["cure_rate_90plus"], 0.04, places=12)
        self.assertAlmostEqual(summary["roll_rate_1_30"], 0.15, places=12)

    def test_empty_matrix_stays_none(self) -> None:
        summary = roll_rate_summary(["0", "1-30"], [[0, 0], [0, 0]])
        self.assertEqual(summary["n"], 0)
        self.assertIsNone(summary["rows"][0]["stay"])
        self.assertIsNone(summary["roll_rate_1_30"])


if __name__ == "__main__":
    unittest.main()
