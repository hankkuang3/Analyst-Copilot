from pathlib import Path

from rag_knowledge.qa import RetrievedChunk, retrieve_chunks
from rag_knowledge.vector_store import LocalVectorStore

RAG_STORE_PATH = Path(__file__).resolve().parents[2] / "rag_knowledge" / "chroma_db"
COLLECTION_NAME = "fictional_risk_knowledge"


def retrieve_knowledge(question: str, top_k: int = 4) -> list[RetrievedChunk]:
    # Reuse the existing rag_knowledge persistent store and retriever; never create a second index.
    if not RAG_STORE_PATH.is_dir():
        raise FileNotFoundError(
            f"Existing RAG store not found at {RAG_STORE_PATH}; initialize rag_knowledge first"
        )
    store = LocalVectorStore(RAG_STORE_PATH, collection_name=COLLECTION_NAME)
    return retrieve_chunks(store, question, top_k=top_k)
