import json

import pandas as pd

from analyst_copilot.call_logger import CallLogger
from analyst_copilot.orchestrator import Orchestrator
from analyst_copilot.session_memory import SessionMemory
from analyst_copilot.tools.report_renderer import REPORT_WARNING
from rag_knowledge.qa import RetrievedChunk


def _chunk(text: str, source: str) -> RetrievedChunk:
    return RetrievedChunk(
        text=text,
        title=f"虚构文档 {source}",
        source=source,
        version="1.0",
        effective_date="2026-01-01",
        distance=0.1,
    )


def test_intent_router_distinguishes_topic_and_monitor() -> None:
    assert Orchestrator.classify_intent("分析近期 M1 坏账抬升原因") == "topic"
    assert Orchestrator.classify_intent("监控近期 M1 指标异动") == "monitor"
    assert Orchestrator.classify_intent("你好") is None


def test_conflicting_metric_definitions_pause_before_topic_agent(
    tmp_path, monkeypatch
) -> None:
    from analyst_copilot import orchestrator as orchestrator_module

    references = [
        _chunk("M1 定义：模拟逾期账户数除以观察账户数。", "m1_definition_a.md"),
        _chunk("M1 定义：模拟逾期余额除以总余额。", "m1_definition_b.md"),
    ]
    monkeypatch.setattr(
        orchestrator_module,
        "retrieve_documents",
        lambda query: references,
    )
    agent = orchestrator_module.TopicAgent()
    analyze_calls: list[dict[str, object]] = []
    original_analyze = agent.analyze

    def observe_analyze(*args, **kwargs):
        analyze_calls.append(kwargs)
        return original_analyze(*args, **kwargs)

    monkeypatch.setattr(agent, "analyze", observe_analyze)
    orchestrator = Orchestrator(
        topic_agent=agent,
        memory=SessionMemory(),
        logger=CallLogger(tmp_path / "calls.jsonl"),
    )

    blocked = orchestrator.handle(
        "帮我分析近期 M1 坏账抬升",
        session_id="conflict-session",
    )

    assert blocked.status == "blocked_conflict"
    assert "m1_definition_a.md" in blocked.message
    assert "m1_definition_b.md" in blocked.message
    assert not analyze_calls

    completed = orchestrator.handle(
        "m1_definition_a.md",
        session_id="conflict-session",
    )
    try:
        assert completed.status == "completed"
        assert analyze_calls
        assert "m1_definition_a.md" in completed.report
        assert "m1_definition_b.md" not in completed.report
        assert REPORT_WARNING in completed.report
    finally:
        if completed.report_path:
            completed.report_path.unlink(missing_ok=True)


def test_missing_strategy_rule_requests_clarification_then_uses_user_condition(
    tmp_path, monkeypatch
) -> None:
    from analyst_copilot import orchestrator as orchestrator_module

    reference = _chunk(
        "M1 定义：模拟逾期账户数除以观察账户数。score 准入评分口径说明。",
        "score_dictionary.md",
    )
    monkeypatch.setattr(
        orchestrator_module,
        "retrieve_documents",
        lambda query: [reference],
    )
    orchestrator = Orchestrator(
        memory=SessionMemory(),
        logger=CallLogger(tmp_path / "calls.jsonl"),
    )

    waiting = orchestrator.handle(
        "请做准入规则回测并分析通过率",
        session_id="strategy-session",
    )

    assert waiting.status == "needs_clarification"
    assert "提供本次离线回测的准入条件" in waiting.message

    completed = orchestrator.handle(
        "score >= 650",
        session_id="strategy-session",
    )
    try:
        assert completed.status == "completed"
        assert "准入规则：score >= 650" in completed.report
    finally:
        if completed.report_path:
            completed.report_path.unlink(missing_ok=True)


def test_case2_keeps_strategy_route_after_m1_definition_is_supplied(
    tmp_path, monkeypatch
) -> None:
    from analyst_copilot import orchestrator as orchestrator_module

    reference = _chunk(
        "score 是虚构的准入评分，仅用于离线演示。",
        "score_dictionary.md",
    )
    monkeypatch.setattr(
        orchestrator_module,
        "retrieve_documents",
        lambda query: [reference],
    )
    orchestrator = Orchestrator(
        memory=SessionMemory(),
        logger=CallLogger(tmp_path / "calls.jsonl"),
    )

    waiting = orchestrator.handle("case2", session_id="case2-strategy-session")
    assert waiting.status == "needs_clarification"
    assert "M1" in waiting.message

    completed = orchestrator.handle(
        "M1 定义为模拟 M1 逾期账户数除以观察账户数。",
        session_id="case2-strategy-session",
    )
    try:
        assert completed.status == "completed"
        assert "准入规则：score >= 620" in completed.report
        assert "总体通过率" in completed.report
        assert "模拟准入规则" in completed.report
    finally:
        if completed.report_path:
            completed.report_path.unlink(missing_ok=True)


def test_monitor_intent_routes_and_requests_missing_time_series_data(
    tmp_path,
) -> None:
    orchestrator = Orchestrator(
        memory=SessionMemory(),
        logger=CallLogger(tmp_path / "calls.jsonl"),
    )

    result = orchestrator.handle(
        "监控 M1 指标异动",
        session_id="monitor-session",
    )

    assert result.intent == "monitor"
    assert result.status == "needs_clarification"
    assert "需要时序指标数据" in result.message


def test_monitor_waits_for_metric_definition_then_runs_agent(
    tmp_path, monkeypatch
) -> None:
    from analyst_copilot import orchestrator as orchestrator_module

    sample = pd.DataFrame(
        [
            {
                "period": period,
                "metric": "m1_bad_rate",
                "value": value,
                "channel": "digital",
                "score_band": "mid",
                "segment": "everyday",
            }
            for period, values in (
                ("2026-10", [0.01, 0.02, 0.03, 0.04]),
                ("2026-11", [0.08, 0.09, 0.1, 0.11]),
            )
            for value in values
        ]
    )
    monkeypatch.setattr(orchestrator_module, "retrieve_documents", lambda query: [])
    orchestrator = Orchestrator(
        memory=SessionMemory(),
        logger=CallLogger(tmp_path / "calls.jsonl"),
    )

    waiting = orchestrator.handle(
        "监控 M1 指标异动",
        session_id="monitor-definition-session",
        monitor_data=sample,
    )

    assert waiting.status == "needs_clarification"
    assert "指标的明确口径" in waiting.message

    completed = orchestrator.handle(
        "m1_bad_rate 定义为模拟 M1 逾期账户数除以观察账户数",
        session_id="monitor-definition-session",
    )
    try:
        assert completed.status == "completed"
        assert "## 异动简报" in completed.report
        assert "## 人工复核事项" in completed.report
        assert "用户提供的指标口径" in completed.report
    finally:
        if completed.report_path:
            completed.report_path.unlink(missing_ok=True)


def test_session_memory_applies_follow_up_condition_changes(
    tmp_path, monkeypatch
) -> None:
    from analyst_copilot import orchestrator as orchestrator_module

    reference = _chunk(
        "M1 定义：模拟逾期账户数除以观察账户数。准入评分口径说明。",
        "score_rules.md",
    )
    monkeypatch.setattr(
        orchestrator_module,
        "retrieve_documents",
        lambda query: [reference],
    )
    memory = SessionMemory()
    orchestrator = Orchestrator(
        memory=memory,
        logger=CallLogger(tmp_path / "calls.jsonl"),
    )

    first = orchestrator.handle(
        "准入规则回测 score >= 620",
        session_id="follow-up-session",
    )
    follow_up = orchestrator.handle(
        "阈值改成 650",
        session_id="follow-up-session",
    )

    try:
        assert first.status == "completed"
        assert follow_up.status == "completed"
        assert "准入规则：score >= 650" in follow_up.report
        assert len(memory.history("follow-up-session")) == 4
    finally:
        if first.report_path:
            first.report_path.unlink(missing_ok=True)
        if follow_up.report_path:
            follow_up.report_path.unlink(missing_ok=True)


def test_orchestrator_persists_rag_and_tool_call_records(tmp_path, monkeypatch) -> None:
    from analyst_copilot import orchestrator as orchestrator_module

    reference = _chunk("M1 定义：模拟逾期账户占观察账户的比例。", "m1.md")
    monkeypatch.setattr(
        orchestrator_module,
        "retrieve_documents",
        lambda query: [reference],
    )
    log_path = tmp_path / "tool_calls.jsonl"
    orchestrator = Orchestrator(
        memory=SessionMemory(),
        logger=CallLogger(log_path),
    )

    result = orchestrator.handle(
        "分析 M1 坏账抬升",
        session_id="audit-session",
    )
    try:
        assert result.status == "completed"
        records = [
            json.loads(line)
            for line in log_path.read_text(encoding="utf-8").splitlines()
        ]
        assert any(record["event"] == "rag_search" for record in records)
        tool_names = {
            record["details"].get("tool")
            for record in records
            if record["event"] == "tool_call"
        }
        assert "duckdb_query.execute_query" in tool_names
        assert "risk_metrics.calculate_psi" in tool_names
        assert "metric_tool.population_stability_index" in tool_names
        assert "plot_tool.plot_m1_trend" in tool_names
        assert "report_renderer.render_risk_report" in tool_names
    finally:
        if result.report_path:
            result.report_path.unlink(missing_ok=True)
