# 风控分析师多Agent副驾驶 —— 项目开发路线图
> 📌 续作交接索引：中断后恢复开发请先读 [`docs/cockpit_handoff.md`](docs/cockpit_handoff.md)（当前测试基线、已完成边界、阶段 1–5 交付说明与后续可扩展点）；重启电脑后的恢复/留档步骤见 [`docs/archive_20261214_recovery.md`](docs/archive_20261214_recovery.md)。

> 项目定位：新加坡信用卡风控分析师「副驾驶」，作品集项目
> 核心约束：仅产出分析方案、测算结果、分析结论、报告；**不自动上线、不自动调整任何策略**；所有口径冲突、不确定项强制 HITL（人工复核）
> 开发环境：Mac M4 Pro、VS Code、conda 环境 risk-agent、Codex / GPT-6 luna；本地 DuckDB 模拟数据；本地私有 RAG；使用 pytest 做测算逻辑校验
> 仓库目录约定：
> - `analyst_copilot/`：主程序入口、Agent、工具调度、Cockpit 驾驶舱
> - `rag_knowledge/`：知识库（指标字典、SOP、产品文档、分析框架）
> - `tests/`：pytest 单元测试，重点保护风控测算公式
> - `data/`：脱敏模拟数据集，禁止存放真实企业敏感数据
> - `docs/`：架构文档、本 roadmap、作品集说明
> - `configs/`：指标目录、阈值、维度等配置（单一事实来源）
> - `dashboard/`：驾驶舱原生 JS 前端
> - `schedule_agent/`：独立日程 Agent，和本风控副驾驶项目隔离

## 一、当前完成基线

✅ 顶层架构文档：多 Agent 设计、数据流、安全边界、HITL 机制（见 `docs/retail_credit_monitoring_agent.md`）
✅ RAG 知识库底座：支持指标口径、策略 SOP、产品文档检索
✅ 两个可运行 Demo 入口：`case1`（M1 异动）、`case2`（准入回测）
✅ Cockpit 驾驶舱（`analyst_copilot/cockpit/` + `dashboard/`）：DuckDB 星型模拟数仓 + FastAPI + 原生 JS 前端
✅ 总览补强（P0/P1/P2）：金额口径逾期率、放款规模 KPI、vintage 账龄曲线、cohort 成熟度提示
✅ 可选 LLM 接入（P0）：对话填槽（白名单 JSON）+ 报告「AI 摘要与待验证猜想」，默认 `none`，全程可降级为确定性输出
✅ 定额定价扩展：新增 `pricing` 指标域（13 指标，L0–L5）、ABCD 风险分档维度、额度/BTI/预授信/盖帽字段、`fact_limit_price_event` 调额调价事件表；新增「定额定价」tab、`/api/pricing`、`/api/limit-price-matrix` 与 `kind=adjustment` 事件告警（仅提示，不自动调额/调价）

## 二、驾驶舱功能模块总表（8 模块）

| # | 模块 | 状态 | 待补齐动作 |
|---|------|------|-----------|
| ① | 指标总览 | ✅ 完成（总览补强） | 金额口径逾期率、放款规模 KPI、vintage 账龄曲线、cohort 成熟度 |
| ② | 监控告警 | ✅ 完成（阶段1） | 统计检测（稳健 z-score / EWMA / 滚动分位 / FDR）、最小样本抑制、数据质量闸门 |
| ③ | 异动下钻&归因 | ✅ 完成（阶段2） | shift-share 贡献度分解、vintage / roll-rate |
| ④ | 专题分析台 | ✅ 完成（含可选 LLM） | 三场景确定性引擎；可选模型填槽 + 报告 AI 摘要（默认关闭，未配置时行为不变） |
| ⑤ | 口径&知识检索 | ✅ 完成（阶段3 + 本轮口径词典） | `GET /api/knowledge/search`、报告真引用 + 未命中标注、知识检索 UI；确定性指标/字段口径卡（`structured`）与对话内口径问答 |
| ⑥ | 报告中心 | ✅ 完成 | — |
| ⑦ | 审计留痕 | ✅ 完成（阶段4） | run_id + JSONL 审计 + SQL/参数/引用落盘 + 审计视图 |
| ⑧ | 人工复核(HITL) | ✅ 完成（阶段5） | 低样本/缺数据/口径冲突追问闭环 + 复核状态 |

## 三、统一实施路线（阶段 1–5）

```text
阶段1  加固②监控告警：统计检测 + 最小样本抑制 + 数据质量闸门
阶段2  补完③归因：    shift-share 贡献度 + vintage/roll-rate（下钻从「描述」升级到「归因」）
阶段3  接通⑤口径&知识检索：接入 rag_knowledge 检索 + 知识检索 UI + 报告真引用  ✅ 已完成
阶段4  补⑦审计留痕： run_id + JSONL 审计 + SQL/参数/引用落盘 + 审计视图  ✅ 已完成
阶段5  补⑧人工复核： 低样本/缺数据/口径冲突 → 追问闭环 + 复核状态  ✅ 已完成
```

### 阶段1 交付（已完成）

- `analyst_copilot/cockpit/detection.py`：稳健 z-score（median/MAD）、EWMA、滚动分位（P1/P99）、BH-FDR、`series_quality` 数据质量闸门（缺期/空值/负值/小样本），全部为纯函数，便于单测与复用。
- `alerts.py`：序列点携带分母/样本量；最小样本按指标可配；质量闸门阻断问题期；统计证据（z / 分位 / EWMA / 样本 n）写入告警；FDR 仅用于「纯统计漂移」新增告警，规则告警只做统计确认，避免告警爆炸。
- `configs/alerts.yaml`：新增 `business.min_sample` 与 `business.statistics`（开关 / 窗口 / z 阈值 / EWMA alpha / P1·P99 / FDR q）。
- API / 前端：`/api/alerts` 返回 `statistics` / `gate` / `quality`；预警卡片展示「统计证据」与「统计确认 / 数据闸门抑制」摘要。
- 验收：pytest `100 passed / 33 subtests`；jsdom 冒烟 `59/59`（含统计徽标与证据行断言），0 JS 错误。

### 阶段2 交付（已完成）

- `analyst_copilot/cockpit/attribution.py`：纯函数归因/曲线模块——`shift_share`（Bennet 对称分解，结构效应 + 表现效应严格等于分组可解释变化，无交互项）、`volume_contribution`（量级指标加性分解）、`vintage_matrix` / `vintage_summary`（cohort×MOB 透视 + 最近 3 个 cohort 趋势）、`roll_rate_summary`（DPD 档位迁移 → 停留/治愈/上迁 + 90+ 治愈率、1-30 上迁率）。
- `metrics.py`：新增 `OPERATIONAL_WEIGHT_KEYS` / `RISK_WEIGHT_KEYS` 分母映射与 `VINTAGE_MIN_BASE`；`drilldown_series` 每组返回 `weight`，风险类指标分母纳入 `principal`；新增 `vintage_snapshot` / `roll_rate_snapshot`（同一笔贷款 MOB m→m+1 自连接，消除 cohort 账龄错配）。
- `analysis.py`：下钻报告新增「横向归因（结构 vs 表现）」「Vintage 账龄曲线」「Roll-rate 档位迁移」章节（章节号动态编号），payload 增加 `attribution` / `vintage` / `roll_rate` 与对应 caveats；比率指标用 3 个月合并口径做基线（唯一能让 mix/rate 严格闭合的口径），量级指标用加性增量；单侧缺失分组不插补，差额进残差并给出 `coverage` / `low_coverage` 提示；新增 `build_attribution_view` 供独立接口复用告警口径。
- `api.py`：新增 `GET /api/attribution`（metric × breakdown，支持 as_of / current_period / 过滤）、`GET /api/vintage`（bucket / max_mob / min_base）、`GET /api/rollrate`（bucket / mob_from / mob_to）；参数非法、未知维度、不支持归因的指标统一 400。
- `dashboard/`：下钻结果顶部新增「归因速览」条（每个维度一张卡片：总变化、结构/表现或量级增量、残差、基线覆盖、最大贡献分组及其占比与主导因素），并在底部附 Vintage MOB3 最近 cohort 与 Roll-rate 摘要；量级指标自动切换为「量级分解」样式。
- 验收：pytest `115 passed / 47 subtests`（新增 `test_attribution.py` 13 项纯函数单测 + `/api/attribution`、`/api/vintage`、`/api/rollrate` 正常态/错误态接口测试 + 下钻归因闭合断言）；真实下钻 payload 在 Node 中渲染归因速览条（运营/风险/量级三类指标）0 JS 错误，归因残差 ≤ 0.07pp。

### 阶段3 交付（已完成）

- `analyst_copilot/cockpit/knowledge.py`：检索结果与报告引用的桥接层——`chunk_to_dict` / `dict_to_chunk`（`RetrievedChunk` 与 JSON 双向序列化，供 HITL pending 跨请求回传）、`metric_query`（指标的 code + 名称 + 公式组成检索 query）、`references_for_queries`（多 query 跨指标去重合并、按 distance 排序截断 top_k）、`metric_references`、`knowledge_block`（结构化 `{query, metrics, count, hit, citations, note}`）、`render_knowledge_lines`（Markdown 引用小节）；常量 `DEFAULT_TOP_K=4`、`PROTOTYPE_NOTE`、`MISS_NOTE`、`BACKTEST_QUERY`。
- `analysis.py`：趋势/回测/下钻三种场景的报告均新增「知识库引用来源（检索）」章节，引用真实 chunk 的 `citation`（`source (vX)`）+ 生效日期 + 检索原文摘录（截断 160 字）；payload 增加 `knowledge` 块；未命中时写 `MISS_NOTE`（知识库未命中，待人工确认），**不编造口径**。回测场景固定使用 `BACKTEST_QUERY`（阈值 + FPD-30 口径语义）。
- `api.py`：新增 `GET /api/knowledge/search?q=&top_k=`（`q` 长度 1–200、`top_k` 1–10，返回 `query/top_k/count/hit/citations/hits/note`），与报告引用走**同一条检索链路**（不新建第二个向量库）。
- `dashboard/`：新增「审计与引用」tab 右栏「知识库检索」表单（`#knowledge-form` / `#knowledge-query` / `#knowledge-hits`）；分析结果渲染引用列表（`renderCitations` / `renderKnowledgeBlock`）；下钻结果加载时重置引用区。
- 验收：`pytest analyst_copilot/tests/test_cockpit_stages.py` 覆盖 `knowledge_block` / `metric_query` / 引用去重 / 报告含 citation / 未命中走 `MISS_NOTE` / 检索端点正常态与空 query（422）。
- 2026-12-17 RAG 升级（阶段3 增强）：`rag_knowledge/embeddings.py` 接入本地 Ollama `bge-m3` 语义嵌入（哈希保留为离线兜底）；`vector_store.py` 按集合元数据 `embedding_model` 自动迁移并新增 `semantic_search`（支持 `kind` 过滤）；`qa.py` 用 RRF 融合 BM25 与语义候选 + `SEMANTIC_MIN_SIMILARITY=0.55` 闸门，并新增基于 `LLMConfig` 的带 `[n]` 引用生成式作答；`report_loader.py` + `ingest-reports` 把历史报告（`.md`+`.json` 侧车）写入同一集合（`kind=report`，分析引用默认排除、知识检索可见）；新增 4 篇口径文档与 15 项测试；`放款成功率` 别名 → `order_disburse_rate`，LLM 槽位不得覆盖正则唯一匹配。

### 阶段4 交付（已完成）

- `analyst_copilot/cockpit/audit.py`：append-only JSONL 审计——`new_run_id()`（复用 `new_report_id(prefix="run")`）、`audit_path()`（默认 `analyst_copilot/logs/cockpit_audit.jsonl`，可用 `COCKPIT_AUDIT_PATH` 覆盖）、`record_run`（线程锁内追加写，`_json_safe` 递归清洗，非有限浮点转 `null`）、`list_runs(limit)`（倒序）、`get_run(run_id)`（按 run 精确取全部事件）。
- `analysis.py`：`run_analysis` 统一生成/透传 `run_id`（请求可指定，便于复现），`finally` 中旁路写审计（成功与异常都记），字段含 `run_id/event/status/error/scenario/as_of/lookback_months/filters/metrics/thresholds/alert/sql/citations/knowledge_count/hitl_status/report_id/elapsed_ms`；报告元数据写入 `run_id` / `knowledge_citations` / `hitl_status`；**审计失败绝不影响分析结果**（`try/except: pass`）。
- `api.py`：`AnalysisRequest` 增加可选 `run_id` 并在响应回传；新增 `GET /api/audit?run_id=&limit=`（`limit` 1–200，未知 run → 404）；`POST /api/hitl/resolve` 成功后在带 `run_id` 时追加 `event=hitl_resolve` 审计行。
- `dashboard/`：新增「审计与引用」tab（`#tab-audit` / `#audit-list` / `#audit-refresh`），展示时间、事件、场景、状态、知识命中数、HITL 状态、耗时、SQL 条数、引用、错误摘要。
- 验收：`AuditTests` + `StageApiTests` 覆盖写读 roundtrip、`run_id` 反查、失败请求 `status=error`、append-only（不覆盖历史）、空行/坏行跳过、`limit` 校验（422）。

### 阶段5 交付（已完成）

- `analyst_copilot/cockpit/hitl.py`：复用 `HITLInterceptor` + `PendingInteraction` 的 cockpit 桥接——`evaluate`（先跑拦截器判定口径冲突/缺定义，再叠加 cockpit 数据质量检查）、`data_checks`（低覆盖 `attribution_low_coverage`、vintage 小样本 `vintage_min_sample`、知识未命中 `knowledge_hit`）、`decision_payload`、`pending_payload`/`pending_from_payload`（**无状态**：浏览器把完整 `pending` 对象回传，服务端不存会话）、`resolve_pending`（空答复 → `ValueError` → 400）、`blocks_conclusions`、`_resolve_low_sample`（识别「受限展示/确认/按现有」等 `AFFIRMATIVE` 词，命中则 `continue` 并附 `human_note`，否则继续追问）；状态集 `continue / restricted / needs_clarification / blocked_conflict`。
- `analysis.py`：三种场景在结论生成前调用 `evaluate`；阻断态（`blocked_conflict` / `needs_clarification`）**不生成结论、不归档报告**，改为渲染「暂停待复核」Markdown 并返回结构化 `hitl`；受限态正常出报告但在报告头部加人工复核标记。
- `api.py`：新增 `POST /api/hitl/resolve`（`HITLResolveRequest`：`kind/question/request/intent/references/detail/response/run_id`，空 `response` → 400），返回 `{status, message, human_note, pending?}`；命中 `run_id` 时旁路写审计。
- `dashboard/`：专题分析结果上方新增 `#analysis-hitl` 复核面板，展示状态徽标、检查项、问题文案、冲突文档、快捷答复按钮（`hitlOptions`）；提交后 `submitHitl` 调接口并就地更新状态；阻断态与受限态用不同色调（`success`/`continue` → ok，`error`/`blocked_conflict`/`needs_clarification` → high）。
- 验收：`HitlTests`（10 项）+ `StageApiTests` 覆盖冲突阻断、低覆盖暂停、肯定/含糊答复分流、缺定义受限、空答复 400、复核写审计、复核后不把用户口径标记为权威。

### 总览补强交付（已完成）

- **P0 金额口径 + 规模**：修正 `risk_snapshot` / `risk_series` 的 `amount_rate` 分母为**放款本金合计**（`principal_base`），使其成为真正的金额口径逾期率（原分母为逾期本金，`~0.94` 无意义）；`configs/metrics/risk.yaml` 同步 denominator 说明；`RISK_WEIGHT_KEYS["amount_rate"] = "principal_base"`。总览新增「本月放款额 / 放款笔数 / 笔均承做金额 / FPD30 金额率」KPI，风险分桶表新增「金额率」列；核心趋势下拉新增放款金额、放款笔数、笔均金额、FPD30/MOB3 金额率。
- **P1 Vintage 账龄曲线**：`overview.py` 复用 `vintage_snapshot(dpd_min=30, max_mob=12)` 并挂到 `build_overview` 的 `vintage` 字段；前端新增「Vintage 账龄曲线」（MOB3 最近 3 cohort 趋势）与「账龄 × 逾期率矩阵」（cohort×MOB 热力图，斜体=样本<`min_base`，空白格=右删失）。
- **P2 成熟度提示**：`vintage_snapshot` 每格补 `principal_base` 并修正 `amount_rate` 口径；风险表新增「成熟度」徽标（`latest_cohort + mob <= as_of` → 已成熟），`risk-hint` 说明 cohort 已按 MOB 对齐。
- **P3 口径与布局收尾**：新增 `docs/cockpit_overview_caliber.md` 统一总览口径（运营/规模/风险/vintage/催收/变量）；Vintage 卡片加「金额 / 笔数」双口径下拉（矩阵上色+数值+趋势线联动，金额趋势前端由 `rows` 现算）；KPI 首栏按「运营 → 规模 → 风险 → 监控」重排为 14 张（新增 人数通过率 / MOB3-30+ 金额率 / MOB12-90+ 笔数率 / 收入 CSI）；风险表「cohort 窗口」列改为合并区间 `cohort_start ~ cohort_end`。
- **P4 其他板块口径对齐**：`TREND_OPTIONS` 补 人数通过率 / MOB12-90+ 笔数率（与 14 张 KPI 对齐）；`ANALYSIS_METRICS` 补 人数通过率 / FPD30·MOB3·MOB12 金额率 / 收入 CSI（展示即可分析）；`analysis.py metric_sql` 风险指标 SQL 按 `order/person/amount` 口径分别渲染（金额率记录 `SUM(principal)` 分母与 `SUM(balance)` 分子，不再统一写笔数 SQL）；新增知识库检索摘要 `rag_knowledge/documents/cockpit_overview_caliber.md`（`document_id=cockpit-overview-caliber`）并重建索引，报告「口径与引用」可直接命中总览口径。
- **P4.1 预警监控补齐 + 下钻金额口径**：`configs/alerts.yaml` 的 `business.metrics` 新增 `risk_fpd30_amount_rate` / `risk_mob3_30_amount_rate` / `risk_mob12_90_order_rate` / `risk_mob12_90_amount_rate`，`min_sample.metrics` 统一沿用笔数门槛 50（ratio 类一视同仁：变化用 pp、阈值取 `absolute_rate_change_threshold`，不特判金额口径）；`vintage_snapshot` 每行补 `principal_base`，`vintage_matrix` 增透 `amount_rates` / `principal_bases` 网格、`vintage_summary` 增算 `amount_trend` / `amount_trend_change`；`analysis.py _render_vintage` 对 `*_amount_rate` 指标渲染金额口径（逾期未还本金 / 放款本金、样本列显示放款本金），其余风险指标保持笔数口径；`docs/cockpit_overview_caliber.md` §4/§4.1 与知识库摘要同步补「监控覆盖 + 金额口径」并重建索引。
- 验收：`test_cockpit_overview.py` 8 项；全量 `164 passed / 47 subtests`（P4.1 新增 6 项：vintage 金额口径 3 项 + overview 金额矩阵 1 项 + 预警覆盖/阈值 2 项）；`node --check dashboard/app.js` 通过；`/api/overview` 暴露 `vintage` 与金额率字段，冒烟通过；P4 追加：趋势/分析 DOM 冒烟（14 个趋势项 / 17 个分析指标）、`rag_knowledge` 3 项单测、`run_trend_analysis` 金额/人数/CSI 三指标实测（含 `cockpit_overview_caliber.md` 引用）；P4.1 追加：金额率下钻实测（`risk_fpd30_amount_rate` 渲染「金额口径…放款本金(元)」表、`risk_fpd30_order_rate` 仍为笔数口径）。

### 结构监控扩展交付（已完成）

- **P0 客群结构**：`warehouse.py` 扩展 `dim_person`（`consumption`/`occupation`）与 `fact_application`（`term` 3/6/12/24、`pricing`、`credit_limit`、`loan_amount`、新老客状态机字段、件均/定价分桶、历史拒绝），`fact_repayment` 同步冗余结构列并按期限右删失；`DIMENSION_COLUMNS` 扩到 9 个维度；运营域新增 `credit_limit_total / avg_credit_limit_order / credit_utilization_rate / avg_pricing / avg_term`；新增 `structure.py`（`structure_snapshot` / `drawdown_matrix`）与 `GET /api/structure`；总览新增「客群结构」卡片（维度下拉 + 三段漏斗 + 结构表 + 交叉热力图）。
- **P1 模型与变量漂移**：新增 `anti_fraud_score / credit_score / limit_score / pricing_score / inlife_score(MOB3) / postloan_score(MOB6)`；`variables.yaml` 扩到 18 个变量（消费、职业、五档客群、距上次放款/结清、历史拒绝、4 个申请模型 PSI、2 个行为模型 PSI）；`metrics.py FEATURE_SPECS` 按申请/还款两源分派；总览新增变量/模型 PSI-CSI 热力图。
- **P2 排序倒挂 / 排序漂移**：`detection.py` 新增 `auc_score / ks_statistic / rank_inversion_pairs`；`model_monitor.py` 新增 `rank_inversion_snapshot / model_ordering_drift`；`configs/alerts.yaml → ranking` 与 `kind=rank_inversion / model_drift` 预警（仅展示、不自动处置）；总览新增「模型排序监控」与「排序倒挂」卡片。
- **方案留档**：`docs/cockpit_structure_monitoring_design.md`；人读口径补 `docs/cockpit_overview_caliber.md §10`；交接补 `docs/cockpit_handoff.md §2.8`。
- **验收**：新增 `test_cockpit_structure.py` 28 项；全量 `239 passed / 47 subtests`；`node --check dashboard/app.js` 通过；`/api/health`（74 指标）、`/api/meta`、`/api/overview`、`/api/structure`（结构 + 矩阵）、`/api/alerts` 冒烟通过。

### 分析师助手升级交付（已完成）

- **双视角归因叙述**：`attribution.py` / `analysis.py` 把「幅度视角」（组内自身变化 `top_driver`）与「贡献视角」（shift-share 结构与表现 `top_contributor`）分开写，shift-share 表补当期占比，避免把「变化最大」误读成「贡献最大」。
- **确定性口径词典**：新增 `cockpit/glossary.py`（`FIELD_DICTIONARY` + `FIELD_ALIASES` + `resolve_metric`/`resolve_field` + 卡片构建 + Markdown 渲染），口径卡含公式 / 数据表 / 涉及字段 / 口径 SQL，全部由目录与仓库表结构生成，**不经过 LLM**；多义（如「FPD30」）返回 `None` 而非猜一个。
- **三处入口一致**：`GET /api/knowledge/search` 附加 `structured` 卡片；`POST /api/chat` 对「…怎么算 / …是什么 / 字段怎么来的」直接回 `status=knowledge` + 卡片，不再强行追问分析场景；指标明细页展示同一份口径与 SQL。
- **指标明细「总-分」**：`metrics.metric_breakdowns` + `GET /api/metrics/{code}/breakdowns` 给当期总量与客群/渠道分组（含样本基数）；PSI/CSI 改为「分箱贡献」（加总等于同口径指数），并在对话层提前说明不可 shift-share 拆解（`status=needs_guidance`）。
- **报告中心检索/分页**：`reports.search_reports` 支持 `q` + `page/page_size`，`GET /api/reports` 返回 `total/pages`；前端加搜索框与翻页器。
- **验收**：新增 `test_cockpit_glossary.py` 25 项；全量 `264 passed / 47 subtests`；`node --check dashboard/app.js` 通过；冒烟覆盖 breakdowns / 口径卡 / 报告检索 / `status=knowledge` 与 `needs_guidance`；交接文档补 `docs/cockpit_handoff.md §2.9`。

### 可选 LLM 接入交付（已完成，P0）

- **开关**：`ANALYST_LLM_PROVIDER` 默认 `none`（可选 `doubao-1.5-pro` / `qwen-plus` / `ollama`；云端分别读 `ARK_API_KEY` / `DASHSCOPE_API_KEY`，`ollama` 为本地 OpenAI 兼容端点、无需真实密钥，默认 `qwen2.5-coder:14b-instruct-q4_K_M`，可用 `OLLAMA_MODEL` / `OLLAMA_BASE_URL` 覆盖）。`api.get_llm_config()` 把配置错误吞成 `None`，因此**缺 key / 写错 provider 只会降级，不会 500**。
- **只解释、不执行**：
  - 填槽：`dialogue_llm.extract_slots_with_llm` 要求模型只输出 `SlotExtraction` JSON；`Literal` 枚举 + `metric_code` 目录校验，非法值丢弃（`meta.rejected`），模型不可用/JSON 非法则回退 regex 基线（`meta.source="regex"`，`reason` 记录原因）。
  - 摘要：`analysis.inject_llm_summary` 在 `render_*_markdown` 之后、`save_report` 之前插入「`## AI 摘要与待验证猜想`」，固定带 `【本结论由AI生成…】`；证据只来自引擎已算好的 `payload`（baseline→latest→change、预警、回测样本、top driver/contributor、hypotheses、caveats）。
- **安全闸门**：空回复、调用异常、命中 `_UNSAFE_NARRATIVE`（建议上线 / 直接上线 / 批准申请 / 调高阈值 / 确定导致 等）→ 整段丢弃，报告保持确定性版本；HITL 阻断态不注入摘要。
- **对外可见**：`/api/meta` 增 `llm{provider,model,enabled,narrative,slot_extraction}`；`/api/analysis` 增 `ai_summary` / `llm`；`/api/chat` 增 `slot_source` / `ai_summary` / `llm`（均不含 key）；前端对话卡 `#chat-llm` 徽标、消息 `· LLM 填槽` 角标、分析结果 `.llm-note`。
- **验收**：新增 `test_cockpit_llm.py` 23 项（stub / `patch.object` 全程不联网）；全量 `287 passed / 47 subtests`；`node --check dashboard/app.js` 通过；冒烟：provider=none → `slot_source=regex` 且报告无 `## AI 摘要`；启用（mock）→ `/api/analysis` 响应与归档文件均含摘要段；交接补 `docs/cockpit_handoff.md §2.10`。
- **本地 provider 补充（Path B）**：`ollama` 作为正式 provider 接入（OpenAI 兼容端点，默认 `http://127.0.0.1:11434/v1/chat/completions` + `qwen2.5-coder:14b-instruct-q4_K_M`），**免真实密钥**（占位 `ollama`，`OLLAMA_API_KEY` 可覆盖）；前端徽标显示「AI 已启用 · 本地 Ollama」；新增 3 项配置/meta 单测（免密钥默认值、env 覆盖、`/api/meta` 报启用）。

### 定额定价扩展交付（已完成）

- **数仓**：`warehouse.py` 新增 `risk_grade`（双写申请/还款两表）、`bti`、`bti_cap`、`preapproval_flag`、`limit_cap`、`cap_hit`、`utilization_pre`；新增 `fact_limit_price_event`（调额/调价事件 + 原因码 + 幅度 + `outcome_bad` / `outcome_draw`），独立随机流 `seed + 305419`，既有数据/指标保持不变。
- **目录与指标**：新增 `configs/metrics/pricing.yaml`（域 `pricing`「定额定价」，13 指标，L0/L1/L2/L4/L5）；四份 yaml `dimensions` + `DIMENSION_COLUMNS` 新增 `risk_grade`；`catalog.py` 新增 `_expand_pricing`。
- **计算与接口**：`metrics.py` 新增 `pricing_metrics/snapshot/series`、`limit_price_matrix`、`adjustment_snapshot`，`metric_series` / `drilldown_series` / `metric_breakdowns` / `metric_sql` 支持 pricing 域；`GET /api/pricing`、`GET /api/limit-price-matrix`；总览增加 `pricing` 区块与 `series.pricing`。
- **监控告警**：`alerts.yaml` 新增 6 个定价指标 + `min_sample` + `adjustment` 配置；`detect_alerts` 新增 `kind=adjustment` 事件量/风险回溯告警（仅提示，不自动调额/调价）；`glossary.py` 增补字段口径卡；`structure.py` 支持 `risk_grade`。
- **前端**：新增「定额定价」tab（KPI、趋势、ABCD 结构、风险分档×定价分档矩阵、调额调价事件），指标目录与预警类型同步。
- **文档 / 验收**：`docs/credit_limit_pricing_methodology.md`、`rag_knowledge/documents/credit_limit_pricing.md`（已 ingest）、`docs/cockpit_overview_caliber.md §11`、`docs/cockpit_handoff.md §2.11`；新增 `test_cockpit_pricing.py` 28 项；全量 `315 passed / 49 subtests`；`node --check dashboard/app.js` 通过。

### 历史口径查档 + 受控 Agent + SSE（Phase B/C，已完成，2026-12-18）

- **历史口径**：`dialogue.py` 支持相对时间（`三个月前`/`上个月`/`去年12月`，按观测月轴解析，越界返回 `None`），LLM 不得覆盖正则已解析的 `as_of`；`reports.find_report` 精确匹配场景/期间/筛选/指标并排除 `origin=qa_recompute`；`history.py` 提供「历史口径 / 当前口径重算」标签与提示；编排层先查归档（命中返回原文），未命中置 `origin="qa_recompute"` 重算且永不入历史或索引（`report_loader._is_searchable_report`）。
- **受控 Agent**：`cockpit/agent_tools.py` 只读白名单（attribution / vintage / rollrate，`analysis` 仍走槽位引擎）；`dialogue_orchestrator` 注入 planner 后对工具线索走有界循环（≤3 步 decide→act→observe，失败回传 observation 重试，支持 clarify），LLM 只选工具与参数，不计算、不写 SQL；非法输出回退确定性槽位流。
- **SSE**：`POST /api/chat` 支持 `Accept: text/event-stream`（`start`/`step`/`done`/`error`，线程+队列实时转发），前端 `fetch` 流式解析并逐步回显；其他 `Accept` 保留 JSON 契约。
- **知识库懒加载**：`ingest_report_chunks` 按 `source_mtime` 增量、`--full` 全量；`semantic_search(filters=...)` / `retrieve_chunks(metadata_filter=...)` 支持按场景/期间/报告/指标过滤；集合非空时拒绝隐式切换嵌入模型（避免误清口径文档）。
- **验收**：新增历史/Agent/增量入库/SSE 用例，全量 `355 passed, 49 subtests`；`node --check dashboard/app.js` 通过；8124 E2E（历史重算、rollrate、vintage、SSE 进度、放款成功率口径卡）通过。

## 四、里程碑建议

```text
M0  方案评审通过，配置与数据契约冻结
M1  ✅ 阶段1~2 完成：告警可信度加固 + 归因量化可演示
M2  ✅ 阶段3~4 完成：知识检索 + 审计留痕可演示
M3  ✅ 阶段5 完成：HITL 人工复核闭环可演示
```

## 五、硬性边界（不变）

1. 只做描述性分析与待验证假设，不生成可上线策略、不作最终风控决策
2. 每份报告强制附 `【本结论由AI生成，仅供分析师参考，必须人工复核，不可直接上线】`
3. 仅使用虚构脱敏模拟数据（SIM-*），禁止接入真实客户/账户/策略/生产库
4. 口径冲突、缺数据、低样本必须进入 HITL，不自行补值或仲裁
