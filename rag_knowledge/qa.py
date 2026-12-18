from dataclasses import dataclass
import json
import os
from typing import Any
from urllib.request import Request, urlopen

from rag_knowledge.relevance import BM25Index
from rag_knowledge.vector_store import LocalVectorStore

#: Minimum cosine similarity for a purely semantic (no lexical overlap) hit.
#: Measured with bge-m3: greetings ("你好" ≈ 0.49) stay below, legitimate paraphrases
#: (≥ 0.65) clear it, so the gate holds while paraphrases reach the right document.
SEMANTIC_MIN_SIMILARITY = 0.55
#: Reciprocal-rank-fusion damping constant for mixing BM25 and semantic ranks.
RRF_K = 60

KNOWLEDGE_SYSTEM_PROMPT = (
    "你是信用卡风控知识库问答助手。只能依据提供的资料片段作答，"
    "不得编造资料外的数字、政策、口径或结论；资料不足时明确说明缺少什么。"
    "引用资料时用方括号编号（如 [1]），回答使用简体中文：先给结论，再给依据。"
    "你只做信息检索与解释，不生成可上线策略，也不替分析师作最终决策。"
)


@dataclass(frozen=True)
class RetrievedChunk:
    text: str
    title: str
    source: str
    version: str
    effective_date: str
    distance: float
    score: float | None = None

    @property
    def citation(self) -> str:
        return f"{self.source} (v{self.version})"


def _semantic_positions(
    store: LocalVectorStore,
    query: str,
    candidates: list[tuple[str, dict]],
    *,
    top_k: int,
    min_similarity: float,
    kinds: tuple[str, ...] | None = None,
    filters: dict[str, str] | None = None,
) -> tuple[list[int], dict[int, float]]:
    """Map semantic hits back onto candidate positions.

    Any failure (hash-embedded store, model offline, unexpected payload) degrades
    to no semantic signal so retrieval stays lexical.
    """

    text_to_position: dict[str, int] = {}
    for position, (text, _metadata) in enumerate(candidates):
        text_to_position.setdefault(text, position)
    kwargs: dict[str, Any] = {
        "top_k": max(top_k * 4, 10),
        "min_similarity": min_similarity,
        "kinds": kinds,
    }
    if filters:
        kwargs["filters"] = filters
    try:
        hits = store.semantic_search(query, **kwargs)
    except Exception:  # noqa: BLE001 - semantic retrieval is best-effort
        return [], {}
    order: list[int] = []
    scores: dict[int, float] = {}
    for text, _metadata, similarity in hits:
        position = text_to_position.get(text)
        if position is None or position in scores:
            continue
        order.append(position)
        scores[position] = float(similarity)
    return order, scores


def _is_report(metadata: dict) -> bool:
    return str(metadata.get("kind") or "document") == "report"


#: Metadata keys Chroma can pre-filter directly; ``metric`` is matched in Python
#: because chunk metadata stores the metric list as a comma-separated string.
_SEMANTIC_FILTER_KEYS = ("scenario", "effective_date", "report_id", "document_id")


def _matches_metadata_filter(metadata: dict, wanted: dict[str, str] | None) -> bool:
    for key, value in (wanted or {}).items():
        if value in (None, ""):
            continue
        if key == "metric":
            metrics = {
                item.strip()
                for item in str(metadata.get("metrics") or "").split(",")
                if item.strip()
            }
            if str(value) not in metrics:
                return False
        elif str(metadata.get(key) or "") != str(value):
            return False
    return True


def retrieve_chunks(
    store: LocalVectorStore,
    question: str,
    top_k: int = 4,
    max_distance: float = 1.0,
    min_score: float = 0.0,
    *,
    include_reports: bool = False,
    metadata_filter: dict[str, str] | None = None,
) -> list[RetrievedChunk]:
    """Rank active chunks for a query with BM25 fused with optional semantic hits.

    Lexical (BM25) ranking is always computed and acts as the relevance gate:
    queries that share no token with the corpus (for example a greeting such as
    ``你好``) score 0 and are filtered out. When the store was built with a
    semantic embedding model, its top hits are fused in with reciprocal-rank
    fusion but must clear ``SEMANTIC_MIN_SIMILARITY`` to enter on their own, so
    the gate still holds while paraphrases can reach the right document.

    Archived historical reports (``kind == "report"``) are excluded by default so
    analysis reports keep citing curated caliber documents; pass
    ``include_reports=True`` from the knowledge-search path to search them too.
    ``metadata_filter`` pre-filters chunks by sidecar metadata (``scenario`` /
    ``effective_date`` / ``report_id`` exact match, ``metric`` in the report's
    saved metric list).
    """

    query = (question or "").strip()
    if not query:
        return []
    candidates = store.all_active()
    if not include_reports:
        candidates = [(text, meta) for text, meta in candidates if not _is_report(meta)]
    if metadata_filter:
        candidates = [
            (text, meta)
            for text, meta in candidates
            if _matches_metadata_filter(meta, metadata_filter)
        ]
    if not candidates:
        return []

    index = BM25Index([text for text, _ in candidates])
    ranked = index.rank(query, top_k=None, min_score=min_score)
    bm25_scores = {position: score for position, score in ranked}
    bm25_order = [position for position, _score in ranked]

    semantic_filters = {
        key: value
        for key, value in (metadata_filter or {}).items()
        if key in _SEMANTIC_FILTER_KEYS and value not in (None, "")
    } or None
    semantic_order, semantic_scores = _semantic_positions(
        store,
        query,
        candidates,
        top_k=top_k,
        min_similarity=SEMANTIC_MIN_SIMILARITY,
        kinds=None if include_reports else ("document",),
        filters=semantic_filters,
    )
    if not bm25_order and not semantic_order:
        return []

    fused: dict[int, float] = {}
    for rank, position in enumerate(bm25_order):
        fused[position] = fused.get(position, 0.0) + 1.0 / (RRF_K + rank + 1)
    for rank, position in enumerate(semantic_order):
        fused[position] = fused.get(position, 0.0) + 1.0 / (RRF_K + rank + 1)
    ordered = sorted(
        fused,
        key=lambda position: (
            fused[position],
            bm25_scores.get(position, 0.0),
            semantic_scores.get(position, 0.0),
        ),
        reverse=True,
    )[:top_k]

    matches: list[RetrievedChunk] = []
    for position in ordered:
        text, metadata = candidates[position]
        score = bm25_scores.get(position, 0.0)
        if score <= 0.0:
            # Semantic-only hit: surface its cosine similarity as the score.
            score = semantic_scores.get(position, 0.0)
        # Keep ``distance`` meaningful (lower = more relevant) for existing consumers.
        distance = 1.0 / (1.0 + score)
        if distance > max_distance:
            continue
        matches.append(
            RetrievedChunk(
                text=text,
                title=str(metadata.get("title", "")),
                source=str(metadata.get("source", "")),
                version=str(metadata.get("version", "")),
                effective_date=str(metadata.get("effective_date", "")),
                distance=float(distance),
                score=float(score),
            )
        )
    return matches



def _format_citations(chunks: list[RetrievedChunk]) -> str:
    citations: list[str] = []
    for chunk in chunks:
        if chunk.citation not in citations:
            effective = f", 生效日期 {chunk.effective_date}" if chunk.effective_date else ""
            citations.append(f"- {chunk.title} — {chunk.citation}{effective}")
    return "引用来源：\n" + "\n".join(citations)


def _local_answer(chunks: list[RetrievedChunk]) -> str:
    excerpts: list[str] = []
    for chunk in chunks:
        excerpt = " ".join(chunk.text.split())
        if len(excerpt) > 360:
            excerpt = excerpt[:357].rstrip() + "..."
        if excerpt not in excerpts:
            excerpts.append(excerpt)
    return "以下为检索到的模拟文档内容摘录，请以引用文档为准：\n" + "\n".join(
        f"- {excerpt}" for excerpt in excerpts
    )


def _anthropic_answer(question: str, chunks: list[RetrievedChunk]) -> str:
    from anthropic import Anthropic

    context = "\n\n".join(
        f"[{index}] {chunk.title} | {chunk.citation}\n{chunk.text}"
        for index, chunk in enumerate(chunks, start=1)
    )
    client = Anthropic()
    response = client.messages.create(
        model=os.getenv("ANTHROPIC_MODEL", "claude-3-5-haiku-latest"),
        max_tokens=500,
        system=(
            "你是信用卡风控知识库助手。仅使用提供的模拟文档片段回答；"
            "资料不足时明确说明，不得补充文档外的政策或数字。"
            "引用片段时使用方括号编号，例如 [1]。"
        ),
        messages=[
            {
                "role": "user",
                "content": f"问题：{question}\n\n检索片段：\n{context}",
            }
        ],
    )
    return "\n".join(
        block.text for block in response.content if getattr(block, "type", None) == "text"
    )


def _chat_answer(
    question: str,
    context: str,
    *,
    config: Any,
    timeout: float = 45.0,
) -> str | None:
    if (
        config is None
        or getattr(config, "provider", "none") == "none"
        or not getattr(config, "api_key", None)
    ):
        return None
    body = json.dumps(
        {
            "model": config.model,
            "temperature": 0.1,
            "messages": [
                {"role": "system", "content": KNOWLEDGE_SYSTEM_PROMPT},
                {"role": "user", "content": f"问题：{question}\n\n资料片段：\n{context}"},
            ],
        }
    ).encode("utf-8")
    request = Request(
        config.base_url,
        data=body,
        headers={
            "Authorization": f"Bearer {config.api_key}",
            "Content-Type": "application/json",
        },
        method="POST",
    )
    try:
        with urlopen(request, timeout=timeout) as response:  # noqa: S310 - configured endpoint
            payload = json.loads(response.read().decode("utf-8"))
    except Exception:  # noqa: BLE001 - answer generation is best-effort
        return None
    choices = payload.get("choices") or []
    if not choices:
        return None
    content = (choices[0].get("message") or {}).get("content")
    return content.strip() if isinstance(content, str) and content.strip() else None


def generate_answer(
    question: str,
    chunks: list[RetrievedChunk],
    *,
    extra_context: str = "",
    config: Any = None,
    timeout: float = 45.0,
) -> str | None:
    """Generate a cited, grounded answer from retrieved chunks with the configured LLM.

    Returns ``None`` when no LLM provider is configured (or the call fails), so
    callers can fall back to deterministic excerpts. ``extra_context`` carries
    structured caliber cards that are not part of the retrieved snippets.
    """

    if config is None:
        try:
            from analyst_copilot.config import LLMConfig

            config = LLMConfig.from_env()
        except ValueError:
            return None
    if not chunks and not extra_context.strip():
        return None
    blocks: list[str] = []
    if extra_context.strip():
        blocks.append(extra_context.strip())
    for index, chunk in enumerate(chunks, start=1):
        blocks.append(f"[{index}] {chunk.title} | {chunk.citation}\n{chunk.text}")
    return _chat_answer(question, "\n\n".join(blocks), config=config, timeout=timeout)


def answer_question(
    store: LocalVectorStore,
    question: str,
    top_k: int = 4,
    max_distance: float = 1.0,
    *,
    config: Any = None,
) -> str:
    if not question.strip():
        raise ValueError("Question must not be empty")
    chunks = retrieve_chunks(store, question, top_k=top_k, max_distance=max_distance)
    if not chunks:
        return "未在当前有效版本的模拟知识库中找到足够相关的内容。请调整问题或先导入文档。"

    generated = generate_answer(question, chunks, config=config)
    if generated:
        answer = generated
    elif os.getenv("ANTHROPIC_API_KEY"):
        answer = _anthropic_answer(question, chunks)
    else:
        answer = _local_answer(chunks)
    return f"{answer}\n\n{_format_citations(chunks)}"
