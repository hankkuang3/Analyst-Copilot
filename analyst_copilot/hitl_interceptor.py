from dataclasses import dataclass
import math
import re
from typing import Any

from rag_knowledge.qa import RetrievedChunk

from analyst_copilot.session_memory import PendingInteraction

_METRIC_KEY = re.compile(
    r"\b(?:M\d{1,2}|ODR-\d{1,3}|FPD-\d{1,3}|[A-Z]{2,8}-\d{1,3})\b",
    re.IGNORECASE,
)
_DEFINITION_MARKER = re.compile(
    r"定义|口径|分子|分母|计算为|定义为|表示|指标：|指标是|is defined as|definition",
    re.IGNORECASE,
)
_STRATEGY_RULE = re.compile(
    r"(?:score\s*(?:>=|≥|>|高于|不低于)\s*\d{1,4}|"
    r"(?:演示|示例|默认).{0,12}(?:规则|阈值))",
    re.IGNORECASE,
)
_DEFINITION_LINE = re.compile(r"[^\n。；;]+")


@dataclass(frozen=True)
class ConflictDocument:
    metric: str
    title: str
    source: str
    citation: str
    excerpt: str


@dataclass(frozen=True)
class HITLDecision:
    status: str
    message: str
    references: tuple[RetrievedChunk, ...] = ()
    human_note: str = ""
    pending: PendingInteraction | None = None


class HITLInterceptor:
    """Block report generation until ambiguous definitions or required inputs are resolved."""

    @staticmethod
    def monitor_data_question(data: Any) -> str | None:
        if data is None:
            return (
                "监控异动分析需要时序指标数据。请通过调用接口传入模拟 DataFrame，"
                "或明确回复“使用模拟数据”运行内置演示样本；不会自行构造业务指标值。"
            )
        if not hasattr(data, "columns") or not hasattr(data, "empty"):
            return "请提供包含 period、metric、value 列的模拟 DataFrame。"
        required = {"period", "metric", "value"}
        missing = required.difference(data.columns)
        if missing:
            return f"时序数据缺少必要字段 {', '.join(sorted(missing))}，请补充后再分析。"
        if data.empty:
            return "时序数据为空，请提供至少两个周期的模拟指标观测。"
        if data[["period", "metric", "value"]].isna().any().any():
            return "period、metric、value 存在缺失值，请补全或清理模拟数据后再分析。"
        try:
            values = data["value"].astype(float)
        except (TypeError, ValueError):
            return "value 字段必须是数值，请修正模拟时序数据后再分析。"
        if not all(math.isfinite(value) for value in values):
            return "value 字段包含非有限数值，请修正模拟时序数据后再分析。"
        if data["period"].nunique() < 2:
            return "监控异动至少需要两个周期的数据，请补充前后周期后再分析。"
        return None

    def find_conflicts(
        self,
        references: list[RetrievedChunk],
    ) -> list[ConflictDocument]:
        definitions: dict[str, list[ConflictDocument]] = {}
        for chunk in references:
            metric_keys = {value.upper() for value in _METRIC_KEY.findall(chunk.text)}
            for metric in metric_keys:
                matching_lines = [
                    line.strip()
                    for line in _DEFINITION_LINE.findall(chunk.text)
                    if metric.lower() in line.lower() and _DEFINITION_MARKER.search(line)
                ]
                if not matching_lines:
                    continue
                definitions.setdefault(metric, []).append(
                    ConflictDocument(
                        metric=metric,
                        title=chunk.title,
                        source=chunk.source,
                        citation=chunk.citation,
                        excerpt="；".join(matching_lines),
                    )
                )

        conflicts: list[ConflictDocument] = []
        for metric, candidates in definitions.items():
            distinct_sources = {candidate.source for candidate in candidates}
            distinct_definitions = {
                re.sub(r"\s+", "", candidate.excerpt).lower()
                for candidate in candidates
            }
            if len(distinct_sources) > 1 and len(distinct_definitions) > 1:
                conflicts.extend(candidates)
        return conflicts

    def inspect(
        self,
        *,
        request: str,
        intent: str,
        references: list[RetrievedChunk],
        monitor_data: Any = None,
    ) -> HITLDecision:
        conflicts = self.find_conflicts(references)
        if conflicts:
            lines = [
                f"- {item.metric}: {item.title} — {item.citation} ({item.source})\n"
                f"  检索原文：{item.excerpt}"
                for item in conflicts
            ]
            prompt = (
                "检测到同一指标存在多份不同口径，已暂停分析结论。"
                "请明确选择要采用的文档来源（回复文档文件名或引用），"
                "或说明暂不确认。\n"
                + "\n".join(lines)
            )
            pending = PendingInteraction(
                kind="conflict",
                request=request,
                intent=intent,
                question=prompt,
                references=references,
                detail={"conflicts": conflicts},
            )
            return HITLDecision("blocked_conflict", prompt, pending=pending)

        if intent == "topic":
            if not references:
                question = (
                    "知识库没有返回相关指标口径。请提供要采用的指标定义/计算口径，"
                    "或补充可检索的模拟文档；确认前不会生成结论。"
                )
                pending = PendingInteraction(
                    kind="missing_definition",
                    request=request,
                    intent=intent,
                    question=question,
                )
                return HITLDecision("needs_clarification", question, pending=pending)
            requested_metrics = {
                value.upper()
                for value in _METRIC_KEY.findall(request)
                if value.upper() in {"M1"} or value.upper().startswith(("ODR-", "FPD-"))
            }
            if re.search(r"回测|准入|通过率|策略评估", request, re.IGNORECASE):
                requested_metrics.add("M1")
            undefined_metrics = [
                metric
                for metric in requested_metrics
                if not any(
                    metric.lower() in chunk.text.lower()
                    and _DEFINITION_MARKER.search(chunk.text)
                    for chunk in references
                )
            ]
            if undefined_metrics:
                question = (
                    "知识库未找到以下指标的明确口径："
                    + "、".join(sorted(undefined_metrics))
                    + "。请提供要采用的模拟指标定义/计算口径；确认前不会生成结论。"
                )
                pending = PendingInteraction(
                    kind="missing_definition",
                    request=request,
                    intent=intent,
                    question=question,
                    references=references,
                    detail={"metrics": undefined_metrics},
                )
                return HITLDecision("needs_clarification", question, pending=pending)

            if re.search(r"回测|准入|通过率|策略评估", request, re.IGNORECASE) and not _STRATEGY_RULE.search(
                request
            ):
                question = (
                    "请提供本次离线回测的准入条件/阈值（例如 score >= 620），"
                    "或明确回复“使用演示规则 score >= 620”。确认前不会代填规则。"
                )
                pending = PendingInteraction(
                    kind="strategy_rule",
                    request=request,
                    intent=intent,
                    question=question,
                    references=references,
                )
                return HITLDecision("needs_clarification", question, pending=pending)

        if intent == "monitor":
            question = self.monitor_data_question(monitor_data)
            if question is not None:
                pending = PendingInteraction(
                    kind="monitor_data",
                    request=request,
                    intent=intent,
                    question=question,
                    references=references,
                )
                return HITLDecision("needs_clarification", question, pending=pending)

            metrics = {str(value) for value in monitor_data["metric"].dropna().unique()}
            undefined_metrics = [
                metric
                for metric in metrics
                if not any(
                    metric.casefold() in chunk.text.casefold()
                    and _DEFINITION_MARKER.search(chunk.text)
                    for chunk in references
                )
            ]
            if undefined_metrics:
                question = (
                    "知识库未找到以下监控指标的明确口径："
                    + "、".join(sorted(undefined_metrics))
                    + "。请提供要采用的模拟指标定义/计算口径；确认前不会生成异动结论。"
                )
                pending = PendingInteraction(
                    kind="missing_definition",
                    request=request,
                    intent=intent,
                    question=question,
                    references=references,
                    detail={"metrics": undefined_metrics},
                )
                return HITLDecision("needs_clarification", question, pending=pending)

        return HITLDecision("continue", "人工拦截检查通过。", tuple(references))

    def resolve(
        self,
        pending: PendingInteraction,
        response: str,
    ) -> HITLDecision:
        answer = response.strip()
        if pending.kind == "conflict":
            conflicts: list[ConflictDocument] = pending.detail["conflicts"]
            matching_sources = {
                item.source
                for item in conflicts
                if item.source.lower() in answer.lower()
                or item.title.lower() in answer.lower()
                or item.citation.lower() in answer.lower()
            }
            if len(matching_sources) != 1:
                return HITLDecision(
                    "blocked_conflict",
                    pending.question
                    + "\n请只选择一个来源，或回复“暂不确认”。",
                    pending=pending,
                )
            selected_source = next(iter(matching_sources))
            selected = tuple(
                chunk for chunk in pending.references if chunk.source == selected_source
            )
            note = f"分析师已确认采用知识来源 {selected_source}；该选择不代表系统自动裁定口径。"
            return HITLDecision("continue", "口径来源已由用户选择。", selected, note)

        if pending.kind == "strategy_rule":
            if re.search(r"演示|示例|默认", answer, re.IGNORECASE):
                answer = "使用演示规则 score >= 620"
            rule_matches = re.findall(
                r"(?:score\s*(?:>=|≥|>|高于|不低于)\s*\d{1,4}|"
                r"(?:阈值|规则)\s*(?:为|改为|调整为|设为|=|:)?\s*\d{1,4})",
                answer,
                re.IGNORECASE,
            )
            if not rule_matches:
                return HITLDecision("needs_clarification", pending.question, pending=pending)
            return HITLDecision(
                "continue",
                "已收到准入条件。",
                tuple(pending.references),
                f"用户补充的离线回测准入条件：{answer}",
            )

        if pending.kind == "monitor_data":
            if re.search(r"模拟|示例|demo", answer, re.IGNORECASE):
                return HITLDecision("continue", "用户明确选择内置模拟数据。", human_note=answer)
            return HITLDecision(
                "needs_clarification",
                pending.question,
                pending=pending,
            )

        if pending.kind == "missing_definition":
            if len(answer) < 8:
                return HITLDecision(
                    "needs_clarification",
                    "请提供足够明确的指标定义或计算口径后再继续。",
                    pending=pending,
                )
            metrics = pending.detail.get("metrics", [])
            metric_label = f"{'、'.join(metrics)} " if metrics else ""
            supplied = RetrievedChunk(
                text=f"{metric_label}用户提供的指标口径（待人工复核）：{answer}",
                title="分析师补充口径",
                source="analyst-confirmed-input",
                version="user-provided",
                effective_date="",
                distance=0.0,
            )
            return HITLDecision(
                "continue",
                "已收到用户提供的口径说明。",
                references=(supplied,),
                human_note=f"用户提供的口径说明（待人工复核）：{answer}",
            )

        raise ValueError(f"Unknown pending HITL interaction: {pending.kind}")
