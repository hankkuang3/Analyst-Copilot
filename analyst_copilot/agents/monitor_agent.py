from dataclasses import dataclass
from typing import Any

import numpy as np
import pandas as pd

from analyst_copilot.agents.base_agent import BaseAgent
from analyst_copilot.mcp_tools.metric_tool import population_stability_index
from analyst_copilot.tool_audit import audited_tool
from analyst_copilot.tools.report_renderer import render_monitor_brief

_DEFAULT_DIMENSIONS = ("channel", "score_band", "segment", "customer_segment")


@dataclass(frozen=True)
class MonitorResult:
    report: str
    alerts: tuple[dict[str, Any], ...]
    root_cause_hypotheses: tuple[str, ...]
    review_items: tuple[str, ...]


class MonitorAgent(BaseAgent):
    """Detect synthetic time-series changes and describe reviewable hypotheses."""

    @audited_tool("monitor_agent.analyze")
    def analyze(
        self,
        data: pd.DataFrame,
        dimensions: tuple[str, ...] | None = None,
        relative_jump_threshold: float = 0.2,
        absolute_jump_threshold: float = 0.02,
        psi_threshold: float = 0.1,
    ) -> MonitorResult:
        """Compare the latest two periods and automatically inspect available groups.

        Args:
            data: Synthetic time-series observations with ``period``, ``metric``,
                and numeric ``value`` columns. Optional dimensions include
                channel, score band, segment, or customer segment.
            dimensions: Explicit grouping dimensions. When omitted, all known
                dimension columns present in the input are used.
            relative_jump_threshold: Relative absolute change in group means
                required to flag a jump (default 20%).
            absolute_jump_threshold: Absolute mean change floor to flag a jump
                (default 0.02, useful for rates).
            psi_threshold: Distribution-shift threshold for descriptive PSI.

        Returns:
            A report with detected changes, subgroup directions, hypotheses, and
            human-review items. No final cause or credit decision is returned.
        """
        required = {"period", "metric", "value"}
        missing = required.difference(data.columns)
        if missing:
            raise ValueError(f"data is missing required columns: {', '.join(sorted(missing))}")
        if data.empty:
            raise ValueError("time-series data must not be empty")
        if not 0 <= relative_jump_threshold or not 0 <= absolute_jump_threshold:
            raise ValueError("jump thresholds must be non-negative")
        if not 0 <= psi_threshold:
            raise ValueError("psi_threshold must be non-negative")
        if data[list(required)].isna().any().any():
            raise ValueError("period, metric, and value must not contain nulls")

        values = pd.to_numeric(data["value"], errors="raise").astype(float)
        if not np.isfinite(values.to_numpy()).all():
            raise ValueError("value must contain only finite numbers")
        periods = sorted(data["period"].unique())
        if len(periods) < 2:
            raise ValueError("at least two distinct periods are required")
        previous_period, current_period = periods[-2:]

        selected_dimensions = dimensions or tuple(
            name for name in _DEFAULT_DIMENSIONS if name in data.columns
        )
        invalid_dimensions = set(selected_dimensions).difference(data.columns)
        if invalid_dimensions:
            raise ValueError(
                f"unknown dimensions: {', '.join(sorted(invalid_dimensions))}"
            )
        if set(selected_dimensions).intersection(required):
            raise ValueError("period, metric, and value cannot be grouping dimensions")

        frame = data.copy()
        frame["value"] = values
        grouping = ["metric", *selected_dimensions]
        means = (
            frame.loc[frame["period"].isin([previous_period, current_period])]
            .groupby([*grouping, "period"], dropna=False)["value"]
            .mean()
            .unstack("period")
        )
        if previous_period not in means.columns or current_period not in means.columns:
            raise ValueError("each monitored metric/group must have both comparison periods")
        means = means.dropna(subset=[previous_period, current_period])
        if means.empty:
            raise ValueError("no metric/group has observations in both comparison periods")

        findings: list[dict[str, Any]] = []
        alerts: list[dict[str, Any]] = []
        for key, row in means.iterrows():
            values_key = key if isinstance(key, tuple) else (key,)
            metric = str(values_key[0])
            group = {
                dimension: str(value)
                for dimension, value in zip(selected_dimensions, values_key[1:], strict=True)
            }
            previous_value = float(row[previous_period])
            current_value = float(row[current_period])
            absolute_change = current_value - previous_value
            relative_change = (
                absolute_change / abs(previous_value) if previous_value != 0 else None
            )

            subset = frame.loc[
                (frame["metric"] == values_key[0])
                & frame["period"].isin([previous_period, current_period])
            ]
            for dimension, value in group.items():
                subset = subset.loc[subset[dimension].astype(str) == value]
            prior_distribution = subset.loc[
                subset["period"] == previous_period, "value"
            ].tolist()
            current_distribution = subset.loc[
                subset["period"] == current_period, "value"
            ].tolist()
            psi = population_stability_index(
                prior_distribution, current_distribution, bins=10, epsilon=1e-6
            )

            finding = {
                "metric": metric,
                "group": group,
                "previous_period": str(previous_period),
                "current_period": str(current_period),
                "previous_mean": previous_value,
                "current_mean": current_value,
                "absolute_change": absolute_change,
                "relative_change": relative_change,
                "psi": psi,
            }
            findings.append(finding)
            jump_flag = abs(absolute_change) >= absolute_jump_threshold and (
                relative_change is None
                or abs(relative_change) >= relative_jump_threshold
            )
            psi_flag = psi >= psi_threshold
            if jump_flag or psi_flag:
                alerts.append(
                    {
                        **finding,
                        "alert_types": tuple(
                            name
                            for name, enabled in (("mean_jump", jump_flag), ("distribution_shift", psi_flag))
                            if enabled
                        ),
                    }
                )

        findings.sort(key=lambda item: abs(item["absolute_change"]), reverse=True)
        hypotheses = [
            (
                f"{item['metric']} 在 "
                + (", ".join(f"{key}={value}" for key, value in item["group"].items()) or "整体")
                + f" 的观测变化较明显，可优先核查该分层的样本构成、数据质量和时间窗口；"
                "这只是待验证方向，不代表已确认根因。"
            )
            for item in findings[:5]
        ]
        if not hypotheses:
            hypotheses = ["当前样本未形成明显分层变化信号；仍需结合业务背景人工复核。"]

        review_items = [
            "核对指标定义、分母范围、观察窗口及数据完整性。",
            "确认渠道、分数段、客群拆分是否与分析问题一致，并检查样本量。",
            "结合人工掌握的业务事件验证或否定根因假设；Agent 不判定最终根因。",
            "任何策略或账户处置均须由授权分析师独立复核；本报告不提供上线指令。",
        ]
        alert_lines = (
            [
                f"- {item['metric']} {item['group'] or '整体'}："
                f"{item['previous_period']} 均值 {item['previous_mean']:.6f} -> "
                f"{item['current_period']} 均值 {item['current_mean']:.6f}，"
                f"变化 {item['absolute_change']:+.6f}，PSI={item['psi']:.6f}；"
                f"类型：{', '.join(item['alert_types'])}。"
                for item in alerts
            ]
            if alerts
            else ["- 未达到当前配置的均值跳变或 PSI 提示阈值。"]
        )
        finding_lines = [
            f"- {item['metric']} {item['group'] or '整体'}："
            f"{item['previous_period']}={item['previous_mean']:.6f}，"
            f"{item['current_period']}={item['current_mean']:.6f}，"
            f"变化={item['absolute_change']:+.6f}，PSI={item['psi']:.6f}"
            for item in findings[:10]
        ]
        report = self.call_tool(
            render_monitor_brief,
            previous_period=str(previous_period),
            current_period=str(current_period),
            alert_lines=alert_lines,
            finding_lines=finding_lines,
            hypotheses=hypotheses,
            review_items=review_items,
        )
        report = self.validate_report(
            report,
            ("## 异动简报", "## 根因假设清单（待验证）", "## 人工复核事项"),
        )
        return MonitorResult(report, tuple(alerts), tuple(hypotheses), tuple(review_items))
