import argparse
import os
from pathlib import Path

from rag_knowledge.document_loader import load_markdown_documents
from rag_knowledge.embeddings import (
    DEFAULT_SEMANTIC_MODEL,
    HASH_EMBEDDING_MODEL,
    embed_semantic,
)
from rag_knowledge.qa import answer_question
from rag_knowledge.report_loader import ingest_report_chunks
from rag_knowledge.vector_store import LocalVectorStore

PACKAGE_DIR = Path(__file__).resolve().parent
DEFAULT_DOCUMENTS = PACKAGE_DIR / "documents"
DEFAULT_REPORTS = PACKAGE_DIR.parent / "analyst_copilot" / "reports" / "cockpit"
DEFAULT_STORE = PACKAGE_DIR / "chroma_db"


def _resolve_embedding(value: str) -> str:
    """Pick the embedding model: explicit flag > env > bge-m3 if reachable > hash."""

    candidate = (value or "").strip()
    if candidate and candidate != "auto":
        return candidate
    configured = (os.getenv("RAG_EMBEDDING_MODEL") or "").strip()
    if configured:
        return configured
    if embed_semantic(["ping"], model=DEFAULT_SEMANTIC_MODEL, timeout=5.0) is not None:
        return DEFAULT_SEMANTIC_MODEL
    return HASH_EMBEDDING_MODEL


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="本地虚构新加坡信用卡风控 RAG 知识库原型"
    )
    parser.add_argument("--store", type=Path, default=DEFAULT_STORE, help="Chroma 持久化目录")
    commands = parser.add_subparsers(dest="command", required=True)

    ingest = commands.add_parser("ingest", help="批量加载 Markdown 并写入 Chroma")
    ingest.add_argument("--docs", type=Path, default=DEFAULT_DOCUMENTS, help="Markdown 文档目录")
    ingest.add_argument("--chunk-size", type=int, default=1000)
    ingest.add_argument("--overlap", type=int, default=120)
    ingest.add_argument(
        "--embedding",
        default="auto",
        help="嵌入模型：auto（默认，优先 bge-m3）| hash | 其他 Ollama 模型名",
    )

    reports = commands.add_parser(
        "ingest-reports", help="把历史驾驶舱报告（Markdown + JSON 侧车）写入 Chroma"
    )
    reports.add_argument(
        "--reports", type=Path, default=DEFAULT_REPORTS, help="报告目录（*.md 与 *.json）"
    )
    reports.add_argument("--chunk-size", type=int, default=1000)
    reports.add_argument("--overlap", type=int, default=120)
    reports.add_argument(
        "--embedding",
        default="auto",
        help="嵌入模型：auto（默认，优先 bge-m3）| hash | 其他 Ollama 模型名",
    )
    reports.add_argument(
        "--full",
        action="store_true",
        help="忽略增量判断，重建全部报告片段（默认只导入新增/变更的报告）",
    )

    ask = commands.add_parser("ask", help="提问；不提供问题时进入交互模式")
    ask.add_argument("question", nargs="?")
    ask.add_argument("--top-k", type=int, default=4)
    return parser


def main() -> None:
    args = _build_parser().parse_args()
    store = LocalVectorStore(args.store)

    if args.command == "ingest":
        chunks = load_markdown_documents(
            args.docs,
            chunk_size=args.chunk_size,
            overlap=args.overlap,
        )
        model = _resolve_embedding(args.embedding)
        count = store.upsert_chunks(
            chunks, embedding_model=model, allow_model_switch=True
        )
        print(
            f"已导入 {count} 个文档片段（{len({chunk.document_id for chunk in chunks})} 份文档）；"
            f"嵌入模型={model}。"
        )
        return

    if args.command == "ingest-reports":
        # Incremental by default: unchanged reports keep their vectors instead of
        # being re-embedded on every ingest (new/changed reports enter lazily).
        model = _resolve_embedding(args.embedding)
        result = ingest_report_chunks(
            store,
            args.reports,
            chunk_size=args.chunk_size,
            overlap=args.overlap,
            embedding_model=model,
            full=args.full,
        )
        if not result["reports"] and not result["skipped_reports"]:
            print(f"未在 {args.reports} 找到可导入的报告。")
            return
        print(
            f"已导入 {result['chunks']} 个报告片段（{result['reports']} 份报告）；"
            f"跳过未变更 {result['skipped_reports']} 份；嵌入模型={model}。"
        )
        return

    if args.question:
        print(answer_question(store, args.question, top_k=args.top_k))
        return

    print("进入交互问答，输入 exit 或 quit 退出。")
    while True:
        try:
            question = input("问题> ").strip()
        except EOFError:
            print()
            return
        if question.lower() in {"exit", "quit"}:
            return
        if question:
            print(answer_question(store, question, top_k=args.top_k))


if __name__ == "__main__":
    main()
