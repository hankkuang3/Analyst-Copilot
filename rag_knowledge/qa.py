from dataclasses import dataclass
import os

from rag_knowledge.relevance import BM25Index
from rag_knowledge.vector_store import LocalVectorStore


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


def retrieve_chunks(
    store: LocalVectorStore,
    question: str,
    top_k: int = 4,
    max_distance: float = 1.0,
    min_score: float = 0.0,
) -> list[RetrievedChunk]:
    """Rank active chunks for a query with BM25 and drop off-topic matches.

    Queries that share no token with the corpus (for example a greeting such as
    ``你好``) score 0 and are filtered out, so the caller can honestly report a
    miss instead of surfacing arbitrary hash-embedding noise.
    """

    query = (question or "").strip()
    if not query:
        return []
    candidates = store.all_active()
    if not candidates:
        return []

    index = BM25Index([text for text, _ in candidates])
    ranked = index.rank(query, top_k=top_k, min_score=min_score)
    matches: list[RetrievedChunk] = []
    for position, score in ranked:
        text, metadata = candidates[position]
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


def answer_question(
    store: LocalVectorStore,
    question: str,
    top_k: int = 4,
    max_distance: float = 1.0,
) -> str:
    if not question.strip():
        raise ValueError("Question must not be empty")
    chunks = retrieve_chunks(store, question, top_k=top_k, max_distance=max_distance)
    if not chunks:
        return "未在当前有效版本的模拟知识库中找到足够相关的内容。请调整问题或先导入文档。"

    if os.getenv("ANTHROPIC_API_KEY"):
        answer = _anthropic_answer(question, chunks)
    else:
        answer = _local_answer(chunks)
    return f"{answer}\n\n{_format_citations(chunks)}"
