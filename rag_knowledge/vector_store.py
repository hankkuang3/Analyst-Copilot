from pathlib import Path
from typing import Sequence

import chromadb

from rag_knowledge.document_loader import DocumentChunk
from rag_knowledge.embeddings import (
    HASH_EMBEDDING_MODEL,
    embed_semantic,
    embed_text,
    embed_texts_for_model,
    embedding_model_from_env,
)

_BASE_METADATA = {"hnsw:space": "cosine"}


class LocalVectorStore:
    def __init__(
        self,
        persist_directory: Path,
        collection_name: str = "fictional_risk_knowledge",
    ) -> None:
        self.client = chromadb.PersistentClient(path=str(persist_directory))
        self._name = collection_name
        self.collection = self.client.get_or_create_collection(
            name=collection_name,
            metadata=dict(_BASE_METADATA),
        )

    @property
    def embedding_model(self) -> str:
        """Embedding model recorded on the collection ("hash" when unset)."""

        metadata = self.collection.metadata or {}
        return str(metadata.get("embedding_model") or HASH_EMBEDDING_MODEL)

    def _ensure_embedding_model(self, model: str, *, allow_switch: bool = False) -> None:
        if self.embedding_model == model:
            return
        if not allow_switch and self.collection.count() > 0:
            # Never destroy an existing index implicitly (a lazy/incremental
            # upsert must not wipe curated documents by switching model).
            raise ValueError(
                f"嵌入模型不一致：现有集合为 {self.embedding_model!r}，请求 {model!r}；"
                "请显式运行 `python -m rag_knowledge.cli ingest --embedding <model>` 重建索引"
            )
        # Vectors from different embedding models live in incompatible spaces
        # (dimension and geometry), so switching model rebuilds the collection
        # instead of mixing spaces. The corpus is small and re-ingest is cheap.
        try:
            self.client.delete_collection(self._name)
        except Exception:  # noqa: BLE001 - collection may already be absent
            pass
        self.collection = self.client.create_collection(
            name=self._name,
            metadata={**_BASE_METADATA, "embedding_model": model},
        )

    def upsert_chunks(
        self,
        chunks: list[DocumentChunk],
        embedding_model: str | None = None,
        *,
        allow_model_switch: bool = False,
    ) -> int:
        if not chunks:
            return 0
        model = (embedding_model or embedding_model_from_env()).strip() or HASH_EMBEDDING_MODEL
        self._ensure_embedding_model(model, allow_switch=allow_model_switch)

        document_ids = sorted({chunk.document_id for chunk in chunks})
        for document_id in document_ids:
            self.collection.delete(where={"document_id": document_id})

        texts = [chunk.text for chunk in chunks]
        self.collection.add(
            ids=[chunk.chunk_id for chunk in chunks],
            documents=texts,
            metadatas=[chunk.metadata() for chunk in chunks],
            embeddings=embed_texts_for_model(texts, model),
        )
        return len(chunks)

    def semantic_search(
        self,
        question: str,
        *,
        top_k: int = 8,
        min_similarity: float = 0.0,
        kinds: Sequence[str] | None = None,
        filters: dict[str, str] | None = None,
    ) -> list[tuple[str, dict[str, str | int], float]]:
        """Return ``(text, metadata, cosine_similarity)`` for semantically close chunks.

        Returns an empty list for hash-embedded collections and whenever the
        embedding model/endpoint is unavailable, so callers fall back to BM25.
        ``kinds`` optionally restricts results to chunk kinds (e.g. ``("document",)``);
        ``filters`` adds exact-match metadata pre-filters (e.g. ``{"scenario": "trend"}``).
        """

        model = self.embedding_model
        if model == HASH_EMBEDDING_MODEL:
            return []
        count = self.collection.count()
        if count == 0:
            return []
        vectors = embed_semantic([question], model=model)
        if vectors is None:
            return []
        clauses: list[dict] = [{"status": "active"}]
        if kinds:
            clauses.append({"kind": {"$in": list(kinds)}})
        for key, value in (filters or {}).items():
            if value in (None, ""):
                continue
            clauses.append({str(key): {"$eq": value}})
        where: dict = clauses[0] if len(clauses) == 1 else {"$and": clauses}
        result = self.collection.query(
            query_embeddings=vectors,
            n_results=min(max(1, top_k), count),
            where=where,
            include=["documents", "metadatas", "distances"],
        )
        documents = (result.get("documents") or [[]])[0]
        metadatas = (result.get("metadatas") or [[]])[0]
        distances = (result.get("distances") or [[]])[0]
        hits: list[tuple[str, dict[str, str | int], float]] = []
        for document, metadata, distance in zip(documents, metadatas, distances):
            similarity = 1.0 - float(distance)
            if similarity >= min_similarity:
                hits.append((str(document), dict(metadata or {}), similarity))
        return hits

    def search(self, question: str, top_k: int = 4) -> dict[str, list]:
        if top_k <= 0:
            raise ValueError("top_k must be greater than zero")
        if self.collection.count() == 0:
            return {"documents": [[]], "metadatas": [[]], "distances": [[]]}
        model = self.embedding_model
        if model == HASH_EMBEDDING_MODEL:
            vectors = [embed_text(question)]
        else:
            vectors = embed_semantic([question], model=model)
            if vectors is None:
                return {"documents": [[]], "metadatas": [[]], "distances": [[]]}
        return self.collection.query(
            query_embeddings=vectors,
            n_results=min(top_k, self.collection.count()),
            where={"status": "active"},
            include=["documents", "metadatas", "distances"],
        )

    def report_source_mtimes(self) -> dict[str, int]:
        """Map archived report id to the source mtime stored with its chunks."""

        if self.collection.count() == 0:
            return {}
        try:
            result = self.collection.get(
                where={"kind": "report"},
                include=["metadatas"],
            )
        except Exception:  # noqa: BLE001 - incremental ingest degrades to full
            return {}
        metadatas = result.get("metadatas") or []
        versions: dict[str, int] = {}
        for metadata in metadatas:
            record = dict(metadata or {})
            report_id = str(record.get("report_id") or "")
            if not report_id:
                continue
            try:
                mtime = int(record.get("source_mtime") or 0)
            except (TypeError, ValueError):
                mtime = 0
            versions[report_id] = max(versions.get(report_id, 0), mtime)
        return versions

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

