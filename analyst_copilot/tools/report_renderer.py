from analyst_copilot.tool_audit import audited_tool

REPORT_WARNING = "【本结论由AI生成，仅供分析师参考，必须人工复核，不可直接上线】"


@audited_tool("report_renderer.render_risk_report")
def render_risk_report(
    task: str,
    summary: str,
    metric_lines: list[str],
    knowledge_sources: list[str],
    sql_queries: list[str],
    aggregate_row_count: int,
) -> str:
    """Render a risk-analysis Markdown report without calculating any metrics.

    Args:
        task: Human-readable Singapore credit-card risk-analysis task.
        summary: Already-computed analysis summary and hypotheses.
        metric_lines: Precomputed metric values and calculation parameters.
        knowledge_sources: Preformatted RAG citation lines; conflicting sources
            are preserved as supplied.
        sql_queries: Read-only SQL statements already executed to obtain results.
        aggregate_row_count: Number of aggregate result rows, not raw records.

    Returns:
        A complete Markdown report using the existing risk-topic report template.

    Business boundary:
        This renderer only formats supplied evidence. It does not interpret
        metric values, resolve conflicting Singapore credit-risk definitions,
        recommend strategies, or make credit decisions.
    """
    safe_task = task.replace("\n", " ").strip()
    report = "\n".join(
        [
            f"# 风控分析报告：{safe_task}",
            "",
            REPORT_WARNING,
            "",
            "> 数据说明：本报告仅使用代码生成的虚构模拟观察数据；不是生产数据、策略建议或最终风控决策。",
            "",
            "## 任务拆解",
            "1. 使用模拟数据集执行只读聚合查询。",
            "2. 计算本任务相关指标并检查结果。",
            "3. 检索现有 RAG 知识库作为口径参考，输出溯源。",
            "",
            "## 分析摘要与待验证猜想",
            summary,
            "",
            "## 指标结果与计算参数",
            *metric_lines,
            "",
            "## 知识库引用来源",
            *knowledge_sources,
            "",
            "## 执行的只读 SQL",
            *[f"```sql\n{query}\n```" for query in sql_queries],
            "",
            "## 结果校验",
            f"- 模拟数据记录数：{aggregate_row_count} 个聚合结果行。",
            "- SQL 执行器只接受单条 SELECT，且数据源限定为内存模拟表 `account_performance`。",
            "- 输出为分析猜想，不代表因果关系，不构成策略上线建议或最终风控决定。",
            "",
            REPORT_WARNING,
            "",
        ]
    )
    if REPORT_WARNING not in report:
        raise RuntimeError("Mandatory AI disclaimer missing from generated report")
    return report


@audited_tool("report_renderer.render_monitor_brief")
def render_monitor_brief(
    previous_period: str,
    current_period: str,
    alert_lines: list[str],
    finding_lines: list[str],
    hypotheses: list[str],
    review_items: list[str],
) -> str:
    """Render a monitoring brief from already-computed findings.

    The line arguments are display-ready descriptions produced by the caller;
    this function only places them into the monitoring report template.
    """
    report = "\n".join(
        [
            "# 风控监控异动简报",
            "",
            REPORT_WARNING,
            "",
            f"> 输入数据为合成时序数据；比较周期：{previous_period} -> {current_period}。",
            "",
            "## 异动简报",
            *(alert_lines or ["- 未达到当前配置的均值跳变或 PSI 提示阈值。"]),
            "",
            "## 分维度观察",
            *(finding_lines or ["- 无可用分层结果。"]),
            "",
            "## 根因假设清单（待验证）",
            *[f"- {hypothesis}" for hypothesis in hypotheses],
            "",
            "## 人工复核事项",
            *[f"- {item}" for item in review_items],
            "",
            REPORT_WARNING,
            "",
        ]
    )
    if REPORT_WARNING not in report:
        raise RuntimeError("Mandatory AI disclaimer missing from generated report")
    return report
