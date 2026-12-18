"""Tests for hybrid (BM25 + semantic RRF) retrieval and grounded answer generation.

All semantic/LLM paths are stubbed so the suite stays deterministic and offline.
"""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from analyst_copilot.config import LLMConfig
from analyst_copilot.cockpit.knowledge import structured_context
from rag_knowledge import embeddings, qa
from rag_knowledge.document_loader import load_markdown_documents
from rag_knowledge.qa import RetrievedChunk, generate_answer, retrieve_chunks
from rag_knowledge.report_loader import load_report_documents
from rag_knowledge.vector_store import LocalVectorStore

PROJECT_DIR = Path(__file__).resolve().parents[2]
DOCUMENTS_DIR = PROJECT_DIR / "rag_knowledge" / "documents"


def _meta(source: str, title: str = "样例文档") -> dict[str, str]:
    return {
        "title": title,
        "source": source,
        "version": "1.0",
        "effective_date": "",
    }


class _FakeStore:
    """Minimal store stub exposing only what ``retrieve_chunks`` consumes."""

    def __init__(self, candidates, semantic_hits):
        self._candidates = candidates
        self._semantic_hits = semantic_hits
        self.semantic_calls: list[tuple[str, int, float]] = []

    def all_active(self):
        return self._candidates

    def semantic_search(self, question, *, top_k=8, min_similarity=0.0, kinds=None):  # noqa: ARG002
        self.semantic_calls.append((question, top_k, min_similarity))
        return [hit for hit in self._semantic_hits if hit[2] >= min_similarity]


class _FakeResponse:
    def __init__(self, payload):
        self._payload = payload

    def read(self) -> bytes:
        return json.dumps(self._payload).encode("utf-8")

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


class HybridRetrievalTests(unittest.TestCase):
    def test_semantic_hit_enters_without_lexical_overlap(self) -> None:
        text = "放款成功率 = 放款笔数 / 审批通过笔数"
        meta = _meta("business_glossary.md")
        store = _FakeStore([(text, meta)], [(text, meta, 0.72)])

        matches = retrieve_chunks(store, "zzz", top_k=3)

        self.assertEqual(len(matches), 1)
        self.assertEqual(matches[0].source, "business_glossary.md")
        self.assertAlmostEqual(matches[0].score or 0.0, 0.72)
        self.assertEqual(store.semantic_calls[0][2], qa.SEMANTIC_MIN_SIMILARITY)

    def test_semantic_hit_below_threshold_is_gated_out(self) -> None:
        text = "催收沟通前需要核验身份"
        meta = _meta("demo_collections_sop.md")
        store = _FakeStore([(text, meta)], [(text, meta, 0.49)])

        self.assertEqual(retrieve_chunks(store, "你好", top_k=3), [])

    def test_bm25_and_semantic_hits_are_fused(self) -> None:
        lexical = ("放款笔数 审批通过笔数", _meta("a.md"))
        paraphrase = ("利率定价口径说明", _meta("b.md"))
        store = _FakeStore([lexical, paraphrase], [(paraphrase[0], paraphrase[1], 0.8)])

        matches = retrieve_chunks(store, "放款", top_k=2)
        sources = {match.source for match in matches}

        self.assertEqual(sources, {"a.md", "b.md"})

    def test_semantic_search_failure_degrades_to_bm25(self) -> None:
        text = "放款笔数 审批通过笔数"
        meta = _meta("a.md")
        store = _FakeStore([(text, meta)], [])

        def boom(*args, **kwargs):  # noqa: ARG001
            raise RuntimeError("embedding offline")

        store.semantic_search = boom  # type: ignore[method-assign]
        matches = retrieve_chunks(store, "放款", top_k=2)

        self.assertEqual([match.source for match in matches], ["a.md"])


class GenerateAnswerTests(unittest.TestCase):
    def _chunk(self) -> RetrievedChunk:
        return RetrievedChunk(
            text="放款笔数 / 审批通过笔数",
            title="术语表",
            source="business_glossary.md",
            version="1.0",
            effective_date="2026-12-17",
            distance=0.5,
            score=1.0,
        )

    def test_returns_none_when_llm_not_configured(self) -> None:
        config = LLMConfig(provider="none", api_key=None, model="", base_url="")
        self.assertIsNone(generate_answer("放款成功率怎么算", [self._chunk()], config=config))

    def test_sends_grounding_context_and_returns_model_answer(self) -> None:
        config = LLMConfig(
            provider="ollama",
            api_key="ollama",
            model="qwen2.5:14b-instruct",
            base_url="http://127.0.0.1:11434/v1/chat/completions",
        )
        captured: dict[str, str] = {}

        def fake_urlopen(request, timeout=0.0):  # noqa: ARG001
            captured["data"] = request.data.decode("utf-8")
            return _FakeResponse(
                {"choices": [{"message": {"content": "放款成功率 = 放款笔数 / 通过笔数 [1]。"}}]}
            )

        with patch.object(qa, "urlopen", side_effect=fake_urlopen):
            answer = generate_answer(
                "放款成功率怎么算",
                [self._chunk()],
                extra_context="结构化指标口径卡：放款成功率（order_disburse_rate）",
                config=config,
            )

        self.assertIsNotNone(answer)
        self.assertIn("放款笔数", answer or "")
        payload = json.loads(captured["data"])
        user_content = payload["messages"][1]["content"]
        self.assertIn("business_glossary.md", user_content)
        self.assertIn("结构化指标口径卡", user_content)
        self.assertIn("放款成功率怎么算", user_content)


class EmbeddingFallbackTests(unittest.TestCase):
    def test_semantic_embedding_unavailable_degrades(self) -> None:
        with patch.object(embeddings, "urlopen", side_effect=OSError("offline")):
            self.assertIsNone(embeddings.embed_semantic(["hi"], model="bge-m3"))
            with self.assertRaises(RuntimeError):
                embeddings.embed_texts_for_model(["hi"], "bge-m3")

    def test_hash_store_has_no_semantic_hits(self) -> None:
        chunks = load_markdown_documents(DOCUMENTS_DIR)
        with tempfile.TemporaryDirectory() as temp_dir:
            store = LocalVectorStore(Path(temp_dir))
            store.upsert_chunks(chunks)

            self.assertEqual(store.embedding_model, "hash")
            self.assertEqual(store.semantic_search("放款成功率"), [])


class ReportLoaderTests(unittest.TestCase):
    def test_builds_chunks_from_markdown_and_sidecar(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            directory = Path(temp_dir)
            (directory / "cockpit_x.md").write_text("# 报告标题\n\n正文内容", encoding="utf-8")
            (directory / "cockpit_x.json").write_text(
                json.dumps(
                    {
                        "id": "cockpit_x",
                        "title": "FPD 趋势报告",
                        "scenario": "trend",
                        "as_of": "2026-11",
                    },
                    ensure_ascii=False,
                ),
                encoding="utf-8",
            )
            chunks = load_report_documents(directory)

        self.assertTrue(chunks)
        first = chunks[0]
        self.assertEqual(first.document_id, "report:cockpit_x")
        self.assertEqual(first.source, "report:cockpit_x")
        self.assertEqual(first.kind, "report")
        self.assertEqual(first.title, "FPD 趋势报告")
        self.assertEqual(first.scenario, "trend")
        self.assertEqual(first.effective_date, "2026-11")
        self.assertIn("正文内容", first.text)

    def test_falls_back_to_heading_without_sidecar(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            directory = Path(temp_dir)
            (directory / "legacy_report.md").write_text(
                "# 旧版报告\n\n旧内容", encoding="utf-8"
            )
            chunks = load_report_documents(directory)

        self.assertTrue(chunks)
        self.assertEqual(chunks[0].report_id, "legacy_report")
        self.assertEqual(chunks[0].title, "旧版报告")

    def test_missing_directory_returns_empty(self) -> None:
        self.assertEqual(load_report_documents(Path("/nonexistent/reports")), [])


class StructuredContextTests(unittest.TestCase):
    def test_renders_metric_card_fields(self) -> None:
        text = structured_context(
            {
                "kind": "metric",
                "title": "放款成功率",
                "code": "order_disburse_rate",
                "description": "放款笔数 / 审批通过笔数",
                "formula": "safe_ratio(disburse_cnt, pass_cnt)",
                "tables": ["fact_application"],
                "sql": "SELECT 1",
            }
        )
        self.assertIn("order_disburse_rate", text)
        self.assertIn("fact_application", text)
        self.assertIn("放款笔数", text)
        self.assertEqual(structured_context(None), "")


if __name__ == "__main__":
    unittest.main()
