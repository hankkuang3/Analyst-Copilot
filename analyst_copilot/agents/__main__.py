import argparse
from uuid import uuid4

from analyst_copilot.orchestrator import DispatchResult, Orchestrator
from analyst_copilot.examples.monitor_agent_example import build_demo_monitor_data


def _show_result(result: DispatchResult) -> None:
    print(result.message)
    if result.report_path:
        print(f"\n报告已保存：{result.report_path}")


def main() -> None:
    parser = argparse.ArgumentParser(
        description="独立启动专题分析 Agent 或监控异动 Agent（仅虚构模拟数据）"
    )
    commands = parser.add_subparsers(dest="agent", required=True)
    topic = commands.add_parser("topic", help="运行专题分析 Agent")
    topic.add_argument("request", help="自然语言分析需求")
    commands.add_parser("monitor", help="运行内置模拟时序数据的监控 Agent")
    args = parser.parse_args()

    orchestrator = Orchestrator()
    session_id = str(uuid4())
    if args.agent == "topic":
        result = orchestrator.handle(args.request, session_id=session_id)
    else:
        result = orchestrator.handle(
            "监控近期模拟数据异动",
            session_id=session_id,
            monitor_data=build_demo_monitor_data(),
        )
    _show_result(result)
    while result.status != "completed":
        try:
            answer = input("人工补充/确认> ").strip()
        except EOFError:
            break
        if answer:
            result = orchestrator.handle(answer, session_id=session_id)
            _show_result(result)


if __name__ == "__main__":
    main()
