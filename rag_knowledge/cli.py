import argparse
from pathlib import Path

from rag_knowledge.document_loader import load_markdown_documents
from rag_knowledge.qa import answer_question
from rag_knowledge.vector_store import LocalVectorStore

PACKAGE_DIR = Path(__file__).resolve().parent
DEFAULT_DOCUMENTS = PACKAGE_DIR / "documents"
DEFAULT_STORE = PACKAGE_DIR / "chroma_db"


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
        count = store.upsert_chunks(chunks)
        print(f"已导入 {count} 个文档片段（{len({chunk.document_id for chunk in chunks})} 份文档）。")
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
