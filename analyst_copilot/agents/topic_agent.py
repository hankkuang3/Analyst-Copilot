from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
import re

from rag_knowledge.qa import RetrievedChunk

from analyst_copilot.agent_core import (
    REPORT_DIR,
    _UNSAFE_NARRATIVE,
    _run_m1_analysis,
    _run_strategy_analysis,
    _safe_name,
)
from analyst_copilot.agents.base_agent import BaseAgent
from analyst_copilot.config import LLMConfig, generate_narrative
from analyst_copilot.mcp_tools.duckdb_tool import DemoReadOnlyDatabase
from analyst_copilot.tools.report_renderer import render_risk_report


@dataclass(frozen=True)
class AnalysisPlan:
    task_type: str
    title: str
    steps: tuple[str, ...]
    rag_query: str


@dataclass(frozen=True)
class TopicResult:
    plan: AnalysisPlan
    report: str
    report_path: Path


class TopicAgent(BaseAgent):
    """Plan and execute a synthetic-data credit-risk topic analysis."""

    def plan(self, request: str) -> AnalysisPlan:
        """Map a natural-language request to a bounded, reviewable analysis plan."""
        normalized = request.lower()
        if re.search(r"回测|准入|通过率|策略评估", normalized):
            return AnalysisPlan(
                task_type="strategy",
                title="准入规则离线回测专题分析",
                steps=(
                    "使用固定模拟准入规则汇总通过率和通过客群 M1 表现。",
                    "计算通过客群的模拟回收率并核对 SQL 结果。",
                    "检索相关口径，整理分析结论与人工复核事项。",
                ),
                rag_query="信用卡准入规则回测、通过率、逾期指标和评估口径",
            )
        if re.search(r"m1|坏账抬升|异动|贷中", normalized):
            return AnalysisPlan(
                task_type="m1",
                title="贷中 M1 异动专题分析",
                steps=(
                    "比较模拟月度 M1 率及近期客群表现。",
                    "计算 score 分布 PSI、KS、分数段迁移和模拟回收率。",
                    "检索相关口径，整理待验证猜想与人工复核事项。",
                ),
                rag_query="贷中 M1 逾期坏账指标定义、分群监控和人工复核",
            )
        raise ValueError("无法识别分析任务，请描述 M1 异动或准入规则回测")

    def analyze(
        self,
        request: str,
        config: LLMConfig | None = None,
        references: list[RetrievedChunk] | None = None,
        human_note: str = "",
    ) -> TopicResult:
        """Run the planned analysis and render a traceable Markdown report.

        The agent only analyzes fictional observations. It highlights multiple
        relevant knowledge chunks for human comparison and never confirms a
        disputed definition or emits a strategy deployment instruction.
        """
        plan = self.plan(request)
        database = DemoReadOnlyDatabase()
        try:
            if plan.task_type == "m1":
                runner = _run_m1_analysis
                result = self.call_tool(runner, database)
            else:
                threshold = _strategy_threshold(request)
                result = self.call_tool(
                    _run_strategy_analysis,
                    database,
                    threshold=threshold,
                )
            summary, sql_queries, metric_lines, aggregate_rows = result
        finally:
            database.close()

        if references is None:
            references = self.retrieve_context(plan.rag_query)
        knowledge_sources = [
            f"- {chunk.title} — {chunk.citation}"
            + (f"，生效日期 {chunk.effective_date}" if chunk.effective_date else "")
            + f"\n  原文片段：{chunk.text}"
            for chunk in references
        ]
        if not knowledge_sources:
            knowledge_sources = ["- 未检索到有效知识库片段，请人工确认口径。"]
        elif len(references) > 1:
            knowledge_sources.insert(
                0,
                "- 检索到多条相关片段，口径差异需人工确认；Agent 不做仲裁。",
            )

        planned_summary = (
            f"分析计划：{'；'.join(plan.steps)}\n\n"
            f"{summary}\n\n"
            "复核边界：以下结果均为模拟数据上的描述性分析，不判定最终根因，"
            "不生成可直接上线的策略或最终风控决策。"
        )
        if human_note:
            planned_summary += f"\n\n人工补充/确认：{human_note}"
        if config is not None:
            generated = generate_narrative(
                config,
                planned_summary
                + "\n检索到的原文：\n"
                + "\n".join(chunk.text for chunk in references),
            )
            if generated and not _UNSAFE_NARRATIVE.search(generated):
                planned_summary = generated

        report = self.call_tool(
            render_risk_report,
            task=request,
            summary=planned_summary,
            metric_lines=metric_lines,
            knowledge_sources=knowledge_sources,
            sql_queries=sql_queries,
            aggregate_row_count=len(aggregate_rows),
        )
        report = self.validate_report(
            report,
            (
                "## 分析摘要与待验证猜想",
                "## 指标结果与计算参数",
                "## 知识库引用来源",
                "## 执行的只读 SQL",
            ),
        )

        REPORT_DIR.mkdir(parents=True, exist_ok=True)
        report_path = REPORT_DIR / (
            f"topic_{_safe_name(plan.task_type)}_"
            f"{datetime.now().strftime('%Y%m%d_%H%M%S_%f')}.md"
        )
        report_path.write_text(report, encoding="utf-8")
        return TopicResult(plan, report, report_path)


def _strategy_threshold(request: str) -> int:
    matches = re.findall(
        r"(?:score\s*(?:>=|≥|>|高于|不低于)\s*|(?:阈值|规则)\s*"
        r"(?:改成|改为|调整为|设为|为|=|:)?\s*)(\d{1,4})",
        request,
        re.IGNORECASE,
    )
    if not matches:
        raise ValueError("Strategy analysis requires an explicit confirmed score threshold")
    threshold = int(matches[-1])
    if not 0 <= threshold <= 1000:
        raise ValueError("Confirmed score threshold must be in [0, 1000]")
    return threshold
