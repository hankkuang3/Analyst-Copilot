"""Tests for the deterministic glossary, metric total-split view and report search."""

from __future__ import annotations

import os
import tempfile
import unittest

from fastapi.testclient import TestClient

from analyst_copilot.cockpit import load_catalog
from analyst_copilot.cockpit.api import app
from analyst_copilot.cockpit.glossary import (
    FIELD_DICTIONARY,
    build_field_card,
    build_metric_card,
    glossary_answer,
    render_card_markdown,
    resolve_field,
    resolve_metric,
)
from analyst_copilot.cockpit.metrics import (
    metric_breakdowns,
    variable_contribution,
    variable_snapshot,
)
from analyst_copilot.cockpit.reports import save_report, search_reports
from analyst_copilot.cockpit.warehouse import CockpitWarehouse

_ENV_KEYS = ("COCKPIT_REPORT_DIR", "COCKPIT_AUDIT_PATH")


class GlossaryTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.catalog = load_catalog()
        cls.period = "2026-11"

    def test_metric_aliases_resolve_case_and_spacing(self) -> None:
        for query in ("FPD30 笔数率", "FPD 30+ 笔数率", "看下 fpd 30+ 笔数率"):
            metric = resolve_metric(query, self.catalog)
            self.assertIsNotNone(metric, query)
            self.assertEqual(metric.code, "risk_fpd30_order_rate", query)
        passed = resolve_metric("笔数通过率怎么算", self.catalog)
        self.assertEqual(passed.code, "order_pass_rate")

    def test_filler_words_do_not_block_resolution(self) -> None:
        # "的" between bucket and measure used to break the compact match.
        for query in (
            "FPD 30+ 的笔数率是什么",
            "请问 MOB12-90+ 金额率的计算口径是什么",
            "FPD 30+ 笔数率定义",
        ):
            metric = resolve_metric(query, self.catalog)
            self.assertIsNotNone(metric, query)
        self.assertEqual(
            resolve_metric("FPD 30+ 的笔数率是什么", self.catalog).code,
            "risk_fpd30_order_rate",
        )
        self.assertEqual(
            resolve_metric("请问 MOB12-90+ 金额率的计算口径是什么", self.catalog).code,
            "risk_mob12_90_amount_rate",
        )

    def test_ambiguous_metric_returns_none(self) -> None:
        # "FPD30" alone matches all six measures of the bucket -> ambiguous.
        self.assertIsNone(resolve_metric("FPD30 是什么", self.catalog))

    def test_field_aliases_resolve_chinese_terms(self) -> None:
        self.assertEqual(resolve_field("dpd 字段怎么来的"), "dpd")
        self.assertEqual(resolve_field("账龄"), "mob")
        self.assertEqual(resolve_field("放款金额"), "loan_amount")
        self.assertIsNone(resolve_field("今天天气怎么样"))

    def test_metric_card_is_deterministic(self) -> None:
        metric = self.catalog.metric("risk_fpd30_order_rate")
        card = build_metric_card(metric, self.catalog, self.period)
        self.assertEqual(card["kind"], "metric")
        self.assertEqual(card["code"], "risk_fpd30_order_rate")
        self.assertEqual(card["tables"], ["fact_repayment"])
        fields = {item["field"] for item in card["sources"]}
        self.assertTrue({"cohort", "mob", "dpd"} <= fields)
        self.assertIn("SELECT", card["sql"])
        self.assertEqual(card, build_metric_card(metric, self.catalog, self.period))

    def test_stability_card_explains_distribution(self) -> None:
        card = glossary_answer("评分 PSI 是什么", self.catalog, self.period)
        self.assertEqual(card["kind"], "metric")
        self.assertIn("PSI/CSI", card["note"])
        self.assertEqual(card["distribution"]["feature"], "score")

    def test_field_card_lists_consumers(self) -> None:
        card = build_field_card("dpd", self.catalog, self.period)
        self.assertEqual(card["kind"], "field")
        self.assertEqual(card["table"], "fact_repayment")
        codes = {item["code"] for item in card["used_by"]}
        self.assertIn("risk_fpd30_order_rate", codes)
        self.assertTrue(set(FIELD_DICTIONARY) >= {"dpd", "mob", "cohort"})

    def test_glossary_answer_returns_none_for_off_topic(self) -> None:
        self.assertIsNone(glossary_answer("帮我写一首诗", self.catalog, self.period))

    def test_card_markdown_quotes_caliber(self) -> None:
        card = build_metric_card(
            self.catalog.metric("risk_fpd30_order_rate"), self.catalog, self.period
        )
        markdown = render_card_markdown(card)
        self.assertIn("FPD 30+ 笔数率", markdown)
        self.assertIn("公式：", markdown)
        self.assertIn("还款事实表", markdown)
        field_card = build_field_card("dpd", self.catalog, self.period)
        field_markdown = render_card_markdown(field_card)
        self.assertIn("字段 逾期天数（dpd）", field_markdown)
        self.assertIn("`fact_repayment.dpd`", field_markdown)
        self.assertIn(
            f"等 {len(field_card['used_by'])} 个指标", field_markdown
        )
        self.assertIn("可拆解维度：产品、渠道", markdown)


class MetricBreakdownTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.warehouse = CockpitWarehouse.build()
        cls.catalog = load_catalog()

    @classmethod
    def tearDownClass(cls) -> None:
        cls.warehouse.close()

    def test_business_metric_total_and_groups(self) -> None:
        payload = metric_breakdowns(
            self.warehouse, self.catalog, "order_pass_rate", "2026-11"
        )
        self.assertEqual(payload["total"]["period"], "2026-11")
        self.assertIsNotNone(payload["total"]["value"])
        dimensions = [block["dimension"] for block in payload["breakdowns"]]
        self.assertEqual(dimensions, ["customer_type", "channel"])
        for block in payload["breakdowns"]:
            self.assertTrue(block["rows"])
            for row in block["rows"]:
                self.assertIsNotNone(row["base"])
                self.assertIsNotNone(row["label"])

    def test_stability_metrics_become_bucket_contributions(self) -> None:
        payload = metric_breakdowns(
            self.warehouse, self.catalog, "psi_score", "2026-11"
        )
        self.assertEqual(payload["breakdowns"], [])
        stability = payload["stability"]
        self.assertTrue(stability["rows"])
        total = sum(row["contribution"] for row in stability["rows"])
        self.assertAlmostEqual(total, stability["total"], places=10)
        snapshot = variable_snapshot(self.warehouse, self.catalog, "2026-11")
        self.assertAlmostEqual(total, snapshot["metrics"]["psi_score"], places=10)

    def test_unknown_dimensions_are_ignored(self) -> None:
        payload = metric_breakdowns(
            self.warehouse,
            self.catalog,
            "order_pass_rate",
            "2026-11",
            dimensions=["not_a_dimension"],
        )
        self.assertEqual(payload["breakdowns"], [])
        self.assertEqual(payload["dimensions"], [])

    def test_variable_contribution_rejects_business_metric(self) -> None:
        with self.assertRaises(ValueError):
            variable_contribution(
                self.warehouse, self.catalog, "order_pass_rate", "2026-11"
            )


class ReportSearchTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.tmp = tempfile.TemporaryDirectory()
        cls.previous = {key: os.environ.get(key) for key in _ENV_KEYS}
        os.environ["COCKPIT_REPORT_DIR"] = os.path.join(cls.tmp.name, "reports")
        for index, title in enumerate(
            ["渠道通过率下滑归因", "客群风险趋势", "渠道定价弹性"]
        ):
            save_report(
                title,
                f"# {title}\n\n虚构模拟数据",
                scenario="trend",
                as_of="2026-11",
                metadata={"metrics": ["order_pass_rate"], "index": index},
            )

    @classmethod
    def tearDownClass(cls) -> None:
        for key, value in cls.previous.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value
        cls.tmp.cleanup()

    def test_keyword_filter(self) -> None:
        payload = search_reports(q="渠道")
        self.assertEqual(payload["total"], 2)
        self.assertTrue(all("渠道" in item["title"] for item in payload["reports"]))

    def test_pagination_metadata(self) -> None:
        first = search_reports(page=1, page_size=2)
        self.assertEqual((first["total"], first["pages"], first["page"]), (3, 2, 1))
        self.assertEqual(len(first["reports"]), 2)
        second = search_reports(page=2, page_size=2)
        self.assertEqual(len(second["reports"]), 1)
        clamped = search_reports(page=99, page_size=2)
        self.assertEqual(clamped["page"], 2)

    def test_limit_caps_page_size(self) -> None:
        payload = search_reports(limit=1)
        self.assertEqual(payload["page_size"], 1)
        self.assertEqual(len(payload["reports"]), 1)


class GlossaryApiTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.tmp = tempfile.TemporaryDirectory()
        cls.previous = {key: os.environ.get(key) for key in _ENV_KEYS}
        os.environ["COCKPIT_REPORT_DIR"] = os.path.join(cls.tmp.name, "reports")
        os.environ["COCKPIT_AUDIT_PATH"] = os.path.join(cls.tmp.name, "audit.jsonl")
        cls.client = TestClient(app)

    @classmethod
    def tearDownClass(cls) -> None:
        cls.client.close()
        for key, value in cls.previous.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value
        cls.tmp.cleanup()

    def test_metric_breakdowns_endpoint(self) -> None:
        response = self.client.get("/api/metrics/order_pass_rate/breakdowns")
        self.assertEqual(response.status_code, 200)
        payload = response.json()
        self.assertEqual(payload["metric"]["code"], "order_pass_rate")
        self.assertTrue(payload["breakdowns"])
        self.assertEqual(
            payload["filters"]["dimensions"],
            [block["dimension"] for block in payload["breakdowns"]],
        )
        self.assertNotIn("dimensions", payload)
        missing = self.client.get("/api/metrics/not_a_metric/breakdowns")
        self.assertEqual(missing.status_code, 404)
        narrowed = self.client.get(
            "/api/metrics/order_pass_rate/breakdowns", params={"dimensions": "channel"}
        ).json()
        self.assertEqual(narrowed["filters"]["dimensions"], ["channel"])
        self.assertEqual(len(narrowed["breakdowns"]), 1)
        unknown = self.client.get(
            "/api/metrics/order_pass_rate/breakdowns",
            params={"dimensions": "not_a_dimension"},
        ).json()
        self.assertEqual(unknown["breakdowns"], [])
        self.assertIsNone(unknown["filters"]["dimensions"])

    def test_stability_breakdowns_endpoint(self) -> None:
        payload = self.client.get("/api/metrics/psi_score/breakdowns").json()
        self.assertIsNotNone(payload["stability"])
        self.assertEqual(payload["stability"]["metric_code"], "psi_score")
        self.assertTrue(payload["stability"]["rows"])

    def test_knowledge_search_returns_structured_card(self) -> None:
        payload = self.client.get(
            "/api/knowledge/search", params={"q": "FPD30 笔数率怎么算"}
        ).json()
        self.assertTrue(payload["hit"])
        card = payload["structured"]
        self.assertEqual(card["kind"], "metric")
        self.assertEqual(card["code"], "risk_fpd30_order_rate")
        self.assertIn("fact_repayment", card["tables"])

    def test_reports_endpoint_paginates(self) -> None:
        for index in range(3):
            save_report(
                f"API 渠道报告 {index}",
                "# 报告\n\n虚构模拟数据",
                scenario="trend",
                as_of="2026-11",
            )
        payload = self.client.get(
            "/api/reports", params={"q": "渠道", "page": 1, "page_size": 1}
        ).json()
        self.assertEqual(payload["page_size"], 1)
        self.assertEqual(payload["count"], len(payload["reports"]))
        self.assertGreaterEqual(payload["total"], 3)
        self.assertGreaterEqual(payload["pages"], 3)

    def test_drilldown_on_stability_metric_is_rejected_early(self) -> None:
        response = self.client.post(
            "/api/chat",
            json={"message": "分渠道看评分 PSI", "session_id": "glossary-guard"},
        )
        self.assertEqual(response.status_code, 200)
        body = response.json()
        self.assertEqual(body["status"], "needs_guidance")
        self.assertIn("PSI", body["message"])
        self.assertIsNone(body["pending"])

    def test_chat_answers_caliber_question_with_card(self) -> None:
        response = self.client.post(
            "/api/chat",
            json={"message": "FPD30 笔数率怎么算", "session_id": "glossary-chat"},
        )
        self.assertEqual(response.status_code, 200)
        body = response.json()
        self.assertEqual(body["status"], "knowledge")
        self.assertIsNone(body["request"])
        self.assertEqual(body["glossary"]["kind"], "metric")
        self.assertEqual(body["glossary"]["code"], "risk_fpd30_order_rate")
        self.assertIn("公式：", body["message"])

    def test_chat_handles_filler_words_before_asking_scenario(self) -> None:
        body = self.client.post(
            "/api/chat",
            json={
                "message": "FPD 30+ 的笔数率是什么",
                "session_id": "glossary-filler",
            },
        ).json()
        self.assertEqual(body["status"], "knowledge")
        self.assertIsNone(body["pending"])
        self.assertEqual(body["glossary"]["code"], "risk_fpd30_order_rate")
        self.assertIn("可拆解维度：", body["message"])

    def test_chat_answers_field_question_with_card(self) -> None:
        body = self.client.post(
            "/api/chat",
            json={"message": "dpd 字段怎么来的", "session_id": "glossary-field"},
        ).json()
        self.assertEqual(body["status"], "knowledge")
        self.assertEqual(body["glossary"]["kind"], "field")
        self.assertEqual(body["glossary"]["field"], "dpd")
        self.assertIn("`fact_repayment.dpd`", body["message"])

    def test_analysis_wording_still_runs_analysis(self) -> None:
        body = self.client.post(
            "/api/chat",
            json={"message": "近 6 个月 笔数通过率 趋势", "session_id": "glossary-trend"},
        ).json()
        self.assertEqual(body["status"], "completed")
        self.assertIsNone(body["glossary"])
        self.assertEqual(body["request"]["scenario"], "trend")

