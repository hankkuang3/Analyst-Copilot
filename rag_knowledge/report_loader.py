"""Build retrievable chunks from archived cockpit reports.

Archived reports are Markdown bodies plus a JSON sidecar (see
:mod:`analyst_copilot.cockpit.reports`). They have no front matter, so metadata
(scenario / as_of / title / id) is read from the sidecar and folded into
:class:`DocumentChunk`, letting the shared retrieval stack search historical
conclusions next to the curated caliber documents.
"""

from __future__ import annotations

import json
from pathlib import Path

from rag_knowledge.document_loader import DocumentChunk, _split_into_chunks

REPORT_KIND = "report"
#: Sidecar metadata origin for QA recomputes; never indexed as history.
QA_RECOMPUTE_ORIGIN = "qa_recompute"


def _sidecar_record(path: Path) -> dict[str, object]:
    sidecar = path.with_suffix(".json")
    if not sidecar.is_file():
        return {}
    try:
        payload = json.loads(sidecar.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, OSError):
        return {}
    return payload if isinstance(payload, dict) else {}


def _is_searchable_report(record: dict[str, object]) -> bool:
    """QA recomputes are ephemeral and must not enter the report index."""

    metadata = record.get("metadata")
    if not isinstance(metadata, dict):
        return True
    return str(metadata.get("origin") or "") != QA_RECOMPUTE_ORIGIN


def _report_metrics(record: dict[str, object]) -> str:
    metadata = record.get("metadata")
    if not isinstance(metadata, dict):
        return ""
    raw = metadata.get("metrics")
    if raw is None and metadata.get("metric"):
        raw = [metadata.get("metric")]
    if not isinstance(raw, (list, tuple)):
        return str(raw or "")
    return ",".join(str(item) for item in raw if str(item).strip())


def _report_title(path: Path, record: dict[str, object]) -> str:
    title = str(record.get("title") or "").strip()
    if title:
        return title
    for line in path.read_text(encoding="utf-8").splitlines():
        stripped = line.strip()
        if stripped.startswith("#"):
            heading = stripped.lstrip("#").strip()
            if heading:
                return heading
    return path.stem


def load_report_documents(
    report_dir: Path,
    *,
    chunk_size: int = 1000,
    overlap: int = 120,
) -> list[DocumentChunk]:
    """Load ``*.md`` reports with their ``*.json`` sidecars into chunks."""

    if not report_dir.is_dir():
        return []
    chunks: list[DocumentChunk] = []
    for path in sorted(report_dir.glob("*.md")):
        body = path.read_text(encoding="utf-8")
        if not body.strip():
            continue
        record = _sidecar_record(path)
        if not _is_searchable_report(record):
            continue
        report_id = str(record.get("id") or path.stem)
        title = _report_title(path, record)
        effective_date = str(record.get("as_of") or "")
        scenario = str(record.get("scenario") or "")
        metrics = _report_metrics(record)
        try:
            source_mtime = int(path.stat().st_mtime)
        except OSError:
            source_mtime = 0
        for index, content in enumerate(_split_into_chunks(body, chunk_size, overlap)):
            chunks.append(
                DocumentChunk(
                    chunk_id=f"report:{report_id}:{index}",
                    document_id=f"report:{report_id}",
                    title=title,
                    version="1.0",
                    status="active",
                    effective_date=effective_date,
                    source=f"report:{report_id}",
                    chunk_index=index,
                    text=content,
                    kind=REPORT_KIND,
                    scenario=scenario,
                    report_id=report_id,
                    metrics=metrics,
                    source_mtime=source_mtime,
                )
            )
    return chunks


def ingest_report_chunks(
    store: object,
    report_dir: Path,
    *,
    chunk_size: int = 1000,
    overlap: int = 120,
    embedding_model: str | None = None,
    full: bool = False,
) -> dict[str, int]:
    """Lazily ingest only new/changed archived reports into ``store``.

    The vector store records each report's source file mtime; reports whose mtime
    is unchanged are skipped instead of re-embedded. ``full=True`` (or an
    embedding-model switch, which rebuilds the collection) re-ingests everything.
    """

    all_chunks = load_report_documents(
        report_dir, chunk_size=chunk_size, overlap=overlap
    )
    if not all_chunks:
        return {"reports": 0, "chunks": 0, "skipped_reports": 0}
    current_model = str(getattr(store, "embedding_model", "") or "")
    # Incremental/lazy ingest must reuse the collection's existing embedding
    # model; only an explicit caller-selected model may differ (and then the
    # store refuses to rebuild implicitly, see LocalVectorStore).
    target_model = embedding_model or current_model or None
    chunks = all_chunks
    if not full:
        if embedding_model and current_model and current_model != embedding_model:
            full = True
        versions = (
            {}
            if full
            else getattr(store, "report_source_mtimes", lambda: {})()  # type: ignore[attr-defined]
        )
        if not full and versions:
            skipped: set[str] = set()
            for chunk in all_chunks:
                if chunk.report_id in skipped:
                    continue
                recorded = versions.get(chunk.report_id)
                if recorded is not None and int(recorded) == int(chunk.source_mtime):
                    skipped.add(chunk.report_id)
            if skipped:
                chunks = [
                    chunk for chunk in all_chunks if chunk.report_id not in skipped
                ]
    report_ids = {chunk.report_id for chunk in chunks}
    if chunks:
        store.upsert_chunks(chunks, embedding_model=target_model)  # type: ignore[attr-defined]
    all_report_ids = {chunk.report_id for chunk in all_chunks}
    return {
        "reports": len(report_ids),
        "chunks": len(chunks),
        "skipped_reports": len(all_report_ids) - len(report_ids),
    }
