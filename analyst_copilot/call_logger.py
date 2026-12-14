from contextlib import contextmanager
from contextvars import ContextVar
from datetime import datetime, timezone
import json
from pathlib import Path
import threading
from typing import Any, Iterator
from uuid import uuid4

import pandas as pd


class CallLogger:
    """Append-only JSONL logger for orchestrator turns and tool-call evidence."""

    def __init__(self, path: Path | None = None) -> None:
        self.path = path or Path(__file__).resolve().parent / "logs" / "tool_calls.jsonl"
        self._lock = threading.Lock()

    def log(
        self,
        session_id: str,
        turn_number: int,
        event: str,
        details: dict[str, Any] | None = None,
    ) -> None:
        record = {
            "event_id": str(uuid4()),
            "timestamp": datetime.now(timezone.utc).isoformat(),
            "session_id": session_id,
            "turn": turn_number,
            "event": event,
            "details": _json_safe(details or {}),
        }
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self._lock, self.path.open("a", encoding="utf-8") as file:
            file.write(json.dumps(record, ensure_ascii=False, sort_keys=True) + "\n")


def _json_safe(value: Any) -> Any:
    if isinstance(value, pd.DataFrame):
        return {
            "type": "DataFrame",
            "shape": list(value.shape),
            "columns": [str(column) for column in value.columns],
        }
    if isinstance(value, Path):
        return str(value)
    if isinstance(value, dict):
        return {str(key): _json_safe(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_json_safe(item) for item in value]
    if hasattr(value, "citation") and hasattr(value, "text"):
        return {
            "source": getattr(value, "source", ""),
            "title": getattr(value, "title", ""),
            "citation": getattr(value, "citation", ""),
            "text": getattr(value, "text", ""),
        }
    if isinstance(value, (str, int, float, bool)) or value is None:
        return value
    return repr(value)


_ACTIVE_AUDIT: ContextVar[tuple[CallLogger, str, int] | None] = ContextVar(
    "analyst_copilot_active_audit", default=None
)


@contextmanager
def audit_context(
    logger: CallLogger,
    session_id: str,
    turn_number: int,
) -> Iterator[None]:
    token = _ACTIVE_AUDIT.set((logger, session_id, turn_number))
    try:
        yield
    finally:
        _ACTIVE_AUDIT.reset(token)


def record_tool_call(
    name: str,
    inputs: dict[str, Any],
    operation: Any,
) -> Any:
    """Execute a tool, logging sanitized input and output summary when active."""
    audit = _ACTIVE_AUDIT.get()
    if audit is None:
        return operation()

    logger, session_id, turn_number = audit
    safe_inputs = _json_safe(inputs)
    try:
        result = operation()
    except Exception as error:
        logger.log(
            session_id,
            turn_number,
            "tool_call",
            {
                "tool": name,
                "inputs": safe_inputs,
                "status": "error",
                "error": f"{type(error).__name__}: {error}",
            },
        )
        raise

    logger.log(
        session_id,
        turn_number,
        "tool_call",
        {
            "tool": name,
            "inputs": safe_inputs,
            "status": "success",
            "output": _json_safe(result),
        },
    )
    return result
