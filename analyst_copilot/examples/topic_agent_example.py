from uuid import uuid4

from analyst_copilot.orchestrator import Orchestrator


def main() -> None:
    orchestrator = Orchestrator()
    session_id = str(uuid4())
    result = orchestrator.handle(
        "帮我分析近期 M1 坏账抬升的可能原因",
        session_id=session_id,
    )
    print(result.message)
    while result.status != "completed":
        answer = input("人工补充/确认> ").strip()
        result = orchestrator.handle(answer, session_id=session_id)
        print(result.message)
    if result.report_path:
        print(f"\n报告已保存：{result.report_path}")


if __name__ == "__main__":
    main()
