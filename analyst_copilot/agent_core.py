from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
import re

import pandas as pd

from analyst_copilot.config import LLMConfig, generate_narrative
from analyst_copilot.mcp_tools.duckdb_tool import DemoReadOnlyDatabase
from analyst_copilot.mcp_tools.metric_tool import bad_debt_recovery_rate
from analyst_copilot.mcp_tools.plot_tool import plot_m1_trend, plot_strategy_performance
from analyst_copilot.tools.duckdb_query import execute_query
from analyst_copilot.tools.rag_retriever import retrieve_documents
from analyst_copilot.tools.report_renderer import REPORT_WARNING, render_risk_report
from analyst_copilot.tools.risk_metrics import (
    calculate_ks,
    calculate_m1_bad_rate,
    calculate_psi,
    calculate_score_migration_matrix,
    calculate_simulated_recovery_rate,
)

PROJECT_DIR = Path(__file__).resolve().parent
REPORT_DIR = PROJECT_DIR / "reports"
_UNSAFE_NARRATIVE = re.compile(
    r"建议|应该|应当|必须|推荐|上线|执行|决策|策略|批准|拒绝|放宽|收紧|"
    r"调高|调低|调整|实施|停止|启用|优化|立即|直接|可考虑|可以考虑|"
    r"可采用|可以采用|可设置|可以设置|确定导致|证明因果",
)

# This agent is strictly an analysis assistant: it must never produce launch-ready strategy
# instructions or final risk decisions. All records queried by the agent are synthetic.


@dataclass(frozen=True)
class AnalysisResult:
    report: str
    report_path: Path


def _classify_task(task: str) -> str:
    normalized = task.lower()
    if re.search(r"回测|准入|通过率|策略评估", normalized):
        return "strategy"
    if re.search(r"m1|坏账抬升|异动|贷中", normalized):
        return "m1"
    raise ValueError("无法识别任务类型，请描述 M1 异动分析或准入规则回测评估")


def _query_rows(database: DemoReadOnlyDatabase, sql: str) -> list[dict[str, object]]:
    return execute_query(sql, database).to_dict(orient="records")


def _safe_name(value: str) -> str:
    return re.sub(r"[^a-zA-Z0-9_-]+", "_", value).strip("_")[:48] or "analysis"


def _run_m1_analysis(database: DemoReadOnlyDatabase) -> tuple[str, list[str], list[str], list[dict[str, object]]]:
    sql_monthly = (
        "SELECT period, COUNT(*) AS account_count, SUM(m1_bad) AS m1_bad_accounts, "
        "AVG(m1_bad::DOUBLE) AS m1_bad_rate "
        "FROM account_performance GROUP BY period ORDER BY period"
    )
    monthly_aggregates = _query_rows(database, sql_monthly)
    monthly = calculate_m1_bad_rate(pd.DataFrame(monthly_aggregates))
    if len(monthly) < 2:
        raise ValueError("At least two monthly cohorts are required for an M1 trend comparison")

    sql_segment = (
        "SELECT segment, COUNT(*) AS account_count, SUM(m1_bad) AS m1_bad_accounts, "
        "AVG(m1_bad::DOUBLE) AS m1_bad_rate "
        "FROM account_performance WHERE period = (SELECT MAX(period) FROM account_performance) "
        "GROUP BY segment ORDER BY segment"
    )
    segments = _query_rows(database, sql_segment)

    sql_score = (
        "SELECT period, score, m1_bad FROM account_performance "
        "WHERE period IN ((SELECT MIN(period) FROM account_performance), "
        "(SELECT MAX(period) FROM account_performance)) ORDER BY period"
    )
    score_rows = _query_rows(database, sql_score)
    score_frame = pd.DataFrame(score_rows)
    psi = calculate_psi(score_frame)
    ks = calculate_ks(score_frame)

    sql_migration = (
        "SELECT account_id, period, score_band FROM account_performance "
        "WHERE period IN ((SELECT MIN(period) FROM account_performance), "
        "(SELECT MAX(period) FROM account_performance)) ORDER BY account_id, period"
    )
    migration_rows = _query_rows(database, sql_migration)
    migration_frame = pd.DataFrame(migration_rows)
    migration = calculate_score_migration_matrix(migration_frame)

    sql_recovery = (
        "SELECT SUM(recovered_amount) AS recovered_amount, "
        "SUM(bad_debt_amount) AS bad_debt_amount FROM account_performance "
        "WHERE period = (SELECT MAX(period) FROM account_performance)"
    )
    recovery_rows = _query_rows(database, sql_recovery)
    recovery_rate = calculate_simulated_recovery_rate(pd.DataFrame(recovery_rows))

    baseline_rate = float(monthly[0]["m1_bad_rate"])
    recent_rate = float(monthly[-1]["m1_bad_rate"])
    narrative = (
        f"模拟数据中 M1 坏账率从 {monthly[0]['period']} 的 {baseline_rate:.1%} "
        f"变化至 {monthly[-1]['period']} 的 {recent_rate:.1%}。"
        f"分数分布 PSI={psi:.4f}，近期分数对 M1 标签的 KS={ks:.4f}。"
    )
    if segments:
        highest = max(segments, key=lambda row: float(row["m1_bad_rate"]))
        narrative += (
            f"近期分群中 {highest['segment']} 的观测 M1 率最高"
            f"（{float(highest['m1_bad_rate']):.1%}），可作为待核查的分层方向。"
        )
    hypothesis = (
        "分数分布变化、分群构成或模拟标签随机波动可能与近期 M1 变化相关；"
        "这些仅是待验证猜想，聚合结果不能证明因果。"
    )
    params = [
        "M1 定义：模拟字段 m1_bad=1 的账户数 / 当期全部模拟账户数。",
        "PSI：基期为最早月份，比较期为最近月份；基期分位数分箱 bins=10，epsilon=1e-6。",
        "KS：最近月份，以 m1_bad 为二元标签、score 为分数。",
        "迁移矩阵：同一合成 account_id 的最早月份与最近月份 score_band 转移计数。",
        f"回收率：最近月份 recovered_amount / bad_debt_amount = {recovery_rate:.4f}。",
    ]
    metric_lines = [
        f"- PSI（bins=10, epsilon=1e-6）：{psi:.6f}",
        f"- KS（近期 score vs m1_bad）：{ks:.6f}",
        f"- 近期回收率：{recovery_rate:.2%}",
        f"- score_band 迁移矩阵（最早月份 -> 最近月份计数）：`{migration}`",
    ]
    queries = [sql_monthly, sql_segment, sql_score, sql_migration, sql_recovery]
    chart = plot_m1_trend(monthly, REPORT_DIR / "plots" / "m1_trend.png")
    metric_lines.append(f"- 趋势图：`{chart.relative_to(PROJECT_DIR)}`")
    return narrative + "\n\n" + hypothesis, queries, params + metric_lines, monthly


def _run_strategy_analysis(
    database: DemoReadOnlyDatabase,
    threshold: int = 620,
) -> tuple[str, list[str], list[str], list[dict[str, object]]]:
    if type(threshold) is not int or not 0 <= threshold <= 1000:
        raise ValueError("threshold must be an integer score in [0, 1000]")
    rule = f"score >= {threshold}"
    sql_strategy = (
        "SELECT period, COUNT(*) AS applicant_count, "
        f"SUM(CASE WHEN {rule} THEN 1 ELSE 0 END) AS passed_accounts, "
        f"AVG(CASE WHEN {rule} THEN m1_bad::DOUBLE ELSE NULL END) AS m1_bad_rate, "
        f"SUM(CASE WHEN {rule} THEN bad_debt_amount ELSE 0 END) AS bad_debt_amount, "
        f"SUM(CASE WHEN {rule} THEN recovered_amount ELSE 0 END) AS recovered_amount "
        "FROM account_performance GROUP BY period ORDER BY period"
    )
    queried = _query_rows(database, sql_strategy)
    sql_count = (
        "SELECT COUNT(*) AS applicant_count, "
        f"SUM(CASE WHEN {rule} THEN 1 ELSE 0 END) AS passed_accounts "
        "FROM account_performance"
    )
    totals = _query_rows(database, sql_count)[0]
    applicants = int(totals["applicant_count"])
    pass_rate = int(totals["passed_accounts"]) / applicants

    summary = (
        f"SELECT SUM(CASE WHEN {rule} THEN 1 ELSE 0 END)::DOUBLE / COUNT(*) AS pass_rate, "
        f"AVG(CASE WHEN {rule} THEN m1_bad::DOUBLE ELSE NULL END) AS m1_bad_rate, "
        f"SUM(CASE WHEN {rule} THEN bad_debt_amount ELSE 0 END) AS bad_debt_amount, "
        f"SUM(CASE WHEN {rule} THEN recovered_amount ELSE 0 END) AS recovered_amount "
        "FROM account_performance"
    )
    overall = _query_rows(database, summary)[0]
    bad_debt = float(overall["bad_debt_amount"])
    recovery_rate = bad_debt_recovery_rate(float(overall["recovered_amount"]), bad_debt)
    monthly = [
        {
            "period": row["period"],
            "pass_rate": int(row["passed_accounts"]) / int(row["applicant_count"]),
            "m1_bad_rate": float(row["m1_bad_rate"]),
        }
        for row in queried
    ]
    weighted_bad_rate = float(overall["m1_bad_rate"])
    narrative = (
        f"模拟准入规则 `{rule}` 共通过 {int(totals['passed_accounts'])}/"
        f"{applicants} 条观察记录，通过率 {pass_rate:.1%}；通过群体的 M1 观测率 "
        f"{weighted_bad_rate:.1%}，模拟坏账回收率 {recovery_rate:.1%}。"
    )
    params = [
        f"准入规则：{rule}（仅用于模拟评估，不是上线建议）。",
        "通过率：规则通过的模拟观察记录数 / 全部模拟观察记录数。",
        "坏账表现：通过群体 m1_bad=1 的观察记录率。",
        "回收率：通过群体 recovered_amount / bad_debt_amount。",
        f"计算结果：通过 {int(totals['passed_accounts'])}/{applicants}，"
        f"M1={weighted_bad_rate:.6f}，回收率={recovery_rate:.6f}。",
    ]
    metric_lines = [
        f"- 总体通过率：{pass_rate:.2%}",
        f"- 通过群体 M1 观测率：{weighted_bad_rate:.2%}",
        f"- 通过群体模拟回收率：{recovery_rate:.2%}",
    ]
    chart = plot_strategy_performance(
        [{"pass_rate": pass_rate, "m1_bad_rate": weighted_bad_rate}],
        REPORT_DIR / "plots" / "strategy_performance.png",
    )
    metric_lines.append(f"- 评估图：`{chart.relative_to(PROJECT_DIR)}`")
    return narrative, [sql_strategy, sql_count, summary], params + metric_lines, monthly


def run_analysis(task: str, config: LLMConfig | None = None) -> AnalysisResult:
    task_type = _classify_task(task)
    database = DemoReadOnlyDatabase()
    try:
        if task_type == "m1":
            narrative, queries, params, rows = _run_m1_analysis(database)
            rag_query = "贷中 M1 逾期坏账指标定义、分群监控和人工复核"
        else:
            narrative, queries, params, rows = _run_strategy_analysis(database)
            rag_query = "信用卡准入规则回测、通过率、逾期指标和评估口径"
    finally:
        database.close()

    # RAG is an evidence source only; it cannot make or approve a final credit decision.
    references = retrieve_documents(rag_query)
    reference_lines = (
        [
            f"- {chunk.title} — {chunk.citation}"
            + (f"，生效日期 {chunk.effective_date}" if chunk.effective_date else "")
            for chunk in references
        ]
        if references
        else ["- 未检索到有效知识库片段。"]
    )

    narrative_text = narrative
    if config is not None:
        generated = generate_narrative(
            config,
            narrative + "\n知识库片段：\n" + "\n".join(chunk.text for chunk in references),
        )
        # Reject model text containing prescriptive or final-decision language.
        if generated and not _UNSAFE_NARRATIVE.search(generated):
            narrative_text = generated

    report_id = datetime.now().strftime("%Y%m%d_%H%M%S_%f")
    report_path = REPORT_DIR / f"{_safe_name(task_type)}_{report_id}.md"
    safe_task = task.replace("\n", " ").strip()
    report = render_risk_report(
        task=safe_task,
        summary=narrative_text,
        metric_lines=params,
        knowledge_sources=reference_lines,
        sql_queries=queries,
        aggregate_row_count=len(rows),
    )

    REPORT_DIR.mkdir(parents=True, exist_ok=True)
    report_path.write_text(report, encoding="utf-8")
    return AnalysisResult(report, report_path)
