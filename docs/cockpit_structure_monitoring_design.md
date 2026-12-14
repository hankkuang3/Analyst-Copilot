# 驾驶舱扩展方案：客群结构 × 模型/变量漂移 × 风险排序倒挂

> 状态：**已完成实施与验收（P0 → P1 → P2，2026-12-01）**
> 适用范围：`analyst_copilot/cockpit` 只读模拟数仓驾驶舱（默认端口 8123）
> 数据口径：全部基于虚构模拟数仓（`SIM-*` 编号），不接入任何真实客户数据
> 验收基线：`239 passed / 47 subtests`；`node --check dashboard/app.js` 通过；`ruff check` 通过
> 文档用途：方案留档 + 实施记录 + 口径与限制说明（后续改动请同步更新本文件 §9/§10）

---

## 0. 背景与目标

现有驾驶舱已具备「运营漏斗 / 风险分桶 / 迁移矩阵 / 回收率 / Vintage / 预警中心 / 专题分析 / 报告中心 / HITL / 审计」能力。本次扩展补齐三块业务最常被追问的分析视角：

1. **首页客群结构下钻**：渠道 × 新老客 × 件均 × 期限 × 定价，回答「结构变了还是表现变了」。
2. **风险变量 / 模型 PSI-CSI 漂移监控**：从「评分 PSI」扩展到「进件变量 + 6 个风险模型分数」的稳定性监控。
3. **风险排序倒挂检测**：模型/评分的风险排序出现倒挂、以及模型排序能力（AUC/KS）随时间漂移时给出展示级预警。

设计原则（与原驾驶舱保持一致）：

- **只读**：所有 SQL 走 `CockpitWarehouse.execute_select` 白名单 + `_FORBIDDEN_SQL` 守卫。
- **可复现**：模拟数仓固定 seed，指标可复算。
- **不臆造**：样本不足 / 缺数走质量闸门或 HITL，不静默补零。
- **展示级**：新增预警只提示，不触发任何自动处置动作；HITL 四态语义不变。
- **口径单一来源**：指标定义写在 `configs/metrics/*.yaml`，告警阈值写在 `configs/alerts.yaml`。

### 0.1 交付状态总览

| 阶段 | 交付内容 | 状态 | 主要落点 |
| --- | --- | --- | --- |
| P0 | 客群结构维度 / 五档新老客 / 四段式漏斗 / 结构快照 / 交叉矩阵 / 首页结构卡 | ✅ 已完成 | `warehouse.py`、`metrics.py`、`structure.py`、`api.py`、`dashboard/` |
| P1 | 6 个模型分数 / 18 个变量与模型 PSI-CSI / 稳定性热力图 | ✅ 已完成 | `warehouse.py`、`variables.yaml`、`overview.py`、`dashboard/` |
| P2 | AUC/KS/排序倒挂纯函数 / 倒挂快照 / 排序漂移 / 两类展示级预警 | ✅ 已完成 | `detection.py`、`model_monitor.py`、`alerts.py`、`configs/alerts.yaml` |
| 配套 | 单测 / 口径文档 / 交接文档 / 路线图 | ✅ 已完成 | `test_cockpit_structure.py`、`docs/*`、`roadmap.md` |

> 本文件记录**方案设计与最终实现**；人读口径见 `docs/cockpit_overview_caliber.md §10`，交接与坑位见 `docs/cockpit_handoff.md §2.8`。

---

## 1. 数据模型扩展（P0）

### 1.1 `dim_person` 新增字段

| 字段 | 类型 | 说明 |
| --- | --- | --- |
| `consumption` | float | 月均消费金额（模拟） |
| `occupation` | str | 职业：`salary` / `self_employed` / `merchant` / `public` / `other` |

### 1.2 `fact_application` 新增字段

| 字段 | 类型 | 说明 |
| --- | --- | --- |
| `term` | int | 期限（月），取值 `{3, 6, 12, 24}` |
| `pricing` | float | 定价（年化，APR） |
| `credit_limit` | float | 授信额度（仅审批通过 > 0） |
| `loan_amount` | float | 支用金额（仅放款 > 0，且 ≤ `credit_limit`） |
| `is_first_borrow` | int | 是否首借（1/0） |
| `prev_draw_gap_months` | int/null | 距上次放款月数 |
| `prev_settle_gap_months` | int/null | 距上次结清月数 |
| `history_reject_cnt` | int | 历史拒绝次数 |
| `ever_rejected` | int | 是否曾被拒（`history_reject_cnt > 0`） |
| `customer_type` | str | 五档新老客（见 1.3） |
| `new_vs_existing` | str | 粗粒度 `new` / `existing` |
| `ticket_bucket` | str | 件均分桶（未放款为 `未放款`） |
| `pricing_bucket` | str | 定价分桶 |
| `consumption` / `occupation` | - | 从 `dim_person` 冗余，便于变量监控 |

### 1.3 新老客五档状态机

按「申请月之前」的客户状态判定（同月多笔申请使用月前快照，避免同月自影响）：

| `customer_type` | 含义 |
| --- | --- |
| `new` | 首借（从未放过款） |
| `in_loan` | 在贷（上次放款距今 < 上次期限） |
| `settled_0_3` | 结清 0–3 个月 |
| `settled_3_6` | 结清 3–6 个月 |
| `settled_6p` | 结清 6 个月以上 |

`new_vs_existing = 'new' if customer_type == 'new' else 'existing'`。

### 1.4 `fact_repayment` 同步冗余

为让风险指标（只读 `fact_repayment`）也能按新维度筛选，`fact_repayment` 冗余：`term`、`pricing`、`credit_limit`、`customer_type`、`new_vs_existing`、`ticket_bucket`、`pricing_bucket`，并补充 `inlife_score` / `postloan_score`（P1）。

### 1.5 分桶阈值（默认值，集中配置）

- 件均：`<5k` / `5–10k` / `10–20k` / `20–50k` / `≥50k`（未放款为 `未放款`）。
- 定价（APR）：`<8%` / `8–12%` / `12–18%` / `18–24%` / `≥24%`。
- 期限：`3` / `6` / `12` / `24` 期。

### 1.6 场景注入（`SCENARIO_EFFECTS`）

在保留既有异常（`2026-02` 量跌、`2026-05` 审批收紧、`2026-07` 风险抬升、`2026-09` 评分上移）的前提下，新增：

- `2026-04`：定价结构上移（高风险客群占比提升）。
- `2026-06`：件均下移（小额短期占比提升）。
- `2026-10`：新客占比抬升（渠道拉新）。
- 模型侧：`2026-08` 起 `credit_score` 轻微漂移，用于演示 PSI / 排序漂移。

所有新增随机量使用**独立随机源** `rng_extra = np.random.default_rng(seed + 104729)`，既有生成逻辑继续使用主随机源，保证既有指标、既有单测与告警基线不变。`fact_repayment` 的还款快照最多生成 `MAX_REPAYMENT_MOB = 12` 期，24 期贷款在 16 个月观察窗口内**右删失**，不做外推或补造。


---

## 2. 指标与口径（P0）

### 2.1 新增结构维度

`DIMENSION_COLUMNS` 扩展为 9 个：`product / channel / segment / region / customer_type / new_vs_existing / tenor / pricing_bucket / ticket_bucket`。其中 `tenor` 映射到物理列 `term`；新增维度在 `fact_application` 与 `fact_repayment` 均物化为普通列，`dimension_column()` / `sql_filter()` / 分组查询走同一套逻辑。首页结构卡只暴露 `STRUCTURE_DIMENSIONS = (customer_type, new_vs_existing, tenor, ticket_bucket, pricing_bucket, channel)`，避免把 `product/region` 这类低价值维度塞进下拉。展示标签统一由 `DIMENSION_VALUE_LABELS` / `dimension_value_label()` 提供（如 `settled_0_3 → 结清0-3月`、`≥50k → 5万以上`）。

### 2.2 四段式漏斗指标（运营域新增）

| 指标 | 口径 |
| --- | --- |
| `credit_limit_total` | 审批通过订单的授信额度合计 |
| `avg_credit_limit_order` | 授信额度合计 / 通过笔数 |
| `credit_utilization_rate` | 放款金额 / 授信额度合计（额度支用率） |
| `avg_pricing` | 申请订单平均定价（APR） |
| `avg_term` | 放款订单平均期限 |

### 2.3 结构快照 `structure_snapshot`

按任一结构维度对**观察窗口（`lookback` 个月，默认 1）**的申请订单分组，输出四段式结构：

- 规模：`apply_cnt / pass_cnt / disburse_cnt / person_cnt`；
- 金额：`disburse_amount / credit_limit_total / avg_ticket`；
- 价格与期限：`avg_pricing / avg_term`；
- 转化与占比：`pass_rate / disburse_rate / utilization / disburse_share / credit_share`。

返回体：`as_of / window / dimension / dimension_label / filters / rows / totals / funnel / empty`。`funnel.stages` 为「申请 → 审批通过 → 放款」三段（`value` + `rate`），并附 `funnel.credit` 授信总额。**样本为 0 时返回 `rows=[]`、`empty=true`，不补 0 行、不插补**。

### 2.4 支用矩阵 `drawdown_matrix`

任意「行维度 × 列维度」交叉的申请数 / 放款金额矩阵，并给出按行归一化的放款金额占比，用于渠道 × 新老客、新老客 × 期限等交叉视图。返回体：`as_of / window / row_dimension / col_dimension / row_label / col_label / rows / row_labels / cols / col_labels / counts / amount / percent`。**空单元格为真实 0（该组合无申请），不是插补值**；行列取值按业务顺序排序（如 `new → in_loan → settled_0_3 → settled_3_6 → settled_6p`、`3 → 6 → 12 → 24`）。

---

## 3. 模型与变量漂移（P1）

### 3.1 六个模型分数（300–900，分数越高越优）

| 模型 | 时点 | 生成逻辑 |
| --- | --- | --- |
| `anti_fraud_score` | 申请 | 反欺诈分：由多头/历史拒绝等模拟因子生成 |
| `credit_score` | 申请 | 信用分：现有 `score` 的稳定映射 |
| `limit_score` | 申请 | 额度分：由收入、负债率、消费生成 |
| `pricing_score` | 申请 | 定价分：由风险与渠道生成 |
| `inlife_score` | 贷中 MOB3 | `base + 60 − 25×dpd_band_ordinal@MOB3 − 40×(1−已还比例) + 噪声` |
| `postloan_score` | 贷后 MOB6 | `base + 40 − 20×dpd_band_ordinal@MOB6 − 30×(1−已还比例) + 噪声` |

`dpd_band_ordinal` 取 `{0:0, 1-30:1, 31-60:2, 61-90:3, 90+:4}`；贷中/贷后分数按申请维度落在 `fact_repayment` 的固定 MOB 上，便于按月观察分布。系数为**演示用可调值**，已在文档中显式标注。

### 3.2 变量监控清单

- 申请时点（`fact_application`，`apply_month = ?`）：`consumption`、`occupation`、`customer_type`、`prev_draw_gap_months`、`prev_settle_gap_months`、`history_reject_cnt`、`ever_rejected`、`anti_fraud_score`、`credit_score`、`limit_score`、`pricing_score`。
- 行为时点（`fact_repayment`，`period = ? AND mob = ?`）：`inlife_score`（MOB3）、`postloan_score`（MOB6）。
- 既有变量保持不变：`score`（PSI/CSI）、`income`、`debt_ratio`、`multi_head`。合计 **18 个变量**，全部在 `configs/metrics/variables.yaml` 声明。

`_feature_values()` 按 `FEATURE_SPECS` 分派到 `fact_application` 或 `fact_repayment`，复用现有 `population_stability_index` / `categorical_stability_index`；行为模型变量的基线取「序列中首个有数据的月份」，避免全空基线导致 PSI 恒为空。

### 3.3 「模型/变量监控」页

总览页新增两张卡：

- **变量/模型稳定性热力图**：行 = 18 个变量（含 6 个模型分数），列 = 最近 12 个月，单元格 = PSI（数值）或 CSI（类别），配色按阈值分档；悬停显示基线月与当期值。
- **模型排序监控卡**：展示 `credit` 模型的月度 AUC / KS 序列、最新值、样本量、是否 `reliable`，以及当前阈值（`auc_min` / `auc_drop_threshold`）。
- **排序倒挂卡**：展示分数分箱坏率（`bins` 行）与相邻倒挂标记，附 `inversion_rate` / `max_gap` / `monotonic`。

前端实现：`renderVariableHeatmap` / `renderModelMonitor` / `renderInversion`（`dashboard/app.js`），数据由 `/api/overview` 的 `variables` 与 `models` 字段提供。

---

## 4. 风险排序倒挂与排序漂移（P2）

### 4.1 纯函数（`detection.py`）

- `auc_score(scores, labels)`：Mann–Whitney 秩和 AUC。
- `ks_statistic(scores, labels)`：最大累计分布差 KS。
- `rank_inversion_pairs(bins, bad_rates, tolerance)`：识别高分箱坏率反而更高的相邻倒挂。

### 4.2 快照

- `rank_inversion_snapshot`：按模型分数**分位数分箱**（默认 10 箱，分位不足自动降箱），取 `mob`（默认 3）的 30+ 坏率，输出每箱 `label/low/high/n/bad_cnt/bad_rate`，以及相邻倒挂对 `inversions`、`inversion_rate`（倒挂对数 / 相邻对数）、`max_gap`、`monotonic`、`sufficient_sample`（样本 ≥ `min_sample`）。
- `model_ordering_drift`：按 cohort 逐月计算 AUC / KS 序列，输出 `series / latest / auc_change / ks_change`。**AUC 在 `-score` 上计算**：分数越低风险越高，因此 `AUC > 0.5` 表示排序方向正确；`latest.reliable` 由该 cohort 样本量决定。

### 4.3 预警

- `kind = "rank_inversion"`：`sufficient_sample` 且（`inversion_rate ≥ 0.34` 或 `max_gap ≥ 0.05`）时触发；`inversion_rate ≥ 0.51` 或 `max_gap ≥ 0.10` 升级为 `high`，否则 `warn`。
- `kind = "model_drift"`：最新月 `reliable` 且（`AUC < 0.55` 或 AUC 环比下降 ≥ `0.05`）时触发；`AUC < 0.50` 为 `high`，否则 `warn`。
- 两类预警均为**展示级**：不触发自动处置、不改 HITL 状态、不阻断报告；`domain = "model"`，`detector = "ranking" / "model_drift"`。
- 阈值全部写在 `configs/alerts.yaml → ranking`：

| 配置项 | 默认值 | 含义 |
| --- | --- | --- |
| `model` | `credit` | 监控模型（可选 `anti_fraud/credit/limit/pricing/inlife/postloan`） |
| `mob` | `3` | 倒挂与排序能力使用的账龄 |
| `bins` | `10` | 分数分箱数 |
| `lookback` | `3` | 倒挂快照回溯月数 |
| `min_sample` | `200` | 倒挂最小样本 |
| `tolerance` | `0.01` | 判定相邻倒挂的最小坏率回升幅度 |
| `inversion_rate_threshold` | `0.34` | 倒挂率阈值 |
| `max_gap_threshold` | `0.05` | 最大倒挂幅度阈值 |
| `ordering_lookback` | `12` | AUC/KS 序列长度 |
| `auc_min` | `0.55` | AUC 下限 |
| `auc_drop_threshold` | `0.05` | AUC 环比下降阈值 |

---

## 5. 接口与前端

### 5.1 新增 / 变更接口

- `GET /api/structure`：参数 `as_of`（默认最新月）、`dimension`（默认 `customer_type`）、`lookback`（1–12，默认 1）、`filter_dimension` / `filter_value`（可选，单维度筛选）、`row` / `col`（可选，同时给出则附 `matrix`）。返回结构快照 + 三段漏斗 + 授信/支用；非法维度 / 未知筛选值 → **400**（中文 `detail`），并附 `disclaimers`。
- `GET /api/overview`：新增
  - `structure`：默认 `customer_type` 的结构快照；
  - `structure_dimensions`：供前端渲染下拉；
  - `models = {rank_inversion, ordering}`：`credit` 模型的倒挂快照与 AUC/KS 序列。
  两者均 **best-effort**：异常时降级为空结构，不影响主 KPI。
- `GET /api/meta`：`dimension_values` 覆盖新增维度（`customer_type` / `new_vs_existing` / `tenor` / `ticket_bucket` / `pricing_bucket`），前端筛选条与结构卡下拉共用。
- `POST /api/analysis`（drilldown）：`dimensions` 新增支持 `customer_type / new_vs_existing / tenor / ticket_bucket / pricing_bucket`（默认横向下钻为 `channel / segment / customer_type / score_band`）。

### 5.2 前端（`dashboard/`）

- 总览「客群结构」卡：维度下拉（五档客群 / 新老客 / 期限 / 件均 / 定价 / 渠道）+ 三段漏斗 + 结构表（规模/金额/件均/定价/期限/转化/占比）+ 交叉热力图（行×列维度可选）。
- 「变量 / 模型稳定性」卡：18 个变量的 PSI/CSI 热力图（12 个月）。
- 「模型排序监控」卡：AUC/KS 月度趋势 + 最新值与阈值。
- 「排序倒挂」卡：分数分箱坏率表 + 倒挂高亮。
- 预警中心类型下拉新增 `rank_inversion` / `model_drift`。
- 实现函数：`loadStructure` / `renderStructure` / `renderStructureMatrix`（结构）、`renderVariableHeatmap`、`renderModelMonitor`、`renderInversion`；样式复用 `.card` / 表格 / 热力图类。

---

## 6. 质量与测试

### 6.1 测试覆盖

新增 `analyst_copilot/tests/test_cockpit_structure.py`（**28 项**）：

| 组 | 覆盖点 |
| --- | --- |
| 数仓（7） | 新增字段存在性、`loan_amount ≤ credit_limit`、期限 ∈ {3,6,12,24}、五档状态机、件均/定价分桶、24 期右删失（无 MOB>12 行）、`fact_repayment` 结构列 |
| 结构（5） | `DIMENSION_COLUMNS` 与 catalog 一致、快照合计 = 运营快照总数、行合计 = 总量、空切片 `empty=true`、交叉矩阵维度与合计 |
| 指标（1） | 四段式指标口径（额度支用率、件均、平均定价/期限） |
| 变量（2） | `FEATURE_SPECS` 覆盖全部新变量、`variable_snapshot` 含 6 个模型 PSI |
| 纯函数（5） | `auc_score`（完全可分/反向/单一类别）、`ks_statistic` 完全分离、`rank_inversion_pairs` 倒挂与单调 |
| 快照（3） | 倒挂快照分箱与 `monotonic`、排序漂移 AUC 方向、未知模型报错 |
| 预警（1） | **强制阈值**下 `rank_inversion` / `model_drift` 触发且为展示级（默认阈值不假设触发） |
| 接口（4） | `/api/structure` 正常、矩阵、未知维度 400、`/api/overview` 暴露 `structure` / `structure_dimensions` / `models` |

同时更新 `test_cockpit.py` 的 `/api/meta` 断言（新增 `alerts` 元信息与 `dimension_values` 新维度）。

### 6.2 回归与验收记录（2026-12-01）

```text
pytest -q                      → 239 passed, 47 subtests passed（23s）
node --check dashboard/app.js  → OK
ruff check analyst_copilot/cockpit analyst_copilot/tests/test_cockpit_structure.py → All checks passed
```

接口冒烟（临时 uvicorn `:8137`，独立 `COCKPIT_REPORT_DIR` / `COCKPIT_AUDIT_PATH`）：

```text
GET /api/health     → 74 个指标
GET /api/meta       → dimensions=9，dimension_values 含五档客群
GET /api/overview   → structure(5 rows) + models{rank_inversion, ordering} + variables(18)
GET /api/structure?dimension=customer_type&row=new_vs_existing&col=tenor → rows=5，matrix 2×4
GET /api/alerts     → 正常，无 500
```

下钻冒烟（`run_analysis`，`persist=False`）：

```text
order_pass_rate        × [customer_type, tenor]        → 5 / 4 行
risk_fpd30_order_rate  × [customer_type, ticket_bucket] → 5 / 4 行
```

## 7. 约束与风险

- **只读 SQL 守卫不变**：新查询仍只走 `execute_select` 白名单，`_FORBIDDEN_SQL` 不放宽。
- **HITL 四态不变**：`continue / restricted / needs_clarification / blocked_conflict` 语义不调整。
- **不臆造**：结构表样本为 0 返回空行并标记 `empty`；交叉矩阵空格为真实 0；预警受 `min_sample` 闸门约束。
- **右删失**：24 期贷款在演示窗口内只观测到 MOB12，MOB12 之后的格不生成、不外推。
- **展示级**：`rank_inversion` / `model_drift` 只展示，不触发任何自动处置。
- **性能**：结构/矩阵为单窗口聚合；模型监控为固定 MOB 聚合；`/api/overview` 中两者均 best-effort，异常降级不拖垮主 KPI。
- **演示声明**：所有页面继续展示 `REPORT_WARNING` 与 `SIMULATION_WARNING`。

---

## 8. 实施顺序（已执行）

1. P0：数仓字段与状态机 → 维度/指标配置 → `structure_snapshot` / `drawdown_matrix` → API → 前端客群结构卡片 → 测试。
2. P1：6 个模型分数 → 变量监控清单 → 监控页 → 测试。
3. P2：AUC/KS/倒挂纯函数 → 快照 → 预警 → 测试。

每个阶段完成后运行全量测试、前端语法检查与接口冒烟，通过后再进入下一阶段。

---

## 9. 实现映射（代码 → 本文档）

| 能力 | 代码位置 | 文档章节 |
| --- | --- | --- |
| 结构字段 / 五档状态机 / 模型分数 | `analyst_copilot/cockpit/warehouse.py`（`dim_person` / `fact_application` / `fact_repayment`） | §1 |
| 结构维度 / 标签 / 漏斗指标 | `analyst_copilot/cockpit/metrics.py`（`DIMENSION_COLUMNS` / `STRUCTURE_DIMENSIONS` / `DIMENSION_VALUE_LABELS` / `FEATURE_SPECS`） | §2.1 / §3.2 |
| 结构快照 / 交叉矩阵 | `analyst_copilot/cockpit/structure.py`（`structure_snapshot` / `drawdown_matrix`） | §2.3 / §2.4 |
| AUC / KS / 倒挂纯函数 | `analyst_copilot/cockpit/detection.py`（`auc_score` / `ks_statistic` / `rank_inversion_pairs`） | §4.1 |
| 倒挂快照 / 排序漂移 | `analyst_copilot/cockpit/model_monitor.py`（`rank_inversion_snapshot` / `model_ordering_drift`） | §4.2 |
| 预警 | `analyst_copilot/cockpit/alerts.py`（`ranking` 段） + `configs/alerts.yaml` | §4.3 |
| 总览聚合 | `analyst_copilot/cockpit/overview.py`（`structure` / `structure_dimensions` / `models`） | §5.1 |
| 接口 | `analyst_copilot/cockpit/api.py`（`/api/structure`、`/api/meta`、`/api/overview`） | §5.1 |
| 下钻维度 | `analyst_copilot/cockpit/analysis.py`（`DRILLDOWN_DIMENSIONS` / `DIMENSION_LABELS`） | §5.1 |
| 前端 | `dashboard/index.html` / `dashboard/app.js` / `dashboard/styles.css` | §5.2 |
| 测试 | `analyst_copilot/tests/test_cockpit_structure.py`、`test_cockpit.py` | §6 |

## 10. 关键决策与已知限制

1. **随机源隔离**：新增字段统一用 `seed + 104729`（`rng_extra`），主随机序列不动 → 既有指标、既有单测、既有告警基线零漂移。**不要**把新字段改回主 RNG，否则会连带改动历史指标。
2. **新老客按「申请月前」判定**：同月多笔使用月前快照，避免同月放款把客户从 `new` 变成 `in_loan` 的自影响。结清月按「放款月 + 期限」计算，未模拟提前结清/展期。
3. **还款快照封顶 12 期**：`MAX_REPAYMENT_MOB=12`，24 期贷款右删失。这是有意为之，**不要**为了填满矩阵而外推。
4. **贷中/贷后公式为演示系数**：`inlife = base + 60 − 25×ordinal@MOB3 − 40×(1−已还比例) + 噪声`；`postloan = base + 40 − 20×ordinal@MOB6 − 30×(1−已还比例) + 噪声`；`ordinal = {0:0, 1-30:1, 31-60:2, 61-90:3, 90+:4}`。它们是**可调演示值**，不是生产模型；调整需同步本节与 `caliber §10`。
5. **AUC 在 `-score` 上计算**：分数越低风险越高，故 `AUC > 0.5` 才表示排序正确；前端/文档不要把它误读成「AUC 越低越好」。
6. **两类预警默认可能不触发**：模拟数据下 `credit` 模型排序仍健康，默认阈值不保证产生 `rank_inversion` / `model_drift`。**不要**为“让页面有告警”而下调生产阈值；测试用 `dataclasses.replace(catalog, alert_config=...)` 强制阈值验证触发路径。
7. **维度扩展需双写**：新增维度必须同时（a）在 `fact_application` 与 `fact_repayment` 物化列，（b）写入三份 `configs/metrics/*.yaml` 的 `dimensions`，（c）加入 `DIMENSION_COLUMNS`。`test_dimension_columns_match_catalog` 会强制校验，漏写直接失败。
8. **结构卡只暴露 6 个维度**：`product/region` 仍可用于 API 与下钻，但不进首页下拉，避免低价值维度干扰主叙事。
9. **`/api/overview` 降级策略**：结构/模型区块 best-effort，异常时返回空结构，主 KPI 不受影响；因此前端需容忍 `structure.empty` / `models.ordering.series=[]`。
10. **格式约定**：仓库原有文件未统一 `ruff format`，本次只跑 `ruff check`（lint）。若后续统一格式化，请单独提交，避免与业务改动混在一起。
