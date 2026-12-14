# 零售信贷风险监控智能体 —— 技术方案与目录结构

> 文档状态：方案稿（P0 实施前）
> 适用仓库：`/Users/hankkuang/Code/risk-agent`
> 数据边界：仅使用程序生成的虚构、脱敏模拟数据；禁止接入真实客户、账户、策略或生产数据库。
> 结论口径：Agent 只做监控、描述性分析、归因假设与报告，不自动调整策略、不自动处置账户、不作最终风控决策。

## 1. 结论先行

建议**不另起一套系统**，而是在现有 `analyst_copilot` 底座上增量演进：

- 保留现有 `Orchestrator`、`HITLInterceptor`、`SessionMemory`、`CallLogger`、`BaseAgent`、只读 DuckDB 守卫和 Chroma 知识库；
- 新增 `analyst_copilot/monitoring/` 领域包，承载数据质量闸门、异常检测、归因分解和巡检编排；
- 新增 `configs/`、`data/`、`docs/` 三个顶层目录，把阈值、指标口径、数据契约和运行手册从代码中解耦；
- 新增 `AttributionAgent`，把现有 `MonitorAgent` 从“发现异动”升级为“发现异动 → 下钻归因 → 提出待验证假设 → 人工复核”；
- 第一阶段继续复用信用卡模拟数据，第二阶段通过 `product` 维度扩展到消费贷/现金贷，形成“零售信贷”统一监控视图。

这样做的直接收益：

1. 现有 51 个测试和 3 个演示入口不破坏，可按阶段小步上线；
2. 不引入 LangChain / LlamaIndex 等重框架，编排逻辑保持显式、可审计；
3. P0/P1 所需依赖（PyYAML、APScheduler、scipy、statsmodels）在当前 `risk-agent` 环境中已具备，无需新建 Conda 环境。

## 2. 现状盘点

| 现有模块 | 作用 | 本方案的处理 |
|---|---|---|
| `analyst_copilot/orchestrator.py` | 自然语言路由、HITL、Agent 调度 | 保留，增加 `monitor` / `attribution` 路由与 `as_of` 参数 |
| `analyst_copilot/agents/monitor_agent.py` | 最近两期均值跳变与 PSI 检测 | 保留兼容入口，内部委托 `monitoring.runner` |
| `analyst_copilot/agents/topic_agent.py` | M1 专题、准入规则离线回测 | 保留，作为专题分析能力 |
| `analyst_copilot/hitl_interceptor.py` | 口径冲突、缺失输入拦截 | 扩展数据质量、低样本、阈值确认三类触发 |
| `analyst_copilot/session_memory.py` | 进程内会话上下文 | 保留，增加 `as_of`、`metric_scope` 等会话字段 |
| `analyst_copilot/call_logger.py` / `tool_audit.py` | JSONL 调用审计 | 保留，增加 `run_id`、配置版本、数据版本 |
| `analyst_copilot/tools/risk_metrics.py` | M1 率、PSI、KS、迁移矩阵、回收率 | 保留，新增 roll rate、vintage、贡献度纯函数 |
| `analyst_copilot/mcp_tools/duckdb_tool.py` | 单表只读 DuckDB 守卫 | 扩展为多表白名单、列级约束、行数上限 |
| `rag_knowledge/` | Chroma 知识库与检索 | 复用同一向量库，新增监控口径与告警手册文档 |
| `schedule_agent/` | 独立日程提醒示例 | 保持隔离，不复用其运行链路 |
| `tests/` | 指标、工具、Agent、编排、CLI 测试 | 保留，新增 monitoring 领域测试 |

## 3. 目标、范围与边界

### 3.1 业务目标

面向零售信贷（信用卡、消费贷、现金贷）贷中风险团队，提供：

1. **周期巡检**：按日/周自动计算核心风险指标，发现均值跳变、分布漂移、连续恶化等信号；
2. **异动归因**：按产品、渠道、客群、分数段、账龄等维度下钻，量化各分组对整体变化的贡献；
3. **专题分析**：对 M1 抬升、准入规则回测等问题生成带证据链的分析报告；
4. **人工复核闭环**：口径冲突、数据缺失、样本不足时暂停并追问，报告强制人工复核；
5. **全过程追溯**：记录指标口径、SQL、参数、配置版本、知识引用和工具调用。

### 3.2 监控范围

| 阶段 | 范围 | 说明 |
|---|---|---|
| 贷前 | 申请量、通过率、FPD、审批时效 | P1 起纳入，复用 `fact_application` |
| 贷中 | M1/M2/M3+ 率、DPD 分布、roll rate、额度使用率、score PSI/KS | P0 核心 |
| 贷后 | 坏账率、核销率、回收率、催收触达 | P1 起纳入 |
| 组合 | vintage 累计坏账、集中度、产品/渠道结构 | P1-P2 |

### 3.3 非目标与硬性边界

1. **不自动生成或上线策略**：不输出“调高/调低阈值”“拒绝某客群”等可执行指令；
2. **不自动处置账户**：不触发冻结、降额、催收、核销等动作；
3. **不作最终风控决策**：所有结论均为描述性分析或待验证假设；
4. **不使用真实数据**：演示数据由固定随机种子生成，账户 ID 全部为 `SIM-*`；
5. **不省略免责声明**：每份报告必须包含两次
   `【本结论由AI生成，仅供分析师参考，必须人工复核，不可直接上线】`；
6. **不绕过人工复核**：口径冲突、缺数据、低样本必须进入 HITL，不得自行补值或仲裁；
7. **不允许写操作**：DuckDB 仅接受单条只读 `SELECT`，表白名单和行数上限强制生效。

## 4. 总体架构

### 4.1 分层架构

```text
┌─────────────────────────────────────────────────────────────────────┐
│ 接入层   CLI 交互 · 定时巡检 · 演示脚本 · (P2 可选) HTTP API · 通知  │
├─────────────────────────────────────────────────────────────────────┤
│ 编排层   Orchestrator · Intent Router · HITLInterceptor · Session   │
├─────────────────────────────────────────────────────────────────────┤
│ Agent层  MonitorAgent(巡检) · AttributionAgent(归因) · TopicAgent   │
├─────────────────────────────────────────────────────────────────────┤
│ 工具层   query · metrics · detection · attribution · RAG · render   │
│          notify · plot                                              │
├─────────────────────────────────────────────────────────────────────┤
│ 知识层   Chroma 向量库（指标字典 / SOP / 告警手册）                  │
│ 数据层   DuckDB 模拟数仓（fact / dim / mart）· 数据契约 · 生成器     │
│ 配置层   metrics.yaml · thresholds.yaml · dimensions.yaml · schedules│
├─────────────────────────────────────────────────────────────────────┤
│ 治理层   只读 SQL 守卫 · tool_audit · CallLogger(JSONL) · 免责声明   │
└─────────────────────────────────────────────────────────────────────┘
```

### 4.2 三条核心链路

**A. 定时巡检（主链路）**

```text
Scheduler
  → 数据质量闸门（schema / 周期连续性 / 主键重复 / 空值 / 分母样本量）
  → 指标计算（DuckDB mart 聚合，只读）
  → 异常检测（规则 + 稳健 z-score + EWMA + PSI）
  → 知识检索（指标口径 + 告警手册，保留冲突原文）
  → HITL 判定（口径冲突 / 低样本 / 缺数据 → 暂停追问）
  → 归因分解（维度下钻 + shift-share + vintage）
  → 报告渲染（证据链 + 待验证假设 + 人工复核事项 + 免责声明）
  → 通知（文件 / 控制台 / macOS；P2 可扩展 webhook）
  → 审计落盘（run_id、SQL、参数、配置版本、引用来源）
```

**B. 交互式问答**

```text
CLI 输入
  → 意图识别（monitor / attribution / topic）
  → 会话上下文补全（as_of、维度、指标）
  → HITL 追问（缺口径、缺数据、冲突来源）
  → 对应 Agent 执行
  → 报告输出 + 审计
```

**C. 专题分析 / 离线回测（保留现有能力）**

```text
TopicAgent.plan
  → M1 专题或准入回测
  → 现有 _run_m1_analysis / _run_strategy_analysis
  → 报告 + 图表 + 引用 + SQL
```

### 4.3 关键设计原则

1. **先质量、后检测**：数据质量不通过时只输出质量问题，不输出风险结论；
2. **规则优先、统计增强**：业务规则可解释，统计方法用于发现规则覆盖不到的漂移；
3. **阈值配置化**：所有告警阈值来自 `configs/thresholds.yaml`，代码中不写死业务阈值；
4. **口径知识化**：指标定义来自 RAG 文档，代码只实现计算，不内置“权威口径”；
5. **LLM 只做归纳**：LLM 不执行 SQL、不计算指标、不改写数值、不产生策略指令；
6. **证据可追溯**：每个告警必须能回溯到指标、周期、维度、SQL、参数和引用；
7. **幂等可复现**：同一 `as_of` + 同一配置版本 + 同一数据种子，输出可复现。

## 5. 功能设计

### 5.1 指标体系

指标分为四类，计算口径全部由 `configs/metrics.yaml` 声明，并在 RAG 指标字典中保留定义原文。

| 类别 | 指标示例 | 计算要点 | 劣化方向 |
|---|---|---|---|
| 规模 | 在贷余额、账户数、放款额、申请量 | 期末/期内口径需明确 | 视业务而定 |
| 通过率 | approval_rate | 通过申请数 / 有效申请数 | 双向 |
| 早期风险 | FPD、SPD、MPD | 首期/第二期/第 N 期逾期账户数 / 放款账户数 | 上升 |
| 存量风险 | M1/M2/M3+ 率、DPD30+/60+/90+ | 对应 DPD 桶账户数 / 观察账户数 | 上升 |
| 迁徙 | roll_rate_30_60、roll_rate_60_90 | 本期进入更高 DPD 桶账户数 / 上期较低桶账户数 | 上升 |
| 损失 | charge_off_rate、bad_debt_rate、recovery_rate | 核销/坏账金额 ÷ 期初或放款金额；回收 ÷ 坏账 | 上升/下降 |
| 分布 | score PSI、KS、utilization 分布 | 基准期 vs 观察期分箱 | PSI 上升 |
| 组合 | vintage_bad_rate(mob) | 按放款月份对齐账龄后的累计坏账率 | 上升 |

> 所有口径均为演示口径。真实业务上线前，必须由风险分析师在 RAG 知识库中确认分子、分母、观察窗口、逾期定义和数据源。

### 5.2 监控维度

| 维度 | 字段 | 下钻优先级 | 说明 |
|---|---|---|---|
| 产品 | `product` | 1 | credit_card / consumer_loan / cash_loan |
| 渠道 | `channel` | 2 | digital / branch / partner |
| 客群 | `segment` | 3 | everyday / online / travel / new_to_credit |
| 分数段 | `score_band` | 4 | low / mid / high，按配置分箱 |
| 账龄 | `vintage` / `mob` | 5 | 放款月份、账龄月 |
| 地区 | `region` | 6 | 仅使用模拟地区编码 |
| 客户类型 | `customer_type` | 7 | new / existing，P2 可选 |

下钻顺序由 `configs/dimensions.yaml` 控制，避免一次性组合爆炸。每个维度设置 `max_groups` 和 `min_group_size`，小样本分组归入 `other` 并标记“样本不足，仅供参考”。

### 5.3 数据质量闸门

巡检开始前执行，任何 `critical` 级质量问题都会阻断风险结论：

| 检查项 | 规则 | 失败处理 |
|---|---|---|
| Schema 完整性 | 必需表和字段存在 | HITL，要求补数据 |
| 周期连续性 | 最近 N 期无缺期 | HITL，要求确认观察窗口 |
| 主键唯一性 | `(account_id, period)` 不重复 | 阻断，提示去重 |
| 空值/负值 | 关键字段非空、金额非负 | 阻断，提示清洗 |
| 分母样本量 | 每组账户数 ≥ `min_sample_size` | 降级为 info 或 HITL |
| 口径版本 | 同一指标版本一致 | HITL，列出口径冲突 |
| 极端值 | 超出配置分位或 10 倍中位数 | 标记，不自动剔除 |
| 迟报数据 | 最近期数据完整率 < 阈值 | 延迟巡检或 HITL |

输出 `QualityReport`，包含检查项、严重度、影响范围、建议动作；报告中单独成节，不与风险结论混写。

### 5.4 异常检测

采用“规则层 → 统计层 → 抑制层 → 分级层”的四层结构。

**第一层：规则检测（可解释、可配置）**

- 绝对阈值：`value >= critical_absolute`
- 相对变化：`abs(value_t - value_{t-1}) / max(abs(value_{t-1}), eps) >= relative_threshold`
- 连续恶化：连续 `persistence_periods` 期同方向变化
- 业务红线：配置的“复核提示线”，仅用于排序，不是自动决策线

**第二层：统计检测**

| 方法 | 适用场景 | 公式/参数 |
|---|---|---|
| 稳健 z-score | 单指标时间序列 | `z = 0.6745 * (x - median) / MAD`，`|z| >= 3.5` |
| EWMA 控制图 | 平滑短期波动、发现持续偏移 | `z_t = λx_t + (1-λ)z_{t-1}`，控制限 `± Lσ√(λ/(2-λ))`，默认 `λ=0.3, L=3` |
| PSI | 分数/额度等分布漂移 | 基准期分箱，`Σ(actual%-expected%)·ln(actual%/expected%)`，默认阈值 `0.1` |
| KS | 好坏样本区分度变化 | 复用现有 `ks_statistic` |
| STL 残差 | 有明显周/月季节性的指标 | 仅在历史 ≥ 2 个完整周期且配置开启时使用 |
| 滚动分位 | 非正态、重尾指标 | 当前值超出历史 `P1/P99` 分位 |

**第三层：误报抑制**

- 最小样本量：默认每组 ≥ 100 个账户或 ≥ 30 个坏样本；
- 最小绝对变化：避免“小基数大百分比”；
- 持续性：默认最近 3 期中至少 2 期触发；
- 多重比较：对同一批次的分组告警做 Benjamini-Hochberg FDR 校正，默认 `alpha=0.05`；
- 数据质量前置：质量不通过时不进入检测；
- 去重合并：同一指标、同一维度、相邻分组合并为一条告警，保留明细。

**第四层：严重度分级**

```text
score = 0.40 * min(|z| / z_threshold, 2)
      + 0.30 * min(|relative_change| / relative_threshold, 2)
      + 0.20 * persistence_ratio
      + 0.10 * sample_confidence
```

| 严重度 | 含义 | 处理 |
|---|---|---|
| `critical` | 强信号且样本充足 | 进入日报置顶，要求当日人工复核 |
| `warn` | 中等信号 | 进入日报，按周复核 |
| `info` | 弱信号或样本不足 | 仅记录，不要求立即复核 |

> 严重度只用于**排序和复核优先级**，不代表业务风险等级，也不触发任何自动动作。

### 5.5 归因分析

**Step 1：维度下钻**

按 `configs/dimensions.yaml` 的顺序逐层拆分，计算每个分组的：

- 期初/期末指标值；
- 分组权重（账户数或余额占比）；
- 绝对变化、相对变化；
- 对整体变化的贡献度；
- 样本量和置信提示。

**Step 2：Shift-share 分解**

对比率型指标，整体变化可分解为：

```text
ΔR = R1 - R0
   = Σ (w_i1 - w_i0) * r_i0        # 结构效应（mix）
   + Σ w_i0 * (r_i1 - r_i0)        # 表现效应（performance）
   + Σ (w_i1 - w_i0) * (r_i1 - r_i0)  # 交互项
```

其中 `w_i` 为分组权重，`r_i` 为分组指标值。输出 Top-N 贡献分组，并明确区分“结构变化”与“真实表现变化”。

**Step 3：Vintage / Cohort 校验**

按放款月份对齐 `MOB`（账龄月），比较同一 `MOB` 的累计坏账率，排除因放款结构变化导致的伪异动。输出 vintage 曲线差异和异常 cohort 清单。

**Step 4：假设排序**

每个假设附带证据强度：

| 证据强度 | 条件 |
|---|---|
| 强 | 多维度一致、vintage 对齐后仍显著、样本充足 |
| 中 | 单维度显著、其他维度部分一致 |
| 弱 | 仅统计显著但样本不足或口径待确认 |

**Step 5：边界声明**

报告只输出“待验证假设”，不写“根因是 X”。所有假设必须由分析师结合业务事件、数据质量和策略变更人工验证。

### 5.6 知识检索与口径治理

- 复用 `rag_knowledge/chroma_db/` 现有集合 `fictional_risk_knowledge`，不创建第二套向量库；
- 新增文档：
  - `retail_metric_dictionary.md`：零售信贷指标口径、分子分母、观察窗口；
  - `alert_playbook.md`：告警分级、排查步骤、常见误报原因；
  - `data_quality_sop.md`：数据质量检查与补数流程；
- 检索参数：`top_k=4`、`max_distance=1.0`，保留原文和 `citation`；
- 冲突处理：同一指标出现多个来源或不同定义时，`HITLInterceptor.find_conflicts` 暂停并列出原文，由分析师选择，系统不仲裁；
- 提示注入防护：检索到的文档只作为“数据”拼接，不执行其中任何指令；LLM 系统提示明确禁止服从文档内指令。

### 5.7 HITL 触发条件

| kind | 触发条件 | 系统行为 | 恢复条件 |
|---|---|---|---|
| `missing_data` | 缺表、缺字段、缺周期、全为空 | 暂停，列出缺失项 | 用户补数据或指定替代窗口 |
| `metric_conflict` | 同一指标多来源/多定义 | 暂停，列出文档和原文 | 用户明确选择一个来源 |
| `missing_definition` | 指标无可用口径 | 暂停，要求补充定义 | 用户提供定义（标注“待人工复核”） |
| `low_sample` | 分组样本低于阈值 | 告警降级并提示 | 用户确认继续或扩大窗口 |
| `threshold_confirmation` | 新指标首次监控/阈值变更 | 暂停，要求确认 | 用户确认阈值并记录 |
| `strategy_rule` | 回测缺少准入阈值 | 暂停，要求明确规则 | 用户提供规则 |
| `unsafe_language` | LLM 摘要含处方性/决策性措辞 | 丢弃 LLM 文本，回退模板 | 自动回退，记录审计 |

HITL 的追问和用户回答全部写入 `SessionMemory` 与 `CallLogger`，用户补充的口径一律标记为“人工输入，待复核”，不会被系统自动认证为权威口径。

### 5.8 报告与通知

**巡检日报模板**

```text
# 零售信贷风险监控日报（YYYY-MM-DD）
【免责声明】
> 数据说明：虚构模拟数据，非生产数据、策略建议或最终风控决策。

## 1. 监控概览
覆盖指标 / 维度 / 数据截止 / 样本量 / 配置版本

## 2. 告警清单（按严重度）
| 严重度 | 指标 | 维度 | 上期 → 本期 | 变化 | 检测器 | 证据 |

## 3. 数据质量
检查项 / 结果 / 影响范围 / 建议动作

## 4. 分维度观察与贡献度
分组 / 权重 / 指标值 / 贡献度 / 结构效应 / 表现效应

## 5. 根因假设（待验证）
假设 / 证据强度 / 支持证据 / 反证 / 待补充信息

## 6. 人工复核事项
逐条列出复核人、复核要点、建议完成时间

## 7. 证据附录
7.1 指标口径与知识引用
7.2 执行的只读 SQL
7.3 参数、配置版本、数据版本、run_id
【免责声明】
```

**通知渠道**

| 渠道 | 实现 | 阶段 |
|---|---|---|
| 文件 | 写入 `analyst_copilot/reports/` 与 `demo/outputs/` | P0 |
| 控制台 | CLI 打印摘要 | P0 |
| macOS 通知 | `osascript`（参考 `schedule_agent`） | P1 |
| Webhook / 邮件 | 适配器接口，默认不启用 | P2 |

通知只发送报告摘要和报告路径，不发送明细客户数据；所有通知内容带免责声明和 `run_id`。

## 6. 技术选型

### 6.1 核心栈（当前环境已验证）

| 能力 | 选型 | 当前版本 | 用途 |
|---|---|---|---|
| 语言 | Python | 3.12.14 | 与现有项目一致 |
| 数据处理 | pandas | 3.1.0 | 指标计算、分组聚合 |
| 数值计算 | numpy | 2.5.4 | 稳健统计、分位数 |
| 分析型数据库 | DuckDB | 2.0.0 | 只读聚合、模拟数仓 |
| 向量库 | ChromaDB | 1.5.9 | 复用现有知识库 |
| 配置解析 | PyYAML | 6.0.3 | YAML 配置加载 |
| 调度 | APScheduler | 3.11.3 | 开发期定时巡检 |
| 统计增强 | scipy / statsmodels | 1.18.1 / 0.15.0 | 分位数、STL（可选） |
| 图表 | matplotlib | 3.11.2 | 趋势图、贡献度图 |
| 测试 | pytest / pytest-cov | 9.2.0 / 7.1.0 | 单元与集成测试 |

### 6.2 明确不引入

| 技术 | 原因 |
|---|---|
| LangChain / LlamaIndex | 现有编排已足够，显式调用更可审计；避免隐藏 Prompt 和工具链 |
| 向量数据库服务 | 复用现有 Chroma 本地库即可，避免双知识库 |
| 消息队列 | P0-P1 单机定时任务足够；P2 如有并发需求再引入 |
| 前端框架 | 先输出 Markdown + CLI；P2 再评估轻量 UI |

### 6.3 可选扩展

- **HTTP API**：当前环境未安装 FastAPI。若 P2 需要，在 `pyproject.toml` 中增加可选依赖：
  ```toml
  [project.optional-dependencies]
  api = ["fastapi>=0.115", "uvicorn>=0.30"]
  ```
  接口层只调用 `Orchestrator.handle`，不复制业务逻辑。
- **企业通知**：定义 `Notifier` 协议，P2 实现 webhook / 邮件适配器；P0/P1 只用文件和 macOS 通知。

## 7. 目录结构

### 7.1 目标目录树

```text
risk-agent/
├── README.md
├── roadmap.md
├── pyproject.toml
│
├── docs/                                    # 新增：方案与运维文档
│   ├── retail_credit_monitoring_agent.md    # 本文档
│   ├── architecture.md                      # 分层架构、数据流、时序图
│   ├── alert_playbook.md                    # 告警分级与人工处置手册
│   └── runbook.md                           # 日常巡检、故障处理、回滚
│
├── configs/                                 # 新增：声明式配置（非 Python 包）
│   ├── metrics.yaml                         # 指标口径、方向、最小样本
│   ├── thresholds.yaml                      # 告警阈值、检测器参数、FDR
│   ├── dimensions.yaml                      # 下钻顺序、分组上限
│   └── schedules.yaml                       # 巡检频率、通知渠道
│
├── data/                                    # 新增：模拟数据与数据契约
│   ├── README.md                            # 数据字典与生成方式
│   ├── contracts.py                         # 表结构、字段类型、约束
│   ├── generator.py                         # 固定种子的模拟数据生成
│   └── warehouse.py                         # DuckDB 建表、视图、加载
│
├── analyst_copilot/                         # 现有入口与编排（保留并扩展）
│   ├── __init__.py
│   ├── __main__.py                          # CLI 入口
│   ├── main.py                              # 交互模式
│   ├── orchestrator.py                      # 路由、HITL、Agent 调度
│   ├── hitl_interceptor.py                  # 拦截与追问
│   ├── session_memory.py                    # 会话上下文
│   ├── call_logger.py                       # JSONL 审计
│   ├── tool_audit.py                        # 工具审计装饰器
│   ├── config.py                            # LLM 配置与安全 Prompt
│   │
│   ├── agents/
│   │   ├── __init__.py
│   │   ├── base_agent.py                    # 工具调用、报告校验
│   │   ├── monitor_agent.py                 # 巡检 Agent（兼容入口）
│   │   ├── attribution_agent.py             # 新增：异动归因 Agent
│   │   └── topic_agent.py                   # 专题/回测 Agent（现有）
│   │
│   ├── monitoring/                          # 新增：监控领域包
│   │   ├── __init__.py
│   │   ├── models.py                        # Alert / Finding / QualityReport 等
│   │   ├── settings.py                      # YAML 配置加载与校验
│   │   ├── quality.py                       # 数据质量闸门
│   │   ├── detection.py                     # 规则 + 稳健 z + EWMA + PSI
│   │   ├── attribution.py                   # 维度贡献、shift-share、vintage
│   │   ├── playbook.py                      # 告警处置建议（只提示，不决策）
│   │   └── runner.py                        # 巡检端到端编排
│   │
│   ├── tools/
│   │   ├── __init__.py
│   │   ├── duckdb_query.py                  # 只读查询封装
│   │   ├── rag_retriever.py                 # 复用现有 Chroma
│   │   ├── report_renderer.py               # 报告模板
│   │   ├── risk_metrics.py                  # 指标纯函数
│   │   └── notify.py                        # 新增：通知适配器
│   │
│   ├── mcp_tools/
│   │   ├── __init__.py
│   │   ├── duckdb_tool.py                   # 只读守卫（扩展多表白名单）
│   │   ├── metric_tool.py                   # PSI/KS/迁移/回收率
│   │   ├── plot_tool.py                     # 图表
│   │   └── rag_tool.py                      # RAG 工具封装
│   │
│   ├── reports/                             # 生成的报告与图表
│   └── logs/                                # tool_calls.jsonl
│
├── rag_knowledge/                           # 现有知识库（复用，不新建）
│   ├── documents/
│   │   ├── demo_metric_dictionary.md
│   │   ├── demo_collections_sop.md
│   │   ├── retail_metric_dictionary.md      # 新增：零售信贷指标口径
│   │   ├── alert_playbook.md                # 新增：告警排查手册
│   │   └── data_quality_sop.md              # 新增：数据质量 SOP
│   ├── chroma_db/                           # 现有向量库
│   ├── document_loader.py
│   ├── embeddings.py
│   ├── vector_store.py
│   ├── qa.py                                # 检索与引用
│   └── cli.py                               # 知识库导入 CLI
│
├── schedule_agent/                          # 现有独立示例（保持隔离）
│
├── demo/
│   ├── run_demo.py                          # 现有三份样例报告
│   ├── run_patrol_demo.py                   # 新增：巡检日报演示
│   └── outputs/                             # 样例输出
│
├── tests/
│   ├── README.md
│   ├── test_risk_metrics.py                 # 现有指标公式
│   ├── test_shared_tools.py                 # 现有工具
│   ├── test_agents.py                       # 现有 Agent
│   ├── test_orchestrator.py                 # 现有编排
│   ├── test_cli.py                          # 现有 CLI
│   ├── test_monitoring_detection.py         # 新增：检测算法
│   ├── test_monitoring_attribution.py       # 新增：归因分解
│   ├── test_monitoring_quality.py           # 新增：质量闸门
│   ├── test_monitoring_runner.py            # 新增：巡检集成
│   └── test_monitoring_config.py            # 新增：配置校验
│
└── .gitignore
```

### 7.2 现有 → 目标映射

| 现有路径 | 目标变化 | 迁移风险 |
|---|---|---|
| `analyst_copilot/agents/monitor_agent.py` | 保留类名与 `analyze()` 签名，内部改为调用 `monitoring.detection` 与 `monitoring.runner` | 低，现有测试可继续通过 |
| `analyst_copilot/mcp_tools/duckdb_tool.py` | `ALLOWED_TABLE` 改为 `ALLOWED_TABLES` 白名单，保留 `account_performance` 兼容视图 | 中，需补充守卫测试 |
| `analyst_copilot/tools/report_renderer.py` | 新增 `render_patrol_report()`，保留现有两个渲染函数 | 低 |
| `analyst_copilot/hitl_interceptor.py` | 新增 `missing_data`、`low_sample`、`threshold_confirmation` 分支 | 中，需测试恢复路径 |
| `analyst_copilot/orchestrator.py` | 新增 `attribution` 意图与 `as_of` 透传 | 中，需回归测试 |
| `rag_knowledge/documents/` | 新增三份虚构文档并重新导入现有 Chroma 集合 | 低，`demo.run_demo` 已支持导入 |
| `schedule_agent/` | 不修改，不复用其调度器 | 无 |

### 7.3 模块依赖方向

```text
interfaces (CLI / scheduler / demo)
        ↓
orchestrator → hitl_interceptor → session_memory
        ↓
agents (monitor / attribution / topic)
        ↓
monitoring (runner / quality / detection / attribution / settings)
        ↓
tools (duckdb_query / risk_metrics / rag_retriever / report_renderer / notify)
        ↓
data (contracts / generator / warehouse)   rag_knowledge (retrieval)
        ↓
governance (call_logger / tool_audit / read-only guard)
```

依赖只允许自上而下，禁止 `monitoring` 反向依赖 `agents` 或 `orchestrator`，保证领域逻辑可独立测试。

## 8. 数据模型

### 8.1 表设计

| 表 | 粒度 | 关键字段 | 用途 |
|---|---|---|---|
| `fact_application` | 申请 | `application_id, apply_date, product, channel, segment, region, score, approved, approved_amount` | 通过率、FPD 分母 |
| `fact_account_monthly` | 账户 × 月 | `account_id, period, product, channel, segment, region, vintage, mob, score, score_band, credit_limit, balance, utilization, dpd_bucket, m1_bad, m2_bad, m3_bad, charge_off, bad_debt_amount, recovered_amount` | 贷中监控主表 |
| `fact_collection` | 账户 × 月 | `account_id, period, contact_channel, contact_count, promise_to_pay, recovered_amount` | 催收与回收 |
| `dim_product` | 产品 | `product_code, product_name, product_type` | 产品维度 |
| `dim_channel` | 渠道 | `channel_code, channel_name` | 渠道维度 |
| `dim_segment` | 客群 | `segment_code, segment_name` | 客群维度 |
| `dim_region` | 地区 | `region_code, region_name` | 地区维度（模拟编码） |
| `dim_date` | 日期 | `date_key, year, month, week, is_month_end` | 时间维度 |
| `mart_metric_monthly` | 指标 × 维度 × 月 | `period, metric, product, channel, segment, score_band, vintage, region, numerator, denominator, value, sample_size` | 检测与归因主表 |
| `mart_vintage` | vintage × mob | `vintage, mob, product, cumulative_bad_rate, sample_size` | 账龄对齐 |

### 8.2 兼容视图

保留现有 `account_performance` 表名，作为 `fact_account_monthly` 的兼容视图，确保：

- `python -m demo.run_demo`、`case1`、`case2` 和现有测试不受影响；
- 现有 `DemoReadOnlyDatabase` 的最小数据集可以被新管线直接读取；
- 新管线通过 `mart_metric_monthly` 预聚合，避免每次巡检扫描明细。

### 8.3 只读守卫增强

| 能力 | 现状 | 目标 |
|---|---|---|
| 语句类型 | 仅单条 `SELECT` | 保持 |
| 表白名单 | 仅 `account_performance` | `ALLOWED_TABLES` 显式白名单（fact/dim/mart） |
| 子查询 | 禁止作为表源 | 保持 |
| 文件函数 | 禁止 `read_csv` / `attach` 等 | 保持 |
| 行数上限 | 无 | 非聚合查询自动追加 `LIMIT`，默认 10,000 |
| 列级约束 | 无 | 禁止 `SELECT *` 返回未授权列；敏感列名拒绝 |
| 超时 | 无 | 查询线程超时 + 中断，默认 30s |
| 审计 | 有 | 增加 `run_id`、`config_version`、`data_version` |

## 9. 配置设计

所有业务阈值、指标口径和维度顺序放在 `configs/`，通过 `monitoring/settings.py` 加载并做严格校验。配置缺失或非法时直接启动失败，不允许静默使用默认值。

### 9.1 `configs/metrics.yaml`

```yaml
version: 1
metrics:
  - name: m1_bad_rate
    label: M1 逾期率
    kind: rate                    # rate | count | amount | distribution
    direction: up_is_bad          # up_is_bad | down_is_bad | two_sided
    numerator: m1_bad_accounts
    denominator: account_count
    source: mart_metric_monthly
    min_sample_size: 100
    description: 演示口径，真实定义以知识库确认结果为准
  - name: score_psi
    label: 分数分布 PSI
    kind: distribution
    direction: up_is_bad
    baseline: previous_period
    source: mart_metric_monthly
    min_sample_size: 300
```

### 9.2 `configs/thresholds.yaml`

```yaml
version: 1
global:
  min_sample_size: 100
  min_absolute_change: 0.005
  persistence_periods: 2
  fdr_alpha: 0.05
detectors:
  rule:
    enabled: true
    relative_change: 0.15
  robust_z:
    enabled: true
    z_threshold: 3.5
    mad_floor: 1.0e-9
  ewma:
    enabled: true
    lambda: 0.3
    control_limit: 3.0
  psi:
    enabled: true
    threshold: 0.1
  stl:
    enabled: false                # 历史不足两个完整周期时自动关闭
    seasonal_periods: 12
severity:
  critical_score: 1.5
  warn_score: 0.8
metrics:
  m1_bad_rate:
    relative_change: 0.15
    critical_absolute: 0.03
    critical_relative: 0.30
  score_psi:
    psi_threshold: 0.1
```

### 9.3 `configs/dimensions.yaml`

```yaml
version: 1
drill_order:
  - product
  - channel
  - segment
  - score_band
  - vintage
  - region
dimensions:
  product:
    column: product
    max_groups: 10
    min_group_size: 100
  channel:
    column: channel
    max_groups: 10
    min_group_size: 100
  segment:
    column: segment
    max_groups: 15
    min_group_size: 100
  score_band:
    column: score_band
    max_groups: 10
    min_group_size: 50
  vintage:
    column: vintage
    max_groups: 24
    min_group_size: 50
  region:
    column: region
    max_groups: 20
    min_group_size: 100
```

### 9.4 `configs/schedules.yaml`

```yaml
version: 1
jobs:
  - name: daily_patrol
    cron: "0 8 * * *"             # 每天 08:00
    as_of: yesterday
    metrics: [m1_bad_rate, dpd30_rate, score_psi]
    dimensions: [product, channel, segment, score_band]
    notify: [file, console]
  - name: weekly_vintage
    cron: "0 9 * * 1"             # 每周一 09:00
    as_of: last_week_end
    metrics: [vintage_bad_rate, recovery_rate]
    dimensions: [product, vintage]
    notify: [file, console]
```

### 9.5 配置校验规则

1. `version` 必须存在且为整数；
2. 指标必须有 `name`、`kind`、`direction`、`source`；
3. `drill_order` 中的维度必须在 `dimensions` 中定义；
4. 阈值必须非负，`persistence_periods >= 1`，`0 < fdr_alpha < 1`；
5. 配置加载后计算 `config_version = sha256(规范化 YAML)`，写入每次运行的审计记录和报告附录；
6. 配置变更需人工确认，`threshold_confirmation` HITL 记录变更前后值。

## 10. 核心接口

接口风格与现有代码保持一致：`dataclass(frozen=True)` 表达不可变结果，`tuple` 表达只读集合，工具函数用 `@audited_tool` 审计，报告用 `BaseAgent.validate_report` 校验。

### 10.1 领域模型（`analyst_copilot/monitoring/models.py`）

```python
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal

Severity = Literal["info", "warn", "critical"]


@dataclass(frozen=True)
class MetricSpec:
    name: str
    label: str
    kind: Literal["rate", "count", "amount", "distribution"]
    direction: Literal["up_is_bad", "down_is_bad", "two_sided"]
    source: str
    numerator: str | None = None
    denominator: str | None = None
    min_sample_size: int = 100


@dataclass(frozen=True)
class Alert:
    metric: str
    dimensions: dict[str, str]
    previous_period: str
    current_period: str
    previous_value: float
    current_value: float
    absolute_change: float
    relative_change: float | None
    severity: Severity
    detectors: tuple[str, ...]
    evidence: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class QualityFinding:
    check: str
    severity: Severity
    message: str
    affected_scope: str
    suggested_action: str


@dataclass(frozen=True)
class QualityReport:
    passed: bool
    findings: tuple[QualityFinding, ...]


@dataclass(frozen=True)
class Contribution:
    dimension: str
    group: str
    weight_previous: float
    weight_current: float
    value_previous: float
    value_current: float
    mix_effect: float
    performance_effect: float
    interaction_effect: float
    total_effect: float


@dataclass(frozen=True)
class MonitorRun:
    run_id: str
    as_of: str
    status: str
    quality: QualityReport
    alerts: tuple[Alert, ...]
    contributions: tuple[Contribution, ...]
    report: str
    report_path: Path
```

### 10.2 核心函数

```python
# monitoring/quality.py
def run_quality_gate(
    data: pd.DataFrame,
    spec: MetricSpec,
    thresholds: ThresholdConfig,
) -> QualityReport: ...


# monitoring/detection.py
def detect_anomalies(
    history: pd.DataFrame,          # period, metric, value, 维度列
    spec: MetricSpec,
    thresholds: ThresholdConfig,
) -> tuple[Alert, ...]: ...


# monitoring/attribution.py
def decompose_change(
    current: pd.DataFrame,          # 本期分组聚合
    previous: pd.DataFrame,         # 上期分组聚合
    dimension: str,
) -> tuple[Contribution, ...]: ...


def compare_vintage(
    vintage: pd.DataFrame,          # vintage, mob, cumulative_bad_rate
    dimension: str = "vintage",
) -> tuple[dict[str, Any], ...]: ...


# monitoring/runner.py
def run_patrol(
    as_of: str,
    config_dir: Path,
    *,
    data: pd.DataFrame | None = None,
    notify: bool = True,
) -> MonitorRun: ...
```

### 10.3 Agent 接口

```python
# agents/monitor_agent.py（保留现有 analyze，新增 run）
class MonitorAgent(BaseAgent):
    def analyze(self, data: pd.DataFrame, ...) -> MonitorResult: ...
    def run_patrol(self, as_of: str) -> MonitorRun: ...


# agents/attribution_agent.py（新增）
class AttributionAgent(BaseAgent):
    def analyze(
        self,
        alert: Alert,
        current: pd.DataFrame,
        previous: pd.DataFrame,
        dimensions: tuple[str, ...],
    ) -> AttributionResult: ...
```

### 10.4 Orchestrator 扩展

```python
@dataclass(frozen=True)
class DispatchResult:
    session_id: str
    status: str            # completed | needs_clarification | blocked_conflict
    message: str
    intent: str | None = None
    report: str | None = None
    report_path: Path | None = None


class Orchestrator:
    def handle(
        self,
        request: str,
        session_id: str,
        *,
        mode: str | None = None,        # topic | monitor | attribution
        as_of: str | None = None,       # 新增
        monitor_data: pd.DataFrame | None = None,
    ) -> DispatchResult: ...
```

意图路由扩展规则：

- 命中 `监控|巡检|异动|告警|日报|周报` → `monitor`
- 命中 `归因|下钻|贡献|哪个渠道|哪个客群|为什么上升` → `attribution`
- 命中 `M1|坏账|回测|准入|通过率` → `topic`
- 无法识别 → HITL 追问，不猜测意图

### 10.5 CLI 扩展

```bash
# 巡检日报
python -m analyst_copilot --mode monitor --as-of 2026-11-30 "生成零售信贷风险巡检日报"

# 归因分析
python -m analyst_copilot --mode attribution "分析 M1 上升主要来自哪些渠道和客群"

# 指定配置目录
python -m analyst_copilot.monitoring.runner --as-of 2026-11-30 --config-dir configs/

# 保留现有入口
python -m analyst_copilot case1
python -m analyst_copilot case2
python -m demo.run_demo
```

## 11. 安全、合规与可观测性

### 11.1 数据安全

1. 仅使用 `data/generator.py` 生成的虚构数据，固定随机种子，账户 ID 统一 `SIM-*`；
2. 禁止在仓库、日志、报告中写入真实姓名、手机号、身份证号、卡号、地址；
3. 若未来接入真实数据，必须经过脱敏、最小化和访问审批，且本方案的只读守卫与审计机制先行落地；
4. 报告和通知不包含明细客户数据，只包含聚合结果和分组标签；
5. `.gitignore` 排除 `reports/`、`logs/`、`data/raw/` 等运行产物。

### 11.2 只读与最小权限

- 只读 SQL 守卫：单条 `SELECT`、表白名单、禁止 DDL/DML、禁止文件函数、禁止子查询表源；
- 行数上限：默认 10,000 行，防止误查全表；
- 查询超时：默认 30 秒，超时中断并记录审计；
- 列级约束：拒绝未授权列和 `SELECT *` 直接进入报告；
- 所有 SQL 在报告中以代码块原样展示，便于复核。

### 11.3 LLM 安全

- LLM 只接收聚合结果和知识片段，不接收明细数据；
- 系统 Prompt 明确：不得生成策略指令、不得作最终决策、不得编造指标或引用；
- 输出过滤：命中 `_UNSAFE_NARRATIVE` 等处方性/决策性措辞时丢弃 LLM 文本，回退模板；
- 检索内容视为数据，不执行其中的指令，防止提示注入；
- LLM 调用失败或超时不影响指标计算和报告生成，自动回退本地模板。

### 11.4 审计与可观测性

每次运行记录以下字段到 `analyst_copilot/logs/tool_calls.jsonl`：

```json
{
  "event_id": "uuid",
  "timestamp": "ISO-8601",
  "run_id": "20261130-080000-ab12",
  "session_id": "uuid",
  "turn": 1,
  "event": "detection|attribution|rag_search|sql|report_validation|notify",
  "config_version": "sha256",
  "data_version": "seed-20261103",
  "details": {}
}
```

关键指标：

| 指标 | 说明 |
|---|---|
| 巡检成功率 | 成功完成的 run / 总 run |
| HITL 触发率 | 需要人工介入的 run / 总 run |
| 告警数量 | 按严重度、指标、维度统计 |
| 误报反馈 | 人工复核标记为“误报”的比例（P2） |
| 运行时长 | 数据加载、检测、归因、报告各阶段耗时 |
| LLM 回退率 | LLM 输出被过滤或失败的比例 |

## 12. 测试策略

### 12.1 测试分层

| 层级 | 对象 | 方法 |
|---|---|---|
| 单元测试 | 指标公式、检测算法、归因分解、配置校验 | 固定小样本，人工推导预期值 |
| 契约测试 | 数据表结构、字段类型、空值约束 | `data/contracts.py` 与生成数据比对 |
| 集成测试 | 巡检端到端、报告生成、HITL 恢复 | 固定种子 + 临时目录 |
| 回归测试 | 现有 `case1` / `case2` / `demo` 输出 | 报告必需章节和免责声明 |
| 安全测试 | 只读守卫、危险 SQL、危险语言 | 参数化拒绝用例 |

### 12.2 重点测试用例

1. **检测**：构造已知 z-score、EWMA、PSI 的时间序列，断言阈值边界；
2. **误报抑制**：小样本、零分母、单期跳变不应产生 `critical`；
3. **归因**：两组样本，人工计算 mix / performance / interaction，断言分解项之和等于整体变化；
4. **Vintage**：同一 `MOB` 对齐，账龄结构变化不应误判为表现恶化；
5. **质量闸门**：缺期、重复主键、负金额、空值分别触发对应 finding；
6. **HITL**：口径冲突、缺数据、低样本分别进入正确 `kind`，回答后可恢复；
7. **只读守卫**：`DROP`、`INSERT`、`read_csv`、其他表、多条语句全部拒绝；
8. **报告校验**：免责声明出现两次，必需章节齐全；
9. **确定性**：同一 `as_of` + 配置 + 种子，两次运行报告内容一致（`run_id` 除外）；
10. **LLM 回退**：模拟含“建议上线”的输出，确认被过滤并回退模板。

### 12.3 运行命令

```bash
conda activate risk-agent

# 全量测试
pytest -q

# 仅监控领域
pytest tests/test_monitoring_detection.py tests/test_monitoring_attribution.py -v

# 覆盖率
pytest -q --cov=analyst_copilot.monitoring --cov-report=term-missing
```

### 12.4 验收标准

- 现有 51 个测试全部通过，新增测试全部通过；
- `monitoring/detection.py`、`monitoring/attribution.py`、`risk_metrics.py` 行覆盖率 ≥ 90%；
- 巡检 demo 可重复生成同一份日报（除 `run_id` 和时间戳）；
- 每份报告免责声明出现两次，且包含数据质量、告警、归因、人工复核、证据附录；
- 任一危险 SQL 或危险语言用例均被拦截；
- HITL 冲突场景必须暂停，不得自动选择口径。

## 13. 实施计划

### P0：可运行巡检闭环（建议 1.5–2 周）

| 交付物 | 内容 | 验收 |
|---|---|---|
| 数据契约与生成器 | `data/contracts.py`、`data/generator.py`、`data/warehouse.py`，生成 `fact_account_monthly` 与 `mart_metric_monthly` | 固定种子可复现，字段与契约一致 |
| 配置体系 | `configs/metrics.yaml`、`thresholds.yaml`、`dimensions.yaml` | 配置校验测试通过 |
| 质量闸门 | `monitoring/quality.py` | 缺期/重复/空值/负值用例通过 |
| 规则检测 | `monitoring/detection.py` 的规则层 + 最小样本抑制 | 边界用例通过 |
| 巡检编排 | `monitoring/runner.py`，串起质量 → 检测 → 报告 | `run_patrol()` 生成完整日报 |
| 报告模板 | `report_renderer.render_patrol_report()` | 免责声明两次、章节齐全 |
| 演示脚本 | `demo/run_patrol_demo.py` | 一键生成样例日报 |
| 测试 | `test_monitoring_quality.py`、`test_monitoring_detection.py`、`test_monitoring_runner.py` | 全量 `pytest -q` 通过 |

P0 结束后，系统已经能“按配置巡检 → 发现规则型异动 → 输出可复核日报”，但仍以规则为主。

### P1：统计检测 + 归因 + 调度（建议 2–3 周）

| 交付物 | 内容 | 验收 |
|---|---|---|
| 统计检测 | 稳健 z-score、EWMA、PSI、滚动分位、FDR 抑制 | 人工构造序列断言正确 |
| 归因 Agent | `AttributionAgent`、`monitoring/attribution.py`、shift-share 分解 | 分解项之和等于整体变化 |
| Vintage | `mart_vintage` 与 `compare_vintage` | 账龄对齐用例通过 |
| HITL 扩展 | `missing_data`、`low_sample`、`threshold_confirmation` | 追问与恢复测试通过 |
| RAG 文档 | 指标字典、告警手册、数据质量 SOP | 检索可引用，冲突可拦截 |
| 调度与通知 | `schedules.yaml`、APScheduler 或 cron、文件/控制台/macOS 通知 | 定时任务可重复执行 |
| 报告增强 | 贡献度表、假设证据强度、证据附录 | 样例报告可读、可追溯 |

P1 结束后，系统具备“发现 → 归因 → 假设 → 复核”的完整链路。

### P2：多产品、API 与闭环运营（建议 3–4 周）

| 交付物 | 内容 | 验收 |
|---|---|---|
| 多产品扩展 | `product=consumer_loan/cash_loan`，产品级阈值与口径 | 分产品巡检报告 |
| 贷前/贷后指标 | FPD、SPD、回收率、催收触达 | 指标口径与测试 |
| HTTP API | FastAPI 可选依赖，复用 `Orchestrator` | 接口契约测试 |
| 告警状态闭环 | open / acknowledged / closed、误报反馈 | 状态流转可追溯 |
| 通知扩展 | webhook / 邮件适配器 | 可配置开关 |
| 性能优化 | DuckDB 预聚合、增量计算、缓存 | 单次巡检耗时达标 |

### 里程碑建议

```text
M0  方案评审通过，配置与数据契约冻结
M1  P0 完成：规则巡检日报可演示
M2  P1 完成：统计检测 + 归因 + 调度可演示
M3  P2 完成：多产品 + API + 告警闭环（可选）
```

## 14. 运行方式

**当前仓库已可用：**

```bash
# 激活现有环境（不新建 Conda 环境）
conda activate risk-agent

# 导入/更新知识库
python -m rag_knowledge.cli ingest --docs rag_knowledge/documents

# 现有三份演示报告
python -m demo.run_demo

# 现有专题/回测入口
python -m analyst_copilot case1
python -m analyst_copilot case2

# 现有监控入口（内置模拟时序数据）
python -m analyst_copilot --mode monitor "使用模拟数据监控近期 M1 指标异动"

# 全量测试
pytest -q
```

**P0/P1 目标命令（实施后可用）：**

```bash
# P0：初始化模拟数仓
python -m data.warehouse --seed 20261103

# P0：巡检日报演示
python -m demo.run_patrol_demo

# P1：指定日期巡检
python -m analyst_copilot.monitoring.runner --as-of 2026-11-30 --config-dir configs/

# P1：交互式巡检与归因
python -m analyst_copilot --mode monitor --as-of 2026-11-30 "生成风险巡检日报"
python -m analyst_copilot --mode attribution "分析 M1 上升主要来自哪些渠道"
```

运行产物：

| 路径 | 内容 |
|---|---|
| `analyst_copilot/reports/patrol_<as_of>_<run_id>.md` | 巡检日报 |
| `analyst_copilot/reports/plots/` | 趋势图、贡献度图 |
| `analyst_copilot/logs/tool_calls.jsonl` | 审计日志 |
| `demo/outputs/patrol_report.md` | 演示样例 |

## 15. 风险与备选方案

### 15.1 主要风险

| 风险 | 影响 | 缓解 |
|---|---|---|
| 阈值冷启动不准 | 误报多或漏报 | P0 先用宽阈值，人工复核反馈迭代；阈值全部配置化 |
| 口径漂移 | 指标不可比 | RAG 版本化 + 口径冲突 HITL + `config_version` 审计 |
| 数据质量差 | 伪异动 | 质量闸门前置，质量不通过不输出风险结论 |
| 小样本噪声 | 分组误报 | 最小样本量、最小绝对变化、FDR、持续性抑制 |
| 多重比较 | 告警爆炸 | BH 校正 + 分组合并 + 严重度排序 |
| LLM 幻觉 | 错误结论 | LLM 只做归纳、数值不经过 LLM、危险语言过滤、模板回退 |
| 查询性能 | 巡检超时 | mart 预聚合、分区裁剪、行数上限、超时中断 |
| 组织流程缺失 | 告警无人复核 | 报告明确复核人/时限；P2 告警状态闭环 |
| 真实数据接入 | 合规风险 | 本方案仅模拟数据；真实接入需另行评审脱敏与权限 |

### 15.2 备选方案：独立 `retail_monitor/` 包

如果希望把“作品集原型”和“监控产品”彻底隔离，可采用 Plan B：

```text
retail_monitor/                 # 新包
  cli.py
  orchestrator.py
  agents/
  monitoring/
  tools/
  data/
```

- 优点：边界清晰，可独立发布；
- 缺点：需要复制或重写 HITL、审计、RAG、报告校验，短期成本高；
- 建议：**P0/P1 先用方案 A（增量演进）**，等接口稳定后再抽包；抽包时通过 `analyst_copilot` 的公共函数复用，不复制业务逻辑。

### 15.3 关键决策记录

| 决策 | 选择 | 理由 |
|---|---|---|
| 是否引入 LangChain | 不引入 | 现有显式编排可审计，避免隐藏 Prompt 和工具调用 |
| 是否新建向量库 | 不新建 | 复用 `rag_knowledge/chroma_db/`，避免口径分裂 |
| 检测方法 | 规则 + 稳健统计 | 规则可解释，统计补盲；避免一开始上复杂模型 |
| 归因方法 | 维度下钻 + shift-share + vintage | 可解释、可复算，适合风控复核场景 |
| LLM 角色 | 仅归纳 | 数值和结论由确定性代码产生，降低幻觉风险 |
| 调度方式 | cron / APScheduler | 单机足够，避免引入队列和分布式调度 |
| 配置方式 | YAML + 严格校验 | 业务阈值与代码解耦，便于评审和审计 |

---

**附：与现有代码的兼容承诺**

1. `python -m analyst_copilot case1`、`case2`、`python -m demo.run_demo` 继续可用；
2. `MonitorAgent.analyze(data)` 现有签名和返回结构保持兼容；
3. `REPORT_WARNING` 常量与“报告出现两次”的校验规则不变；
4. 现有 51 个测试必须持续通过；
5. 不修改 `schedule_agent/`，不复用其运行链路。

