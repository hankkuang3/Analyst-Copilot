"""Unit tests for the rule-based conversational slot extractor (Phase 0).

The extractor is LLM-free and must only ever return metric codes that exist in
the catalog. Ambiguous wording is expected to surface as multiple candidates so
the orchestrator can ask instead of guessing.
"""

from __future__ import annotations

import unittest

from analyst_copilot.cockpit import load_catalog
from analyst_copilot.cockpit.dialogue import (
    MetricAliasIndex,
    extract_slots,
    to_analysis_request,
)

MONTHS = ("2025-09", "2025-10", "2025-11")


class DialogueSlotTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.catalog = load_catalog()

    def slots(self, text: str):
        return extract_slots(text, catalog=self.catalog, months=MONTHS)

    # --- operational metrics --------------------------------------------
    def test_specific_name_beats_generic_alias(self) -> None:
        slots = self.slots("笔数通过率")
        self.assertEqual(slots.metric_codes, ("order_pass_rate",))
        self.assertEqual(slots.metric_code, "order_pass_rate")
        self.assertIsNone(slots.scenario)
        self.assertEqual(slots.missing_slots(), ["scenario"])

    def test_generic_alias_is_reported_as_a_choice(self) -> None:
        slots = self.slots("看一下通过率")
        self.assertEqual(
            set(slots.metric_codes), {"order_pass_rate", "person_pass_rate"}
        )
        self.assertIn("metric_choice", slots.missing_slots())

    def test_operational_name_does_not_expand_into_risk_codes(self) -> None:
        slots = self.slots("放款笔数")
        self.assertEqual(slots.metric_codes, ("order_disburse_cnt",))

    def test_disburse_success_rate_maps_to_disburse_metric(self) -> None:
        # 放款成功率 = 放款笔数 / 通过笔数, the same caliber as order_disburse_rate.
        slots = self.slots("放款成功率怎么样")
        self.assertEqual(slots.metric_codes, ("order_disburse_rate",))

    # --- risk bucket x measure ------------------------------------------
    def test_bucket_plus_measure_makes_one_code(self) -> None:
        slots = self.slots("mob12 的金额逾期率")
        self.assertEqual(slots.metric_codes, ("risk_mob12_90_amount_rate",))

    def test_measure_only_is_ambiguous_across_buckets(self) -> None:
        slots = self.slots("金额逾期率")
        self.assertEqual(len(slots.metric_codes), 6)
        self.assertTrue(
            all(code.endswith("_amount_rate") for code in slots.metric_codes)
        )
        self.assertIn("metric_choice", slots.missing_slots())

    def test_bucket_only_is_ambiguous_across_measures(self) -> None:
        slots = self.slots("fpd30 怎么样")
        self.assertEqual(len(slots.metric_codes), 6)
        self.assertTrue(
            all(code.startswith("risk_fpd30_") for code in slots.metric_codes)
        )

    def test_unknown_bucket_label_falls_back_to_all_buckets(self) -> None:
        # "mob30" must not be mistaken for mob3_30 (would collapse to one code).
        slots = self.slots("mob30 金额率")
        self.assertEqual(len(slots.metric_codes), 6)

    # --- scenario / period / dimension ----------------------------------
    def test_trend_scenario_with_lookback(self) -> None:
        slots = self.slots("近 6 个月 MOB12-90+ 金额率趋势")
        self.assertEqual(slots.scenario, "trend")
        self.assertEqual(slots.lookback_months, 6)
        self.assertEqual(slots.metric_codes, ("risk_mob12_90_amount_rate",))
        self.assertEqual(slots.missing_slots(), [])

    def test_explicit_period_is_validated_against_months(self) -> None:
        slots = self.slots("2025-10 MOB6-60+ 笔数率")
        self.assertEqual(slots.as_of, "2025-10")
        self.assertEqual(slots.metric_codes, ("risk_mob6_60_order_rate",))
        self.assertIsNone(self.slots("2024-01 MOB6-60+ 笔数率").as_of)

    def test_latest_cue_uses_last_observed_month(self) -> None:
        slots = self.slots("最新 MOB3-30+ 人数率")
        self.assertEqual(slots.as_of, "2025-11")
        self.assertEqual(slots.metric_codes, ("risk_mob3_30_person_rate",))

    def test_drilldown_without_dimension_asks_for_one(self) -> None:
        slots = self.slots("帮我归因 MOB12-90+ 金额率")
        self.assertEqual(slots.scenario, "drilldown")
        self.assertIn("dimension", slots.missing_slots())

    def test_drilldown_with_dimension_is_complete(self) -> None:
        slots = self.slots("分渠道看 MOB12-90+ 金额率")
        self.assertEqual(slots.scenario, "drilldown")
        self.assertEqual(slots.dimension, "channel")
        self.assertEqual(slots.missing_slots(), [])

    def test_filters_are_extracted(self) -> None:
        slots = self.slots("分渠道 MOB12-90+ 金额率 渠道=APP")
        self.assertEqual(slots.dimension, "channel")
        self.assertEqual(slots.filters, {"channel": "app"})
        self.assertEqual(slots.dimension_value, "app")
        self.assertEqual(slots.metric_codes, ("risk_mob12_90_amount_rate",))

    # --- to_analysis_request --------------------------------------------
    def test_backtest_payload_parses_threshold(self) -> None:
        slots = self.slots("回测 score >= 620 的笔数通过率")
        self.assertEqual(slots.scenario, "backtest")
        payload = to_analysis_request(slots, self.catalog)
        self.assertEqual(payload["scenario"], "backtest")
        self.assertEqual(payload["metrics"], ["order_pass_rate"])
        self.assertEqual(payload["thresholds"], [620])

    def test_trend_payload(self) -> None:
        slots = self.slots("近 12 个月 笔数通过率趋势")
        payload = to_analysis_request(slots, self.catalog)
        self.assertEqual(
            payload,
            {
                "scenario": "trend",
                "metrics": ["order_pass_rate"],
                "lookback_months": 12,
            },
        )

    def test_drilldown_payload_requires_alert(self) -> None:
        slots = self.slots("分渠道看 MOB12-90+ 金额率")
        with self.assertRaises(ValueError):
            to_analysis_request(slots, self.catalog)

    def test_drilldown_payload_with_alert(self) -> None:
        slots = self.slots("分渠道看 MOB12-90+ 金额率")
        alert = {
            "metric_code": "risk_mob12_90_amount_rate",
            "current_period": "2025-11",
            "severity": "high",
        }
        payload = to_analysis_request(slots, self.catalog, alert=alert)
        self.assertEqual(payload["scenario"], "drilldown")
        self.assertEqual(payload["alert"], alert)
        self.assertEqual(payload["dimensions"], ["channel"])
        self.assertEqual(payload["as_of"], "2025-11")

    def test_unresolved_slots_raise(self) -> None:
        slots = self.slots("看一下通过率")
        with self.assertRaises(ValueError):
            to_analysis_request(slots, self.catalog)

    # --- normalization / whitelist --------------------------------------
    def test_full_width_text_is_normalized(self) -> None:
        slots = self.slots("ＭＯＢ１２－９０＋ 金额率")
        self.assertEqual(slots.metric_codes, ("risk_mob12_90_amount_rate",))

    def test_unknown_wording_yields_no_metric(self) -> None:
        slots = self.slots("帮我看一下客户满意度")
        self.assertEqual(slots.metric_codes, ())
        self.assertIn("metric", slots.missing_slots())

    def test_alias_index_only_returns_whitelisted_codes(self) -> None:
        index = MetricAliasIndex(self.catalog)
        resolution = index.resolve("金额率 通过率 psi 乱七八糟")
        self.assertTrue(resolution.codes)
        self.assertTrue(
            all(self.catalog.has_metric(code) for code in resolution.codes)
        )


if __name__ == "__main__":
    unittest.main()
