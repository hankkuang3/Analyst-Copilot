import unittest
from unittest.mock import patch

import pandas as pd

from analyst_copilot.agent_core import (
    REPORT_WARNING,
    _run_strategy_analysis,
    run_analysis,
)
from analyst_copilot.config import LLMConfig
from analyst_copilot.mcp_tools.duckdb_tool import DemoReadOnlyDatabase, build_demo_data
from analyst_copilot.mcp_tools.metric_tool import (
    bad_debt_recovery_rate,
    ks_statistic,
    migration_matrix,
    population_stability_index,
)


class AnalystCopilotTests(unittest.TestCase):
    def test_synthetic_dataset_is_repeatable_and_has_recent_m1_lift(self) -> None:
        first = build_demo_data()
        second = build_demo_data()
        self.assertTrue(first.equals(second))
        rates = first.groupby("period")["m1_bad"].mean()
        self.assertGreater(float(rates.iloc[-1]), float(rates.iloc[0]))

    def test_duckdb_allows_select_and_rejects_mutation_and_file_reads(self) -> None:
        database = DemoReadOnlyDatabase()
        try:
            columns, rows = database.execute_select(
                "SELECT COUNT(*) AS n FROM account_performance"
            )
            self.assertEqual(columns, ["n"])
            self.assertGreater(rows[0][0], 0)
            for query in (
                "DELETE FROM account_performance",
                "SELECT * FROM read_csv_auto('/etc/passwd')",
                "SELECT 1; DROP TABLE account_performance",
                "SELECT * FROM unapproved_table",
            ):
                with self.subTest(query=query), self.assertRaises(ValueError):
                    database.execute_select(query)
        finally:
            database.close()

    def test_metrics_compute(self) -> None:
        self.assertGreater(
            population_stability_index([1, 2, 3, 4], [4, 5, 6, 7], bins=4), 0
        )
        self.assertAlmostEqual(ks_statistic([0, 0, 1, 1], [1, 2, 8, 9]), 1.0)
        self.assertEqual(
            migration_matrix(["low", "mid"], ["mid", "high"])["low"]["mid"], 1
        )
        self.assertAlmostEqual(bad_debt_recovery_rate(25, 100), 0.25)

    def test_dataframe_risk_metrics_match_case1_business_definitions(self) -> None:
        from analyst_copilot.tools.risk_metrics import (
            calculate_ks,
            calculate_m1_bad_rate,
            calculate_psi,
            calculate_score_migration_matrix,
            calculate_simulated_recovery_rate,
        )

        data = build_demo_data()
        monthly = (
            data.groupby("period")
            .agg(
                account_count=("m1_bad", "count"),
                m1_bad_accounts=("m1_bad", "sum"),
            )
            .reset_index()
        )
        monthly_result = calculate_m1_bad_rate(monthly)
        self.assertEqual(
            [row["m1_bad_rate"] for row in monthly_result],
            [0.09, 26 / 300, 0.14],
        )
        self.assertAlmostEqual(
            calculate_psi(data[["period", "score"]]), 0.171886, places=5
        )
        self.assertAlmostEqual(
            calculate_ks(data[["period", "score", "m1_bad"]]), 0.126246, places=5
        )
        self.assertEqual(
            calculate_score_migration_matrix(data[["account_id", "period", "score_band"]]),
            {
                "high": {"high": 65, "low": 0, "mid": 44},
                "low": {"high": 0, "low": 27, "mid": 4},
                "mid": {"high": 6, "low": 28, "mid": 126},
            },
        )
        latest = data.loc[data["period"] == data["period"].max()]
        recovery_input = pd.DataFrame(
            [
                {
                    "recovered_amount": latest["recovered_amount"].sum(),
                    "bad_debt_amount": latest["bad_debt_amount"].sum(),
                }
            ]
        )
        self.assertAlmostEqual(
            calculate_simulated_recovery_rate(recovery_input), 0.3570, places=3
        )

    def test_analysis_reports_have_disclaimer_and_sources(self) -> None:
        config = LLMConfig("none", None, "", "")
        for task in (
            "贷中异动分析：帮我分析近期 M1 坏账抬升的可能原因",
            "策略回测评估：评估准入规则的通过率和坏账表现",
        ):
            result = run_analysis(task, config=config)
            try:
                self.assertIn(REPORT_WARNING, result.report)
                self.assertIn("执行的只读 SQL", result.report)
                self.assertIn("指标结果与计算参数", result.report)
                self.assertIn("知识库引用来源", result.report)
                self.assertIn("demo_", result.report)
                self.assertTrue(result.report_path.is_file())
            finally:
                result.report_path.unlink(missing_ok=True)

    def test_empty_provider_configuration_does_not_need_external_service(self) -> None:
        config = LLMConfig("none", None, "", "")
        self.assertEqual(config.provider, "none")

    def test_strategy_threshold_is_validated_and_applied(self) -> None:
        database = DemoReadOnlyDatabase()
        try:
            with self.assertRaises(ValueError):
                _run_strategy_analysis(database, threshold=-1)
            narrative, queries, _, _ = _run_strategy_analysis(database, threshold=700)
        finally:
            database.close()
        self.assertIn("score >= 700", narrative)
        self.assertTrue(all("score >= 700" in query for query in queries))

    def test_unsafe_llm_narrative_is_replaced_with_local_analysis(self) -> None:
        config = LLMConfig("qwen-plus", "test-key", "qwen-plus", "https://example.test")
        with patch(
            "analyst_copilot.agent_core.generate_narrative",
            return_value="建议立即上线该策略并作出最终决策。",
        ):
            result = run_analysis("策略回测评估准入规则通过率", config=config)
        try:
            self.assertNotIn("立即上线", result.report)
            self.assertNotIn("最终决策。", result.report)
            self.assertIn(REPORT_WARNING, result.report)
        finally:
            result.report_path.unlink(missing_ok=True)


if __name__ == "__main__":
    unittest.main()
