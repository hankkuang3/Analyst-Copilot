from dataclasses import dataclass
from pathlib import Path
import re


@dataclass(frozen=True)
class DocumentChunk:
    chunk_id: str
    document_id: str
    title: str
    version: str
    status: str
    effective_date: str
    source: str
    chunk_index: int
    text: str
    kind: str = "document"
    scenario: str = ""
    report_id: str = ""
    #: Comma-separated metric codes an archived report analysed (pre-filter).
    metrics: str = ""
    #: Source file mtime, used for incremental (lazy) report re-ingest.
    source_mtime: int = 0

    def metadata(self) -> dict[str, str | int]:
        return {
            "document_id": self.document_id,
            "title": self.title,
            "version": self.version,
            "status": self.status,
            "effective_date": self.effective_date,
            "source": self.source,
            "chunk_index": self.chunk_index,
            "kind": self.kind,
            "scenario": self.scenario,
            "report_id": self.report_id,
            "metrics": self.metrics,
            "source_mtime": self.source_mtime,
        }


_FRONTMATTER_FIELD = re.compile(r"^([a-zA-Z_][\w-]*):\s*(.*?)\s*$")
_REQUIRED_FIELDS = ("document_id", "title", "version", "status")


def _read_markdown(path: Path) -> tuple[dict[str, str], str]:
    text = path.read_text(encoding="utf-8")
    lines = text.splitlines()
    if not lines or lines[0].strip() != "---":
        raise ValueError(f"{path}: expected YAML-style front matter starting with ---")

    closing_index = next(
        (index for index in range(1, len(lines)) if lines[index].strip() == "---"),
        None,
    )
    if closing_index is None:
        raise ValueError(f"{path}: front matter is missing its closing ---")

    metadata: dict[str, str] = {}
    for line_number, line in enumerate(lines[1:closing_index], start=2):
        if not line.strip():
            continue
        match = _FRONTMATTER_FIELD.match(line)
        if match is None:
            raise ValueError(f"{path}:{line_number}: invalid front matter field")
        key, value = match.groups()
        metadata[key] = value.strip().strip("\"'")

    missing = [field for field in _REQUIRED_FIELDS if not metadata.get(field)]
    if missing:
        raise ValueError(f"{path}: missing required metadata: {', '.join(missing)}")
    if metadata["status"] not in {"active", "inactive"}:
        raise ValueError(f"{path}: status must be 'active' or 'inactive'")

    body = "\n".join(lines[closing_index + 1 :]).strip()
    if not body:
        raise ValueError(f"{path}: document body must not be empty")
    return metadata, body


def _split_into_chunks(text: str, chunk_size: int, overlap: int) -> list[str]:
    paragraphs = [part.strip() for part in re.split(r"\n\s*\n", text) if part.strip()]
    chunks: list[str] = []
    current = ""
    step = chunk_size - overlap

    for paragraph in paragraphs:
        if len(paragraph) > chunk_size:
            if current:
                chunks.append(current)
                current = ""
            for start in range(0, len(paragraph), step):
                piece = paragraph[start : start + chunk_size].strip()
                if piece:
                    chunks.append(piece)
            continue

        candidate = f"{current}\n\n{paragraph}" if current else paragraph
        if len(candidate) <= chunk_size:
            current = candidate
            continue

        if current:
            chunks.append(current)
        prefix = current[-overlap:].strip() if current and overlap else ""
        current = f"{prefix}\n\n{paragraph}" if prefix else paragraph
        if len(current) > chunk_size:
            current = paragraph

    if current:
        chunks.append(current)
    return chunks


def load_markdown_documents(
    source_dir: Path,
    chunk_size: int = 1000,
    overlap: int = 120,
) -> list[DocumentChunk]:
    if chunk_size <= 0 or overlap < 0 or overlap >= chunk_size:
        raise ValueError("chunk_size must be positive and overlap must be in [0, chunk_size)")
    if not source_dir.is_dir():
        raise FileNotFoundError(f"Markdown document directory not found: {source_dir}")

    chunks: list[DocumentChunk] = []
    markdown_files = sorted(source_dir.rglob("*.md"))
    for path in markdown_files:
        metadata, body = _read_markdown(path)
        relative_source = path.relative_to(source_dir).as_posix()
        for index, content in enumerate(_split_into_chunks(body, chunk_size, overlap)):
            chunks.append(
                DocumentChunk(
                    chunk_id=f"{metadata['document_id']}:{metadata['version']}:{index}",
                    document_id=metadata["document_id"],
                    title=metadata["title"],
                    version=metadata["version"],
                    status=metadata["status"],
                    effective_date=metadata.get("effective_date", ""),
                    source=relative_source,
                    chunk_index=index,
                    text=content,
                )
            )
    return chunks
