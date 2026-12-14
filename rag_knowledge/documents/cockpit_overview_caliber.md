---
document_id: cockpit-overview-caliber
title: 风控驾驶舱总览口径说明（检索摘要）
version: "1.0"
status: active
effective_date: "2026-11-27"
---
# 风控驾驶舱总览口径说明（检索摘要）

> 本文是 `docs/cockpit_overview_caliber.md` 的知识库检索摘要，供报告引用与口径问答；口径以 docs 版本为准，修改时请同步两份。
> 全部基于虚构模拟数据（SIM-*），仅供分析师参考、必须人工复核，不可直接用于真实业务决策。

## 运营口径（申请 → 通过 → 放款）

- 笔数通过率 `order_pass_rate` = 通过笔数 / 申请笔数。
- 人数通过率 `person_pass_rate` = 通过人数（去重 person_id）/ 申请人数（去重）。
- 放款成功率 `order_disburse_rate` = 放款笔数 / 通过笔数。
- 人数放款率 `person_disburse_rate` = 放款人数（去重）/ 通过人数（去重）。
- 数据源是 fact_application 的 approved / disbursed 标记，人数按 COUNT(DISTINCT person_id)。

## 规模口径

- 本月放款额 `disburse_amount` = SUM(loan_amount)，只统计放款订单。
- 本月放款笔数 `order_disburse_cnt` = SUM(disbursed)。
- 笔均承做金额 `avg_ticket_order` = 放款额 / 放款笔数。
- 件均放款（人）`avg_ticket_person` = 放款额 / 放款人数。
- 量级指标的环比是相对变化（%），不是百分比点（pp）。

## 风险分桶口径（FPD / MOB）

- 分桶：FPD 0+（fpd0，mob 1，dpd≥1）、FPD 7+（fpd7，mob 1，dpd≥7）、FPD 30+（fpd30，mob 1，dpd≥30）、MOB3-30+（mob3_30，mob 3，dpd≥30）、MOB6-60+（mob6_60，mob 6，dpd≥60）、MOB12-90+（mob12_90，mob 12，dpd≥90）。
- 观察窗口 cohort_window = 3：取最近 3 个已满该账龄的 cohort 合并，latest = as_of 减 mob，窗口为 [latest-2, latest]；未到该账龄的 cohort 剔除（右删失控制）。例：as_of=2026-11 的 MOB3-30+ 用 2026-06 / 07 / 08 三批 cohort。
- 三种率（同一 cohort 窗口、同一 MOB）：
  - 笔数率 `risk_<bucket>_order_rate` = 逾期笔数 / 放款笔数。
  - 人数率 `risk_<bucket>_person_rate` = 逾期去重人数 / 放款去重人数。
  - 金额率 `risk_<bucket>_amount_rate` = 逾期未还本金 SUM(balance, dpd≥阈值) / 放款本金 SUM(principal)；分母是全部放款本金，不是逾期本金。

## Vintage 口径（账龄曲线 + cohort × MOB 矩阵）

- 每个单元格 = cohort × MOB，只返回实际观测到的格，不补空、不插值；空白格表示该 cohort 尚未走到该 MOB。
- 双口径切换（默认金额口径）：
  - 笔数口径：逾期笔数 / 该格放款笔数。
  - 金额口径：逾期未还本金 SUM(balance, dpd≥30) / 该格放款本金 SUM(principal)。
- 趋势线取 MOB3 的最近 3 个 cohort；后端 summary 同时给出笔数 trend 与金额 amount_trend。样本 ≥ 30 视为可靠，不足仅弱化显示、不隐藏。
- 下钻报告的 Vintage 跟随预警指标口径：金额率指标（*_amount_rate）渲染金额口径（逾期未还本金 / 放款本金，样本列显示放款本金），其余风险指标仍用笔数口径；样本门槛一律按笔数判定。

## 预警中心监控覆盖

- configs/alerts.yaml 的 business.metrics 覆盖：运营（order_apply_cnt、person_apply_cnt、order_pass_rate、person_pass_rate）、规模（disburse_amount）、风险（risk_fpd30_order_rate、risk_mob3_30_order_rate、risk_fpd30_amount_rate、risk_mob3_30_amount_rate、risk_mob12_90_order_rate、risk_mob12_90_amount_rate）、贷后（recovery_rate）。
- 比率类指标（笔数率 / 人数率 / 金额率）口径一视同仁：变化用百分比点差（pp），阈值取 absolute_rate_change_threshold（默认 0.02 pp）。
- 最小样本闸门统一按笔数判定：金额率沿用同一风险桶 order_rate 的笔数门槛（默认 50 笔）。
- MOB12-90+ 需满 12 期账龄，模拟数据窗口（16 个月）下可用 cohort 较少，样本常被闸门抑制（不告警但不报错），属预期。

## 催收回收率（坏账核销回收率）

- 公式：`recovery_rate` = recovered_amount / bad_debt_amount。
- 按「核销发生月」归属：period = cohort + mob，观察窗口内求和后计算，不是按逾期发生月、也不是按逾期天数分组。
- 核销触发：dpd_band = 90+（dpd 91~180）且 mob ≥ 3 且此前未核销，每月以 30% 概率核销；bad_debt_amount 是核销当月未还本金，recovered_amount 是未还本金 × 10%~45% 的随机回收比例，与核销同月一次性入账。
- 样本抑制：bad_debt_amount < 100000（configs/alerts.yaml 的 recovery.min_bad_debt_amount）时回收率为空，前端显示「样本不足」；逐月序列不套用该门槛。
- 简化：30% 是模拟参数；回收与核销同月一次性入账；核销只打标 written_off、不冲销余额，该笔本金仍计入金额率与样本分母。这是「坏账核销回收率」，不是 M1/M2/M3 催回率。

## 变量稳定性口径（PSI / CSI）

- PSI / CSI 以基线月分布为期望、当期分布为实际，值越大说明分布漂移越明显。
- 基线 baseline_lag_months = 6（当期往前 6 个月）。
- 指标：`psi_score`、`csi_score`、`csi_income`、`csi_debt_ratio`、`csi_multi_head`；告警阈值 alerts.variable.psi_threshold 默认 0.1。

## 总览 KPI 与代码索引

- 总览 14 张 KPI：笔数通过率、放款成功率、人数通过率、本月放款额、本月放款笔数、笔均承做金额、FPD30 笔数率、FPD30 金额率、MOB3-30+ 笔数率、MOB3-30+ 金额率、MOB12-90+ 笔数率、催收回收率、评分 PSI、收入 CSI。
- 比率卡变化 = 百分比点差（pp）；量级卡变化 = 相对环比（%）。
- 机器可读定义：configs/metrics/operational.yaml、configs/metrics/risk.yaml、configs/metrics/variables.yaml；计算实现：analyst_copilot/cockpit/metrics.py；前端渲染：dashboard/app.js。

---

> 【本结论由AI生成，仅供分析师参考，必须人工复核，不可直接上线】
> 全部数据为虚构模拟数据（SIM-*），不得用于真实客户/账户/策略/生产库。
