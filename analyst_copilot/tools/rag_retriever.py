from pathlib import Path

from rag_knowledge.qa import RetrievedChunk, retrieve_chunks
from rag_knowledge.vector_store import LocalVectorStore

from analyst_copilot.tool_audit import audited_tool

RAG_STORE_PATH = Path(__file__).resolve().parents[2] / "rag_knowledge" / "chroma_db"
COLLECTION_NAME = "fictional_risk_knowledge"


@audited_tool("rag_retriever.retrieve_documents")
def retrieve_documents(
    query: str,
    top_k: int = 4,
    *,
    include_reports: bool = False,
    metadata_filter: dict[str, str] | None = None,
) -> list[RetrievedChunk]:
    """Retrieve active document chunks from the existing local RAG knowledge base.

    Args:
        query: Natural-language query about fictional risk indicators or SOPs.
        top_k: Maximum number of chunks to return.
        include_reports: When true, archived historical reports are searched too
            (knowledge-search path); analysis citations stay on curated docs.
        metadata_filter: Optional sidecar-metadata filter for report chunks
            (``scenario`` / ``effective_date`` / ``report_id`` / ``metric``).

    Returns:
        The retriever's matching chunks in retrieval order, including their
        original text, metadata, and distance. Conflicting definitions are
        returned as-is; this function does not reconcile or select a winner.

    Business boundary:
        Uses the existing ``rag_knowledge/chroma_db`` collection only. It does
        not create another vector database or alter stored documents.
    """
    if not query.strip():
        raise ValueError("RAG query must not be empty")
    if top_k <= 0:
        raise ValueError("top_k must be greater than zero")
    if not RAG_STORE_PATH.is_dir():
        raise FileNotFoundError(
            f"Existing RAG store not found at {RAG_STORE_PATH}; initialize rag_knowledge first"
        )

    store = LocalVectorStore(RAG_STORE_PATH, collection_name=COLLECTION_NAME)
    extra = {"metadata_filter": metadata_filter} if metadata_filter else {}
    if include_reports:
        # Lazily index only new/changed archived reports so history search sees
        # the latest conclusions without a separate ingest step. Best-effort:
        # an ingest failure must never break knowledge search. Only the default
        # archive directory is auto-tracked; an explicit COCKPIT_REPORT_DIR
        # override (tests, alternate archives) is managed by the CLI ingest.
        try:
            import os

            if not os.environ.get("COCKPIT_REPORT_DIR"):
                from analyst_copilot.cockpit.reports import report_dir
                from rag_knowledge.report_loader import ingest_report_chunks

                ingest_report_chunks(store, report_dir())
        except Exception:  # noqa: BLE001 - degrade to searching what is indexed
            pass
        return retrieve_chunks(
            store, query, top_k=top_k, include_reports=True, **extra
        )
    return retrieve_chunks(store, query, top_k=top_k, **extra)
