import pytest

from analyst_copilot.main import _build_parser
from analyst_copilot.orchestrator import Orchestrator


@pytest.mark.parametrize("mode", ["topic", "monitor"])
def test_cli_parser_accepts_explicit_mode(mode: str) -> None:
    args = _build_parser().parse_args(["--mode", mode, "M1 异动分析"])

    assert args.mode == mode
    assert args.request == "M1 异动分析"


def test_legacy_case_alias_remains_supported() -> None:
    args = _build_parser().parse_args(["case2"])

    assert args.mode is None
    assert args.request == "case2"


def test_explicit_mode_overrides_natural_language_routing(tmp_path, monkeypatch) -> None:
    from analyst_copilot import orchestrator as orchestrator_module

    monkeypatch.setattr(orchestrator_module, "retrieve_documents", lambda query: [])
    orchestrator = Orchestrator(
        logger=orchestrator_module.CallLogger(tmp_path / "calls.jsonl")
    )

    result = orchestrator.handle(
        "監控 M1 指標異動",
        session_id="forced-topic-mode",
        mode="topic",
    )

    assert result.intent == "topic"
    assert result.status == "needs_clarification"


def test_orchestrator_rejects_unknown_mode() -> None:
    with pytest.raises(ValueError, match="mode must be"):
        Orchestrator().handle("M1 分析", mode="unknown")
