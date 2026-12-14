"""End-to-end tests for the conversational topic-analysis orchestrator."""

from __future__ import annotations

import unittest

from analyst_copilot.cockpit import load_catalog
from analyst_copilot.cockpit.dialogue_orchestrator import DialogueOrchestrator
from analyst_copilot.cockpit.warehouse import CockpitWarehouse
from analyst_copilot.tools.report_renderer import REPORT_WARNING


class DialogueOrchestratorTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.catalog = load_catalog()
        cls.warehouse = CockpitWarehouse.build()

    def setUp(self) -> None:
        self.orchestrator = DialogueOrchestrator(
            catalog=self.catalog, warehouse=self.warehouse
        )

    def test_missing_scenario_pauses_then_completes(self) -> None:
        first = self.orchestrator.handle(
            "MOB12-90+ 金额率", session_id="scenario", persist=False
        )
        self.assertEqual(first.status, "needs_clarification")
        self.assertIn("scenario", first.pending["detail"]["missing"])
        self.assertIsNotNone(first.pending)
        self.assertIn("趋势", first.message)

        second = self.orchestrator.handle(
            "趋势", session_id="scenario", persist=False
        )
        self.assertEqual(second.status, "completed")
        self.assertEqual(second.request["scenario"], "trend")
        self.assertEqual(second.request["metrics"], ["risk_mob12_90_amount_rate"])
        self.assertIn(REPORT_WARNING, second.message)
        self.assertEqual(second.slots["as_of"], self.warehouse.months[-1])
        self.assertTrue(
            all(self.catalog.has_metric(code) for code in second.request["metrics"])
        )

    def test_ambiguous_metric_resolved_by_index(self) -> None:
        first = self.orchestrator.handle(
            "近 6 个月通过率趋势", session_id="choice", persist=False
        )
        self.assertEqual(first.status, "needs_clarification")
        self.assertIn("metric_choice", first.pending["detail"]["missing"])
        self.assertEqual(len(first.pending["detail"]["candidates"]), 2)

        second = self.orchestrator.handle("2", session_id="choice", persist=False)
        self.assertEqual(second.status, "completed")
        self.assertEqual(second.request["metrics"], ["person_pass_rate"])

    def test_ambiguous_metric_resolved_by_name(self) -> None:
        self.orchestrator.handle("近 6 个月通过率趋势", session_id="name", persist=False)
        result = self.orchestrator.handle(
            "笔数通过率", session_id="name", persist=False
        )
        self.assertEqual(result.status, "completed")
        self.assertEqual(result.request["metrics"], ["order_pass_rate"])

    def test_unknown_wording_recovers_after_metric_supplied(self) -> None:
        first = self.orchestrator.handle(
            "帮我看一下客户满意度", session_id="recover", persist=False
        )
        self.assertEqual(first.status, "needs_clarification")
        self.assertIn("scenario", first.pending["detail"]["missing"])
        self.assertIn("metric", first.pending["detail"]["missing"])

        second = self.orchestrator.handle(
            "近 6 个月 笔数通过率 趋势", session_id="recover", persist=False
        )
        self.assertEqual(second.status, "completed")
        self.assertEqual(second.request["metrics"], ["order_pass_rate"])
        self.assertEqual(second.request["lookback_months"], 6)

    def test_drilldown_completes_for_operational_metric(self) -> None:
        result = self.orchestrator.handle(
            "分渠道看 笔数通过率", session_id="drill", persist=False
        )
        self.assertEqual(result.status, "completed")
        self.assertEqual(result.request["scenario"], "drilldown")
        self.assertEqual(result.request["dimensions"], ["channel"])
        self.assertEqual(result.request["alert"]["metric_code"], "order_pass_rate")
        self.assertIn(result.payload["dialogue"]["alert_source"], {"detected", "synthesized"})
        self.assertIn("解析结果", result.message)
        self.assertIn(REPORT_WARNING, result.message)

    def test_drilldown_synthesises_alert_when_not_detected(self) -> None:
        result = self.orchestrator.handle(
            "分客群看 申请笔数", session_id="drill-synth", persist=False
        )
        self.assertEqual(result.status, "completed")
        self.assertEqual(result.payload["dialogue"]["alert_source"], "synthesized")
        self.assertEqual(result.request["alert"]["origin"], "conversation")

    def test_drilldown_surfaces_engine_constraint_as_clarification(self) -> None:
        # MOB12 cohort needs >=3 months of history; the engine pauses instead of
        # inventing a caliber, and the dialogue layer relays that honestly.
        result = self.orchestrator.handle(
            "分渠道看 MOB12-90+ 金额率", session_id="drill-short", persist=False
        )
        self.assertEqual(result.status, "needs_clarification")
        self.assertIn("无法执行分析", result.message)
        self.assertIsNotNone(result.pending)

    def test_session_memory_records_both_turns(self) -> None:
        self.orchestrator.handle(
            "近 6 个月 笔数通过率 趋势", session_id="turns", persist=False
        )
        history = self.orchestrator.memory.history("turns")
        self.assertEqual([turn["role"] for turn in history], ["user", "assistant"])

    def test_metric_outside_catalog_is_never_executed(self) -> None:
        result = self.orchestrator.handle(
            "近 6 个月 客户满意度 趋势", session_id="whitelist", persist=False
        )
        self.assertEqual(result.status, "needs_clarification")
        self.assertIsNone(result.request)
        self.assertIn("metric", result.pending["detail"]["missing"])


if __name__ == "__main__":
    unittest.main()
