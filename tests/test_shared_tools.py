from unittest.mock import patch

import pandas as pd
import pytest

from analyst_copilot.mcp_tools.duckdb_tool import DemoReadOnlyDatabase
from analyst_copilot.tools import duckdb_query, rag_retriever, report_renderer
from rag_knowledge.qa import RetrievedChunk


def test_report_renderer_formats_supplied_results_and_preserves_conflicts() -> None:
    sources = [
        "- 指标字典 v1：模拟 M1 定义甲",
        "- 监控说明 v2：模拟 M1 定义乙",
    ]

    report = report_renderer.render_risk_report(
        task="  贷中分析\n M1 变化 ",
        summary="仅供复核的分析摘要。",
        metric_lines=["- PSI：0.123", "- KS：0.456"],
        knowledge_sources=sources,
        sql_queries=["SELECT COUNT(*) FROM account_performance"],
        aggregate_row_count=2,
    )

    assert "# 风控分析报告：贷中分析  M1 变化" in report
    assert report.count(report_renderer.REPORT_WARNING) == 2
    assert all(source in report for source in sources)
    assert "PSI：0.123" in report
    assert "```sql\nSELECT COUNT(*) FROM account_performance\n```" in report
    assert "模拟数据记录数：2 个聚合结果行。" in report


def test_report_renderer_formats_monitoring_brief_without_calculating() -> None:
    report = report_renderer.render_monitor_brief(
        previous_period="2026-10",
        current_period="2026-11",
        alert_lines=["- m1_bad_rate：均值 0.1 -> 0.2，变化 +0.1。"],
        finding_lines=["- digital：模拟观察结果。"],
        hypotheses=["渠道样本变化可能相关，待验证。"],
        review_items=["人工核对分母和观察窗口。"],
    )

    assert report.startswith("# 风控监控异动简报\n")
    assert "2026-10 -> 2026-11" in report
    assert "- m1_bad_rate：均值 0.1 -> 0.2，变化 +0.1。" in report
    assert "- digital：模拟观察结果。" in report
    assert "- 渠道样本变化可能相关，待验证。" in report
    assert "- 人工核对分母和观察窗口。" in report
    assert report.count(report_renderer.REPORT_WARNING) == 2


def test_rag_retriever_returns_chunks_and_does_not_arbitrate_conflicting_text() -> None:
    chunks = [
        RetrievedChunk(
            text="模拟 M1 指标口径：定义甲。",
            title="模拟指标字典",
            source="metric-v1.md",
            version="1.0",
            effective_date="2026-01-01",
            distance=0.1,
        ),
        RetrievedChunk(
            text="模拟 M1 指标口径：定义乙。",
            title="模拟监控说明",
            source="monitoring-v2.md",
            version="2.0",
            effective_date="2026-02-01",
            distance=0.2,
        ),
    ]
    with (
        patch("analyst_copilot.tools.rag_retriever.RAG_STORE_PATH") as store_path,
        patch.object(rag_retriever, "LocalVectorStore") as store_factory,
        patch.object(rag_retriever, "retrieve_chunks", return_value=chunks) as retriever,
    ):
        store_path.is_dir.return_value = True
        result = rag_retriever.retrieve_documents("模拟 M1 定义冲突", top_k=2)

    assert result == chunks
    assert [chunk.text for chunk in result] == [
        "模拟 M1 指标口径：定义甲。",
        "模拟 M1 指标口径：定义乙。",
    ]
    retriever.assert_called_once_with(store_factory.return_value, "模拟 M1 定义冲突", top_k=2)


@pytest.mark.parametrize(
    "query",
    [
        "DELETE FROM account_performance",
        "UPDATE account_performance SET m1_bad = 0",
        "ALTER TABLE account_performance ADD COLUMN unsafe INTEGER",
        "DROP TABLE account_performance",
        "SELECT * FROM read_csv_auto('/etc/passwd')",
        "SELECT * FROM unapproved_table",
        "SELECT 1; DROP TABLE account_performance",
    ],
)
def test_duckdb_query_rejects_mutation_and_unapproved_sources(query: str) -> None:
    database = DemoReadOnlyDatabase()
    try:
        with pytest.raises(ValueError):
            duckdb_query.execute_query(query, database)
        assert database.connection.execute(
            "SELECT COUNT(*) FROM account_performance"
        ).fetchone()[0] == 900
    finally:
        database.close()


def test_duckdb_query_returns_dataframe_with_ordered_columns() -> None:
    database = DemoReadOnlyDatabase()
    try:
        result = duckdb_query.execute_query(
            "SELECT period, COUNT(*) AS account_count "
            "FROM account_performance GROUP BY period ORDER BY period",
            database,
        )
    finally:
        database.close()

    assert isinstance(result, pd.DataFrame)
    assert result.columns.tolist() == ["period", "account_count"]
    assert result.to_dict(orient="records") == [
        {"period": "2026-09", "account_count": 300},
        {"period": "2026-10", "account_count": 300},
        {"period": "2026-11", "account_count": 300},
    ]


def test_duckdb_query_creates_and_closes_its_owned_database() -> None:
    with patch.object(duckdb_query, "DemoReadOnlyDatabase", create=True) as db_factory:
        instance = db_factory.return_value
        instance.execute_select.return_value = (["value"], [(1,)])

        result = duckdb_query.execute_query("SELECT 1 FROM account_performance")

    assert result.to_dict(orient="records") == [{"value": 1}]
    instance.execute_select.assert_called_once()
    instance.close.assert_called_once_with()
