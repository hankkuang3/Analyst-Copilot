import pandas as pd
import pytest

from analyst_copilot.agents.base_agent import BaseAgent
from analyst_copilot.agents.monitor_agent import MonitorAgent
from analyst_copilot.agents.topic_agent import TopicAgent
from analyst_copilot.tools.report_renderer import REPORT_WARNING
from rag_knowledge.qa import RetrievedChunk


def _chunk(text: str, source: str) -> RetrievedChunk:
    return RetrievedChunk(
        text=text,
        title="虚构模拟口径",
        source=source,
        version="1.0",
        effective_date="2026-01-01",
        distance=0.1,
    )


def _monitor_sample() -> pd.DataFrame:
    rows: list[dict[str, object]] = []
    for channel, shift in (("digital", 0.3), ("branch", 0.05)):
        for period, offset in (("2026-10", 0.0), ("2026-11", shift)):
            for index in range(20):
                rows.append(
                    {
                        "period": period,
                        "metric": "m1_bad_rate",
                        "value": index / 100 + offset,
                        "channel": channel,
                        "score_band": "mid",
                        "segment": "everyday",
                    }
                )
    return pd.DataFrame(rows)


def test_base_agent_calls_tools_and_validates_report() -> None:
    agent = BaseAgent()

    assert agent.call_tool(lambda value: value + 1, 4) == 5
    valid_report = (
        f"# Report\n\n{REPORT_WARNING}\n\n## Findings\n\n"
        f"## Review\n\n{REPORT_WARNING}\n"
    )
    assert agent.validate_report(valid_report, ("## Findings", "## Review")) == valid_report
    with pytest.raises(ValueError, match="mandatory AI disclaimer"):
        agent.validate_report("# incomplete", ("## Findings",))


def test_topic_agent_plans_natural_language_m1_analysis() -> None:
    plan = TopicAgent().plan("帮我分析近期 M1 坏账抬升的可能原因")

    assert plan.task_type == "m1"
    assert any("PSI" in step for step in plan.steps)
    assert "M1" in plan.rag_query


def test_topic_agent_renders_report_and_preserves_possible_conflicting_sources(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    agent = TopicAgent()
    monkeypatch.setattr(
        agent,
        "retrieve_context",
        lambda query: [
            _chunk("模拟 M1 定义甲。", "metric-a.md"),
            _chunk("模拟 M1 定义乙。", "metric-b.md"),
        ],
    )

    result = agent.analyze("贷中 M1 异动分析")
    try:
        assert result.plan.task_type == "m1"
        assert REPORT_WARNING in result.report
        assert "分析计划：" in result.report
        assert "口径差异需人工确认" in result.report
        assert "模拟 M1 定义甲。" in result.report
        assert "模拟 M1 定义乙。" in result.report
        assert "SELECT period" in result.report
        assert result.report_path.is_file()
    finally:
        result.report_path.unlink(missing_ok=True)


def test_topic_agent_rejects_unrecognized_request() -> None:
    with pytest.raises(ValueError, match="无法识别分析任务"):
        TopicAgent().plan("写一首诗")


def test_monitor_agent_finds_jumps_and_channel_splits_as_hypotheses() -> None:
    result = MonitorAgent().analyze(_monitor_sample())

    assert result.alerts
    assert any(alert["group"].get("channel") == "digital" for alert in result.alerts)
    assert any("digital" in hypothesis for hypothesis in result.root_cause_hypotheses)
    assert all("根因" in hypothesis or "方向" in hypothesis for hypothesis in result.root_cause_hypotheses)
    assert "## 异动简报" in result.report
    assert "## 根因假设清单（待验证）" in result.report
    assert "## 人工复核事项" in result.report
    assert result.report.count(REPORT_WARNING) == 2
    assert any("不判定最终根因" in item for item in result.review_items)


def test_monitor_agent_supports_metric_distribution_shift_detection() -> None:
    sample = _monitor_sample()
    result = MonitorAgent().analyze(sample, dimensions=("channel",))

    assert any("distribution_shift" in alert["alert_types"] for alert in result.alerts)


@pytest.mark.parametrize(
    ("data", "message"),
    [
        (pd.DataFrame({"period": ["2026-10"], "value": [0.1]}), "missing"),
        (
            pd.DataFrame(
                {"period": ["2026-10"], "metric": ["m1"], "value": [0.1]}
            ),
            "at least two distinct periods",
        ),
    ],
)
def test_monitor_agent_rejects_invalid_time_series(
    data: pd.DataFrame, message: str
) -> None:
    with pytest.raises(ValueError, match=message):
        MonitorAgent().analyze(data)
