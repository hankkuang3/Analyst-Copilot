"""Tests for cockpit stage 3/4/5: knowledge citations, audit trail and HITL gating."""

from __future__ import annotations

import json
import os
import tempfile
import unittest
from unittest.mock import patch

from fastapi.testclient import TestClient

from analyst_copilot.cockpit import audit, hitl, knowledge, load_catalog
from analyst_copilot.cockpit.alerts import detect_alerts
from analyst_copilot.cockpit.analysis import run_analysis
from analyst_copilot.cockpit.api import app
from analyst_copilot.cockpit.warehouse import CockpitWarehouse


def sample_chunk(text: str, source: str, title: str) -> object:
    from rag_knowledge.qa import RetrievedChunk

    return RetrievedChunk(
        text=text,
        title=title,
        source=source,
        version="1.0",
        effective_date="2026-01-01",
        distance=0.1,
    )


class KnowledgeBlockTests(unittest.TestCase):
    def test_empty_block_is_a_miss(self) -> None:
        block = knowledge.knowledge_block([])
        self.assertEqual(block["count"], 0)
        self.assertFalse(block["hit"])
        self.assertEqual(block["citations"], [])
        self.assertEqual(block["note"], knowledge.MISS_NOTE)

    def test_render_lines_flag_missing_definition(self) -> None:
        lines = knowledge.render_knowledge_lines({"citations": []})
        self.assertIn(f"- {knowledge.MISS_NOTE}", lines)

    def test_render_lines_include_citation_and_snippet(self) -> None:
        chunk = sample_chunk("FPD-30 分母只包括首期账单已到期的账户。", "demo.md", "指标字典")
        lines = knowledge.render_knowledge_lines(
            knowledge.knowledge_block([chunk], query="FPD-30")
        )
        joined = "\n".join(lines)
        self.assertIn("指标字典", joined)
        self.assertIn("demo.md (v1.0)", joined)
        self.assertIn("生效日期 2026-01-01", joined)
        self.assertIn("检索原文：FPD-30 分母只包括首期账单已到期的账户。", joined)
        self.assertIn(knowledge.PROTOTYPE_NOTE, joined)

    def test_chunk_roundtrip(self) -> None:
        chunk = sample_chunk("原文", "doc.md", "标题")
        payload = knowledge.chunk_to_dict(chunk)
        self.assertEqual(payload["citation"], chunk.citation)
        restored = knowledge.dict_to_chunk(payload)
        self.assertEqual(restored.text, chunk.text)
        self.assertEqual(restored.citation, chunk.citation)
        self.assertEqual(restored.distance, chunk.distance)

    def test_metric_query_uses_code_name_and_formula(self) -> None:
        metric = load_catalog().metric("risk_fpd30_order_rate")
        query = knowledge.metric_query(metric)
        self.assertIn("risk fpd30 order rate", query)
        self.assertIn(metric.name, query)

    def test_retrieval_degrades_to_empty_on_failure(self) -> None:
        with patch(
            "analyst_copilot.tools.rag_retriever.retrieve_documents",
            side_effect=RuntimeError("store unavailable"),
        ):
            self.assertEqual(knowledge.references_for_queries(["FPD-30"]), [])

    def test_retrieval_deduplicates_chunks(self) -> None:
        chunk = sample_chunk("同一条原文", "doc.md", "标题")
        with patch(
            "analyst_copilot.tools.rag_retriever.retrieve_documents",
            return_value=[chunk],
        ):
            references = knowledge.references_for_queries(["query-a", "query-b"])
        self.assertEqual(len(references), 1)


class HitlTests(unittest.TestCase):
    def test_blocks_conclusions_statuses(self) -> None:
        self.assertFalse(hitl.blocks_conclusions("continue"))
        self.assertFalse(hitl.blocks_conclusions("restricted"))
        self.assertTrue(hitl.blocks_conclusions("needs_clarification"))
        self.assertTrue(hitl.blocks_conclusions("blocked_conflict"))

    def test_data_checks_flags_low_coverage_and_missing_knowledge(self) -> None:
        checks = hitl.data_checks(
            {"attribution": {"channel": {"low_coverage": True, "coverage": 0.4}}}
        )
        by_code = {check["code"]: check for check in checks}
        self.assertEqual(by_code[hitl.LOW_COVERAGE_CODE]["status"], "restricted")
        self.assertEqual(
            by_code[hitl.LOW_COVERAGE_CODE]["detail"],
            [{"dimension": "channel", "coverage": 0.4}],
        )
        self.assertEqual(by_code[hitl.KNOWLEDGE_CODE]["status"], "restricted")

    def test_data_checks_vintage_cells(self) -> None:
        checks = hitl.data_checks(
            {
                "vintage": {
                    "rows": [{"reliable": False}, {"reliable": True}],
                    "min_base": 30,
                },
                "knowledge": {"hit": True, "count": 2},
            }
        )
        by_code = {check["code"]: check for check in checks}
        self.assertEqual(by_code[hitl.VINTAGE_CODE]["status"], "restricted")
        self.assertEqual(by_code[hitl.VINTAGE_CODE]["detail"]["unreliable_cells"], 1)
        self.assertEqual(by_code[hitl.VINTAGE_CODE]["detail"]["min_base"], 30)
        self.assertEqual(by_code[hitl.KNOWLEDGE_CODE]["status"], "ok")

    def test_low_coverage_pauses_conclusions(self) -> None:
        payload = {
            "attribution": {"channel": {"low_coverage": True, "coverage": 0.4}},
            "knowledge": {"hit": True, "count": 1},
        }
        decision, checks = hitl.evaluate(
            payload, intent="drilldown", request="trend", references=[]
        )
        self.assertEqual(decision.status, "needs_clarification")
        self.assertIsNotNone(decision.pending)
        self.assertEqual(decision.pending.kind, "low_sample")
        self.assertIn("受限展示", decision.pending.question)
        serialized = hitl.decision_payload(decision, checks)
        self.assertTrue(serialized["blocking"])
        self.assertEqual(
            serialized["pending"]["detail"]["checks"][0]["code"],
            hitl.LOW_COVERAGE_CODE,
        )

    def test_low_sample_affirmative_resolution(self) -> None:
        decision, _ = hitl.evaluate(
            {
                "attribution": {"segment": {"low_coverage": True, "coverage": 0.2}},
                "knowledge": {"hit": True},
            },
            intent="drilldown",
            request="drilldown",
            references=[],
        )
        pending = hitl.pending_payload(decision.pending)
        resolved = hitl.resolve_pending({**pending, "response": "按现有分组受限展示"})
        self.assertEqual(resolved["status"], "continue")
        self.assertIn("受限展示", resolved["human_note"])
        self.assertFalse(resolved["blocking"])
        self.assertIsNone(resolved["pending"])

    def test_low_sample_unclear_resolution_stays_pending(self) -> None:
        decision, _ = hitl.evaluate(
            {
                "attribution": {"segment": {"low_coverage": True, "coverage": 0.2}},
                "knowledge": {"hit": True},
            },
            intent="drilldown",
            request="drilldown",
            references=[],
        )
        pending = hitl.pending_payload(decision.pending)
        resolved = hitl.resolve_pending({**pending, "response": "再查一下"})
        self.assertEqual(resolved["status"], "needs_clarification")
        self.assertIsNotNone(resolved["pending"])
        self.assertEqual(resolved["pending"]["kind"], "low_sample")

    def test_missing_definition_is_restricted_without_blocking(self) -> None:
        decision, checks = hitl.evaluate(
            {"knowledge": {"hit": False, "count": 0, "metrics": ["order_pass_rate"]}},
            intent="trend",
            request="trend",
            references=[],
        )
        self.assertEqual(decision.status, "restricted")
        self.assertIsNotNone(decision.pending)
        self.assertEqual(decision.pending.kind, "missing_definition")
        self.assertEqual(decision.pending.detail["metrics"], ["order_pass_rate"])
        serialized = hitl.decision_payload(decision, checks)
        self.assertFalse(serialized["blocking"])
        self.assertEqual(
            {check["code"] for check in serialized["checks"]},
            {hitl.LOW_COVERAGE_CODE, hitl.KNOWLEDGE_CODE},
        )

    def test_conflicting_definitions_block_until_chosen(self) -> None:
        first = sample_chunk("M1 定义：逾期超过 30 天。", "doc_a.md", "A 文档")
        second = sample_chunk("M1 定义：逾期超过 60 天。", "doc_b.md", "B 文档")
        decision, _ = hitl.evaluate(
            {"knowledge": {"hit": True, "count": 2}},
            intent="drilldown",
            request="drilldown",
            references=[first, second],
        )
        self.assertEqual(decision.status, "blocked_conflict")
        self.assertEqual(decision.pending.kind, "conflict")
        serialized = hitl.pending_payload(decision.pending)
        conflicts = serialized["detail"]["conflicts"]
        self.assertEqual({item["metric"] for item in conflicts}, {"M1"})
        self.assertEqual(
            {item["source"] for item in conflicts}, {"doc_a.md", "doc_b.md"}
        )
        resolved = hitl.resolve_pending({**serialized, "response": "doc_a.md (v1.0)"})
        self.assertEqual(resolved["status"], "continue")
        self.assertTrue(resolved["human_note"])

    def test_empty_response_is_rejected(self) -> None:
        with self.assertRaises(ValueError):
            hitl.resolve_pending({"kind": "conflict", "response": "   "})

    def test_decision_payload_shape(self) -> None:
        decision, checks = hitl.evaluate(
            {"knowledge": {"hit": True, "count": 1}},
            intent="trend",
            request="trend",
            references=[],
        )
        payload = hitl.decision_payload(decision, checks)
        self.assertEqual(payload["status"], "continue")
        self.assertEqual(payload["message"], decision.message)
        self.assertFalse(payload["human_note"])
        self.assertIsNone(payload["pending"])
        self.assertEqual(payload["references"], [])
        self.assertFalse(payload["blocking"])


class AuditTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmpdir = tempfile.TemporaryDirectory()
        self.path = os.path.join(self.tmpdir.name, "audit.jsonl")
        self.env = patch.dict(os.environ, {"COCKPIT_AUDIT_PATH": self.path})
        self.env.start()

    def tearDown(self) -> None:
        self.env.stop()
        self.tmpdir.cleanup()

    def test_record_run_appends_timestamp(self) -> None:
        entry = audit.record_run(
            {"run_id": "run_a", "event": "analysis", "status": "success"}
        )
        self.assertEqual(entry["run_id"], "run_a")
        self.assertIn("timestamp", entry)
        self.assertEqual(audit.list_runs(10)[0]["run_id"], "run_a")

    def test_list_runs_is_most_recent_first_and_limited(self) -> None:
        for index in range(3):
            audit.record_run({"run_id": f"run_{index}", "event": "analysis"})
        self.assertEqual([run["run_id"] for run in audit.list_runs(2)], ["run_2", "run_1"])
        self.assertEqual(len(audit.list_runs(0)), 3)

    def test_get_run_filters_by_run_id(self) -> None:
        audit.record_run({"run_id": "run_a", "event": "analysis"})
        audit.record_run({"run_id": "run_b", "event": "analysis"})
        audit.record_run({"run_id": "run_a", "event": "hitl_resolve"})
        self.assertEqual(
            [entry["event"] for entry in audit.get_run("run_a")],
            ["analysis", "hitl_resolve"],
        )
        self.assertEqual(audit.get_run("missing"), [])

    def test_invalid_lines_are_skipped(self) -> None:
        audit.record_run({"run_id": "run_a", "event": "analysis"})
        with open(self.path, "a", encoding="utf-8") as handle:
            handle.write("not json at all\n")
        self.assertEqual(len(audit.list_runs(10)), 1)

    def test_non_finite_values_are_sanitised(self) -> None:
        entry = audit.record_run({"run_id": "run_nan", "elapsed_ms": float("nan")})
        self.assertIsNone(entry["elapsed_ms"])
        with open(self.path, encoding="utf-8") as handle:
            stored = json.loads(handle.readline())
        self.assertIsNone(stored["elapsed_ms"])

    def test_new_run_id_is_unique(self) -> None:
        first, second = audit.new_run_id(), audit.new_run_id()
        self.assertTrue(first.startswith("run"))
        self.assertNotEqual(first, second)


class StageApiTests(unittest.TestCase):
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

    def _audit_for(self, run_id: str) -> dict:
        response = self.client.get("/api/audit", params={"run_id": run_id})
        self.assertEqual(response.status_code, 200)
        return response.json()

    def test_knowledge_search_returns_citations(self) -> None:
        response = self.client.get(
            "/api/knowledge/search", params={"q": "FPD-30 首期逾期率", "top_k": 3}
        )
        self.assertEqual(response.status_code, 200)
        payload = response.json()
        self.assertEqual(payload["query"], "FPD-30 首期逾期率")
        self.assertEqual(payload["top_k"], 3)
        self.assertEqual(payload["count"], len(payload["citations"]))
        self.assertEqual(payload["hits"], payload["citations"])
        self.assertEqual(payload["hit"], payload["count"] > 0)
        for citation in payload["citations"]:
            self.assertTrue(citation["citation"])
            self.assertIn(citation["source"], citation["citation"])
            self.assertIn(citation["version"], citation["citation"])

    def test_knowledge_search_rejects_blank_query(self) -> None:
        response = self.client.get("/api/knowledge/search", params={"q": ""})
        self.assertEqual(response.status_code, 422)

    def test_knowledge_search_gates_off_topic_query(self) -> None:
        response = self.client.get("/api/knowledge/search", params={"q": "你好"})
        self.assertEqual(response.status_code, 200)
        payload = response.json()
        self.assertEqual(payload["count"], 0)
        self.assertFalse(payload["hit"])
        self.assertEqual(payload["note"], knowledge.SEARCH_MISS_NOTE)

    def test_knowledge_document_endpoint_serves_markdown(self) -> None:
        response = self.client.get("/api/knowledge/documents/demo_metric_dictionary.md")
        self.assertEqual(response.status_code, 200)
        self.assertIn("FPD-30", response.text)
        self.assertTrue(response.headers["content-type"].startswith("text/markdown"))

    def test_knowledge_document_endpoint_hides_missing_and_traversal(self) -> None:
        missing = self.client.get("/api/knowledge/documents/missing.md")
        self.assertEqual(missing.status_code, 404)
        traversal = self.client.get("/api/knowledge/documents/..%2Fpyproject.toml")
        self.assertIn(traversal.status_code, (400, 404))

    def test_analysis_returns_knowledge_hitl_and_audit(self) -> None:
        response = self.client.post(
            "/api/analysis",
            json={
                "scenario": "trend",
                "metrics": ["order_pass_rate", "risk_fpd30_order_rate"],
                "lookback_months": 12,
            },
        )
        self.assertEqual(response.status_code, 200)
        payload = response.json()
        self.assertIn("knowledge", payload)
        self.assertIn("hitl", payload)
        self.assertTrue(payload["run_id"].startswith("run"))
        self.assertIn("citations", payload["knowledge"])
        self.assertIn("checks", payload["hitl"])
        codes = {check["code"] for check in payload["hitl"]["checks"]}
        self.assertIn(hitl.KNOWLEDGE_CODE, codes)

        audit_payload = self._audit_for(payload["run_id"])
        self.assertEqual(audit_payload["count"], 1)
        entry = audit_payload["runs"][0]
        self.assertEqual(entry["event"], "analysis")
        self.assertEqual(entry["status"], "success")
        self.assertEqual(entry["scenario"], "trend")
        self.assertEqual(entry["knowledge_count"], payload["knowledge"]["count"])
        self.assertEqual(entry["hitl_status"], payload["hitl"]["status"])
        self.assertIsInstance(entry["sql"], list)
        self.assertEqual(
            entry["citations"],
            [item["citation"] for item in payload["knowledge"]["citations"]],
        )

    def test_explicit_run_id_is_reused(self) -> None:
        response = self.client.post(
            "/api/analysis",
            json={
                "scenario": "backtest",
                "thresholds": [560, 620],
                "run_id": "run_fixed_001",
            },
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["run_id"], "run_fixed_001")
        self.assertEqual(self._audit_for("run_fixed_001")["count"], 1)

    def test_failed_analysis_is_audited(self) -> None:
        response = self.client.post("/api/analysis", json={"scenario": "drilldown"})
        self.assertEqual(response.status_code, 400)
        entries = self.client.get("/api/audit", params={"limit": 50}).json()["runs"]
        failures = [
            entry
            for entry in entries
            if entry["event"] == "analysis" and entry["status"] == "error"
        ]
        self.assertTrue(failures)
        self.assertIn("alert", failures[0]["error"])

    def test_hitl_resolution_is_audited(self) -> None:
        analysis = self.client.post(
            "/api/analysis",
            json={"scenario": "trend", "metrics": ["order_pass_rate"]},
        ).json()
        pending = {
            "kind": "missing_definition",
            "question": "知识库未命中口径",
            "request": "trend",
            "intent": "trend",
            "references": [],
            "detail": {"metrics": ["order_pass_rate"]},
            "response": "按现有报告口径受限展示",
            "run_id": analysis["run_id"],
        }
        response = self.client.post("/api/hitl/resolve", json=pending)
        self.assertEqual(response.status_code, 200)
        decision = response.json()
        self.assertEqual(decision["status"], "continue")
        self.assertTrue(decision["human_note"])

        audit_payload = self._audit_for(analysis["run_id"])
        self.assertEqual(
            [entry["event"] for entry in audit_payload["runs"]],
            ["analysis", "hitl_resolve"],
        )
        self.assertEqual(audit_payload["runs"][1]["response"], pending["response"])

    def test_hitl_resolution_rejects_empty_response(self) -> None:
        response = self.client.post(
            "/api/hitl/resolve", json={"kind": "conflict", "response": ""}
        )
        self.assertEqual(response.status_code, 400)

    def test_audit_unknown_run_returns_404(self) -> None:
        response = self.client.get("/api/audit", params={"run_id": "run_missing"})
        self.assertEqual(response.status_code, 404)

    def test_audit_rejects_invalid_limit(self) -> None:
        response = self.client.get("/api/audit", params={"limit": 0})
        self.assertEqual(response.status_code, 422)


class AnalysisStageTests(unittest.TestCase):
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
        cls.warehouse = CockpitWarehouse.build()
        cls.catalog = load_catalog()

    @classmethod
    def tearDownClass(cls) -> None:
        cls.env.stop()
        cls.tmpdir.cleanup()

    def test_trend_citations_appear_in_report(self) -> None:
        payload = run_analysis(
            self.warehouse,
            self.catalog,
            {
                "scenario": "trend",
                "metrics": ["order_pass_rate", "risk_fpd30_order_rate"],
                "lookback_months": 12,
            },
            persist=False,
        )
        self.assertFalse(payload["run_id"] is None)
        self.assertIn(payload["hitl"]["status"], {"continue", "restricted"})
        citations = payload["knowledge"]["citations"]
        if citations:
            self.assertIn(citations[0]["citation"], payload["markdown"])
            self.assertIn("知识库引用来源（检索）", payload["markdown"])
        else:
            self.assertIn(knowledge.MISS_NOTE, payload["markdown"])

    def test_backtest_payload_has_hitl_checks(self) -> None:
        payload = run_analysis(
            self.warehouse,
            self.catalog,
            {"scenario": "backtest", "thresholds": [560, 620]},
            persist=False,
        )
        codes = {check["code"] for check in payload["hitl"]["checks"]}
        self.assertIn(hitl.KNOWLEDGE_CODE, codes)
        self.assertIn("citations", payload["knowledge"])

    def test_drilldown_payload_carries_citations_and_checks(self) -> None:
        alerts = detect_alerts(self.warehouse, self.catalog, "2026-11")["alerts"]
        alert = next(
            item
            for item in alerts
            if item["metric_code"] == "order_pass_rate"
            and item["current_period"] == "2026-11"
        )
        payload = run_analysis(
            self.warehouse,
            self.catalog,
            {"scenario": "drilldown", "alert": alert, "dimensions": ["channel"]},
            persist=False,
        )
        codes = {check["code"] for check in payload["hitl"]["checks"]}
        self.assertIn(hitl.LOW_COVERAGE_CODE, codes)
        self.assertIn(hitl.KNOWLEDGE_CODE, codes)
        self.assertFalse(payload["hitl"]["blocking"])
        citations = payload["knowledge"]["citations"]
        if citations:
            self.assertIn(citations[0]["citation"], payload["markdown"])
