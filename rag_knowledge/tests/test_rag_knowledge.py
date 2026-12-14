from pathlib import Path
import tempfile
import unittest

from rag_knowledge.document_loader import load_markdown_documents
from rag_knowledge.qa import answer_question, retrieve_chunks
from rag_knowledge.vector_store import LocalVectorStore


PACKAGE_DIR = Path(__file__).resolve().parents[1]


class RAGKnowledgeTests(unittest.TestCase):
    def test_demo_documents_load_with_version_and_status(self) -> None:
        chunks = load_markdown_documents(PACKAGE_DIR / "documents")

        self.assertGreaterEqual(len(chunks), 2)
        self.assertTrue(all(chunk.status == "active" for chunk in chunks))
        self.assertTrue(all(chunk.version == "1.0" for chunk in chunks))
        self.assertTrue(any("ODR-7" in chunk.text for chunk in chunks))

    def test_query_returns_grounded_answer_with_source_citation(self) -> None:
        chunks = load_markdown_documents(PACKAGE_DIR / "documents")
        with tempfile.TemporaryDirectory() as temp_dir:
            store = LocalVectorStore(Path(temp_dir))
            store.upsert_chunks(chunks)

            answer = answer_question(store, "ODR-7 怎么计算？")

        self.assertIn("ODR-7", answer)
        self.assertIn("demo_metric_dictionary.md", answer)

    def test_inactive_documents_are_not_retrieved(self) -> None:
        chunks = load_markdown_documents(PACKAGE_DIR / "documents")
        inactive = chunks[0]
        from dataclasses import replace

        chunks[0] = replace(
            inactive,
            document_id="inactive-copy",
            chunk_id="inactive-copy:1.0:0",
            title="失效版本测试文档",
            status="inactive",
            text="完全虚构的催收身份核验测试内容。",
        )
        with tempfile.TemporaryDirectory() as temp_dir:
            store = LocalVectorStore(Path(temp_dir))
            store.upsert_chunks(chunks)

            answer = answer_question(store, "ODR-7 怎么计算？")

        self.assertNotIn("失效版本测试文档", answer)

    def test_irrelevant_query_is_gated_out(self) -> None:
        chunks = load_markdown_documents(PACKAGE_DIR / "documents")
        with tempfile.TemporaryDirectory() as temp_dir:
            store = LocalVectorStore(Path(temp_dir))
            store.upsert_chunks(chunks)

            self.assertEqual(retrieve_chunks(store, "你好"), [])

    def test_relevant_query_ranks_matching_document_first(self) -> None:
        chunks = load_markdown_documents(PACKAGE_DIR / "documents")
        with tempfile.TemporaryDirectory() as temp_dir:
            store = LocalVectorStore(Path(temp_dir))
            store.upsert_chunks(chunks)

            matches = retrieve_chunks(store, "FPD-30 首期逾期率", top_k=4)

        self.assertGreaterEqual(len(matches), 1)
        self.assertEqual(matches[0].source, "demo_metric_dictionary.md")
        self.assertIsNotNone(matches[0].score)
        self.assertGreater(matches[0].score or 0.0, 0.0)
        scores = [match.score or 0.0 for match in matches]
        self.assertEqual(scores, sorted(scores, reverse=True))

    def test_bucket_code_query_matches_bucket_definition(self) -> None:
        chunks = load_markdown_documents(PACKAGE_DIR / "documents")
        with tempfile.TemporaryDirectory() as temp_dir:
            store = LocalVectorStore(Path(temp_dir))
            store.upsert_chunks(chunks)

            matches = retrieve_chunks(store, "fpd-30+", top_k=1)

        self.assertEqual(len(matches), 1)
        self.assertIn("FPD 30+", matches[0].text)
        self.assertEqual(matches[0].source, "cockpit_overview_caliber.md")


if __name__ == "__main__":
    unittest.main()
