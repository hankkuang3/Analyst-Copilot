"""Conversational topic-analysis orchestrator (Phases 1-3).

Bridges free-form analyst wording onto the cockpit analysis engines:

    utterance -> whitelisted slots -> run_analysis -> Markdown report

The LLM (or, in Phase 0/1, plain regex) only fills slots; execution stays
deterministic and reproducible through the existing engines. Missing or
ambiguous slots pause for clarification via ``SessionMemory.pending`` instead of
guessing a caliber.

Two further controlled paths sit on top of the same engines:

* **Phase B historical caliber** — a past-period request is first matched against
  archived reports (``history.lookup_archived_report``); a hit returns the
  archived conclusion labelled 「历史口径」, a miss recomputes with
  ``origin="qa_recompute"`` and is labelled 「当前口径重算」 (never archived as
  history, never indexed).
* **Phase C controlled agent** — for tool-style asks (账龄曲线 / 档位迁移 / 归因
  拆解) an injected planner picks one whitelisted read-only tool and its
  arguments; the loop runs at most ``_AGENT_MAX_STEPS`` calls, feeds the
  deterministic observation back to the planner on failure, and every number is
  produced by the engines — the LLM never computes or writes SQL.
"""

from __future__ import annotations

from dataclasses import dataclass, field
import json
import re
from typing import Any, Callable

from analyst_copilot.session_memory import (
    PendingInteraction,
    SessionMemory,
    SessionState,
)
from analyst_copilot.cockpit.agent_tools import (
    ALLOWED_TOOLS,
    ToolArgumentError,
    run_tool,
)
from analyst_copilot.cockpit.alerts import detect_alerts
from analyst_copilot.cockpit.analysis import run_analysis
from analyst_copilot.cockpit.catalog import Catalog
from analyst_copilot.cockpit.dialogue import (
    DialogueSlots,
    MetricAliasIndex,
    _normalize,
    extract_slots,
    to_analysis_request,
)
from analyst_copilot.cockpit.dialogue_llm import SlotExtractor, extract_slots_with_llm
from analyst_copilot.cockpit import history
from analyst_copilot.cockpit.hitl import BLOCKING_STATUSES, pending_payload
from analyst_copilot.cockpit.glossary import glossary_answer, render_card_markdown
from analyst_copilot.cockpit.reports import ReportNotFoundError, get_report
from analyst_copilot.cockpit.warehouse import CockpitWarehouse
from analyst_copilot.config import LLMConfig

#: Pending kind used while a slot is missing/ambiguous.
SLOT_PENDING_KIND = "topic_slots"
#: Pending kind used when the cockpit engine itself paused (口径冲突/样本不足).
COCKPIT_HITL_KIND = "topic_cockpit_hitl"
#: Pending kind used when the agent planner asked a clarifying question.
AGENT_PENDING_KIND = "agent_clarify"

#: Hard cap on tool calls per turn (controlled loop, never unbounded).
AGENT_MAX_STEPS = 3
#: Planner callable ``(system_prompt, user_prompt) -> str | None``.
AgentPlanner = Callable[[str, str], str | None]

#: Wording that asks for a read-only tool view rather than a topic analysis.
_AGENT_CUES = re.compile(
    r"账龄|vintage|roll\s*rate|迁移|滚动率|归因|拆解|贡献|驱动|贡献度", re.IGNORECASE
)

AGENT_PLAN_PROMPT = """你是风控驾驶舱受控 Agent 的工具选择器（第一步：决策）。
只输出一个 JSON 对象，不要解释、不要写 SQL、不要给出任何数值结论或业务建议。

JSON 字段：
- action: "tool" | "clarify" | "none"
- tool: "analysis" | "attribution" | "vintage" | "rollrate" | null
- args: 对象，仅可包含所选工具的白名单参数
- question: action="clarify" 时的追问（一句话）

工具与白名单参数：
- analysis: {"scenario": "trend|backtest|drilldown", "metric": code 或 null, "as_of": "YYYY-MM" 或 null, "lookback_months": 3-24 或 null, "dimension": "channel|segment|product|region|score_band" 或 null, "filters": {维度: 取值}}
- attribution: {"metric": code, "as_of": "YYYY-MM", "current_period": "YYYY-MM" 或 null, "breakdown": "channel|segment|product|region|score_band", "dimension": 维度 或 null, "value": 取值 或 null}
- vintage: {"bucket": 风险档位 code, "as_of": "YYYY-MM", "max_mob": 1-24}
- rollrate: {"bucket": 风险档位 code, "as_of": "YYYY-MM", "mob_from": 1-24, "mob_to": 1-24}

规则：
1. 只能从上面四个工具中选择；闲聊或与工具无关时 action="none"；缺少执行所需的关键条件（指标/档位/期间）时 action="clarify"。
2. 工具选择优先级：
   - 「账龄 / vintage / 账龄曲线」→ vintage（用户未指定档位时 bucket="fpd30"）
   - 「档位迁移 / 迁移矩阵 / roll-rate / 滚动率」→ rollrate（用户未指定档位时 bucket="mob3_30"，mob_from/mob_to 取该档位默认 MOB）
   - 「归因 / 拆解 / 贡献 / 驱动」→ attribution
   - 「趋势 / 回测 / 专题分析」→ analysis
3. 所有数字、归因、曲线都由确定性引擎计算，你只选择工具与参数，绝不自行计算或编造。
4. args 只能使用提示中列出的键；指标 code、档位 code、期间必须来自提示给出的候选；用户未明确提到期间时 as_of 留 null（引擎默认最新月）。
5. 若上一轮工具返回错误，请根据错误信息给出修正后的参数或 clarify。"""

_METRIC_EXAMPLES = (
    "笔数通过率",
    "放款总量",
    "MOB12-90+ 金额率",
    "FPD 30+ 笔数率",
    "评分 PSI",
)

_DIGITS = re.compile(r"\d+")

#: Wording that asks *what a metric/field means*, not for an analysis run.
_KNOWLEDGE_INTENT = re.compile(
    r"怎么算|如何算|怎么计算|如何计算|计算口径|口径|是什么|什么意思|定义|含义|"
    r"代表什么|怎么来|哪来的|取自|数据来源|字段|表结构"
)

#: Wording that asks for an analysis run; it always wins over the glossary.
_ANALYSIS_INTENT = re.compile(
    r"趋势|回测|拆解|归因|下钻|预警|专题分析|对比|变化|下滑|上升"
)



def _parse_agent_json(raw: str) -> dict[str, Any] | None:
    """Parse the planner's JSON object, tolerating code fences/prose around it."""

    text = (raw or "").strip()
    if not text:
        return None
    start, end = text.find("{"), text.rfind("}")
    if start == -1 or end <= start:
        return None
    try:
        parsed = json.loads(text[start : end + 1])
    except (json.JSONDecodeError, ValueError):
        return None
    return parsed if isinstance(parsed, dict) else None


@dataclass
class DialogueResult:
    """One turn's outcome, serialisable for the REST layer (Phase 3)."""

    status: str
    message: str
    session_id: str
    slots: dict[str, Any] = field(default_factory=dict)
    request: dict[str, Any] | None = None
    payload: dict[str, Any] | None = None
    report_path: str | None = None
    run_id: str | None = None
    hitl_status: str | None = None
    pending: dict[str, Any] | None = None
    slot_source: str | None = None
    history: dict[str, Any] | None = None
    agent: dict[str, Any] | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "status": self.status,
            "message": self.message,
            "session_id": self.session_id,
            "slots": self.slots,
            "request": self.request,
            "run_id": self.run_id,
            "hitl_status": self.hitl_status,
            "report_path": self.report_path,
            "pending": self.pending,
            "slot_source": self.slot_source,
            "history": self.history,
            "agent": self.agent,
            "payload": self.payload,
        }


class DialogueOrchestrator:
    """多轮对话式专题分析入口（趋势 / 回测 / 归因拆解）。"""

    def __init__(
        self,
        *,
        catalog: Catalog,
        warehouse: CockpitWarehouse,
        memory: SessionMemory | None = None,
        config: LLMConfig | None = None,
        slot_llm: SlotExtractor | None = None,
        agent_llm: AgentPlanner | None = None,
    ) -> None:
        self.catalog = catalog
        self.warehouse = warehouse
        self.memory = memory or SessionMemory()
        self.index = MetricAliasIndex(catalog)
        self.config = config
        self.slot_llm = slot_llm
        #: Planner for the controlled agent loop; ``None`` disables the agent.
        self.agent_llm = agent_llm
        #: Where the latest turn's slots came from: ``"llm"`` or ``"regex"``.
        self.slot_source: str | None = None
        #: Optional progress callback ``(event: dict) -> None`` for SSE streaming.
        self.on_step: Callable[[dict[str, Any]], None] | None = None

    def _emit(self, stage: str, label: str, **detail: Any) -> None:
        """Report one progress step to the optional streaming callback."""

        callback = self.on_step
        if callback is None:
            return
        try:
            callback({"stage": stage, "label": label, **detail})
        except Exception:  # noqa: BLE001 - progress reporting must never break a turn
            pass

    # --- slot extraction ---------------------------------------------------
    def _extract_slots(self, text: str) -> tuple[DialogueSlots, dict[str, Any]]:
        """Map wording to slots: LLM-assisted when configured, regex otherwise."""

        if self.config is not None and self.config.provider != "none":
            return extract_slots_with_llm(
                text,
                catalog=self.catalog,
                months=self.warehouse.months,
                index=self.index,
                llm=self.slot_llm,
            )
        return (
            extract_slots(
                text,
                catalog=self.catalog,
                months=self.warehouse.months,
                index=self.index,
            ),
            {"source": "regex", "reason": "llm_disabled"},
        )

    def _stamp(self, result: DialogueResult) -> DialogueResult:
        """Attach the slot provenance to a turn's result."""

        result.slot_source = self.slot_source
        return result

    def handle(
        self,
        message: str,
        *,
        session_id: str = "default",
        persist: bool = True,
        on_step: Callable[[dict[str, Any]], None] | None = None,
    ) -> DialogueResult:
        text = (message or "").strip()
        if not text:
            raise ValueError("message must not be empty")
        self.on_step = on_step
        self._emit("intent", "解析用户意图", text=text[:80])
        state = self.memory.next_turn(session_id, text)

        # Caliber/definition questions ("FPD30 笔数率怎么算") are answered from the
        # deterministic glossary instead of being forced through the analysis flow.
        if state.pending is None:
            card = self._knowledge_card(text)
            if card is not None:
                return self._stamp(self._knowledge(state, card, text, session_id))

        pending = state.pending
        # Phase C: tool-style asks go through the controlled agent loop when a
        # planner is injected. The planner only picks a whitelisted read-only tool
        # plus args; execution and every number stay deterministic.
        agent_continuation = pending is not None and pending.kind == AGENT_PENDING_KIND
        if self.agent_llm is not None and (
            agent_continuation or (pending is None and _AGENT_CUES.search(text))
        ):
            agent_text = (
                f"{str(pending.detail.get('utterance') or '')}\n{text}"
                if agent_continuation
                else text
            )
            decision = self._plan_agent(agent_text)
            if decision is not None:
                state.pending = None
                return self._stamp(
                    self._agent_turn(state, decision, agent_text, session_id)
                )

        chosen: str | None = None
        if pending is not None and pending.kind == SLOT_PENDING_KIND:
            base = str(pending.detail.get("utterance") or "")
            accumulated = f"{base}\n{text}"
            chosen = self._select_candidate(pending, text)
        elif agent_continuation:
            accumulated = f"{str(pending.detail.get('utterance') or '')}\n{text}"
        else:
            accumulated = text
        state.pending = None

        slots, slot_meta = self._extract_slots(accumulated)
        self.slot_source = str(slot_meta.get("source") or "regex")
        if chosen and self.catalog.has_metric(chosen):
            slots.metric_codes = (chosen,)

        # A resolved stability metric can never be drilled down, so reject *before*
        # asking for a breakdown dimension the user could never satisfy.
        guidance = self._unsupported_drilldown(slots)
        if guidance is not None:
            return self._stamp(
                self._guide(state, slots, guidance, accumulated, session_id)
            )

        missing = slots.missing_slots()
        if missing:
            return self._stamp(
                self._ask(state, slots, missing, accumulated, session_id)
            )

        if slots.as_of is None:
            slots.as_of = str(self.warehouse.months[-1])

        alert: dict[str, Any] | None = None
        alert_source: str | None = None
        if slots.scenario == "drilldown":
            alert, alert_source = self._resolve_alert(slots, slots.as_of)

        try:
            request_payload = to_analysis_request(slots, self.catalog, alert=alert)
        except ValueError as exc:
            return self._stamp(
                self._clarify(
                    state,
                    slots,
                    f"按当前条件无法生成分析请求：{exc}。请补充或调整条件。",
                    accumulated,
                    session_id,
                )
            )

        # Phase B: a past period is first matched against archived reports for the
        # exact caliber. A hit serves the archived conclusion (历史口径); a miss is
        # recomputed under the *current* caliber and marked qa_recompute so it can
        # never be served or indexed as history.
        history_meta: dict[str, Any] | None = None
        historical_notice = ""
        if history.is_historical(slots.as_of, self.warehouse.months):
            archived = history.lookup_archived_report(
                scenario=str(slots.scenario),
                as_of=str(slots.as_of),
                metric_code=slots.metric_code,
                filters=dict(slots.filters),
            )
            if archived is not None:
                self._emit(
                    "history_hit",
                    "命中历史归档报告，直接返回历史口径",
                    report_id=archived.get("id"),
                    as_of=str(slots.as_of),
                )
                return self._stamp(
                    self._archived_turn(
                        state,
                        archived,
                        slots,
                        request_payload,
                        accumulated,
                        session_id,
                    )
                )
            self._emit(
                "history_recompute",
                "未找到同口径归档报告，按当前口径重算（不入历史）",
                as_of=str(slots.as_of),
            )
            request_payload["origin"] = "qa_recompute"
            history_meta = history.history_payload(
                "recomputed", str(slots.as_of)
            )
            historical_notice = history.history_notice(
                "recomputed", as_of=str(slots.as_of)
            )

        self._emit(
            "analysis",
            "执行确定性分析引擎",
            scenario=request_payload.get("scenario"),
            metrics=request_payload.get("metrics"),
            as_of=request_payload.get("as_of"),
        )
        try:
            payload = run_analysis(
                self.warehouse,
                self.catalog,
                request_payload,
                persist=persist,
                config=self.config,
            )
        except ValueError as exc:
            return self._stamp(
                self._clarify(
                    state,
                    slots,
                    f"按当前条件无法执行分析：{exc}。请补充或调整条件。",
                    accumulated,
                    session_id,
                )
            )

        hitl = payload.get("hitl") or {}
        hitl_status = str(hitl.get("status") or "continue")
        self._emit(
            "analysis_done",
            "确定性分析完成",
            run_id=payload.get("run_id"),
            hitl_status=hitl_status,
        )
        payload["dialogue"] = {
            "slots": slots.to_dict(),
            "request": request_payload,
            "alert_source": alert_source,
        }
        if history_meta is not None:
            payload["history"] = history_meta
        markdown = str(payload.get("markdown") or "")
        if historical_notice:
            markdown = f"{historical_notice}\n\n{markdown}"

        if hitl_status in BLOCKING_STATUSES:
            question = str(hitl.get("message") or "")
            inner = hitl.get("pending") or {}
            if inner.get("question"):
                question = f"{question} {inner['question']}".strip()
            state.pending = PendingInteraction(
                kind=COCKPIT_HITL_KIND,
                request=accumulated,
                intent=slots.scenario or "topic",
                question=question,
                detail={
                    "utterance": accumulated,
                    "hitl": hitl,
                    "request": request_payload,
                },
            )
            self.memory.save_response(state, markdown, active_request=accumulated)
            result = DialogueResult(
                status=hitl_status,
                message=markdown,
                session_id=session_id,
                slots=slots.to_dict(),
                request=request_payload,
                payload=payload,
                run_id=payload.get("run_id"),
                hitl_status=hitl_status,
                pending=pending_payload(state.pending),
                history=history_meta,
            )
            return self._stamp(result)

        report = payload.get("report") or {}
        message_text = f"{self._echo(slots, alert_source)}\n\n{markdown}"
        self.memory.save_response(state, message_text, active_request=accumulated)
        result = DialogueResult(
            status="completed",
            message=message_text,
            session_id=session_id,
            slots=slots.to_dict(),
            request=request_payload,
            payload=payload,
            report_path=report.get("report_path"),
            run_id=payload.get("run_id"),
            hitl_status=hitl_status,
            history=history_meta,
        )
        return self._stamp(result)

    # --- historical caliber (Phase B) ------------------------------------
    def _archived_turn(
        self,
        state: SessionState,
        archived: dict[str, Any],
        slots: DialogueSlots,
        request_payload: dict[str, Any],
        accumulated: str,
        session_id: str,
    ) -> DialogueResult:
        """Serve an archived report whose caliber matches the asked period."""

        report_id = str(archived.get("id") or "")
        try:
            record = get_report(report_id)
        except (ReportNotFoundError, ValueError):
            content = str(archived.get("content") or "")
        else:
            content = str(record.get("content") or "")
        history_meta = history.history_payload(
            "archived", str(slots.as_of), report=archived
        )
        notice = history.history_notice(
            "archived", as_of=str(slots.as_of), report=archived
        )
        markdown = f"{notice}\n\n{content}".strip()
        message_text = f"{self._echo(slots, None)}\n\n{markdown}"
        public_report = {
            key: value for key, value in archived.items() if key != "content"
        }
        payload = {
            "markdown": markdown,
            "history": history_meta,
            "history_report": public_report,
            "report": public_report,
        }
        self.memory.save_response(state, message_text, active_request=accumulated)
        return DialogueResult(
            status="completed",
            message=message_text,
            session_id=session_id,
            slots=slots.to_dict(),
            request=request_payload,
            payload=payload,
            report_path=archived.get("report_path"),
            history=history_meta,
        )

    # --- controlled agent (Phase C) --------------------------------------
    def _plan_agent(
        self, text: str, *, observation: str | None = None
    ) -> dict[str, Any] | None:
        """Ask the planner for a validation-filtered tool decision.

        Returns ``{"action": "tool", "tool": ..., "args": {...}}`` or
        ``{"action": "clarify", "question": ...}``; ``None`` means the planner is
        unavailable/unsure/invalid and the deterministic slot flow should handle
        the turn instead.
        """

        if self.agent_llm is None:
            return None
        months = self.warehouse.months
        metrics = ", ".join(sorted(self.catalog.metrics))
        buckets = ", ".join(
            f"{bucket.code}（{bucket.name}，DPD≥{bucket.dpd_min}，MOB{bucket.mob}）"
            for bucket in self.catalog.risk_buckets
        )
        lines = [
            f"可用期间：{', '.join(months) if months else '未提供'}",
            f"指标 code 候选：{metrics}",
            f"风险档位候选：{buckets}",
            f"用户原话：{text}",
        ]
        if observation:
            lines.append(f"上一轮工具 observation：{observation}")
        raw = self.agent_llm(AGENT_PLAN_PROMPT, "\n".join(lines))
        if not raw:
            return None
        parsed = _parse_agent_json(raw)
        if parsed is None:
            return None
        action = str(parsed.get("action") or "").strip().lower()
        if action == "clarify":
            question = str(parsed.get("question") or "").strip()
            if not question:
                return None
            return {"action": "clarify", "question": question}
        if action != "tool":
            return None
        tool = str(parsed.get("tool") or "").strip().lower()
        if tool not in ALLOWED_TOOLS or tool == "analysis":
            # ``analysis`` stays on the deterministic slot/engine pipeline.
            return None
        args = parsed.get("args")
        if not isinstance(args, dict):
            args = {}
        return {"action": "tool", "tool": tool, "args": args}

    def _agent_turn(
        self,
        state: SessionState,
        decision: dict[str, Any],
        agent_text: str,
        session_id: str,
    ) -> DialogueResult:
        """Run the bounded decide -> act -> observe loop for one turn."""

        if decision.get("action") == "clarify":
            return self._agent_clarify(
                state, str(decision.get("question") or ""), agent_text, session_id
            )

        steps: list[dict[str, Any]] = []
        current: dict[str, Any] | None = decision
        observation = ""
        outcome = None
        while current is not None and current.get("action") == "tool":
            if len(steps) >= AGENT_MAX_STEPS:
                break
            tool = str(current.get("tool"))
            args = current.get("args") if isinstance(current.get("args"), dict) else {}
            step: dict[str, Any] = {
                "step": len(steps) + 1,
                "tool": tool,
                "args": dict(args),
            }
            self._emit(
                "tool_call",
                f"调用只读工具 {tool}（第 {step['step']} 步）",
                tool=tool,
                args=dict(args),
                step=step["step"],
            )
            try:
                outcome = run_tool(
                    tool, args, warehouse=self.warehouse, catalog=self.catalog
                )
                step["status"] = "ok"
                self._emit(
                    "tool_result",
                    f"工具 {outcome.tool} 返回确定性结果",
                    tool=outcome.tool,
                    observation=outcome.observation,
                )
            except (ToolArgumentError, ValueError) as exc:
                outcome = None
                observation = f"工具调用失败：{exc}"
                step["status"] = "error"
                step["error"] = str(exc)
                self._emit(
                    "tool_error",
                    "工具参数被白名单校验拒绝",
                    tool=tool,
                    error=str(exc),
                )
            steps.append(step)
            if outcome is not None:
                break
            # Observation goes back to the planner for a corrected call, still
            # bounded by AGENT_MAX_STEPS.
            current = self._plan_agent(agent_text, observation=observation)

        if outcome is None:
            if current is not None and current.get("action") == "clarify":
                return self._agent_clarify(
                    state,
                    str(current.get("question") or ""),
                    agent_text,
                    session_id,
                )
            return self._agent_failed(state, steps, observation, session_id)

        agent_meta = {
            "tool": outcome.tool,
            "args": outcome.args,
            "steps": steps,
            "observation": outcome.observation,
            "step_count": len(steps),
        }
        echo = "\n".join(
            [
                "### 受控 Agent 执行回显",
                f"- 工具：`{outcome.tool}`（只读白名单）",
                f"- 参数：`{json.dumps(outcome.args, ensure_ascii=False)}`",
                f"- 步数：{len(steps)}（上限 {AGENT_MAX_STEPS}）",
            ]
        )
        message_text = f"{echo}\n\n{outcome.markdown}"
        payload = dict(outcome.payload)
        payload["markdown"] = outcome.markdown
        payload["agent"] = agent_meta
        self.memory.save_response(state, message_text, active_request=agent_text)
        return DialogueResult(
            status="completed",
            message=message_text,
            session_id=session_id,
            slots={},
            request={"tool": outcome.tool, "args": outcome.args},
            payload=payload,
            agent=agent_meta,
        )

    def _agent_clarify(
        self,
        state: SessionState,
        question: str,
        agent_text: str,
        session_id: str,
    ) -> DialogueResult:
        pending = PendingInteraction(
            kind=AGENT_PENDING_KIND,
            request=agent_text,
            intent="agent_tool",
            question=question,
            detail={"utterance": agent_text},
        )
        state.pending = pending
        message_text = (
            f"### 需要补充信息\n\n{question}\n\n"
            "> 已通过受控 Agent 选择只读工具；所有结论与数字由确定性引擎计算。"
        )
        self.memory.save_response(state, message_text, active_request=agent_text)
        return DialogueResult(
            status="needs_clarification",
            message=message_text,
            session_id=session_id,
            slots={},
            pending=pending_payload(pending),
            agent={"action": "clarify", "question": question},
        )

    def _agent_failed(
        self,
        state: SessionState,
        steps: list[dict[str, Any]],
        observation: str,
        session_id: str,
    ) -> DialogueResult:
        detail = observation or "工具参数未能通过白名单校验"
        message_text = (
            "### 受控 Agent 未能完成本次工具调用\n\n"
            f"{detail}\n\n"
            f"> 已尝试 {len(steps)} 步（上限 {AGENT_MAX_STEPS}），"
            "未产生任何结论；请补充或调整条件后重试。"
        )
        self.memory.save_response(state, message_text, active_request="")
        return DialogueResult(
            status="needs_guidance",
            message=message_text,
            session_id=session_id,
            slots={},
            agent={"action": "failed", "steps": steps, "observation": observation},
        )

    # --- clarification ---------------------------------------------------
    def _ask(
        self,
        state: SessionState,
        slots: DialogueSlots,
        missing: list[str],
        accumulated: str,
        session_id: str,
    ) -> DialogueResult:
        question = self._question_for(missing, slots)
        return self._clarify(state, slots, question, accumulated, session_id)

    def _clarify(
        self,
        state: SessionState,
        slots: DialogueSlots,
        question: str,
        accumulated: str,
        session_id: str,
        *,
        status: str = "needs_clarification",
    ) -> DialogueResult:
        candidates = [
            {"code": candidate.code, "name": candidate.name}
            for candidate in slots.candidates(self.catalog)
        ]
        self._emit("clarify", "需要补充或确认信息", question=question)
        pending = PendingInteraction(
            kind=SLOT_PENDING_KIND,
            request=accumulated,
            intent=slots.scenario or "topic",
            question=question,
            detail={
                "utterance": accumulated,
                "missing": slots.missing_slots(),
                "candidates": candidates,
                "slots": slots.to_dict(),
            },
        )
        state.pending = pending
        message_text = (
            f"### 需要补充信息\n\n{question}\n\n"
            f"> 已识别槽位：{self._partial_echo(slots)}"
        )
        self.memory.save_response(state, message_text, active_request=accumulated)
        return DialogueResult(
            status=status,
            message=message_text,
            session_id=session_id,
            slots=slots.to_dict(),
            pending=pending_payload(pending),
        )

    def _knowledge_card(self, text: str) -> dict[str, Any] | None:
        """Resolve a definition/caliber question to a glossary card, if any."""

        if not _KNOWLEDGE_INTENT.search(text) or _ANALYSIS_INTENT.search(text):
            return None
        months = self.warehouse.months
        if not months:
            return None
        period = str(months[-1])
        card = glossary_answer(text, self.catalog, period)
        if card is not None:
            return card
        # Alias wording (e.g. 放款成功率 → order_disburse_rate) resolves through the
        # dialogue alias index; only a uniquely resolved metric becomes a card.
        resolution = self.index.resolve(_normalize(text))
        if len(resolution.codes) == 1:
            return glossary_answer(resolution.codes[0], self.catalog, period)
        return None

    def _knowledge(
        self,
        state: SessionState,
        card: dict[str, Any],
        text: str,
        session_id: str,
    ) -> DialogueResult:
        """Answer a caliber question without entering the analysis flow."""

        self._emit(
            "knowledge",
            "命中指标口径字典（确定性口径卡片）",
            kind=card.get("kind"),
            code=card.get("code") or card.get("field"),
        )
        message_text = (
            f"{render_card_markdown(card)}\n\n"
            "> 以上口径来自指标目录与仓库字段字典（确定性生成，未经模型改写）。"
            "需要看实际走势或归因时，直接说「近 6 个月 <指标> 趋势」即可。"
        )
        self.memory.save_response(state, message_text, active_request=text)
        return DialogueResult(
            status="knowledge",
            message=message_text,
            session_id=session_id,
            slots={},
            payload={"glossary": card},
        )

    def _unsupported_drilldown(self, slots: DialogueSlots) -> str | None:
        """Explain (early) why a resolved metric cannot be dimension-attributed."""

        if slots.scenario != "drilldown":
            return None
        code = slots.metric_code
        if not code or not self.catalog.has_metric(code):
            return None
        metric = self.catalog.metric(code)
        if metric.domain == "variables":
            return (
                f"`{metric.name}`（{code}）是**分布稳定性指数（PSI/CSI）**，"
                "衡量进件变量当期分布相对基线分布的漂移，不是可按渠道/客群拆分的比率，"
                "因此**不支持 shift-share 归因拆解**。\n\n"
                "可以改为：\n"
                "1. **看漂移来自哪些分箱**：在「指标明细」查看该变量的分箱贡献"
                "（各分箱占比变化对指数的贡献，加总等于同口径 PSI/CSI）；\n"
                "2. **定位业务下滑来源**：改用可拆解比率指标做归因，例如 "
                "`order_pass_rate`（笔数通过率）、`risk_fpd30_order_rate`（FPD30 笔数率）、"
                "`order_disburse_rate`（放款成功率）。"
            )
        if code == "recovery_rate":
            return (
                f"`{metric.name}`（{code}）按**核销发生月**归属，缺少可按渠道/客群复算的分组口径，"
                "暂不支持 shift-share 归因拆解。\n\n"
                "建议改用可拆解比率指标（如 `order_pass_rate` / `risk_fpd30_order_rate`）做归因，"
                "或在「趋势」场景查看回收率时间序列与样本闸门。"
            )
        return None

    def _guide(
        self,
        state: SessionState,
        slots: DialogueSlots,
        message: str,
        accumulated: str,
        session_id: str,
    ) -> DialogueResult:
        """Return actionable guidance without a pending slot question."""

        state.pending = None
        message_text = (
            f"### 暂不支持该分析方式\n\n{message}\n\n"
            f"> 已识别槽位：{self._partial_echo(slots)}"
        )
        self.memory.save_response(state, message_text, active_request=accumulated)
        return DialogueResult(
            status="needs_guidance",
            message=message_text,
            session_id=session_id,
            slots=slots.to_dict(),
            pending=None,
        )

    def _question_for(self, missing: list[str], slots: DialogueSlots) -> str:
        parts: list[str] = []
        if "scenario" in missing:
            parts.append(
                "要做哪类专题分析？（趋势 trend / 回测 backtest / 归因拆解 drilldown）"
            )
        if "metric" in missing:
            examples = "、".join(_METRIC_EXAMPLES)
            parts.append(
                f"要分析哪个指标？请给出指标目录内的名称或编码（例如：{examples}）。"
            )
        if "metric_choice" in missing:
            options = "；".join(
                f"{index}. {candidate.code}（{candidate.name}）"
                for index, candidate in enumerate(
                    slots.candidates(self.catalog), start=1
                )
            )
            parts.append(f"指标存在多个口径，请选择其一：{options}。")
        if "dimension" in missing:
            parts.append(
                "按哪个维度拆解？（channel 渠道 / segment 客群 / "
                "product 产品 / region 地区 / score_band 分数段）"
            )
        return " ".join(parts) or "请补充分析所需的场景、指标与维度信息。"

    @staticmethod
    def _partial_echo(slots: DialogueSlots) -> str:
        found: list[str] = []
        if slots.scenario:
            found.append(f"场景={slots.scenario}")
        if slots.metric_codes:
            found.append(f"指标候选={list(slots.metric_codes)}")
        if slots.dimension:
            found.append(f"维度={slots.dimension}")
        if slots.as_of:
            found.append(f"期间={slots.as_of}")
        if slots.lookback_months:
            found.append(f"回看={slots.lookback_months}个月")
        return "；".join(found) or "暂无可确认槽位"

    def _echo(self, slots: DialogueSlots, alert_source: str | None) -> str:
        metric = self.catalog.metric(str(slots.metric_code))
        lines = [
            "### 解析结果（执行前回显）",
            f"- 场景：`{slots.scenario}`",
            f"- 指标：`{metric.code}`（{metric.name}）",
            f"- 期间：`{slots.as_of}`",
        ]
        if slots.lookback_months:
            lines.append(f"- 回看：{slots.lookback_months} 个月")
        if slots.dimension:
            lines.append(f"- 维度：`{slots.dimension}`")
        if slots.filters:
            lines.append(f"- 筛选：{slots.filters}")
        if alert_source:
            lines.append(f"- 预警来源：`{alert_source}`")
        return "\n".join(lines)

    # --- disambiguation --------------------------------------------------
    @staticmethod
    def _select_candidate(pending: PendingInteraction, message: str) -> str | None:
        candidates = pending.detail.get("candidates") or []
        if not candidates:
            return None
        answer = _normalize(message)
        if not answer:
            return None
        digits = _DIGITS.findall(answer)
        if len(digits) == 1 and len(answer) <= 4:
            index = int(digits[0])
            if 1 <= index <= len(candidates):
                return str(candidates[index - 1].get("code"))
        compact = answer.replace(" ", "")
        for candidate in candidates:
            code = str(candidate.get("code") or "")
            name = _normalize(str(candidate.get("name") or ""))
            if code and code == compact:
                return code
            if name and (answer == name or compact == name.replace(" ", "")):
                return code
        if len(compact) >= 2:
            for candidate in candidates:
                code = str(candidate.get("code") or "")
                name = _normalize(str(candidate.get("name") or ""))
                if code and code in compact:
                    return code
                if name and (answer in name or compact in name.replace(" ", "")):
                    return code
        return None

    # --- drilldown alert -------------------------------------------------
    def _resolve_alert(
        self, slots: DialogueSlots, as_of: str
    ) -> tuple[dict[str, Any], str]:
        metric_code = str(slots.metric_code)
        dimension = next(iter(slots.filters), None) if len(slots.filters) == 1 else None
        value = slots.filters.get(dimension) if dimension else None
        try:
            block = detect_alerts(self.warehouse, self.catalog, as_of, dimension, value)
        except Exception:  # noqa: BLE001 - detection is best-effort context
            block = {}
        for alert in block.get("alerts") or []:
            if (
                alert.get("metric_code") == metric_code
                and alert.get("current_period") == as_of
            ):
                return dict(alert), "detected"
        return (
            {
                "metric_code": metric_code,
                "current_period": as_of,
                "origin": "conversation",
            },
            "synthesized",
        )
