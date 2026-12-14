from pathlib import Path

import matplotlib

matplotlib.use("Agg")

import matplotlib.pyplot as plt

from analyst_copilot.tool_audit import audited_tool


@audited_tool("plot_tool.plot_m1_trend")
def plot_m1_trend(rows: list[dict[str, object]], output_path: Path) -> Path:
    if not rows:
        raise ValueError("monthly M1 results are required to create a trend plot")
    output_path.parent.mkdir(parents=True, exist_ok=True)
    periods = [str(row["period"]) for row in rows]
    rates = [float(row["m1_bad_rate"]) * 100 for row in rows]

    figure, axis = plt.subplots(figsize=(8, 4.5))
    axis.plot(periods, rates, marker="o", linewidth=2, color="#1565c0")
    axis.set(title="Synthetic M1 bad rate by month", xlabel="Period", ylabel="M1 bad rate (%)")
    axis.grid(axis="y", alpha=0.25)
    figure.tight_layout()
    figure.savefig(output_path, dpi=150)
    plt.close(figure)
    return output_path


@audited_tool("plot_tool.plot_strategy_performance")
def plot_strategy_performance(
    rows: list[dict[str, object]],
    output_path: Path,
) -> Path:
    if not rows:
        raise ValueError("strategy result is required to create a performance plot")
    output_path.parent.mkdir(parents=True, exist_ok=True)
    row = rows[0]
    labels = ["Pass rate", "M1 bad rate among passed"]
    rates = [float(row["pass_rate"]) * 100, float(row["m1_bad_rate"]) * 100]

    figure, axis = plt.subplots(figsize=(7, 4.5))
    bars = axis.bar(labels, rates, color=["#2e7d32", "#ef6c00"])
    axis.bar_label(bars, fmt="%.1f%%")
    axis.set(title="Synthetic admission-rule evaluation", ylabel="Rate (%)")
    axis.set_ylim(0, max(10, max(rates, default=0) * 1.2))
    axis.grid(axis="y", alpha=0.25)
    figure.tight_layout()
    figure.savefig(output_path, dpi=150)
    plt.close(figure)
    return output_path
