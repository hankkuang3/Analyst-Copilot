from pathlib import Path

import chromadb

from rag_knowledge.document_loader import DocumentChunk
from rag_knowledge.embeddings import embed_text, embed_texts


class LocalVectorStore:
    def __init__(
        self,
        persist_directory: Path,
        collection_name: str = "fictional_risk_knowledge",
    ) -> None:
        self.client = chromadb.PersistentClient(path=str(persist_directory))
        self.collection = self.client.get_or_create_collection(
            name=collection_name,
            metadata={"hnsw:space": "cosine"},
        )

    def upsert_chunks(self, chunks: list[DocumentChunk]) -> int:
        if not chunks:
            return 0

        document_ids = sorted({chunk.document_id for chunk in chunks})
        for document_id in document_ids:
            self.collection.delete(where={"document_id": document_id})

        self.collection.add(
            ids=[chunk.chunk_id for chunk in chunks],
            documents=[chunk.text for chunk in chunks],
            metadatas=[chunk.metadata() for chunk in chunks],
            embeddings=embed_texts([chunk.text for chunk in chunks]),
        )
        return len(chunks)

    def search(self, question: str, top_k: int = 4) -> dict[str, list]:
        if top_k <= 0:
            raise ValueError("top_k must be greater than zero")
        if self.collection.count() == 0:
            return {"documents": [[]], "metadatas": [[]], "distances": [[]]}

        return self.collection.query(
            query_embeddings=[embed_text(question)],
            n_results=min(top_k, self.collection.count()),
            where={"status": "active"},
            include=["documents", "metadatas", "distances"],
        )

    def all_active(self) -> list[tuple[str, dict]]:
        """Return every active chunk's ``(text, metadata)`` for lexical re-ranking.

        The hash-embedding cosine distance is not a reliable relevance signal, so
        the retriever ranks the full active set with BM25 instead of trusting the
        vector-search ordering.
        """

        if self.collection.count() == 0:
            return []
        result = self.collection.get(
            where={"status": "active"},
            include=["documents", "metadatas"],
        )
        documents = result.get("documents") or []
        metadatas = result.get("metadatas") or []
        return [
            (str(document), dict(metadata or {}))
            for document, metadata in zip(documents, metadatas, strict=False)
        ]

