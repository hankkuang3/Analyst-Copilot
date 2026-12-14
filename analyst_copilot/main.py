import argparse
import os
from uuid import uuid4

from analyst_copilot.config import LLMConfig
from analyst_copilot.orchestrator import DispatchResult, Orchestrator


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="新加坡信用卡风控分析师副驾驶（自然语言统一入口，仅限模拟数据）"
    )
    parser.add_argument(
        "--mode",
        choices=("topic", "monitor"),
        help="强制选择专题分析或监控异动模式；不指定时由自然语言自动路由",
    )
    parser.add_argument("request", nargs="?", help="自然语言分析需求；也可输入 case1 / case2")
    return parser


def _show_result(result: DispatchResult) -> None:
    print(result.message)
    if result.report_path:
        print(f"\n报告已保存：{result.report_path}")


def main() -> None:
    args = _build_parser().parse_args()
    config = LLMConfig.from_env()
    orchestrator = Orchestrator(config=config)
    session_id = str(uuid4())
    provider = os.getenv("ANALYST_LLM_PROVIDER", "none")

    if args.request:
        result = orchestrator.handle(
            args.request,
            session_id=session_id,
            mode=args.mode,
        )
        _show_result(result)
        while result.status != "completed":
            try:
                answer = input("人工补充/确认> ").strip()
            except EOFError:
                break
            if not answer:
                continue
            result = orchestrator.handle(
                answer,
                session_id=session_id,
                mode=args.mode,
            )
            _show_result(result)
    else:
        print("风控分析副驾驶已启动。请直接描述需求；输入 exit 或 quit 退出。")
        while True:
            try:
                request = input("你> ").strip()
            except EOFError:
                print()
                break
            if request.lower() in {"exit", "quit"}:
                break
            if not request:
                continue
            result = orchestrator.handle(
                request,
                session_id=session_id,
                mode=args.mode,
            )
            _show_result(result)

    if provider == "none":
        print("提示：当前为本地模板分析；可配置豆包 / qwen-plus / 本地 Ollama 启用 LLM 摘要。")


if __name__ == "__main__":
    main()
