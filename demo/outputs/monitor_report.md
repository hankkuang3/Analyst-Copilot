# 风控监控异动简报

【本结论由AI生成，仅供分析师参考，必须人工复核，不可直接上线】

> 输入数据为合成时序数据；比较周期：2026-10 -> 2026-11。

## 异动简报
- m1_bad_rate {'channel': 'branch', 'score_band': 'high', 'segment': 'everyday'}：2026-10 均值 0.000000 -> 2026-11 均值 0.066667，变化 +0.066667，PSI=0.000000；类型：mean_jump。
- m1_bad_rate {'channel': 'branch', 'score_band': 'high', 'segment': 'online'}：2026-10 均值 0.033333 -> 2026-11 均值 0.133333，变化 +0.100000，PSI=0.000000；类型：mean_jump。
- m1_bad_rate {'channel': 'branch', 'score_band': 'high', 'segment': 'travel'}：2026-10 均值 0.166667 -> 2026-11 均值 0.200000，变化 +0.033333，PSI=0.000000；类型：mean_jump。
- m1_bad_rate {'channel': 'branch', 'score_band': 'low', 'segment': 'everyday'}：2026-10 均值 0.166667 -> 2026-11 均值 0.100000，变化 -0.066667，PSI=0.000000；类型：mean_jump。
- m1_bad_rate {'channel': 'branch', 'score_band': 'low', 'segment': 'travel'}：2026-10 均值 0.166667 -> 2026-11 均值 0.366667，变化 +0.200000，PSI=0.000000；类型：mean_jump。
- m1_bad_rate {'channel': 'branch', 'score_band': 'mid', 'segment': 'everyday'}：2026-10 均值 0.066667 -> 2026-11 均值 0.133333，变化 +0.066667，PSI=0.000000；类型：mean_jump。
- m1_bad_rate {'channel': 'branch', 'score_band': 'mid', 'segment': 'online'}：2026-10 均值 0.100000 -> 2026-11 均值 0.200000，变化 +0.100000，PSI=0.081093；类型：mean_jump。
- m1_bad_rate {'channel': 'branch', 'score_band': 'mid', 'segment': 'travel'}：2026-10 均值 0.100000 -> 2026-11 均值 0.233333，变化 +0.133333，PSI=0.134352；类型：mean_jump, distribution_shift。
- m1_bad_rate {'channel': 'digital', 'score_band': 'high', 'segment': 'online'}：2026-10 均值 0.066667 -> 2026-11 均值 0.166667，变化 +0.100000，PSI=0.000000；类型：mean_jump。
- m1_bad_rate {'channel': 'digital', 'score_band': 'high', 'segment': 'travel'}：2026-10 均值 0.100000 -> 2026-11 均值 0.033333，变化 -0.066667，PSI=0.078005；类型：mean_jump。
- m1_bad_rate {'channel': 'digital', 'score_band': 'low', 'segment': 'travel'}：2026-10 均值 0.100000 -> 2026-11 均值 0.166667，变化 +0.066667，PSI=0.039186；类型：mean_jump。
- m1_bad_rate {'channel': 'digital', 'score_band': 'mid', 'segment': 'everyday'}：2026-10 均值 0.100000 -> 2026-11 均值 0.133333，变化 +0.033333，PSI=0.010847；类型：mean_jump。
- m1_bad_rate {'channel': 'digital', 'score_band': 'mid', 'segment': 'online'}：2026-10 均值 0.133333 -> 2026-11 均值 0.233333，变化 +0.100000，PSI=0.000000；类型：mean_jump。
- m1_bad_rate {'channel': 'digital', 'score_band': 'mid', 'segment': 'travel'}：2026-10 均值 0.100000 -> 2026-11 均值 0.266667，变化 +0.166667，PSI=0.197604；类型：mean_jump, distribution_shift。

## 分维度观察
- m1_bad_rate {'channel': 'branch', 'score_band': 'low', 'segment': 'travel'}：2026-10=0.166667，2026-11=0.366667，变化=+0.200000，PSI=0.000000
- m1_bad_rate {'channel': 'digital', 'score_band': 'mid', 'segment': 'travel'}：2026-10=0.100000，2026-11=0.266667，变化=+0.166667，PSI=0.197604
- m1_bad_rate {'channel': 'branch', 'score_band': 'mid', 'segment': 'travel'}：2026-10=0.100000，2026-11=0.233333，变化=+0.133333，PSI=0.134352
- m1_bad_rate {'channel': 'branch', 'score_band': 'high', 'segment': 'online'}：2026-10=0.033333，2026-11=0.133333，变化=+0.100000，PSI=0.000000
- m1_bad_rate {'channel': 'branch', 'score_band': 'mid', 'segment': 'online'}：2026-10=0.100000，2026-11=0.200000，变化=+0.100000，PSI=0.081093
- m1_bad_rate {'channel': 'digital', 'score_band': 'mid', 'segment': 'online'}：2026-10=0.133333，2026-11=0.233333，变化=+0.100000，PSI=0.000000
- m1_bad_rate {'channel': 'digital', 'score_band': 'high', 'segment': 'online'}：2026-10=0.066667，2026-11=0.166667，变化=+0.100000，PSI=0.000000
- m1_bad_rate {'channel': 'digital', 'score_band': 'high', 'segment': 'travel'}：2026-10=0.100000，2026-11=0.033333，变化=-0.066667，PSI=0.078005
- m1_bad_rate {'channel': 'branch', 'score_band': 'high', 'segment': 'everyday'}：2026-10=0.000000，2026-11=0.066667，变化=+0.066667，PSI=0.000000
- m1_bad_rate {'channel': 'branch', 'score_band': 'mid', 'segment': 'everyday'}：2026-10=0.066667，2026-11=0.133333，变化=+0.066667，PSI=0.000000

## 根因假设清单（待验证）
- m1_bad_rate 在 channel=branch, score_band=low, segment=travel 的观测变化较明显，可优先核查该分层的样本构成、数据质量和时间窗口；这只是待验证方向，不代表已确认根因。
- m1_bad_rate 在 channel=digital, score_band=mid, segment=travel 的观测变化较明显，可优先核查该分层的样本构成、数据质量和时间窗口；这只是待验证方向，不代表已确认根因。
- m1_bad_rate 在 channel=branch, score_band=mid, segment=travel 的观测变化较明显，可优先核查该分层的样本构成、数据质量和时间窗口；这只是待验证方向，不代表已确认根因。
- m1_bad_rate 在 channel=branch, score_band=high, segment=online 的观测变化较明显，可优先核查该分层的样本构成、数据质量和时间窗口；这只是待验证方向，不代表已确认根因。
- m1_bad_rate 在 channel=branch, score_band=mid, segment=online 的观测变化较明显，可优先核查该分层的样本构成、数据质量和时间窗口；这只是待验证方向，不代表已确认根因。

## 人工复核事项
- 核对指标定义、分母范围、观察窗口及数据完整性。
- 确认渠道、分数段、客群拆分是否与分析问题一致，并检查样本量。
- 结合人工掌握的业务事件验证或否定根因假设；Agent 不判定最终根因。
- 任何策略或账户处置均须由授权分析师独立复核；本报告不提供上线指令。

【本结论由AI生成，仅供分析师参考，必须人工复核，不可直接上线】

## 知识库引用来源
- 分析师补充口径 — analyst-confirmed-input (vuser-provided)
  原文片段：m1_bad_rate 用户提供的指标口径（待人工复核）：M1 定义：模拟观察期间 M1 逾期账户数除以该期间观察账户数。

人工补充：用户提供的口径说明（待人工复核）：M1 定义：模拟观察期间 M1 逾期账户数除以该期间观察账户数。
