from collections.abc import Callable, Sequence
from typing import TypeVar

from rag_knowledge.qa import RetrievedChunk

from analyst_copilot.tools.rag_retriever import retrieve_documents
from analyst_copilot.tools.report_renderer import REPORT_WARNING
from analyst_copilot.call_logger import record_tool_call

T = TypeVar("T")


class BaseAgent:
    """Shared tool invocation, RAG retrieval, and output validation."""

    def call_tool(self, tool: Callable[..., T], /, *args: object, **kwargs: object) -> T:
        """Call a supplied tool function and return its result without hiding errors."""
        if not callable(tool):
            raise TypeError("tool must be callable")
        name = getattr(tool, "__qualname__", getattr(tool, "__name__", type(tool).__name__))
        return record_tool_call(
            name,
            {"args": args, "kwargs": kwargs},
            lambda: tool(*args, **kwargs),
        )

    def retrieve_context(self, query: str, top_k: int = 4) -> list[RetrievedChunk]:
        """Retrieve knowledge chunks, preserving source wording and conflicts."""
        return self.call_tool(retrieve_documents, query, top_k=top_k)

    def validate_report(
        self,
        report: str,
        required_sections: Sequence[str],
    ) -> str:
        """Validate mandatory disclaimer and report sections, returning valid Markdown."""
        if not report.strip():
            raise ValueError("Report must not be empty")
        if report.count(REPORT_WARNING) < 2:
            raise ValueError("Report must contain the mandatory AI disclaimer twice")
        missing = [section for section in required_sections if section not in report]
        if missing:
            raise ValueError(f"Report is missing required sections: {', '.join(missing)}")
        return report
