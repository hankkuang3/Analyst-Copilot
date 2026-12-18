"""Knowledge-base retrieval wiring for the cockpit (stage 3).

Reports cite the documents they relied on, and ``/api/knowledge/search`` exposes the
same retrieval stack to the UI. Imports of the vector store are kept lazy because
``chromadb`` is pulled in at import time and the cockpit must stay importable even
when the knowledge base has not been built yet.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any, Iterable, Sequence

if TYPE_CHECKING:  # pragma: no cover - typing only
    from analyst_copilot.cockpit.catalog import Metric
    from rag_knowledge.qa import RetrievedChunk

DEFAULT_TOP_K = 4
PROTOTYPE_NOTE = "检索基于本地知识库（BM25 + 语义向量混合召回），命中结果需人工复核，非生产级问答。"
MISS_NOTE = "知识库未命中相关口径，相关定义待人工确认（HITL），报告不做推断。"
SEARCH_MISS_NOTE = "未命中：知识库收录指标口径、准入规则、预警、产品流程与历史分析报告等风控文档，请据此提问。"
BACKTEST_QUERY = "准入规则回测 评分阈值 FPD-30 首期逾期率 分母"


def structured_context(card: dict[str, Any] | None) -> str:
    """Render a structured caliber card as grounding context for answer generation."""

    if not card:
        return ""
    if card.get("kind") == "field":
        parts = [
            f"结构化字段口径卡：{card.get('title', '')}（{card.get('table', '')}.{card.get('column', '')}）",
            f"业务含义：{card.get('meaning', '')}",
            f"生成方式：{card.get('generation', '')}",
        ]
    else:
        parts = [
            f"结构化指标口径卡：{card.get('title', '')}（{card.get('code', '')}）",
            f"定义：{card.get('description', '')}",
            f"口径公式：{card.get('formula', '')}",
            f"取数表：{', '.join(card.get('tables') or [])}",
        ]
        if card.get("sql"):
            parts.append(f"口径 SQL：{card['sql']}")
    return "\n".join(part for part in parts if part.split("：", 1)[-1].strip())


def chunk_to_dict(chunk: "RetrievedChunk") -> dict[str, Any]:
    """Serialise a retriever chunk for JSON payloads and audit logs."""

    return {
        "text": chunk.text,
        "title": chunk.title,
        "source": chunk.source,
        "version": chunk.version,
        "effective_date": chunk.effective_date,
        "citation": chunk.citation,
        "distance": chunk.distance,
        "score": chunk.score,
    }


def dict_to_chunk(payload: dict[str, Any]) -> "RetrievedChunk":
    """Rebuild a retriever chunk from a payload produced by :func:`chunk_to_dict`."""

    from rag_knowledge.qa import RetrievedChunk

    score = payload.get("score")
    return RetrievedChunk(
        text=str(payload.get("text") or ""),
        title=str(payload.get("title") or ""),
        source=str(payload.get("source") or ""),
        version=str(payload.get("version") or ""),
        effective_date=str(payload.get("effective_date") or ""),
        distance=float(payload.get("distance") or 0.0),
        score=float(score) if score is not None else None,
    )



def metric_query(metric: "Metric") -> str:
    """Build a retrieval query from a metric's name, description and formula."""

    parts = [metric.code.replace("_", " "), metric.name]
    for extra in (metric.description, metric.numerator, metric.denominator):
        if extra:
            parts.append(str(extra))
    return " ".join(part for part in parts if part).strip()


def references_for_queries(
    queries: Iterable[str],
    top_k: int = DEFAULT_TOP_K,
    *,
    include_reports: bool = False,
    metadata_filter: dict[str, str] | None = None,
) -> list["RetrievedChunk"]:
    """Retrieve and de-duplicate chunks for several queries.

    Retrieval failures must never break a report: when the knowledge base is missing or
    mis-configured we degrade to "no citations" and let the HITL layer flag it.
    Historical reports are excluded unless ``include_reports`` is set (knowledge search).
    ``metadata_filter`` restricts results by sidecar metadata (report chunks).
    """

    from analyst_copilot.tools.rag_retriever import retrieve_documents

    seen: set[tuple[str, str]] = set()
    references: list["RetrievedChunk"] = []
    for query in queries:
        if not query or not str(query).strip():
            continue
        try:
            if include_reports:
                chunks = retrieve_documents(
                    str(query),
                    top_k=top_k,
                    include_reports=True,
                    metadata_filter=metadata_filter,
                )
            else:
                chunks = retrieve_documents(str(query), top_k=top_k)
        except Exception:  # noqa: BLE001 - citations are best-effort, never fatal
            continue
        for chunk in chunks:
            key = (chunk.citation, chunk.text)
            if key in seen:
                continue
            seen.add(key)
            references.append(chunk)
    return references


def metric_references(
    metrics: Sequence["Metric"], top_k: int = DEFAULT_TOP_K
) -> list["RetrievedChunk"]:
    return references_for_queries((metric_query(metric) for metric in metrics), top_k=top_k)


def knowledge_block(
    references: Sequence["RetrievedChunk"],
    *,
    query: str = "",
    metrics: Sequence[str] = (),
) -> dict[str, Any]:
    """Structured knowledge section attached to every analysis payload."""

    citations = [chunk_to_dict(chunk) for chunk in references]
    return {
        "query": query,
        "metrics": list(metrics),
        "count": len(citations),
        "hit": bool(citations),
        "citations": citations,
        "note": PROTOTYPE_NOTE if citations else MISS_NOTE,
    }


def render_knowledge_lines(knowledge: dict[str, Any] | None) -> list[str]:
    """Markdown bullets for the report's citation section."""

    citations = (knowledge or {}).get("citations") or []
    if not citations:
        return [f"- {MISS_NOTE}"]
    lines: list[str] = []
    for item in citations:
        effective = (
            f"，生效日期 {item['effective_date']}" if item.get("effective_date") else ""
        )
        lines.append(f"- {item['title']} — {item['citation']}{effective}")
        snippet = " ".join(str(item.get("text") or "").split())
        if snippet:
            if len(snippet) > 160:
                snippet = snippet[:157].rstrip() + "..."
            lines.append(f"  > 检索原文：{snippet}")
    lines.append("")
    lines.append(f"> {PROTOTYPE_NOTE}")
    return lines
