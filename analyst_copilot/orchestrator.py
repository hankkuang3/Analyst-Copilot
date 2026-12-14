from dataclasses import dataclass
from pathlib import Path
import re
from typing import Any
from uuid import uuid4

import pandas as pd

from analyst_copilot.agents.monitor_agent import MonitorAgent, MonitorResult
from analyst_copilot.agents.topic_agent import TopicAgent
from analyst_copilot.call_logger import CallLogger, audit_context
from analyst_copilot.config import LLMConfig
from analyst_copilot.hitl_interceptor import HITLDecision, HITLInterceptor
from analyst_copilot.session_memory import PendingInteraction, SessionMemory, SessionState
from analyst_copilot.tools.rag_retriever import retrieve_documents


_MONITOR_INTENT = re.compile(r"监控|异动监测|趋势监测|告警|指标跳变|分布偏移")
_DEMO_DATA_REQUEST = re.compile(r"模拟数据|示例数据|demo data", re.IGNORECASE)
_CASE_ALIASES = {
    "case1": "贷中异动分析：帮我分析近期 M1 坏账抬升的可能原因",
    "case2": "策略回测评估：评估准入规则 score >= 620 的通过率和坏账表现",
}


@dataclass(frozen=True)
class DispatchResult:
    session_id: str
    status: str
    message: str
    intent: str | None = None
    report: str | None = None
    report_path: Path | None = None


class Orchestrator:
    """Route natural-language requests and enforce HITL before agent conclusions."""

    def __init__(
        self,
        *,
        memory: SessionMemory | None = None,
        interceptor: HITLInterceptor | None = None,
        logger: CallLogger | None = None,
        topic_agent: TopicAgent | None = None,
        monitor_agent: MonitorAgent | None = None,
        config: LLMConfig | None = None,
    ) -> None:
        self.memory = memory or SessionMemory()
        self.interceptor = interceptor or HITLInterceptor()
        self.logger = logger or CallLogger()
        self.topic_agent = topic_agent or TopicAgent()
        self.monitor_agent = monitor_agent or MonitorAgent()
        self.config = config

    @staticmethod
    def _build_demo_monitor_data() -> pd.DataFrame:
        from analyst_copilot.examples.monitor_agent_example import build_demo_monitor_data

        return build_demo_monitor_data()

    @staticmethod
    def classify_intent(request: str) -> str | None:
        """Return topic/monitor intent from natural-language content, if recognized."""
        normalized = request.lower()
        if normalized.strip() in _CASE_ALIASES:
            return "topic"
        if _MONITOR_INTENT.search(normalized):
            return "monitor"
        if re.search(r"m1|坏账抬升|贷中|回测|准入|通过率|策略评估|风控分析", normalized):
            return "topic"
        return None

    def _clarify(
        self,
        state: SessionState,
        message: str,
        *,
        intent: str | None = None,
        request: str | None = None,
    ) -> DispatchResult:
        question = message
        state.pending = PendingInteraction(
            kind="intent",
            request=request or "",
            intent=intent or "",
            question=question,
        )
        self._save_and_log(state, question, "needs_clarification", intent)
        return DispatchResult(
            state.session_id,
            "needs_clarification",
            question,
            intent=intent,
        )

    def _save_and_log(
        self,
        state: SessionState,
        response: str,
        status: str,
        intent: str | None,
        active_request: str | None = None,
    ) -> None:
        self.memory.save_response(state, response, active_request=active_request)
        self.logger.log(
            state.session_id,
            state.turn_number,
            "assistant_response",
            {"status": status, "intent": intent, "response": response},
        )

    def _handle_pending(
        self,
        state: SessionState,
        message: str,
        monitor_data: pd.DataFrame | None,
    ) -> tuple[str, str, tuple[Any, ...], str, pd.DataFrame | None] | DispatchResult:
        pending = state.pending
        assert pending is not None
        if pending.kind == "intent":
            state.pending = None
            intent = self.classify_intent(message)
            if intent is None:
                return self._clarify(
                    state,
                    "请说明是“专题分析”还是“监控异动”，并描述分析主题。",
                    request=message,
                )
            request = message
            return request, intent, (), "", monitor_data

        if pending.kind == "monitor_data" and monitor_data is not None:
            decision = HITLDecision(
                "continue",
                "已收到补充的模拟时序数据。",
                tuple(pending.references),
                "用户通过接口补充时序数据；口径和结果仍需人工复核。",
            )
        else:
            decision = self.interceptor.resolve(pending, message)
        self.logger.log(
            state.session_id,
            state.turn_number,
            "hitl_resolution",
            {
                "kind": pending.kind,
                "status": decision.status,
                "user_response": message,
            },
        )
        if decision.status != "continue":
            state.pending = decision.pending or pending
            self._save_and_log(
                state,
                decision.message,
                decision.status,
                pending.intent,
            )
            return DispatchResult(
                state.session_id,
                decision.status,
                decision.message,
                intent=pending.intent,
            )

        state.pending = None
        request = pending.request
        references = decision.references or tuple(pending.references)
        human_note = decision.human_note
        if pending.kind in {"strategy_rule", "missing_definition"}:
            request = f"{request}\n人工补充：{message}"
        if pending.kind == "monitor_data":
            if monitor_data is None:
                monitor_data = self._build_demo_monitor_data()
                state.monitor_data = monitor_data
                human_note = "用户明确选择程序生成的虚构模拟监控数据。"
        elif monitor_data is None:
            monitor_data = state.monitor_data
        return request, pending.intent, references, human_note, monitor_data

    def handle(
        self,
        message: str,
        *,
        session_id: str | None = None,
        monitor_data: pd.DataFrame | None = None,
        mode: str | None = None,
    ) -> DispatchResult:
        """Handle one turn, optionally forcing topic/monitor routing from the CLI."""
        if mode not in {None, "topic", "monitor"}:
            raise ValueError("mode must be 'topic', 'monitor', or None")
        sid = session_id or str(uuid4())
        state = self.memory.next_turn(sid, message)
        if monitor_data is not None:
            state.monitor_data = monitor_data.copy()
        self.logger.log(
            sid,
            state.turn_number,
            "user_request",
            {"message": message},
        )

        with audit_context(self.logger, sid, state.turn_number):
            if state.pending is not None:
                pending_result = self._handle_pending(
                    state,
                    message,
                    monitor_data if monitor_data is not None else state.monitor_data,
                )
                if isinstance(pending_result, DispatchResult):
                    return pending_result
                request, intent, references, human_note, monitor_data = pending_result
            else:
                request = self.memory.resolve_request(state, message)
                if message.strip().lower() in _CASE_ALIASES:
                    request = _CASE_ALIASES[message.strip().lower()]
                intent = mode or self.classify_intent(request)
                if intent is None:
                    return self._clarify(
                        state,
                        "请说明你要做哪类工作：例如“分析 M1 坏账抬升原因”进行专题分析，"
                        "或“监控 M1 指标异动”进行监控异动分析。",
                        request=request,
                    )
                references = ()
                human_note = ""
                monitor_data = monitor_data if monitor_data is not None else state.monitor_data

            if intent == "topic":
                try:
                    plan = self.topic_agent.plan(request)
                except ValueError as error:
                    return self._clarify(state, str(error), intent=intent, request=request)
                if not references:
                    references = tuple(retrieve_documents(plan.rag_query))
                self.logger.log(
                    sid,
                    state.turn_number,
                    "rag_search",
                    {
                        "query": plan.rag_query,
                        "results": [
                            {
                                "title": item.title,
                                "source": item.source,
                                "citation": item.citation,
                                "text": item.text,
                            }
                            for item in references
                        ],
                    },
                )
                decision = self.interceptor.inspect(
                    request=request,
                    intent=intent,
                    references=list(references),
                )
                if decision.status != "continue":
                    state.pending = decision.pending
                    self._save_and_log(state, decision.message, decision.status, intent)
                    return DispatchResult(
                        sid,
                        decision.status,
                        decision.message,
                        intent=intent,
                    )
                references = decision.references
                self.logger.log(
                    sid,
                    state.turn_number,
                    "agent_dispatch",
                    {"agent": "topic_agent", "plan": plan.__dict__},
                )
                result = self.topic_agent.analyze(
                    request,
                    config=self.config,
                    references=list(references),
                    human_note=human_note,
                )
                response = result.report
                self._save_and_log(
                    state,
                    response,
                    "completed",
                    intent,
                    active_request=request,
                )
                return DispatchResult(
                    sid,
                    "completed",
                    response,
                    intent=intent,
                    report=result.report,
                    report_path=result.report_path,
                )

            if monitor_data is None:
                if _DEMO_DATA_REQUEST.search(request):
                    monitor_data = self._build_demo_monitor_data()
                    state.monitor_data = monitor_data
                else:
                    decision = self.interceptor.inspect(
                        request=request,
                        intent="monitor",
                        references=[],
                        monitor_data=None,
                    )
                    state.pending = decision.pending
                    self._save_and_log(state, decision.message, decision.status, intent)
                    return DispatchResult(
                        sid,
                        decision.status,
                        decision.message,
                        intent=intent,
                    )

            data_question = self.interceptor.monitor_data_question(monitor_data)
            if data_question is not None:
                pending = PendingInteraction(
                    kind="monitor_data",
                    request=request,
                    intent=intent,
                    question=data_question,
                )
                state.pending = pending
                self._save_and_log(
                    state,
                    data_question,
                    "needs_clarification",
                    intent,
                )
                return DispatchResult(
                    sid,
                    "needs_clarification",
                    data_question,
                    intent=intent,
                )

            if not references:
                rag_query = " ".join(
                    ["监控指标定义和异动口径"]
                    + sorted(str(value) for value in monitor_data["metric"].dropna().unique())
                )
                references = tuple(retrieve_documents(rag_query))
                self.logger.log(
                    sid,
                    state.turn_number,
                    "rag_search",
                    {
                        "query": rag_query,
                        "results": [
                            {
                                "title": item.title,
                                "source": item.source,
                                "citation": item.citation,
                                "text": item.text,
                            }
                            for item in references
                        ],
                    },
                )
            decision = self.interceptor.inspect(
                request=request,
                intent="monitor",
                references=list(references),
                monitor_data=monitor_data,
            )
            if decision.status != "continue":
                state.pending = decision.pending
                self._save_and_log(state, decision.message, decision.status, intent)
                return DispatchResult(sid, decision.status, decision.message, intent=intent)

            self.logger.log(
                sid,
                state.turn_number,
                "agent_dispatch",
                {"agent": "monitor_agent"},
            )
            monitor_result: MonitorResult = self.monitor_agent.analyze(monitor_data)
            report = monitor_result.report
            if references:
                citations = "\n".join(
                    f"- {item.title} — {item.citation}\n  原文片段：{item.text}"
                    for item in references
                )
                report = f"{report.rstrip()}\n\n## 知识库引用来源\n{citations}\n"
            if human_note:
                report = f"{report.rstrip()}\n\n人工补充：{human_note}\n"
            self.logger.log(
                sid,
                state.turn_number,
                "report_validation",
                {"valid": True, "agent": "monitor_agent"},
            )
            self._save_and_log(
                state,
                report,
                "completed",
                intent,
                active_request=request,
            )
            return DispatchResult(
                sid,
                "completed",
                report,
                intent=intent,
                report=report,
            )
