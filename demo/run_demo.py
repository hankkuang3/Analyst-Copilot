from pathlib import Path
from uuid import uuid4

from rag_knowledge.cli import DEFAULT_DOCUMENTS, DEFAULT_STORE
from rag_knowledge.document_loader import load_markdown_documents
from rag_knowledge.vector_store import LocalVectorStore

from analyst_copilot.orchestrator import DispatchResult, Orchestrator

PROJECT_ROOT = Path(__file__).resolve().parents[1]
OUTPUT_DIR = Path(__file__).resolve().parent / "outputs"
M1_DEFINITION = "M1 定义：模拟观察期间 M1 逾期账户数除以该期间观察账户数。"


def _seed_knowledge_base() -> None:
    """Load only the repository's fictional Markdown into the existing Chroma store."""
    chunks = load_markdown_documents(DEFAULT_DOCUMENTS)
    store = LocalVectorStore(DEFAULT_STORE)
    count = store.upsert_chunks(chunks)
    print(f"知识库已就绪：{count} 个虚构文档片段，索引位置 {DEFAULT_STORE}")


def _answer_if_needed(
    orchestrator: Orchestrator,
    result: DispatchResult,
    session_id: str,
) -> DispatchResult:
    if result.status == "needs_clarification":
        print(f"HITL 追问：{result.message}")
        result = orchestrator.handle(M1_DEFINITION, session_id=session_id)
    if result.status != "completed":
        raise RuntimeError(f"演示未能完成：{result.status}: {result.message}")
    return result


def _save_report(filename: str, report: str | None) -> Path:
    if not report:
        raise RuntimeError(f"没有生成报告：{filename}")
    OUTPUT_DIR.mkdir(parents=True, exist_ok=True)
    path = OUTPUT_DIR / filename
    path.write_text(report.rstrip() + "\n", encoding="utf-8")
    return path


def _run_topic_demo(
    orchestrator: Orchestrator,
    *,
    request: str,
    mode: str,
    output_name: str,
) -> Path:
    session_id = str(uuid4())
    result = orchestrator.handle(request, session_id=session_id, mode=mode)
    result = _answer_if_needed(orchestrator, result, session_id)
    return _save_report(output_name, result.report)


def _run_monitor_demo(orchestrator: Orchestrator) -> Path:
    session_id = str(uuid4())
    result = orchestrator.handle(
        "使用模拟数据监控近期 M1 指标异动",
        session_id=session_id,
        mode="monitor",
    )
    result = _answer_if_needed(orchestrator, result, session_id)
    return _save_report("monitor_report.md", result.report)


def main() -> None:
    _seed_knowledge_base()
    orchestrator = Orchestrator()
    reports = [
        _run_topic_demo(
            orchestrator,
            request="case1",
            mode="topic",
            output_name="m1_topic_report.md",
        ),
        _run_topic_demo(
            orchestrator,
            request="case2",
            mode="topic",
            output_name="strategy_backtest_report.md",
        ),
        _run_monitor_demo(orchestrator),
    ]
    for report in reports:
        print(f"样例报告已更新：{report.relative_to(PROJECT_ROOT)}")


if __name__ == "__main__":
    main()
