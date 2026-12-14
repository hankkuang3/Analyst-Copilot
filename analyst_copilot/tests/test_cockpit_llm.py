"""Tests for the optional LLM wiring: report summaries and slot extraction.

Every route must stay fully deterministic when ``ANALYST_LLM_PROVIDER`` is
unset; these tests therefore cover both the disabled default and a mocked
enabled provider (no network access).
"""

from __future__ import annotations

import os
import tempfile
import unittest
from unittest.mock import patch

from fastapi.testclient import TestClient

from analyst_copilot.cockpit import analysis, load_catalog
from analyst_copilot.cockpit.analysis import (
    AI_NARRATIVE_MARKER,
    LLM_SUMMARY_HEADING,
    _llm_evidence,
    inject_llm_summary,
    run_analysis,
)
from analyst_copilot.cockpit.api import app
from analyst_copilot.cockpit.dialogue_orchestrator import DialogueOrchestrator
from analyst_copilot.cockpit.warehouse import CockpitWarehouse
from analyst_copilot.config import LLMConfig

_ENABLED = LLMConfig(
    provider="doubao-1.5-pro",
    api_key="test-key",
    model="test-model",
    base_url="http://example.invalid/chat",
)
_DISABLED = LLMConfig(provider="none", api_key=None, model="", base_url="")
_MARKDOWN = "# 风控分析师专题报告：示例\n\n> 免责声明\n\n## 一、分析任务\n\n正文\n"
_ENV_KEYS = (
    "ANALYST_LLM_PROVIDER",
    "ARK_API_KEY",
    "ARK_MODEL",
    "DASHSCOPE_API_KEY",
    "QWEN_MODEL",
    "QWEN_BASE_URL",
    "OLLAMA_API_KEY",
    "OLLAMA_MODEL",
    "OLLAMA_BASE_URL",
    "COCKPIT_REPORT_DIR",
    "COCKPIT_AUDIT_PATH",
)
_TREND_REQUEST = {
    "scenario": "trend",
    "metrics": ["risk_mob12_90_amount_rate"],
    "lookback_months": 6,
}


def _raise(config: LLMConfig, evidence: str) -> str | None:
    raise RuntimeError("provider down")


class LlmConfigEnvTests(unittest.TestCase):
    """``ollama`` is a first-class provider that needs no real API key."""

    def test_ollama_uses_local_defaults_without_a_key(self) -> None:
        with patch.dict(os.environ, {"ANALYST_LLM_PROVIDER": "ollama"}, clear=True):
            config = LLMConfig.from_env()
        self.assertEqual(config.provider, "ollama")
        self.assertEqual(config.api_key, "ollama")
        self.assertEqual(config.model, "qwen2.5-coder:14b-instruct-q4_K_M")
        self.assertEqual(
            config.base_url, "http://127.0.0.1:11434/v1/chat/completions"
        )

    def test_ollama_env_overrides_model_and_base_url(self) -> None:
        with patch.dict(
            os.environ,
            {
                "ANALYST_LLM_PROVIDER": "ollama",
                "OLLAMA_MODEL": "llama3.1:8b",
                "OLLAMA_BASE_URL": "http://127.0.0.1:9999/v1/chat/completions",
                "OLLAMA_API_KEY": "local-secret",
            },
            clear=True,
        ):
            config = LLMConfig.from_env()
        self.assertEqual(config.api_key, "local-secret")
        self.assertEqual(config.model, "llama3.1:8b")
        self.assertEqual(
            config.base_url, "http://127.0.0.1:9999/v1/chat/completions"
        )


class InjectLlmSummaryTests(unittest.TestCase):
    def test_disabled_config_is_a_noop(self) -> None:
        payload: dict[str, object] = {"title": "示例"}
        self.assertEqual(inject_llm_summary(payload, _MARKDOWN, None), _MARKDOWN)
        self.assertEqual(inject_llm_summary(payload, _MARKDOWN, _DISABLED), _MARKDOWN)
        self.assertNotIn("llm_narrative", payload)

    def test_generated_text_is_inserted_before_first_section(self) -> None:
        payload: dict[str, object] = {"title": "示例"}
        result = inject_llm_summary(
            payload,
            _MARKDOWN,
            _ENABLED,
            narrative_fn=lambda config, evidence: "基线到最新出现抬升，关注样本量是否充足。",
        )
        self.assertIn(AI_NARRATIVE_MARKER, result)
        self.assertIn(LLM_SUMMARY_HEADING, result)
        self.assertLess(
            result.index(LLM_SUMMARY_HEADING), result.index("## 一、分析任务")
        )
        self.assertTrue(payload["llm_narrative"])
        self.assertIn("> 免责声明", result)
        self.assertIn("正文", result)

    def test_directive_text_is_dropped(self) -> None:
        payload: dict[str, object] = {"title": "示例"}
        result = inject_llm_summary(
            payload,
            _MARKDOWN,
            _ENABLED,
            narrative_fn=lambda config, evidence: "建议上线该策略并拒绝申请。",
        )
        self.assertEqual(result, _MARKDOWN)
        self.assertNotIn("llm_narrative", payload)

    def test_empty_reply_and_errors_degrade(self) -> None:
        payload: dict[str, object] = {"title": "示例"}
        self.assertEqual(
            inject_llm_summary(
                payload, _MARKDOWN, _ENABLED, narrative_fn=lambda config, evidence: ""
            ),
            _MARKDOWN,
        )
        self.assertEqual(
            inject_llm_summary(payload, _MARKDOWN, _ENABLED, narrative_fn=_raise),
            _MARKDOWN,
        )

    def test_mandatory_disclaimer_is_not_treated_as_directive(self) -> None:
        # The required disclosure ends with 不可直接上线; it must survive the
        # unsafe-wording filter instead of being dropped as a directive.
        payload: dict[str, object] = {"title": "示例"}
        result = inject_llm_summary(
            payload,
            _MARKDOWN,
            _ENABLED,
            narrative_fn=lambda config, evidence: (
                f"模型摘要：指标回落，需人工复核。\n{AI_NARRATIVE_MARKER}"
            ),
        )
        self.assertIn(LLM_SUMMARY_HEADING, result)
        self.assertTrue(payload["llm_narrative"])

    def test_affirmative_directly_publish_is_still_dropped(self) -> None:
        payload: dict[str, object] = {"title": "示例"}
        result = inject_llm_summary(
            payload,
            _MARKDOWN,
            _ENABLED,
            narrative_fn=lambda config, evidence: "该模型结果可直接上线投产。",
        )
        self.assertEqual(result, _MARKDOWN)
        self.assertNotIn("llm_narrative", payload)

    def test_injected_summary_rewrites_stale_model_caveat(self) -> None:
        payload: dict[str, object] = {"title": "示例"}
        stale = "报告由规则模板生成，未调用外部模型，不构成风险决策依据。"
        markdown = _MARKDOWN + f"- {stale}\n"
        result = inject_llm_summary(
            payload,
            markdown,
            _ENABLED,
            narrative_fn=lambda config, evidence: f"模型摘要：指标回落。\n{stale}",
        )
        self.assertNotIn("未调用外部模型", result)
        self.assertIn("规则模板与AI摘要共同生成", result)

    def test_evidence_digest_keeps_deterministic_numbers(self) -> None:
        evidence = _llm_evidence(
            {
                "scenario": "trend",
                "scenario_label": "趋势分析",
                "title": "示例指标 趋势分析",
                "as_of": "2026-06",
                "window": {"start": "2026-01", "end": "2026-06"},
                "blocks": [
                    {
                        "code": "risk_mob12_90_amount_rate",
                        "name": "MOB12-90+ 金额率",
                        "summary": {
                            "baseline": 1.23,
                            "latest": 2.34,
                            "change": 1.11,
                            "direction": "up",
                        },
                    }
                ],
                "hypotheses": [{"code": "H1", "title": "样本结构变化"}],
            }
        )
        self.assertIn("MOB12-90+ 金额率", evidence)
        self.assertIn("1.23", evidence)
        self.assertIn("2.34", evidence)
        self.assertIn("H1", evidence)

    def test_evidence_digest_formats_rate_blocks_like_the_report(self) -> None:
        evidence = _llm_evidence(
            {
                "scenario": "trend",
                "scenario_label": "趋势分析",
                "title": "FPD30 金额率 趋势分析",
                "as_of": "2026-11",
                "window": {"start": "2026-06", "end": "2026-11"},
                "blocks": [
                    {
                        "code": "risk_fpd30_amount_rate",
                        "name": "FPD 30+ 金额率",
                        "domain": "risk",
                        "unit": "%",
                        "is_rate": True,
                        "summary": {
                            "baseline": 0.0171,
                            "latest": 0.0112,
                            "change": -0.0059,
                            "direction": "down",
                        },
                    }
                ],
            }
        )
        self.assertIn("1.71%", evidence)
        self.assertIn("1.12%", evidence)
        self.assertIn("-0.59 pp", evidence)


class AnalysisRunLlmTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.catalog = load_catalog()
        cls.warehouse = CockpitWarehouse.build()

    def test_run_analysis_embeds_summary_in_markdown_and_saved_report(self) -> None:
        with tempfile.TemporaryDirectory() as tmp, patch.dict(
            os.environ,
            {
                "COCKPIT_REPORT_DIR": tmp,
                "COCKPIT_AUDIT_PATH": os.path.join(tmp, "audit.jsonl"),
            },
        ), patch.object(
            analysis,
            "generate_narrative",
            lambda config, evidence: "模型摘要：指标抬升，需复核样本结构。",
        ):
            payload = run_analysis(
                self.warehouse, self.catalog, _TREND_REQUEST, persist=True, config=_ENABLED
            )
            with open(payload["report"]["report_path"], encoding="utf-8") as handle:
                saved = handle.read()
        self.assertIn(LLM_SUMMARY_HEADING, payload["markdown"])
        self.assertTrue(payload["llm_narrative"])
        self.assertIsNotNone(payload["report"])
        self.assertIn(LLM_SUMMARY_HEADING, saved)
        self.assertIn("模型摘要", saved)

    def test_run_analysis_without_config_is_unchanged(self) -> None:
        with tempfile.TemporaryDirectory() as tmp, patch.dict(
            os.environ,
            {
                "COCKPIT_REPORT_DIR": tmp,
                "COCKPIT_AUDIT_PATH": os.path.join(tmp, "audit.jsonl"),
            },
        ):
            payload = run_analysis(
                self.warehouse, self.catalog, _TREND_REQUEST, persist=False
            )
        self.assertNotIn(LLM_SUMMARY_HEADING, payload["markdown"])
        self.assertNotIn("llm_narrative", payload)


class OrchestratorSlotSourceTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.catalog = load_catalog()
        cls.warehouse = CockpitWarehouse.build()
        cls.tmp = tempfile.TemporaryDirectory()
        cls._previous = {key: os.environ.get(key) for key in _ENV_KEYS}
        os.environ["COCKPIT_AUDIT_PATH"] = os.path.join(cls.tmp.name, "audit.jsonl")
        os.environ["COCKPIT_REPORT_DIR"] = os.path.join(cls.tmp.name, "reports")

    @classmethod
    def tearDownClass(cls) -> None:
        for key, value in cls._previous.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value
        cls.tmp.cleanup()

    def _orchestrator(self, **kwargs: object) -> DialogueOrchestrator:
        return DialogueOrchestrator(
            catalog=self.catalog, warehouse=self.warehouse, **kwargs
        )

    def test_llm_slots_are_used_when_configured(self) -> None:
        seen: dict[str, str] = {}

        def fake_llm(system: str, user: str) -> str:
            seen["system"] = system
            seen["user"] = user
            return (
                '{"scenario": "trend", '
                '"metric_code": "risk_mob12_90_amount_rate", '
                '"lookback_months": 6}'
            )

        orchestrator = self._orchestrator(config=_ENABLED, slot_llm=fake_llm)
        result = orchestrator.handle(
            "看看这个指标最近怎么样", session_id="llm", persist=False
        )
        self.assertEqual(result.slot_source, "llm")
        self.assertIn("llm", result.slots["matched_terms"])
        self.assertEqual(result.request["scenario"], "trend")
        self.assertEqual(result.request["metrics"], ["risk_mob12_90_amount_rate"])
        self.assertIn("槽位", seen["system"])
        self.assertIn("risk_mob12_90_amount_rate", seen["user"])

    def test_null_optional_slots_still_use_llm(self) -> None:
        # The prompt tells the model to leave unknown fields null; thresholds
        # and filters must therefore accept null instead of failing validation.
        def fake_llm(system: str, user: str) -> str:
            return (
                '{"scenario": "trend", '
                '"metric_code": "risk_mob12_90_amount_rate", '
                '"lookback_months": 6, "thresholds": null, "filters": null}'
            )

        orchestrator = self._orchestrator(config=_ENABLED, slot_llm=fake_llm)
        result = orchestrator.handle(
            "看看这个指标最近怎么样", session_id="null-fields", persist=False
        )
        self.assertEqual(result.slot_source, "llm")
        self.assertIn("llm", result.slots["matched_terms"])

    def test_unavailable_llm_falls_back_to_regex(self) -> None:
        orchestrator = self._orchestrator(
            config=_ENABLED, slot_llm=lambda system, user: None
        )
        result = orchestrator.handle(
            "近 6 个月 MOB12-90+ 金额率的趋势", session_id="fallback", persist=False
        )
        self.assertEqual(result.slot_source, "regex")
        self.assertNotIn("llm", result.slots["matched_terms"])
        self.assertEqual(result.request["metrics"], ["risk_mob12_90_amount_rate"])

    def test_disabled_config_never_calls_the_model(self) -> None:
        def fail(system: str, user: str) -> str:
            raise AssertionError("model must not be called when LLM is disabled")

        orchestrator = self._orchestrator(slot_llm=fail)
        result = orchestrator.handle(
            "近 6 个月 MOB12-90+ 金额率的趋势", session_id="disabled", persist=False
        )
        self.assertEqual(result.slot_source, "regex")
        self.assertEqual(result.status, "completed")


class ApiLlmTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.tmp = tempfile.TemporaryDirectory()
        cls._previous = {key: os.environ.get(key) for key in _ENV_KEYS}
        os.environ["COCKPIT_REPORT_DIR"] = os.path.join(cls.tmp.name, "reports")
        os.environ["COCKPIT_AUDIT_PATH"] = os.path.join(cls.tmp.name, "audit.jsonl")
        cls.client = TestClient(app)

    @classmethod
    def tearDownClass(cls) -> None:
        for key, value in cls._previous.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value
        cls.tmp.cleanup()

    def setUp(self) -> None:
        for key in (
            "ANALYST_LLM_PROVIDER",
            "ARK_API_KEY",
            "ARK_MODEL",
            "OLLAMA_API_KEY",
            "OLLAMA_MODEL",
            "OLLAMA_BASE_URL",
        ):
            os.environ.pop(key, None)

    def test_meta_reports_deterministic_default(self) -> None:
        body = self.client.get("/api/meta").json()
        self.assertEqual(body["llm"]["provider"], "none")
        self.assertFalse(body["llm"]["enabled"])
        self.assertFalse(body["llm"]["narrative"])

    def test_meta_reports_enabled_provider(self) -> None:
        with patch.dict(
            os.environ,
            {"ANALYST_LLM_PROVIDER": "doubao-1.5-pro", "ARK_API_KEY": "test-key"},
        ):
            body = self.client.get("/api/meta").json()
        self.assertTrue(body["llm"]["enabled"])
        self.assertEqual(body["llm"]["provider"], "doubao-1.5-pro")
        self.assertEqual(body["llm"]["model"], "doubao-1.5-pro-32k-250115")

    def test_meta_reports_ollama_as_enabled_without_a_real_key(self) -> None:
        with patch.dict(os.environ, {"ANALYST_LLM_PROVIDER": "ollama"}):
            body = self.client.get("/api/meta").json()
        self.assertTrue(body["llm"]["enabled"])
        self.assertEqual(body["llm"]["provider"], "ollama")
        self.assertEqual(body["llm"]["model"], "qwen2.5-coder:14b-instruct-q4_K_M")

    def test_analysis_endpoint_injects_summary_when_enabled(self) -> None:
        with patch.dict(
            os.environ,
            {"ANALYST_LLM_PROVIDER": "doubao-1.5-pro", "ARK_API_KEY": "test-key"},
        ), patch.object(
            analysis,
            "generate_narrative",
            lambda config, evidence: "模型补充：指标较基线抬升，需复核样本量。",
        ):
            response = self.client.post("/api/analysis", json=_TREND_REQUEST)
        self.assertEqual(response.status_code, 200)
        body = response.json()
        self.assertTrue(body["ai_summary"])
        self.assertTrue(body["llm"]["enabled"])
        self.assertIn(LLM_SUMMARY_HEADING, body["markdown"])
        saved = self.client.get(f"/api/reports/{body['report']['id']}").json()
        self.assertIn(LLM_SUMMARY_HEADING, saved["content"])

    def test_analysis_endpoint_is_deterministic_without_provider(self) -> None:
        response = self.client.post("/api/analysis", json=_TREND_REQUEST)
        self.assertEqual(response.status_code, 200)
        body = response.json()
        self.assertFalse(body["ai_summary"])
        self.assertFalse(body["llm"]["enabled"])
        self.assertNotIn(LLM_SUMMARY_HEADING, body["markdown"])

    def test_chat_reports_slot_provenance(self) -> None:
        response = self.client.post(
            "/api/chat",
            json={
                "message": "近 6 个月 MOB12-90+ 金额率的趋势",
                "session_id": "api-llm",
            },
        )
        self.assertEqual(response.status_code, 200)
        body = response.json()
        self.assertEqual(body["status"], "completed")
        self.assertEqual(body["slot_source"], "regex")
        self.assertFalse(body["ai_summary"])
        self.assertFalse(body["llm"]["enabled"])


if __name__ == "__main__":
    unittest.main()


