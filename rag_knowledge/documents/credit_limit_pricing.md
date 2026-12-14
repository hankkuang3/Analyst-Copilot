---
document_id: credit-limit-pricing
title: 现金分期定额定价监控口径说明（检索摘要）
version: "1.0"
status: active
effective_date: "2026-12-14"
---
# 现金分期定额定价监控口径说明（检索摘要）

> 本文是 `docs/credit_limit_pricing_methodology.md` 的知识库检索摘要，供报告引用与口径问答；口径以 docs 版本为准，修改时请同步两份。
> 全部基于虚构模拟数据（SIM-*），仅供分析师参考、必须人工复核，不可直接上线或用于自动调额/调价。

## ABCD 风险分档（risk_grade）

- 合成分：`composite = 0.5×credit_score + 0.3×income_score − 120×debt_ratio`；`income_score = clip(300 + 90×(ln(income)−8.4), 300, 900)`。
- 阈值：A ≥ 447；B 415–447；C 381–415；D < 381（按模拟客群约 20/30/30/20 标定）。
- 同时写入 `fact_application` 与 `fact_repayment`（双写），是全局维度（可筛选/拆分，含风险域与变量域）。

## 额度与 BTI 口径

- `bti` = 无担保余额 / 月收入（客户级对数正态，中位数约 4.5 倍）；`bti_cap` 按收入档：<6千→8；<1万→10；<1.8万→13；<3万→16；其余→20。
- `preapproval_flag`：老客 且 无历史拒绝 且 `bti ≤ bti_cap` 且 非结清0-3月 → 1（预授信双轨准入）。
- `limit_cap` = min(月收入 × 分档倍数, 6 万)，倍数 A 4.0 / B 3.0 / C 2.0 / D 1.5；`cap_hit` = 通过且 `credit_limit > limit_cap`（仅监控，不改写额度）。
- `utilization_pre` 为申请前额度使用率（新客记 0）。

## 定额定价域指标（configs/metrics/pricing.yaml）

- L0 准入：`preapproval_coverage` = 预授信申请/申请；`preapproval_pass_rate` = 预授信且通过/预授信；`bti_within_cap_rate` = BTI 在弹性上限内占比。
- L1 额度：`avg_limit_granted` = 通过订单授信额度合计/通过笔数；`avg_limit_to_income` = 授信额度/月收入；`cap_hit_rate` = 盖帽命中/通过笔数；`avg_utilization_pre`；`cd_utilization_over_rate` = C/D 档且申请前使用率 >80% 的申请占比。
- L2 定价：`avg_pricing_disbursed` = 放款订单定价均值；`pricing_spread_da` = D 档放款平均定价 − A 档放款平均定价。
- L4 收益：`nim_proxy` = 放款平均定价 − 资金成本 3.5%；`risk_adjusted_return_proxy` = 放款定价 − 3.5% − 分档预期损失（A 1% / B 2% / C 4.5% / D 8%）。
- L5 结构：`cd_share` = C/D 档申请占比；支持 `risk_grade` / `pricing_bucket` / `ticket_bucket` 等维度下钻。

## 定价公式（现有模拟数仓）

- `pricing = 8.5% 基准 + 0.022%×(700−score) + 渠道(线下 −0.6pp / 合作 +2.8pp) + 产品(账单分期 +1.8pp) + 噪声`，裁剪 [5.5%, 30%]。
- `pricing_bucket`：`<8% / 8-12% / 12-18% / 18-24% / ≥24%`。
- `pricing_score = score − (pricing − 10%)×900 + 噪声`。

## 调额调价事件表（fact_limit_price_event）

- `event_type`：`limit_up` / `limit_down` / `price_up` / `price_down`；`reason_code`：`utilization_high` / `score_migration` / `income_change` / `risk_migration` / `competition`。
- `before_value` / `after_value`（额度类为元，定价类为 APR 小数）、`delta_pct`；额度幅度 10%–40%，定价幅度 5%–20%。
- `outcome_bad`：关联贷款 MOB1~3 是否曾 `dpd ≥ 30`；`outcome_draw`：事件月后该客户是否再有放款。
- 事件监控配置 `alerts.yaml → adjustment`：最近 `lookback_months`（默认 6）扫描，相对过去 `baseline_months`（默认 3）均值偏离 ±`relative_change_threshold`（默认 50%）且样本 ≥ `min_sample`（20）→ `kind=adjustment` 告警；风险回溯 `outcome_bad` 占比 ≥ `outcome_bad_threshold`（默认 4%）且样本 ≥ 30 → 回溯告警。**仅提示，不自动调额/调价**。

## 矩阵与接口

- 风险分档 × 定价分档矩阵：`GET /api/limit-price-matrix`（单元格=申请数/放款平均定价，附行汇总）。
- 定额定价总览：`GET /api/pricing`（指标快照 + 分档 + 矩阵 + 调整事件）；`GET /api/overview` 亦含 `pricing` 与 `series.pricing`。
- 机器可读定义：`configs/metrics/pricing.yaml`；计算：`analyst_copilot/cockpit/metrics.py`；前端：`dashboard/app.js`（「定额定价」tab）。

---

> 【本结论由AI生成，仅供分析师参考，必须人工复核，不可直接上线】
> 全部数据为虚构模拟数据（SIM-*），不得用于真实客户/账户/策略/生产库。
