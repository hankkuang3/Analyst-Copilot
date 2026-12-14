"""Conversational topic-analysis orchestrator (Phase 1).

Bridges free-form analyst wording onto the cockpit analysis engines:

    utterance -> whitelisted slots -> run_analysis -> Markdown report

The LLM (or, in Phase 0/1, plain regex) only fills slots; execution stays
deterministic and reproducible through the existing engines. Missing or
ambiguous slots pause for clarification via ``SessionMemory.pending`` instead of
guessing a caliber.
"""

from __future__ import annotations

from dataclasses import dataclass, field
import re
from typing import Any

from analyst_copilot.session_memory import (
    PendingInteraction,
    SessionMemory,
    SessionState,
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
from analyst_copilot.cockpit.hitl import BLOCKING_STATUSES, pending_payload
from analyst_copilot.cockpit.glossary import glossary_answer, render_card_markdown
from analyst_copilot.cockpit.warehouse import CockpitWarehouse
from analyst_copilot.config import LLMConfig

#: Pending kind used while a slot is missing/ambiguous.
SLOT_PENDING_KIND = "topic_slots"
#: Pending kind used when the cockpit engine itself paused (口径冲突/样本不足).
COCKPIT_HITL_KIND = "topic_cockpit_hitl"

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
    ) -> None:
        self.catalog = catalog
        self.warehouse = warehouse
        self.memory = memory or SessionMemory()
        self.index = MetricAliasIndex(catalog)
        self.config = config
        self.slot_llm = slot_llm
        #: Where the latest turn's slots came from: ``"llm"`` or ``"regex"``.
        self.slot_source: str | None = None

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
    ) -> DialogueResult:
        text = (message or "").strip()
        if not text:
            raise ValueError("message must not be empty")
        state = self.memory.next_turn(session_id, text)

        # Caliber/definition questions ("FPD30 笔数率怎么算") are answered from the
        # deterministic glossary instead of being forced through the analysis flow.
        if state.pending is None:
            card = self._knowledge_card(text)
            if card is not None:
                return self._stamp(self._knowledge(state, card, text, session_id))

        pending = state.pending
        chosen: str | None = None
        if pending is not None and pending.kind == SLOT_PENDING_KIND:
            base = str(pending.detail.get("utterance") or "")
            accumulated = f"{base}\n{text}"
            chosen = self._select_candidate(pending, text)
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
        payload["dialogue"] = {
            "slots": slots.to_dict(),
            "request": request_payload,
            "alert_source": alert_source,
        }
        markdown = str(payload.get("markdown") or "")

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
        )
        return self._stamp(result)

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
        return glossary_answer(text, self.catalog, str(months[-1]))

    def _knowledge(
        self,
        state: SessionState,
        card: dict[str, Any],
        text: str,
        session_id: str,
    ) -> DialogueResult:
        """Answer a caliber question without entering the analysis flow."""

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
