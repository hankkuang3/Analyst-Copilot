# 现金分期定额与定价监控方法论（Credit Limit & Pricing Methodology）

> 用途：说明驾驶舱「定额定价」域（现金分期 **额度 / 利率**）的数据口径、模拟数据生成方式、监控指标（L0–L7）与 DCS 卡片中心项目的映射。
> 数据说明：全部基于**虚构模拟数据（SIM-\*）**，仅供分析师参考、必须人工复核，**不可直接用于真实业务决策**。
> 配套：`configs/metrics/pricing.yaml`（机器可读定义）、`analyst_copilot/cockpit/metrics.py`（计算实现）、`docs/cockpit_overview_caliber.md`（总览口径）。
> 最近更新：2026-12-14

---

## 1. 目标与硬边界

**目标**：把「定额（额度）」和「定价（利率）」做成可被监控、可被下钻、可被回看调整事件的分析域，服务信用卡卡片中心的现金分期经营与风险联动。

**硬边界（不变）**：

1. 只做**描述性监控 + 待验证假设**，不自动调额、不自动调价，不产出可上线策略。
2. 所有报告/口径卡必须带 `【本结论由AI生成，仅供分析师参考，必须人工复核，不可直接上线】`。
3. 仅使用虚构模拟数据（`SIM-*`），不接真实客户/账户/策略/生产库。
4. 低样本、缺数据、口径冲突进入 HITL，不做补值或自行仲裁。

---

## 2. 数据层扩展（纯增量，独立随机流）

现有 `fact_application` 已有 `credit_limit`、`pricing`、`limit_score`、`pricing_score`、`pricing_bucket`、`ticket_bucket`、`income`、`debt_ratio`、`credit_score`。本轮**不改动既有字段的生成逻辑**，只新增字段与一张事件表；所有新增随机量使用独立随机源 `seed + 305419`（既有主序列 `seed`、扩展序列 `seed + 104729` 不动），因此既有指标与测试保持字节级可复现。

### 2.1 新增字段

| 字段 | 表 | 类型 | 口径 / 生成方式 |
|---|---|---|---|
| `risk_grade` | `fact_application` + `fact_repayment`（**双写**） | 枚举 A/B/C/D | `composite = 0.5×credit_score + 0.3×income_score − 120×debt_ratio`；`income_score = clip(300 + 90×(ln(income)−8.4), 300, 900)`；阈值 A≥447 / B 415–447 / C 381–415 / D<381，按模拟客群标定至约 20/30/30/20 |
| `bti` | `fact_application`（源自 `dim_person`） | 倍 | 无担保余额 / 月收入；客户级 `lognormal(1.5, 0.75)` 裁剪 [0.2, 30]，同客户跨月稳定 |
| `bti_cap` | `fact_application` | 倍 | 按收入档的弹性上限：<6千→8；<1万→10；<1.8万→13；<3万→16；其余→20 |
| `preapproval_flag` | `fact_application` | 0/1 | 老客 且 无历史拒绝 且 `bti ≤ bti_cap` 且 非 `settled_0_3`（账龄足够）→ 预授信 1 |
| `limit_cap` | `fact_application` | 元 | `min(月收入 × 分档倍数, 6 万)`；倍数 A 4.0 / B 3.0 / C 2.0 / D 1.5 |
| `cap_hit` | `fact_application` | 0/1 | `approved = 1` 且 `credit_limit > limit_cap` → 1（仅监控，不回写 `credit_limit`） |
| `utilization_pre` | `fact_application`（源自 `dim_person`） | 比率 0–1 | 客户级 `Beta(2, 2.5)`；新客置 0 |

> **双写原因**：`risk_grade` 同时作为全局维度（`DIMENSION_COLUMNS["risk_grade"]`）。风险/还款类查询读 `fact_repayment`，运营/定价类查询读 `fact_application`，缺一会导致维度筛选失败。

### 2.2 新增事件表 `fact_limit_price_event`

| 字段 | 说明 |
|---|---|
| `event_id` | `SIM-E000001` 形式 |
| `event_month` | 事件月 = 关联放款月 + 1，仅保留观察窗口内月份 |
| `event_type` | `limit_up` / `limit_down` / `price_up` / `price_down` |
| `reason_code` | `utilization_high` / `score_migration` / `income_change` / `risk_migration` / `competition`（权重 0.30/0.25/0.15/0.20/0.10） |
| `application_id` / `person_id` / `risk_grade` / `cohort` | 关联放款订单信息 |
| `before_value` / `after_value` | 额度类=调整前后授信额度（元）；定价类=调整前后 APR（小数，裁剪 [5.5%, 30%]） |
| `delta_pct` | `(after − before) / before` |
| `outcome_bad` | 关联贷款 MOB1~3 是否曾 `dpd ≥ 30`（L7 风险回溯） |
| `outcome_draw` | 事件月之后该客户是否还有新放款（再借/转化代理） |

**生成规则**：从放款样本按 18% 抽样；A/B 档偏 `limit_up`(0.45) / `price_down`(0.25) / `limit_down`(0.15) / `price_up`(0.15)，C/D 档偏 `limit_down`(0.35) / `price_up`(0.30) / `limit_up`(0.20) / `price_down`(0.15)；额度调整幅度 10%–40%，定价调整幅度 5%–20%。

---

## 3. 指标口径（`configs/metrics/pricing.yaml`）

`as_of = 2026-11` 时点示例值仅用于说明口径，不是业务承诺。

### L0 准入覆盖

| 指标 | code | 公式 |
|---|---|---|
| 预授信覆盖率 | `preapproval_coverage` | 预授信申请数 / 申请数（示例 ≈ 17.5%） |
| 预授信通过率 | `preapproval_pass_rate` | 预授信且通过数 / 预授信申请数（示例 ≈ 73.1%） |
| BTI 在上限内占比 | `bti_within_cap_rate` | `bti ≤ bti_cap` 的申请数 / 申请数（示例 ≈ 84.7%） |

### L1 额度授信

| 指标 | code | 公式 |
|---|---|---|
| 笔均授信额度 | `avg_limit_granted` | 通过订单授信额度合计 / 通过笔数（示例 ≈ 13,264 元） |
| 额度收入比 | `avg_limit_to_income` | 通过订单 `credit_limit / income` 之和 / 通过笔数（示例 ≈ 168.7%） |
| 盖帽命中率 | `cap_hit_rate` | 通过且 `credit_limit > limit_cap` 订单数 / 通过笔数（示例 ≈ 13.1%；C/D 档明显更高） |
| 申请前额度使用率 | `avg_utilization_pre` | `AVG(utilization_pre)`，新客记 0（示例 ≈ 21.3%） |
| C/D 档超额使用率 | `cd_utilization_over_rate` | C/D 档且 `utilization_pre > 80%` 的申请数 / 申请数（示例 ≈ 1.3%） |

### L2 定价区分

| 指标 | code | 公式 |
|---|---|---|
| 放款平均定价 | `avg_pricing_disbursed` | 放款订单 `pricing` 之和 / 放款笔数（示例 ≈ 9.40%） |
| D-A 风险定价利差 | `pricing_spread_da` | D 档放款平均定价 − A 档放款平均定价（示例 ≈ +1.06pp） |

> 现有模拟定价公式（warehouse）：`8.5% 基准 + 0.022%×(700−score) + 渠道(线下 −0.6pp / 合作 +2.8pp) + 产品(账单分期 +1.8pp) + 噪声`，裁剪 [5.5%, 30%]；`pricing_bucket` 分档为 `<8% / 8-12% / 12-18% / 18-24% / ≥24%`。

### L4 收益近似（演示参数，非真实财务口径）

| 指标 | code | 公式 |
|---|---|---|
| 净息差近似 | `nim_proxy` | 放款平均定价 − 资金成本 3.5%（示例 ≈ 5.90%） |
| 风险调整收益近似 | `risk_adjusted_return_proxy` | `AVG(pricing − 3.5% − 分档预期损失)`；分档 EL：A 1% / B 2% / C 4.5% / D 8%（示例 ≈ 2.90%） |

### L5 结构分布

| 指标 | code | 公式 |
|---|---|---|
| C/D 档申请占比 | `cd_share` | C/D 档申请数 / 申请数（示例 ≈ 50.3%） |

结构拆分：可按 `risk_grade` / `pricing_bucket` / `ticket_bucket` / `channel` 等维度下钻；`risk_grade` 已加入四个域的 `dimensions` 与 `DIMENSION_COLUMNS`。

### L3 风险联动（结构层，不单列为标量指标）

- `risk_grade` 维度可在风险域（FPD/MOB）、变量稳定性域（PSI/CSI）直接筛选/拆分，观察分档迁徙与风险表现。
- `limit_price_matrix(as_of, lookback)`：行=风险分档（A/B/C/D），列=定价分档（`<8%`…`≥24%`），单元格=申请数 / 放款平均定价；另附 `avg_limit`、`disburse_counts` 与分行 `row_summary`（通过率、笔均授信、定价、盖帽率、预授信覆盖）。
- 接口：`GET /api/limit-price-matrix`。

### L6 稳定性

- 复用 `configs/metrics/variables.yaml` 的 PSI/CSI（`psi_score`、`psi_pricing`、`psi_limit`、`csi_*`），并支持按 `risk_grade` 拆分。

### L7 调整事件回溯（`fact_limit_price_event`）

- `adjustment_snapshot(as_of, lookback)`：事件总数、按 `event_type` / `reason_code` / `risk_grade` 汇总（事件数、平均幅度、`outcome_bad_rate`、`outcome_draw_rate`）、逐月序列、最近事件明细。
- 接口：`GET /api/pricing` 的 `adjustments` 区块；总览 `GET /api/overview` 的 `pricing.adjustments`。

---

## 4. 监控与预警（`configs/alerts.yaml`）

- 进入 `business.metrics` 的定价指标：`preapproval_coverage`、`preapproval_pass_rate`、`cap_hit_rate`、`avg_pricing_disbursed`、`pricing_spread_da`、`cd_share`；沿用规则（相对变化 / 比率绝对值 pp 阈值）+ 统计确认（稳健 z / EWMA / 分位 + BH-FDR）与最小样本闸门（`business.min_sample.metrics`）。
- 事件监控配置 `adjustment`：
  - 多期扫描最近 `lookback_months`（默认 6）个月；事件量相对过去 `baseline_months`（默认 3）月均值偏离 ≥ `relative_change_threshold`（默认 ±50%）且当月事件数 ≥ `min_sample`（默认 20）→ `kind=adjustment` 告警。
  - 风险回溯：近 `baseline_months` 月事件样本 ≥ `outcome_min_sample`（默认 30）且 `outcome_bad` 加权占比 ≥ `outcome_bad_threshold`（默认 4%）→ `kind=adjustment` 风险回溯告警。
- 告警文案固定包含「仅提示、不自动调额/调价」；`kind=adjustment` 不展示下钻按钮（事件告警不对应单一目录指标）。
- `pricing_spread_da` 是差值为负/正均可能的利差指标，`higher_is_worse=false`（利差扩大视为区分度改善）。

---

## 5. 与 DCS 卡片中心项目的映射

| DCS 项目模块 | 驾驶舱对应 | 说明 |
|---|---|---|
| 客群分层（ABCD） | `risk_grade` 维度 / `cd_share` / `limit_price_matrix` 行 | 用合成分固定阈值分档，可在风险域与定价域交叉观察 |
| 额度策略（盖帽 / 收入倍数） | `limit_cap`、`cap_hit`、`avg_limit_granted`、`avg_limit_to_income` | 盖帽仅监控命中率，不改写既有额度 |
| 负债承受度（BTI） | `bti`、`bti_cap`、`bti_within_cap_rate` | 弹性上限按收入档放宽 |
| 预授信双轨准入 | `preapproval_flag`、`preapproval_coverage`、`preapproval_pass_rate` | 被动预授信 vs 主动申请 |
| 定价分层 / 风险定价 | `pricing`、`pricing_bucket`、`avg_pricing_disbursed`、`pricing_spread_da` | 现有定价公式 + 分档利差 |
| 额度饱和度监控 | `utilization_pre`、`avg_utilization_pre`、`cd_utilization_over_rate` | C/D 档超额使用率仅提示 |
| 收益测算 | `nim_proxy`、`risk_adjusted_return_proxy` | 演示参数，需财务口径复核 |
| 调额调价运营 | `fact_limit_price_event`、`adjustment_snapshot`、`adjustment` 告警 | 事件量/原因码/幅度/风险回溯/再借代理 |

---

## 6. 驾驶舱集成位置

| 层 | 位置 |
|---|---|
| 配置 | `configs/metrics/pricing.yaml`、`configs/metrics/{operational,risk,variables}.yaml`（新增 `risk_grade` 维度）、`configs/alerts.yaml`（6 个指标 + `adjustment` 配置） |
| 目录 | `analyst_copilot/cockpit/catalog.py`（`METRIC_FILES`、`DOMAIN_LABELS`、`_expand_pricing`） |
| 数仓 | `analyst_copilot/cockpit/warehouse.py`（新字段、`fact_limit_price_event`、`ALLOWED_TABLES`、独立随机流 `seed+305419`） |
| 计算 | `analyst_copilot/cockpit/metrics.py`（`pricing_metrics/snapshot/series`、`limit_price_matrix`、`adjustment_snapshot`、`metric_series`/`drilldown_series` 分发、`PRICING_LAYERS`、`PRICING_WEIGHT_KEYS`、`DIMENSION_COLUMNS["risk_grade"]`） |
| 分析 | `analysis.py metric_sql`（pricing 分支）；`alerts.py`（`_series_points` pricing 分支 + `adjustment` 告警）；`overview.py`（总览 `pricing` 区块与 `series.pricing`）；`structure.py`（`risk_grade` 排序与标签）；`glossary.py`（新增字段口径卡） |
| 接口 | `GET /api/pricing`、`GET /api/limit-price-matrix`（另：`/api/metrics/{pricing_code}`、`/api/metrics/{pricing_code}/breakdowns`、`/api/structure?dimension=risk_grade` 自动可用） |
| 前端 | `dashboard/index.html`（`#tab-pricing`）、`dashboard/app.js`（`renderPricing*`、`loadPricing`、指标目录分组、预警类型标签） |
| 测试 | `analyst_copilot/tests/test_cockpit_pricing.py` |

---

## 7. 局限与待验证假设

1. **ABCD 阈值与分档倍数/EL 系数都是演示参数**，真实落地需用样本外表现、审批通过率与收益数据重新标定。
2. **`outcome_draw` 是再借代理**，不是因果转化；调价后的真实需求弹性需 A/B 或断点回归验证。
3. **事件表是模拟抽样的结果**，仅用于演示 L7 回溯看板，不能据此判断「提额导致逾期」或「提价导致流失」。
4. **盖帽不回写额度**：`cap_hit` 只做监控指标，若未来要做额度策略，需要单独的策略引擎与审批，不属于驾驶舱职责。
5. **收益指标未扣除运营成本、获客成本与税费**，`nim_proxy` / `risk_adjusted_return_proxy` 仅为近似。
6. 所有结论均需人工复核，不得直接用于上调/下调额度或利率。

**待验证假设示例**：

- H1：C/D 档盖帽命中率上升 → 检查是否收入下降或客群下移导致 `limit_cap` 收紧；验证：按 `risk_grade × income` 拆分。
- H2：D-A 定价利差收窄 → 检查是否渠道/产品结构变化或定价参数迁移；验证：`pricing_bucket × channel × risk_grade` 交叉，并对比 `pricing_score` 分布。
- H3：提额事件后 `outcome_bad` 上升 → 检查是否为风险迁徙而非提额本身；验证：`limit_up` 事件 cohort 对照（需更长期观察与对照组，不在当前模拟范围）。
- H4：预授信覆盖率提升但通过率下降 → 检查 BTI 上限或历史拒绝分布；验证：按 `bti_cap` 收入档拆分。

---

> 【本结论由AI生成，仅供分析师参考，必须人工复核，不可直接上线】
> 全部数据为虚构模拟数据（SIM-\*），不得用于真实客户/账户/策略/生产库。


