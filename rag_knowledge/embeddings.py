import hashlib
import json
import os
import re
from urllib.request import Request, urlopen

import numpy as np

EMBEDDING_DIMENSION = 768
HASH_EMBEDDING_MODEL = "hash"
DEFAULT_SEMANTIC_MODEL = "bge-m3"
_TOKEN_PATTERN = re.compile(r"[a-zA-Z0-9_]+|[\u4e00-\u9fff]+")


def _tokens(text: str) -> list[str]:
    tokens: list[str] = []
    for match in _TOKEN_PATTERN.findall(text.lower()):
        if match.isascii():
            tokens.append(match)
        elif len(match) == 1:
            tokens.append(match)
        else:
            tokens.extend(match[index : index + 2] for index in range(len(match) - 1))
    return tokens


def embed_text(text: str) -> list[float]:
    """Create a deterministic, local feature-hashing embedding for prototype use."""
    vector = np.zeros(EMBEDDING_DIMENSION, dtype=np.float32)
    for token in _tokens(text):
        digest = hashlib.blake2b(token.encode("utf-8"), digest_size=8).digest()
        value = int.from_bytes(digest, byteorder="big")
        index = value % EMBEDDING_DIMENSION
        vector[index] += 1.0 if value & (1 << 8) else -1.0

    norm = float(np.linalg.norm(vector))
    if norm:
        vector /= norm
    return vector.tolist()


def embed_texts(texts: list[str]) -> list[list[float]]:
    return [embed_text(text) for text in texts]


def embedding_model_from_env() -> str:
    """Resolve the embedding model from ``RAG_EMBEDDING_MODEL`` (hash by default)."""

    return (os.getenv("RAG_EMBEDDING_MODEL") or "").strip() or HASH_EMBEDDING_MODEL


def _embeddings_endpoint() -> str:
    """Derive the OpenAI-compatible embeddings URL from ``OLLAMA_BASE_URL``."""

    base = os.getenv(
        "OLLAMA_BASE_URL", "http://127.0.0.1:11434/v1/chat/completions"
    ).strip()
    if base.endswith("/chat/completions"):
        return base[: -len("/chat/completions")] + "/embeddings"
    return os.getenv("OLLAMA_EMBED_URL", "http://127.0.0.1:11434/v1/embeddings")


def embed_semantic(
    texts: list[str],
    *,
    model: str | None = None,
    timeout: float = 20.0,
) -> list[list[float]] | None:
    """Embed texts with a local Ollama embedding model (e.g. ``bge-m3``).

    Returns ``None`` whenever the endpoint is unreachable or returns an
    unexpected payload, so callers can degrade to lexical (BM25) retrieval
    instead of failing a user request.
    """

    if not texts:
        return []
    resolved = (model or os.getenv("RAG_EMBEDDING_MODEL") or DEFAULT_SEMANTIC_MODEL).strip()
    if resolved in ("", HASH_EMBEDDING_MODEL):
        return embed_texts(texts)
    body = json.dumps({"model": resolved, "input": texts}).encode("utf-8")
    request = Request(
        _embeddings_endpoint(),
        data=body,
        headers={
            "Authorization": f"Bearer {os.getenv('OLLAMA_API_KEY') or 'ollama'}",
            "Content-Type": "application/json",
        },
        method="POST",
    )
    try:
        with urlopen(request, timeout=timeout) as response:  # noqa: S310 - local endpoint
            payload = json.loads(response.read().decode("utf-8"))
    except Exception:  # noqa: BLE001 - semantic embedding is best-effort
        return None
    data = payload.get("data") or []
    vectors = [item.get("embedding") for item in data if isinstance(item, dict)]
    if len(vectors) != len(texts) or any(
        not isinstance(vector, list) or not vector for vector in vectors
    ):
        return None
    return [[float(value) for value in vector] for vector in vectors]


def embed_texts_for_model(
    texts: list[str],
    model: str | None = None,
    *,
    timeout: float = 60.0,
    batch_size: int = 32,
) -> list[list[float]]:
    """Embed texts with ``model``; raise when a requested semantic model is unavailable.

    Semantic embeddings are requested in batches so a large corpus (reports) does
    not exceed a single request timeout.
    """

    resolved = (model or embedding_model_from_env()).strip() or HASH_EMBEDDING_MODEL
    if resolved == HASH_EMBEDDING_MODEL:
        return embed_texts(texts)
    vectors: list[list[float]] = []
    step = max(1, int(batch_size))
    for start in range(0, len(texts), step):
        batch = texts[start : start + step]
        part = embed_semantic(batch, model=resolved, timeout=timeout)
        if part is None:
            raise RuntimeError(
                f"语义嵌入模型 {resolved!r} 不可用；请确认 Ollama 已启动并已拉取该模型，"
                "或改用 --embedding hash"
            )
        vectors.extend(part)
    return vectors
