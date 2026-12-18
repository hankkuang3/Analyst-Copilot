"""Tests for incremental archived-report ingest and metadata-filtered retrieval."""

from __future__ import annotations

import json
import os
import tempfile
import unittest
from pathlib import Path

from rag_knowledge.document_loader import load_markdown_documents
from rag_knowledge.qa import retrieve_chunks
from rag_knowledge.report_loader import (
    ingest_report_chunks,
    load_report_documents,
)
from rag_knowledge.vector_store import LocalVectorStore

PACKAGE_DIR = Path(__file__).resolve().parents[1]


def _write_report(
    directory: Path,
    report_id: str,
    *,
    scenario: str,
    as_of: str,
    body: str,
    metrics: list[str] | None = None,
    origin: str = "analysis",
) -> None:
    record = {
        "id": report_id,
        "title": f"报告 {report_id}",
        "scenario": scenario,
        "as_of": as_of,
        "filters": {},
        "created_at": "2026-02-01T00:00:00+00:00",
        "report_path": str(directory / f"{report_id}.md"),
        "metadata": {"metrics": metrics or [], "origin": origin},
    }
    (directory / f"{report_id}.md").write_text(body, encoding="utf-8")
    (directory / f"{report_id}.json").write_text(
        json.dumps(record, ensure_ascii=False), encoding="utf-8"
    )


class ReportIngestTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.report_dir = self.root / "reports"
        self.report_dir.mkdir()
        self.store_dir = self.root / "chroma"
        self.store_dir.mkdir()
        _write_report(
            self.report_dir,
            "cockpit_trend_1",
            scenario="trend",
            as_of="2026-02",
            body="# 放款成功率趋势\n\n放款成功率在 2026-02 出现下滑。",
            metrics=["order_disburse_rate"],
        )
        _write_report(
            self.report_dir,
            "cockpit_backtest_1",
            scenario="backtest",
            as_of="2026-02",
            body="# 放款成功率回测\n\n放款成功率阈值回测结论。",
            metrics=["order_disburse_rate"],
        )
        _write_report(
            self.report_dir,
            "cockpit_recompute_1",
            scenario="trend",
            as_of="2026-02",
            body="# 放款成功率重算\n\n放款成功率 QA 重算结论。",
            metrics=["order_disburse_rate"],
            origin="qa_recompute",
        )

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_load_skips_qa_recompute_and_carries_metadata(self) -> None:
        chunks = load_report_documents(self.report_dir)
        report_ids = {chunk.report_id for chunk in chunks}
        self.assertEqual(report_ids, {"cockpit_trend_1", "cockpit_backtest_1"})
        sample = next(chunk for chunk in chunks if chunk.report_id == "cockpit_trend_1")
        self.assertEqual(sample.scenario, "trend")
        self.assertEqual(sample.effective_date, "2026-02")
        self.assertEqual(sample.metrics, "order_disburse_rate")
        self.assertGreater(sample.source_mtime, 0)
        metadata = sample.metadata()
        self.assertEqual(metadata["metrics"], "order_disburse_rate")
        self.assertEqual(metadata["kind"], "report")


    def test_incremental_ingest_skips_unchanged_reports(self) -> None:
        store = LocalVectorStore(self.store_dir)
        first = ingest_report_chunks(store, self.report_dir)
        self.assertEqual(first["reports"], 2)
        self.assertEqual(first["skipped_reports"], 0)
        self.assertGreater(first["chunks"], 0)

        second = ingest_report_chunks(store, self.report_dir)
        self.assertEqual(second["reports"], 0)
        self.assertEqual(second["chunks"], 0)
        self.assertEqual(second["skipped_reports"], 2)

        full = ingest_report_chunks(store, self.report_dir, full=True)
        self.assertEqual(full["reports"], 2)
        self.assertEqual(full["skipped_reports"], 0)

    def test_changed_report_is_reingested(self) -> None:
        store = LocalVectorStore(self.store_dir)
        ingest_report_chunks(store, self.report_dir)
        target = self.report_dir / "cockpit_trend_1.md"
        target.write_text("# 放款成功率趋势\n\n放款成功率更新后的结论。", encoding="utf-8")
        future = target.stat().st_mtime + 60
        os.utime(target, (future, future))
        again = ingest_report_chunks(store, self.report_dir)
        self.assertEqual(again["reports"], 1)
        self.assertEqual(again["skipped_reports"], 1)
        versions = store.report_source_mtimes()
        self.assertEqual(versions["cockpit_trend_1"], int(future))

    def test_metadata_filter_restricts_reports_by_scenario(self) -> None:
        store = LocalVectorStore(self.store_dir)
        documents = load_markdown_documents(PACKAGE_DIR / "documents")
        store.upsert_chunks(documents + load_report_documents(self.report_dir))
        hits = retrieve_chunks(
            store,
            "放款成功率",
            top_k=8,
            include_reports=True,
            metadata_filter={"scenario": "trend"},
        )
        self.assertTrue(hits)
        for hit in hits:
            self.assertNotIn("cockpit_backtest_1", hit.source)
            if hit.source.startswith("report:"):
                self.assertIn("cockpit_trend_1", hit.source)

    def test_metric_filter_matches_comma_separated_metrics(self) -> None:
        _write_report(
            self.report_dir,
            "cockpit_multi_1",
            scenario="trend",
            as_of="2026-01",
            body="# 放款成功率 放款成功率\n\n放款成功率多指标报告。",
            metrics=["order_pass_rate", "order_disburse_rate"],
        )
        store = LocalVectorStore(self.store_dir)
        store.upsert_chunks(load_report_documents(self.report_dir))
        hits = retrieve_chunks(
            store,
            "放款成功率",
            top_k=8,
            include_reports=True,
            metadata_filter={"metric": "order_pass_rate"},
        )
        self.assertTrue(hits)
        self.assertTrue(all(hit.source == "report:cockpit_multi_1" for hit in hits))


if __name__ == "__main__":
    unittest.main()

