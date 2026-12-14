# 风控分析师驾驶舱 · 总览口径说明（Overview Caliber）

> 用途：统一说明「总览（overview）」页所有指标的**口径、样本与成熟度处理、代码位置**，作为驾驶舱的说明性文档。
> 数据说明：全部基于**虚构模拟数据（SIM-\*）**，仅供分析师参考、必须人工复核，**不可直接用于真实业务决策**。
> 配套：`configs/metrics/*.yaml`（机器可读的指标定义）、`docs/cockpit_handoff.md`（工程交接与阶段口径）。
> 最近更新：2026-12-14（新增 §11 定额定价域：ABCD 风险分档、额度/BTI/盖帽、定价与调整事件）

---

## 0. 阅读约定

- **观测到某个 MOB**：指某放款 cohort 已走到第 N 个账龄月末，即 `period = cohort + N` 且 `period <= as_of`。
- 所有「窗口」都以**放款月 cohort** 为批次，而不是自然月的余额快照。
- 金额单位：元；比率在数据层统一存 0–1，前端按百分比展示。
- 文中 `as_of` 为顶部「观察月」；示例统一用 `as_of = 2026-11`。

---

## 1. 运营口径（申请 → 通过 → 放款）

| 指标 | code | 分子 | 分母 |
|---|---|---|---|
| 笔数通过率 | `order_pass_rate` | 通过笔数 | 申请笔数 |
| 放款成功率 | `order_disburse_rate` | 放款笔数 | 通过笔数 |
| 人数通过率 | `person_pass_rate` | 通过人数（去重 `person_id`） | 申请人数（去重） |
| 人数放款率 | `person_disburse_rate` | 放款人数（去重） | 通过人数（去重） |

- 数据源：`fact_application` 的单行标记 `approved` / `disbursed`；人数按 `COUNT(DISTINCT person_id)`。
- 位置：`analyst_copilot/cockpit/metrics.py` → `operational_metrics`（`operational_snapshot` / `operational_series` 复用）。

---

## 2. 规模口径

| 指标 | code | 计算 |
|---|---|---|
| 本月放款额 | `disburse_amount` | `SUM(loan_amount)` where `disbursed=1` |
| 本月放款笔数 | `order_disburse_cnt` | `SUM(disbursed)` |
| 笔均承做金额 | `avg_ticket_order` | 放款额 / 放款笔数 |
| 件均放款（人） | `avg_ticket_person` | 放款额 / 放款人数 |

- 都按 `apply_month`（申请月）归集；卡片「环比」= 与上一自然月相比（量级指标为**相对变化**，不是 pp）。
- 位置：同 `operational_metrics`。

---

## 3. 风险分桶口径（FPD / MOB）

### 3.1 分桶定义（`configs/metrics/risk.yaml`）

| 分桶 | code | mob | dpd_min | 含义 |
|---|---|---|---|---|
| FPD 0+ | `fpd0` | 1 | 1 | 首期逾期 ≥ 1 天 |
| FPD 7+ | `fpd7` | 1 | 7 | 首期逾期 ≥ 7 天 |
| FPD 30+ | `fpd30` | 1 | 30 | 首期逾期 ≥ 30 天（首期主指标） |
| MOB3-30+ | `mob3_30` | 3 | 30 | 第 3 账龄月末逾期 ≥ 30 天 |
| MOB6-60+ | `mob6_60` | 6 | 60 | 第 6 账龄月末逾期 ≥ 60 天 |
| MOB12-90+ | `mob12_90` | 12 | 90 | 第 12 账龄月末逾期 ≥ 90 天 |

### 3.2 观察窗口（`cohort_window: 3`）

- **最近 3 个「已满该账龄」的 cohort 合并**：`latest = month_add(as_of, -mob)`，窗口为 `[latest-2, latest]`，共 3 个 cohort。
- 例：`as_of=2026-11`、`MOB3-30+` → cohort `2026-06 / 2026-07 / 2026-08`，各自观测到 **mob3**（分别对应 2026-09 / 10 / 11），再把三批的 mob3 逾期结果合并算率。
- **未到该账龄的 cohort 被剔除**（右删失控制），保证分母完整。所谓「满期」指**满该 MOB 账龄**，不是整笔贷款结清；例如 MOB12 桶用的是 `2025-11` cohort，其贷款未必还清，但已到第 12 账龄月。
- 前端「cohort 窗口」列显示 `cohort_start ~ cohort_end`（如 `2026-06 ~ 2026-08`），不再只写 latest cohort。

### 3.3 三种率

| 指标 | 分子 | 分母 |
|---|---|---|
| 笔数率 `risk_*_order_rate` | 逾期笔数 | 放款笔数（同窗口同 MOB） |
| 人数率 `risk_*_person_rate` | 逾期去重人数 | 放款去重人数（同窗口同 MOB） |
| 金额率 `risk_*_amount_rate` | 逾期未还本金 `SUM(balance)`（dpd≥阈值） | 放款本金 `SUM(principal)`（同窗口同 MOB） |

- 注意：金额率**不是**「逾期余额 / 逾期本金」，而是「逾期未还本金 / **全部放款本金**」。
- 位置：`metrics.py` → `risk_cohort_window` / `risk_snapshot` / `risk_series`。

---

## 4. Vintage 口径（账龄曲线 + 账龄 × 逾期率矩阵）

- 每个单元格 = **cohort × MOB**，只返回**实际观测到的格**，不补空、不插值。
- **双口径切换**（卡片右上角下拉，默认「金额口径」）：
  - 笔数口径：`rate = 逾期笔数 / 该格放款笔数`。
  - 金额口径：`amount_rate = 逾期未还本金 SUM(balance, dpd≥30) / 该格放款本金 SUM(principal)`。
- 矩阵的**上色与格内数值随下拉切换**；悬浮提示**同时**给出样本、逾期笔数、笔数率、金额率。
- 趋势线取 `MOB = min(3, max_mob)`（即 MOB3）的**最近 3 个 cohort**：后端 `summary` 同时提供 `trend`（笔数口径）与 `amount_trend`（金额口径），前端金额趋势可直接复用 `amount_trend` 或从 `rows` 现算（取 `mob==3` 的 `amount_rate`，按 cohort 排序取末 3 个）。
- 矩阵同时透出两种口径网格：`rates` / `bases` / `counts`（笔数）与 `amount_rates` / `principal_bases`（金额），供前端与下钻报告按需取用，互不影响。
- `reliable = 样本 >= VINTAGE_MIN_BASE(30)`，不足仅**斜体弱化**、不隐藏；空白格 = 该 cohort 尚未走到该 MOB（右删失）。
- **下钻报告（drilldown）的 Vintage 会跟随预警指标口径**：金额率指标（`*_amount_rate`）渲染金额口径（逾期未还本金 / 放款本金，样本列显示放款本金），其余风险指标仍为笔数口径；样本门槛一律按笔数判定，与预警中心一致。
- 位置：`metrics.py vintage_snapshot`（逐行产出 `rate`/`amount_rate`/`principal_base`）、`attribution.py vintage_summary`（`rates`+`amount_rates` 与对应趋势）、`analysis.py _render_vintage`（按指标口径切换）、`dashboard/app.js renderVintage`。

### 4.1 预警中心（监控）覆盖的指标

- `configs/alerts.yaml → business.metrics` 现覆盖：运营（`order_apply_cnt`、`person_apply_cnt`、`order_pass_rate`、`person_pass_rate`）、规模（`disburse_amount`）、风险（`risk_fpd30_order_rate`、`risk_mob3_30_order_rate`、`risk_fpd30_amount_rate`、`risk_mob3_30_amount_rate`、`risk_mob12_90_order_rate`、`risk_mob12_90_amount_rate`）、贷后（`recovery_rate`）。
- **比率类指标（笔数率 / 人数率 / 金额率）口径一视同仁**：变化统一用百分比点差（pp），阈值取 `absolute_rate_change_threshold`（默认 0.02 pp），不做特殊处理。
- **最小样本闸门统一按笔数判定**：金额率沿用同一风险桶 `order_rate` 的笔数门槛（`min_sample.metrics` 默认 50 笔），不因金额口径而改门槛。
- 统计漂移检测（z-score / EWMA / 分位 + BH-FDR）对新增风险指标自动生效；MOB12-90+ 需满 12 期账龄，模拟数据窗口（16 个月）下可用 cohort 较少，样本常被闸门抑制（不告警但也不报错），属预期。


---

## 5. 催收回收率（坏账核销回收率）

**公式**：`rate = recovered_amount / bad_debt_amount`（`mcp_tools/metric_tool.py` → `bad_debt_recovery_rate`）。

**怎么产生的（模拟数据，`warehouse.py` L353-358）**：

- **核销触发**：`dpd_band == "90+"`（生成侧 `band==4`，即 **dpd 91~180**）且 `mob >= 3` 且此前未核销；在此基础上**每月以 30% 概率**核销。即约「每月消化当前未核销池的 30%」，累计下来逐步核销，而不是某月一次性全核销。
- `bad_debt_amount` = 核销当月的**未还本金** `balance`（逐笔）。
- `recovered_amount` = `balance × uniform(10%, 45%)`，为每笔核销随机抽取一个 10%~45% 的回收比例，**与核销同月一次性入账**。

**怎么聚合（`metrics.py`）**：

- `recovery_snapshot`：`period BETWEEN period_start AND period_end` 求和后计算，`period = cohort + mob`，即**按「核销发生月」归属**（不是按逾期发生月，也不是按逾期天数分组）。
- **样本抑制**：`bad_debt_amount < min_bad_debt_amount`（默认 **100000**，见 `configs/alerts.yaml` → `recovery.min_bad_debt_amount`）时 `rate = None`，前端显示「样本不足」。
- `recovery_series`：按 `period` 分组逐月计算，`bad_debt_amount > 0` 即出值（**不套用 10 万门槛**，门槛只用于总览快照）。

**必须知晓的简化（写报告/结论时要带着）**：

1. **30% 是模拟参数，没有业务含义**，只为让逐月核销曲线平滑；换成其他比例逻辑不变。
2. 回收与核销**同月一次性入账**，没有跨月回收账龄（真实世界回收会跨月）。
3. 核销**只打标 `written_off`、不冲销余额**：该笔贷款在后续 MOB 仍留在 `fact_repayment`，其本金仍计入金额率/样本的分母。解析金额口径时需注意。
4. 这是「**坏账核销回收率**」，不是常见的「M1/M2/M3 催回率」。

**位置**：`warehouse.py`（生成）、`metrics.py recovery_snapshot/recovery_series`、`mcp_tools/metric_tool.py bad_debt_recovery_rate`、`configs/metrics/risk.yaml special_metrics.recovery_rate`。

---

## 6. 变量稳定性口径（PSI / CSI）

- **定义**：以基线月分布为期望、当期分布为实际，值越大说明分布漂移越明显。
- **基线**：`baseline_lag_months = 6`（当期往前 6 个月），见 `configs/metrics/variables.yaml`。
- **指标（申请时点）**：`psi_score`、`csi_score`、`csi_income`、`csi_debt_ratio`、`csi_multi_head`、`csi_consumption`、`csi_occupation`、`csi_customer_type`、`csi_prev_draw_gap`、`csi_prev_settle_gap`、`csi_history_reject`、`csi_ever_rejected`、`psi_anti_fraud`、`psi_credit`、`psi_limit`、`psi_pricing`。
- **指标（行为时点）**：`psi_inlife`（MOB3）、`psi_postloan`（MOB6），取 `fact_repayment` 固定 MOB 的分数分布。
- **告警阈值**：`alerts.variable.psi_threshold` / `csi_threshold`，默认 `0.1`。
- **位置**：`configs/metrics/variables.yaml`、`metrics.py FEATURE_SPECS / _feature_values / variable_snapshot / variable_series`。

---

## 7. 总览 KPI 卡片顺序（overview）

按「**运营（转化链）→ 规模 → 风险（首逾/账龄）→ 监控（稳定性）**」排序，共 14 张：

| # | 卡片 | 区 | 口径来源 |
|---|---|---|---|
| 1 | 笔数通过率 | 运营 | `order_pass_rate` |
| 2 | 放款成功率 | 运营 | `order_disburse_rate` |
| 3 | 人数通过率 | 运营 | `person_pass_rate` |
| 4 | 本月放款额 | 规模 | `disburse_amount` |
| 5 | 本月放款笔数 | 规模 | `order_disburse_cnt` |
| 6 | 笔均承做金额 | 规模 | `avg_ticket_order` |
| 7 | FPD30 笔数率 | 风险 | `risk_fpd30_order_rate` |
| 8 | FPD30 金额率 | 风险 | `risk_fpd30_amount_rate` |
| 9 | MOB3-30+ 笔数率 | 风险 | `risk_mob3_30_order_rate` |
| 10 | MOB3-30+ 金额率 | 风险 | `risk_mob3_30_amount_rate` |
| 11 | MOB12-90+ 笔数率 | 风险 | `risk_mob12_90_order_rate` |
| 12 | 催收回收率 | 风险/贷后 | §5 |
| 13 | 评分 PSI | 监控 | `psi_score` |
| 14 | 收入 CSI | 监控 | `csi_income` |

- 卡片「变化」：**比率卡 = 百分比点差（pp）**；**量级卡 = 相对环比（%）**。
- 涨跌颜色由各指标的 `higher_is_worse` 决定（风险类越高越差 → 上涨标红）。
- 位置：`dashboard/app.js renderOverview`。

---

## 8. 代码与配置索引

| 想看什么 | 去哪 |
|---|---|
| 指标机器可读定义（运营/规模） | `configs/metrics/operational.yaml` |
| 分桶与三率定义 | `configs/metrics/risk.yaml` |
| PSI/CSI 定义 | `configs/metrics/variables.yaml` |
| 定额定价指标定义（L0–L5） | `configs/metrics/pricing.yaml` |
| 定额定价口径 / 数据生成 / DCS 映射 | `docs/credit_limit_pricing_methodology.md` |
| 定价域计算 / 矩阵 / 调整事件 | `analyst_copilot/cockpit/metrics.py` → `pricing_*` / `limit_price_matrix` / `adjustment_snapshot` |
| 定额定价接口 / 前端 | `GET /api/pricing`、`GET /api/limit-price-matrix`、`dashboard/app.js` → `renderPricing*` |
| 催收样本门槛 | `configs/alerts.yaml` → `recovery.min_bad_debt_amount` |
| 分桶计算 | `analyst_copilot/cockpit/metrics.py` → `risk_cohort_window` / `risk_snapshot` |
| Vintage 计算 | `metrics.py vintage_snapshot`、`attribution.py vintage_summary` |
| 结构快照 / 交叉矩阵 | `analyst_copilot/cockpit/structure.py`、`dashboard/app.js renderStructure` |
| 模型排序 / 排序倒挂 | `analyst_copilot/cockpit/model_monitor.py`、`detection.py auc_score / ks_statistic / rank_inversion_pairs` |
| 模型分数与贷中/贷后行为分 | `analyst_copilot/cockpit/warehouse.py`（MOB3/MOB6） |
| 催收计算 | `metrics.py recovery_snapshot/recovery_series`、`mcp_tools/metric_tool.py` |
| 模拟数据生成（核销/回收） | `analyst_copilot/cockpit/warehouse.py`（L318-392） |
| 前端渲染 | `dashboard/app.js` → `renderOverview` / `renderVintage` / `renderOverviewDetails` |

---

## 9. 与其他文档的关系

- `docs/cockpit_handoff.md §2.3` 记录阶段 2 的**归因（shift-share）** 口径；本文档补齐**总览页全部展示指标**的口径。
- `configs/metrics/*.yaml` 是**机器可读**的指标定义（供 API/告警/报告引用）；本文档是**人读口径**，两者冲突时以配置为准并回写本文档。
- `rag_knowledge/documents/cockpit_overview_caliber.md` 是本文档的**知识库检索摘要**（`document_id=cockpit-overview-caliber`），用于报告「口径与引用」检索与 HITL 口径命中；改口径时两份**同步更新**，口径冲突以本文档为准，改完执行 `python -m rag_knowledge ingest` 重建索引。
- 若后续新增总览指标，请同步：配置定义 → 本文档表格 → 知识库摘要 → `renderOverview` 卡片。
- 本轮（P4）补齐：预警中心已覆盖金额率（FPD30 / MOB3 / MOB12-90+）与 MOB12-90+ 笔数率；下钻 Vintage 支持金额口径。改动涉及 `configs/alerts.yaml`、`attribution.py`、`metrics.py`、`analysis.py`。

---

## 10. 客群结构与模型监控口径（本轮扩展）

### 10.1 结构维度（`DIMENSION_COLUMNS`）

`product` / `channel` / `segment` / `region` / `customer_type` / `new_vs_existing` / `tenor` / `pricing_bucket` / `ticket_bucket` / `risk_grade`（本轮新增，见 §11）。

- **`customer_type` 五档**：`new`（首借）、`in_loan`（在贷）、`settled_0_3`、`settled_3_6`、`settled_6p`。按**申请月之前**的客户状态判定；同月多笔申请统一使用月前快照，避免同月自影响。
- **件均分桶**：`<5k` / `5-10k` / `10-20k` / `20-50k` / `≥50k`；未放款单列为 `未放款`。
- **定价分桶**：`<8%` / `8-12%` / `12-18%` / `18-24%` / `≥24%`（APR）。
- **期限**：`3` / `6` / `12` / `24` 期。

### 10.2 四段式漏斗与结构快照

- 漏斗：申请 → 审批通过 → 放款，另加「授信额度 / 额度支用率」。
- 指标：`credit_limit_total`、`avg_credit_limit_order`、`credit_utilization_rate`、`avg_pricing`、`avg_term`（`configs/metrics/operational.yaml`）。
- 结构快照 `structure_snapshot`：按维度输出申请/通过/放款/人数、放款额、授信额度、件均、期限、定价、通过率、放款率、额度支用率、放款份额、授信份额。
- 交叉矩阵 `drawdown_matrix`：任意「行维度 × 列维度」的申请数 / 放款额 / 按行归一化占比。
- 接口：`GET /api/structure?dimension=&row=&col=&filter_dimension=&filter_value=`。

### 10.3 六个模型分数（300–900，越高越优）

| 模型 | 时点 | 说明 |
|---|---|---|
| `anti_fraud_score` | 申请 | 反欺诈分（多头、历史拒绝等模拟因子） |
| `credit_score` | 申请 | 信用分（现有 `score` 的稳定映射） |
| `limit_score` | 申请 | 额度分（收入、负债率、消费） |
| `pricing_score` | 申请 | 定价分（风险与渠道） |
| `inlife_score` | MOB3 | 贷中行为分 |
| `postloan_score` | MOB6 | 贷后行为分 |

贷中/贷后公式（**演示用可调系数**）：

```
inlife   = base + 60 - 25×dpd_band_ordinal@MOB3 - 40×(1-已还比例) + 噪声
postloan = base + 40 - 20×dpd_band_ordinal@MOB6 - 30×(1-已还比例) + 噪声
```

`base` 为申请时点 `credit_score`；`dpd_band_ordinal` 取 `{0:0,1-30:1,31-60:2,61-90:3,90+:4}`；`已还比例 = 1 - balance / principal`。

### 10.4 风险排序倒挂与排序漂移

- 纯函数：`auc_score`（秩和 AUC）、`ks_statistic`（KS）、`rank_inversion_pairs`（相邻分数箱坏率反向）。
- `rank_inversion_snapshot`：按分数分箱（默认 10 箱）比较 MOB3/MOB6 的 30+ 坏率，输出倒挂对、倒挂率、最大倒挂幅度。
- `model_ordering_drift`：按月计算模型 AUC/KS，输出最新值与环比变化。
- 阈值：`configs/alerts.yaml → ranking`；预警 `kind=rank_inversion` / `model_drift`，**仅展示，不触发自动处置**。

### 10.5 关键约束

- 还款快照最多生成 12 期（`MAX_REPAYMENT_MOB=12`），期限 24 期的贷款在演示窗口内**右删失**，不做臆造。
- 新增字段的随机量使用独立随机源（`seed + 104729`），不改变既有主随机序列，保证既有指标与测试稳定。
- 定额定价扩展字段与 `fact_limit_price_event` 使用第三个独立随机源（`seed + 305419`），同样不改变既有字段与既有指标。
- 结构/矩阵为单月（或指定 lookback）聚合；空切片返回空行并显式标记 `empty`。
- 新增预警不改变 HITL 四态语义，也不改变只读 SQL 守卫。

---

## 11. 定额定价域（本轮扩展）

> 完整方法论（数据生成、DCS 映射、局限与待验证假设）见 `docs/credit_limit_pricing_methodology.md`；本节为总览/驾驶舱口径摘要。

- **新增域 `pricing`（定额定价）**：`configs/metrics/pricing.yaml`，13 个指标，分层 L0/L1/L2/L4/L5：
  - L0 准入：`preapproval_coverage`、`preapproval_pass_rate`、`bti_within_cap_rate`。
  - L1 额度：`avg_limit_granted`、`avg_limit_to_income`、`cap_hit_rate`、`avg_utilization_pre`、`cd_utilization_over_rate`。
  - L2 定价：`avg_pricing_disbursed`、`pricing_spread_da`。
  - L4 收益近似：`nim_proxy`、`risk_adjusted_return_proxy`。
  - L5 结构：`cd_share`。
- **新增维度 `risk_grade`**（A/B/C/D）：`composite = 0.5×credit_score + 0.3×income_score − 120×debt_ratio`，`income_score = clip(300 + 90×(ln(income)−8.4), 300, 900)`；阈值 A≥447 / B 415–447 / C 381–415 / D<381（按模拟客群约 20/30/30/20 标定）；同时写入 `fact_application` 与 `fact_repayment`（双写）。
- **新增字段**：`bti`（无担保余额/月收入）、`bti_cap`（按收入档 8/10/13/16/20）、`preapproval_flag`（老客+无历史拒绝+BTI 在上限内+账龄足够）、`limit_cap = min(收入×分档倍数, 6万)`（A 4.0 / B 3.0 / C 2.0 / D 1.5）、`cap_hit`（通过且 `credit_limit > limit_cap`，仅监控不回写额度）、`utilization_pre`（申请前额度使用率，新客记 0）。
- **新增事件表 `fact_limit_price_event`**：`limit_up / limit_down / price_up / price_down`，原因码 `utilization_high / score_migration / income_change / risk_migration / competition`，`before_value / after_value / delta_pct`，`outcome_bad`（MOB1~3 逾期≥30）、`outcome_draw`（事件后是否再借）。
- **新增计算**：`pricing_metrics / pricing_snapshot / pricing_series`、`limit_price_matrix`（风险分档 × 定价分档 的申请数/放款平均定价矩阵 + 行汇总）、`adjustment_snapshot`（L7 事件回溯）；`metric_series` / `drilldown_series` / `metric_breakdowns` / `metric_sql` 均已支持 `pricing` 域。
- **新增接口**：`GET /api/pricing`（指标快照 + 趋势 + 分档 + 矩阵 + 调额调价事件）、`GET /api/limit-price-matrix`；`/api/health` 增加 `limit_price_events`；`/api/meta` 增加 `pricing` 域与 `risk_grade` 维度值。
- **预警**：`configs/alerts.yaml → business.metrics` 新增 6 个定价指标（`preapproval_coverage`、`preapproval_pass_rate`、`cap_hit_rate`、`avg_pricing_disbursed`、`pricing_spread_da`、`cd_share`）与对应 `min_sample`；新增 `adjustment` 配置（事件量相对过去 3 月均值偏离 ≥ ±50% 且当月样本 ≥ 20；风险回溯 `outcome_bad` 占比 ≥ 4% 且样本 ≥ 30）。事件告警 `kind=adjustment`，文案固定含「仅提示、不自动调额/调价」，不展示下钻按钮。
- **前端**：新增「定额定价」tab（13 张 KPI、趋势、ABCD 风险分档结构、风险分档×定价分档矩阵、调额/调价事件）；指标目录新增「定额定价」分组；预警类型筛选新增「定额定价事件」；结构维度下拉/下钻维度新增「风险分档」。
- **边界**：`cap_hit` 仅做监控；收益指标为演示近似（资金成本 3.5%、分档 EL A 1%/B 2%/C 4.5%/D 8%）；所有输出必须人工复核，不得直接用于上调/下调额度或利率。

---


> 【本结论由AI生成，仅供分析师参考，必须人工复核，不可直接上线】
> 全部数据为虚构模拟数据（SIM-\*），不得用于真实客户/账户/策略/生产库。
