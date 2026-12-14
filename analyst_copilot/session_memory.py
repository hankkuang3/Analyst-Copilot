from dataclasses import dataclass, field
from datetime import datetime, timezone
import re
from typing import Any


_FOLLOW_UP = re.compile(
    r"继续|刚才|上面|上述|这个|那个|它|修改|调整|改成|改为|阈值|"
    r"按.{0,12}(?:规则|口径|条件)|再看|再分析|分渠道|分客群|分数段",
)


@dataclass
class PendingInteraction:
    kind: str
    request: str
    intent: str
    question: str
    references: list[Any] = field(default_factory=list)
    detail: dict[str, Any] = field(default_factory=dict)


@dataclass
class SessionState:
    session_id: str
    turns: list[dict[str, Any]] = field(default_factory=list)
    active_request: str | None = None
    last_response: str | None = None
    pending: PendingInteraction | None = None
    monitor_data: Any = None
    turn_number: int = 0
    updated_at: str = field(
        default_factory=lambda: datetime.now(timezone.utc).isoformat()
    )


class SessionMemory:
    """In-process conversation memory retained for one orchestrator session."""

    def __init__(self) -> None:
        self._sessions: dict[str, SessionState] = {}

    def get(self, session_id: str) -> SessionState:
        if not session_id.strip():
            raise ValueError("session_id must not be empty")
        if session_id not in self._sessions:
            self._sessions[session_id] = SessionState(session_id=session_id)
        return self._sessions[session_id]

    def next_turn(self, session_id: str, user_message: str) -> SessionState:
        state = self.get(session_id)
        state.turn_number += 1
        state.turns.append(
            {
                "role": "user",
                "content": user_message,
                "turn": state.turn_number,
                "timestamp": datetime.now(timezone.utc).isoformat(),
            }
        )
        state.updated_at = datetime.now(timezone.utc).isoformat()
        return state

    def resolve_request(self, state: SessionState, message: str) -> str:
        if state.active_request and _FOLLOW_UP.search(message):
            return f"{state.active_request}\n补充或修改条件：{message}"
        return message

    def save_response(
        self,
        state: SessionState,
        response: str,
        *,
        active_request: str | None = None,
    ) -> None:
        state.last_response = response
        if active_request is not None:
            state.active_request = active_request
        state.turns.append(
            {
                "role": "assistant",
                "content": response,
                "turn": state.turn_number,
                "timestamp": datetime.now(timezone.utc).isoformat(),
            }
        )
        state.updated_at = datetime.now(timezone.utc).isoformat()

    def history(self, session_id: str) -> list[dict[str, Any]]:
        return list(self.get(session_id).turns)
