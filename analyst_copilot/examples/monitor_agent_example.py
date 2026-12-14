import numpy as np
import pandas as pd
from uuid import uuid4

from analyst_copilot.orchestrator import Orchestrator


def build_demo_monitor_data(seed: int = 20261106) -> pd.DataFrame:
    """Build deterministic fictional M1 time-series data for the monitor demo."""
    rng = np.random.default_rng(seed)
    rows: list[dict[str, str | float]] = []
    periods = (("2026-09", 0.05), ("2026-10", 0.07), ("2026-11", 0.13))
    for period, base_rate in periods:
        for channel, channel_shift in (("digital", 0.02), ("branch", 0.0)):
            for score_band, score_shift in (("low", 0.07), ("mid", 0.02), ("high", -0.02)):
                for segment, segment_shift in (
                    ("everyday", 0.0),
                    ("online", 0.025),
                    ("travel", 0.01),
                ):
                    probability = min(
                        0.8, max(0.0, base_rate + channel_shift + score_shift + segment_shift)
                    )
                    outcomes = rng.binomial(1, probability, size=30)
                    rows.extend(
                        {
                            "period": period,
                            "metric": "m1_bad_rate",
                            "value": float(value),
                            "channel": channel,
                            "score_band": score_band,
                            "segment": segment,
                        }
                        for value in outcomes
                    )
    return pd.DataFrame(rows)


def main() -> None:
    orchestrator = Orchestrator()
    session_id = str(uuid4())
    result = orchestrator.handle(
        "监控近期模拟数据异动",
        session_id=session_id,
        monitor_data=build_demo_monitor_data(),
    )
    print(result.message)
    while result.status != "completed":
        answer = input("人工补充/确认> ").strip()
        result = orchestrator.handle(answer, session_id=session_id)
        print(result.message)


if __name__ == "__main__":
    main()
