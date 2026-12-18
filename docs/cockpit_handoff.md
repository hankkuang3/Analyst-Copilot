# 风控分析师驾驶舱 · 续作交接文档（Cockpit Handoff）

> 用途：**让新的会话或新 agent 在没有上下文的情况下，读完本文档即可继续开发。**
> 适用范围：`analyst_copilot/cockpit/`（后端 API + 分析引擎）、`dashboard/`（前端）、`rag_knowledge/`（知识库）。
> 最近更新：2026-12-18
> 当前测试基线：`355 passed, 49 subtests passed`（`python -m pytest -q`，约 42s）
>
> 2026-12-17 本轮：知识检索升级为「BM25 + bge-m3 语义向量 RRF 混合召回（带相似度闸门）」+ 本地 ollama 生成式带引用作答；历史报告（`analyst_copilot/reports/cockpit/*.md`+`.json`）已入索引（默认仅「知识检索」可见，分析引用仍只引用口径文档）；`放款成功率` 别名 → `order_disburse_rate`，且 LLM 槽位不再覆盖正则已唯一解析的指标。
>
> 2026-12-18 本轮（Phase B/C，见 §2.12）：历史口径查档（`history.py` + `reports.find_report`：命中归档返回「历史口径」原文，未命中按当前口径重算并标 `origin=qa_recompute`，重算永不入历史/索引）；受控 Agent 工具循环（`agent_tools.py` 只读白名单 attribution/vintage/rollrate + `dialogue_orchestrator` 有界 decide→act→observe，LLM 只选工具与参数，不计算）；`/api/chat` 支持 `Accept: text/event-stream` 的 SSE 步骤进度（`start`/`step`/`done`/`error`），前端逐步回显；报告增量 ingest（`source_mtime` 跳过未变更，模型不一致时拒绝隐式重建集合保护口径文档）。

---

## 0. 一分钟摘要（TL;DR）

**项目是什么**：新加坡信用卡风控分析师的「副驾驶」原型。只读模拟数仓（DuckDB 星型模型）+ FastAPI + 原生 JS 驾驶舱 + 本地 RAG 知识库。产出分析方案、测算结果、结论、报告。

**硬边界（任何阶段都不得突破）**：
1. 只做描述性分析与待验证假设，**不生成可上线策略、不作最终风控决策**。
2. **每份报告强制**附带 `【本结论由AI生成，仅供分析师参考，必须人工复核，不可直接上线】`。
3. 仅使用虚构脱敏模拟数据（SIM-*），禁止接入真实客户/账户/策略/生产库。
4. 口径冲突、缺数据、低样本 **必须进入 HITL**，不自行补值或仲裁。

**当前进度**（阶段 1–5 全部完成）：
- ✅ 阶段 1：监控告警加固（统计检测 + 最小样本抑制 + 数据质量闸门）
- ✅ 阶段 2：异动下钻归因（shift-share 贡献度 + vintage + roll-rate）
- ✅ 阶段 3：口径 & 知识检索（rag_knowledge → API / 报告真引用 / 前端检索）
- ✅ 阶段 4：审计留痕（run_id + JSONL 审计 + SQL/参数/引用落盘 + 审计视图）
- ✅ 阶段 5：人工复核 HITL（口径冲突/低样本/缺数据 → 追问闭环 + 复核状态）
- ✅ 总览补强（P0/P1/P2）：金额口径逾期率 + 放款规模 KPI、vintage 账龄曲线、cohort 成熟度提示
- ✅ 总览口径与布局：KPI 按「运营 → 规模 → 风险 → 监控」重排为 14 张；Vintage 支持「金额 / 笔数」双口径下拉；统一口径写入 `docs/cockpit_overview_caliber.md`
- ✅ 预警监控补齐 + 下钻金额口径（P4.1）：预警中心监控扩至 FPD30/MOB3/MOB12-90+ 金额率与 MOB12-90+ 笔数率（ratio 类一视同仁、笔数门槛抑制）；下钻 Vintage 对金额率指标渲染金额口径（`amount_rates` / `principal_bases`）
- ✅ 可选 LLM 接入（P0）：对话填槽（`dialogue_llm.extract_slots_with_llm`）+ 报告「AI 摘要与待验证猜想」；`ANALYST_LLM_PROVIDER` 默认 `none`，未配置时全链路保持确定性
- ✅ 定额定价扩展（本轮）：新增 `pricing` 指标域（13 指标，L0–L5）+ ABCD 风险分档维度 + 额度/BTI/预授信/盖帽字段 + `fact_limit_price_event` 调额调价事件表；新增 `/api/pricing`、`/api/limit-price-matrix` 与「定额定价」tab；`kind=adjustment` 事件告警（仅提示，不自动调额/调价）；方法论见 `docs/credit_limit_pricing_methodology.md`

**最重要的一句话**：阶段 3/4/5 的底层能力全部是**复用既有组件**（`rag_knowledge` 检索、`call_logger` 风格的 JSONL 审计、`hitl_interceptor` + `session_memory`），cockpit 侧只新增了三个薄桥接模块 `knowledge.py` / `audit.py` / `hitl.py`；**不要重建轮子，也不要新建第二个向量库**。

---

## 1. 环境与运行

```bash
cd /Users/hankkuang/Code/risk-agent
conda activate risk-agent          # Python 3.12，已装好依赖，无需新建环境
```

| 用途 | 命令 |
|---|---|
| 启动驾驶舱 | `python -m uvicorn analyst_copilot.cockpit.api:app --reload --port 8123`（先用 `conda activate risk-agent`；也可用绝对路径 `/opt/anaconda3/envs/risk-agent/bin/uvicorn ...`） |
| 打开前端 | 浏览器访问 `http://127.0.0.1:8123/`（`dashboard/` 以 `StaticFiles` 挂载在 `/`） |
| 全量测试 | `python -m pytest -q` |
| 前端语法检查 | `node --check dashboard/app.js` |
| 知识库问答（CLI） | `python -m rag_knowledge ask "ODR-7 如何计算？"` |
| 知识库重建索引 | `python -m rag_knowledge ingest` |

**约定与坑**：
- `pyproject.toml` 仅配置 pytest：`pythonpath = ["."]`，`testpaths = ["tests", "analyst_copilot/tests"]`。
- **本仓库已初始化 git**（`main` 分支，远端 `origin` = GitHub 私有仓库）。改动前可先 `git status`，用 `git diff` / `git checkout` 回滚；重启恢复/留档见 `docs/archive_20261214_recovery.md`。
- `schedule_agent/` 是**独立**的日程 Agent，与本项目隔离，不要改。
- `demo/` 是历史演示脚本，可参考但不要作为契约。
- 前端**无构建步骤**（无 npm/webpack），直接改 `dashboard/*.js|css|html` 即可生效。
- 运行期可覆盖路径的环境变量：`COCKPIT_REPORT_DIR`（报告归档目录）、`COCKPIT_AUDIT_PATH`（审计 JSONL 路径）。**写测试/冒烟脚本时必须设置**，否则会写进仓库的 `analyst_copilot/reports/` 与 `analyst_copilot/logs/`。

---

## 2. 已完成状态（阶段 1 – 阶段 5）

### 2.1 后端文件地图（`analyst_copilot/cockpit/`）

| 文件 | 职责 | 关键导出 / 说明 |
|---|---|---|
| `warehouse.py` | 内存 DuckDB 星型模拟数仓、只读 SQL 守卫（三张事实表，含 `fact_limit_price_event`；定额定价扩展字段 `risk_grade` / `bti` / `bti_cap` / `preapproval_flag` / `limit_cap` / `cap_hit` / `utilization_pre`） | `CockpitWarehouse`、`build_simulated_warehouse`、`month_add`、`month_range`、`DPD_BANDS`；`DEFAULT_AS_OF="2026-11"`、`DEFAULT_HISTORY_MONTHS=16`、`DEFAULT_PERSON_POOL=12000`、`DEFAULT_SEED=20261103`；`ALLOWED_TABLES` + `_FORBIDDEN_SQL` 白名单式只读保护 |
| `catalog.py` | 指标目录 / 风险桶 / 维度（单一事实来源） | `Catalog`、`Metric`、`RiskBucket`、`load_catalog`、`DOMAIN_LABELS`；配置来自 `configs/metrics/{operational,risk,variables,pricing}.yaml`；`Catalog.baseline_lag_months=6`、`risk_cohort_window=3` |
| `metrics.py` | 指标快照 / 序列 / 下钻 / vintage / roll-rate 计算 | `metric_series`、`drilldown_series`（每组返回 `weight`）、`operational_*`、`risk_*`、`pricing_metrics/snapshot/series`、`limit_price_matrix`、`adjustment_snapshot`、`migration_snapshot`、`recovery_snapshot/series`、`resolve_bucket`、`vintage_snapshot`、`roll_rate_snapshot`；**指标明细「总-分」** `metric_breakdowns`（总量 + 默认 `customer_type`/`channel` 拆解 + `variable_contribution`/`variable_snapshot` 分箱漂移上下文）；常量 `DIMENSION_COLUMNS`、`DIMENSION_VALUE_LABELS`、`DEFAULT_METRIC_BREAKDOWNS`、`SCORE_BANDS`、`DRILLDOWN_DIMENSIONS`、`OPERATIONAL_WEIGHT_KEYS`、`RISK_WEIGHT_KEYS`、`VINTAGE_MIN_BASE=30` |
| `detection.py` | 纯函数统计检测（无 IO） | `median_absolute_deviation`、`robust_zscore`、`ewma`/`ewma_last`、`percentile`、`empirical_percentile`、`two_sided_p_value`、`benjamini_hochberg`、`StatEvidence`/`statistical_evidence`、`QualityIssue`/`series_quality`、`blocked_periods`、`worst_severity`、`Z_CAP=10.0` |
| `alerts.py` | 告警生成（规则 + 统计） | `detect_alerts`、`rolling3_baseline`、`alert_caliber`；最小样本抑制、质量闸门阻断、FDR 仅用于纯统计漂移新增告警；`kind=adjustment` 调额调价事件量/风险回溯告警（仅提示） |
| `attribution.py` | 纯函数归因 / vintage / roll-rate | `shift_share`（Bennet 对称分解）、`volume_contribution`、`attribute`（按 mode 分发）、`vintage_matrix`、`vintage_summary`、`roll_rate_summary`、`GroupEffect`；`MIX/RATE/VOLUME`、`MIN_COVERAGE=0.90` |
| `analysis.py` | 三种场景分析 + Markdown 报告渲染 | `run_analysis`（分发）、`run_trend_analysis`、`run_backtest_analysis`、`run_drilldown_analysis`、`metric_sql`、`build_attribution_view`、`summarize_series`、`build_hypotheses`、`build_caveats`、`render_*_markdown`、`inject_llm_summary` / `_llm_evidence`（可选 LLM 摘要）；`SIMULATION_WARNING`、`SUPPORTED_SCENARIOS=("trend","backtest","drilldown")`、`MAX_METRICS=6`、`MIN_BREAKDOWN_SAMPLE=30`、`DRILLDOWN_DIMENSIONS`、`LLM_SUMMARY_HEADING`、`AI_NARRATIVE_MARKER` |
| `overview.py` | 总览页聚合 | `build_overview` |
| `knowledge.py` | 知识库检索 → 报告/接口的桥接（阶段3） | `metric_query`、`references_for_queries`、`metric_references`、`knowledge_block`、`render_knowledge_lines`、`chunk_to_dict`、`dict_to_chunk`；常量 `DEFAULT_TOP_K=4`、`PROTOTYPE_NOTE`、`MISS_NOTE`、`SEARCH_MISS_NOTE`、`BACKTEST_QUERY` |
| `audit.py` | append-only JSONL 运行审计（阶段4） | `new_run_id`、`audit_path`、`record_run`、`list_runs(limit)`、`get_run(run_id)`、`_json_safe`；`DEFAULT_AUDIT_PATH=analyst_copilot/logs/cockpit_audit.jsonl`，可用 `COCKPIT_AUDIT_PATH` 覆盖 |
| `hitl.py` | HITL 拦截 → API/分析/前端的桥接（阶段5） | `evaluate`、`data_checks`、`decision_payload`、`pending_payload`/`pending_from_payload`、`resolve_pending`、`blocks_conclusions`；`BLOCKING_STATUSES`、`LOW_COVERAGE_CODE`、`VINTAGE_CODE`、`KNOWLEDGE_CODE`、`AFFIRMATIVE` |
| `reports.py` | 报告归档（文件系统） | `save_report`、`list_reports`、`search_reports`（`q` + 分页，返回 `total/page/page_size/pages`，`limit` 仅兼容旧调用）、`get_report`、`new_report_id`、`ReportNotFoundError`；`DEFAULT_REPORT_DIR=analyst_copilot/reports/cockpit`；`_REPORT_ID` 白名单 |
| `glossary.py` | 确定性指标/字段口径词典（**不走 LLM**） | `FIELD_DICTIONARY`（仓库字段 + 生成方式）、`FIELD_ALIASES`、`resolve_field`、`resolve_metric`（多义 → `None`）、`build_metric_card` / `build_field_card`（含 SQL、数据表、涉及字段、被哪些指标引用）、`glossary_answer`、`render_card_markdown`；复用 `analysis.metric_sql`，卡片完全由目录 + 仓库表结构生成 |
| `dialogue_orchestrator.py` | 对话式专题分析编排 | `DialogueOrchestrator.handle`；构造参数 `config`（`LLMConfig \| None`）与 `slot_llm`（可注入的模型调用，便于测试）；`status` 取值 `completed` / `needs_clarification` / `needs_guidance`（不可拆解指标提前劝退）/ `knowledge`（口径问答直接答）；`slot_source` 记录填槽来源（`llm` / `regex`）；`_unsupported_drilldown`、`_knowledge_card`、`_guide` |
| `dialogue_llm.py` | LLM 填槽（**只填槽，不执行**） | `extract_slots_with_llm(text, catalog, months, llm, index)` → `(DialogueSlots, meta)`；`SlotExtraction`（pydantic 枚举白名单）、`SLOT_EXTRACTION_PROMPT`、`_merge`（非法值丢弃并回退 regex 基线）、`_audit`（`dialogue_slot_extraction` 审计行） |
| `api.py` | FastAPI 应用 | 见 2.2 端点清单；依赖注入 `get_warehouse`（每请求会话级克隆）、`get_catalog`（lru_cache）、`get_llm_config`（每次按 env 读取，非法/缺 key → `None`）、`_llm_meta`（对外仅暴露 `provider/model/enabled/narrative/slot_extraction`，不含 key）；`FRONTEND_DIR=dashboard/` |
| `__init__.py` | 包导出 | `Catalog`、`Metric`、`RiskBucket`、`load_catalog` |

辅助模块（阶段 3/4/5 已实际复用）：
- `analyst_copilot/tools/report_renderer.py` → `REPORT_WARNING`（强制免责声明常量）。
- `analyst_copilot/tools/rag_retriever.py` → `retrieve_documents(query, top_k)`（已带 `@audited_tool`），阶段3 经 `knowledge.references_for_queries` 调用。
- `analyst_copilot/call_logger.py` + `tool_audit.py` → JSONL 审计基建（`cockpit/audit.py` 沿用同样的追加写 + `_json_safe` 思路，但**单独文件**，不与 `tool_calls.jsonl` 混写）。
- `analyst_copilot/hitl_interceptor.py` + `session_memory.py` → HITL 拦截与待办交互（`cockpit/hitl.py` 直接复用 `HITLInterceptor` / `PendingInteraction`）。

### 2.2 API 端点清单（当前已实现）

| 方法 | 路径 | 说明 |
|---|---|---|
| GET | `/api/health` | 健康检查 |
| GET | `/api/meta` | 期间范围、维度、指标目录（`Catalog.public()`）、`llm`（`provider/model/enabled/narrative/slot_extraction`，不含 key） |
| GET | `/api/overview` | 总览 KPI / 漏斗 / 风险桶（笔数率·人数率·**金额率**·成熟度）/ 变量稳定性 / 回收 / 迁移 / **vintage（cohort×MOB）** / 放款规模 / **structure（客群结构）** / **models（排序倒挂 + AUC/KS）** |
| GET | `/api/structure` | 客群结构快照 + 四段式漏斗 + 授信/支用（`as_of` / `dimension`（默认 customer_type） / `lookback`（1–12） / `filter_dimension` / `filter_value` / `row` / `col`）；传 `row`+`col` 时附交叉矩阵 `matrix` |
| GET | `/api/metrics/{code}` | 单指标快照 + 序列 + 口径 |
| GET | `/api/metrics/{code}/breakdowns` | 指标明细「总-分」（`as_of` / `lookback`（1–12） / `dimensions`（逗号分隔，默认 `customer_type,channel`））：`total` 最新总量 + `breakdowns[].rows[]`（`value`/`base`/`weight`/`label`）+ 稳定性指标 `stability`（分箱贡献加总 = 同口径 PSI/CSI）+ `variables` 漂移上下文；`filters.dimensions` 只回显实际生效的维度（未知维度被忽略）；未知指标 404 |
| GET | `/api/pricing` | 定额定价监控（`as_of` / `dimension` / `value` / `lookback`（3–24） / `matrix_lookback`（1–12） / `adjustment_lookback`（1–12））：`metrics`（13 指标）+ `series` + `by_grade` + `matrix`（ABCD×定价分档）+ `adjustments`（调额调价事件） |
| GET | `/api/limit-price-matrix` | 风险分档 × 定价分档 矩阵（`as_of` / `lookback`（1–12） / `dimension` / `value`）：`counts` / `disburse_counts` / `avg_limit` / `avg_pricing` / `row_summary` |
| GET | `/api/alerts` | 告警列表（含 `statistics` / `gate` / `quality`；`kind=adjustment` 为调额调价事件告警） |
| GET | `/api/migration` | 档位迁移矩阵 |
| GET | `/api/attribution` | 指标 × 维度归因（`metric`（必填） / `as_of` / `current_period` / `breakdown`（默认 channel） / `dimension` / `value`） |
| GET | `/api/vintage` | cohort×MOB 透视（`bucket`（默认 fpd30） / `as_of` / `max_mob`（默认 12，1–24） / `min_base`（默认 30） / `dimension` / `value`） |
| GET | `/api/rollrate` | 同笔贷款 MOB m→m+1 迁移（`bucket`（默认 mob3_30） / `as_of` / `mob_from` / `mob_to` / `dimension` / `value`） |
| POST | `/api/analysis` | 生成分析（`scenario=trend|backtest|drilldown`），自动归档报告；响应含 `run_id` / `knowledge` / `hitl` / `ai_summary` / `llm`；请求可选 `run_id` 便于复现；配置了 provider 时报告会在首个 `##` 章节前插入「AI 摘要与待验证猜想」 |
| POST | `/api/chat` | 对话式专题分析入口（body：`message`（1–500 字） + 可选 `session_id`）；自然语言 → 白名单槽位 → 确定性引擎。`status=knowledge` 时直接回口径卡（`glossary` + Markdown，不跑分析）；缺参/歧义返回 `status=needs_clarification` + `pending`（含 `detail.candidates` 供前端一键选择）；不可拆解指标（PSI/CSI、`recovery_rate`）在要维度前返回 `status=needs_guidance`；完成后响应含 `slots` / `request` / `run_id` / `sql` / `report` / `knowledge` / `markdown`（纯报告正文，供前端渲染到「分析结果」面板）；另返回 `slot_source`（`llm` / `regex`）、`ai_summary`、`llm` |
| GET | `/api/knowledge/search` | 知识库检索（`q`（必填，1–200 字） / `top_k`（默认 4，1–10）），BM25 相关度排序 + 相关性闸门；返回 `query/top_k/count/hit/citations/hits/note`，命中口径/字段问题时额外返回确定性卡片 `structured`（`kind=metric|field`，含公式、数据表、涉及字段、口径 SQL），此时 `hit=true`；问题与文档无词项重合且无法解析为指标/字段时 `hit=false` 且 `note=SEARCH_MISS_NOTE` |
| GET | `/api/knowledge/documents/{source}` | 查看知识库 Markdown 原文（`source` 即 citation 的 `source`，如 `demo_metric_dictionary.md`）；路径解析后必须落在 `rag_knowledge/documents/` 内，越界 → 400，缺失/非 `.md` → 404 |
| GET | `/api/audit` | 审计追踪（`run_id` 精确反查，未知 run → 404；`limit` 默认 50，1–200，倒序） |
| POST | `/api/hitl/resolve` | HITL 复核（body：`kind/question/request/intent/references/detail/response` + 可选 `run_id`；空 `response` → 400；带 `run_id` 时追加 `hitl_resolve` 审计行） |
| GET | `/api/reports` | 报告列表 / 搜索（`q` 关键词匹配 id/标题/场景/期间/filters/metadata，`page`（默认 1） / `page_size`（默认 20，1–100））；返回 `total/page/page_size/pages/reports/count` |
| GET | `/api/reports/{report_id}` | 报告详情 |
| GET | `/api/reports/{report_id}/download` | 下载 Markdown |
| — | `/`（StaticFiles） | 托管 `dashboard/`，`html=True` |

**统一约定**（新接口必须沿用）：
- 非法参数 / 未知期间 / 未知维度 / 不支持归因的指标 → **HTTP 400**，`detail` 中文可读。
- 只读接口返回体尽量附 `disclaimers = {"ai": REPORT_WARNING, "simulation": SIMULATION_WARNING}`（由 `api._disclaimers()` 生成）。
- `filters` 一次只允许一个筛选维度（`POST /api/analysis` 已强制）。

### 2.3 阶段 2 的关键口径（**务必保留，不要"顺手优化"**）

- **shift-share（Bennet 对称分解）**：比率指标 `R = Σ w_g r_g`，`ΔR = Σ(w1−w0)·r̄ + Σ w̄·(r1−r0)`，**结构效应 + 表现效应严格等于可解释变化，无交互项**。
- **基线口径**：**比率指标固定使用「最近 3 个月合并」基线**（唯一能让 mix/rate 严格闭合的口径）；**量级指标使用加性增量分解**（`volume_contribution`）。
- **单侧缺失分组**：**丢弃并计入 `residual`**，同时返回 `coverage` / `low_coverage`；**绝不插补、绝不补 0**（缺失走 HITL）。
- **vintage**：只返回**实际观测到的 cohort×MOB 单元格**，不补空；`reliable` 由 `VINTAGE_MIN_BASE=30` 判定。每格 `amount_rate` 分母为**该格放款本金合计**（`principal_base`），即金额口径逾期率。`vintage_matrix` 同时透出 `rates`/`bases`/`counts`（笔数）与 `amount_rates`/`principal_bases`（金额）两套网格；下钻报告 `_render_vintage` 对`*_amount_rate` 指标渲染金额口径（样本列显示放款本金），其余风险指标仍为笔数口径，样本门槛一律按笔数判定。
- **amount_rate 口径**：`risk_*_amount_rate` = 逾期未还本金（`SUM(balance)` where dpd≥阈值） / 同 cohort 窗口放款本金（`principal_base`），**不是**「逾期余额/逾期本金」；归因权重键 `RISK_WEIGHT_KEYS["amount_rate"] = "principal_base"`。
- **roll-rate**：**同一笔贷款 MOB m → m+1 自连接**（真实迁移），不是"不同 cohort 同 MOB 对比"。
- **总览展示口径**：见 **`docs/cockpit_overview_caliber.md`**（Vintage 金额/笔数双口径、风险 3-cohort 合并、催收回收率的核销 DPD 阈值与按核销月归属）。
- `_empty_block(total_change, dropped)` 会把 `dropped` 原因透传到空结果路径，保证缺数据原因不丢失。

### 2.4 前端（`dashboard/`）

- `index.html`：6 个 tab —— `overview` / `alerts` / `metrics` / `analysis` / `reports` / `audit`（审计与引用）；顶部控制条（观察月、筛选维度/取值、回溯月数、刷新）。
- `app.js`（纯原生 DOM，无框架）：`renderAttributionStrip`（归因速览条）、预警卡片统计证据、报告预览；阶段3/4/5 新增 `renderKnowledgeBlock` / `renderCitations`（引用列表，含「打开文档」链接与相关度）、`renderHitl` / `submitHitl` / `hitlOptions` / `HITL_LABELS` / `HITL_PILLS`（复核面板、状态徽标与快捷答复）、`loadAudit`（审计表）、`searchKnowledge`（知识检索表单，命中片段按 Markdown 结构化渲染）、`snippet` / `fmtTimestamp` 等小工具；对话式专题分析由 `sendChat` / `appendChatMarkdown` / `appendChatOptions` / `renderChatReport` 负责：`status=completed` 时把 `markdown` 渲染到右侧「分析结果」并接上归档下载链接，`status=needs_clarification` 时把 `pending.detail.candidates` 渲染为一键选择按钮；总览补强新增 `renderVintage`（vintage 趋势 + cohort×MOB 热力图，**支持金额/笔数双口径下拉**）、`seriesRelChange`（放款规模环比）、`maturityCell`（成熟度徽标），`TREND_OPTIONS` 扩展放款金额/笔数/笔均/金额率；KPI 首栏按「运营 → 规模 → 风险 → 监控」重排为 14 张（新增人数通过率 / MOB3 金额率 / MOB12-90+ 笔数率 / 收入 CSI），风险表「cohort 窗口」列显示合并区间。
- **结构/模型扩展（本轮）**：`renderStructure` / `renderStructureMatrix` / `loadStructure` 渲染「客群结构」卡片（维度下拉 + 三段漏斗 + 结构表 + 交叉热力图）；`renderVariableHeatmap` 渲染变量/模型 PSI-CSI 热力图；`renderModelMonitor` 渲染 AUC/KS 趋势；`renderInversion` 渲染分数分箱坏率与倒挂标记；预警中心类型下拉新增 `rank_inversion` / `model_drift`。
- **口径/总-分/检索扩展（本轮）**：`renderBreakdownPanel`（指标明细「总-分」：总量卡 + 客群/渠道分组表 + 稳定性分箱贡献 + 关联变量漂移）、`renderGlossaryCard`（知识检索与对话里的确定性口径卡，含公式 / 数据表 / 涉及字段 / 口径 SQL 折叠）、`renderReportPager` + `searchReports`（历史报告搜索与翻页，`state.reportQuery/reportPage`）；对话 `status=knowledge` 时先渲染 Markdown 再挂口径卡（`appendChatGlossary`）。
- `styles.css`：`.attr-*` 归因卡片、`.hitl` / `.knowledge-*` / `.audit-*` / `.citation-*` 样式、`.chat-msg .md`（对话气泡内 Markdown 正常换行）/ `.chat-msg.chat-options`（候选按钮行）/ `.citation-text.md`（结构化原文滚动区）/ `.citation-open`、`.banner`、`.card`、表格与图示样式。
- 归因速览条依赖下钻 payload：`payload.scenario === "drilldown"` 且含 `attribution` / `vintage` / `roll_rate`。
- 复核面板依赖 `payload.hitl`（`#analysis-hitl`）；引用列表依赖 `payload.knowledge`；审计 tab 依赖 `GET /api/audit`，知识检索依赖 `GET /api/knowledge/search` 与 `GET /api/knowledge/documents/{source}`。

### 2.5 阶段 3 关键口径（知识检索 / 引用）

- **单一检索链路**：接口与报告都走 `knowledge.references_for_queries` → `rag_retriever.retrieve_documents`，**不新建第二个向量库/第二个 chroma 目录**。
- **排序与闸门用 BM25**：`rag_knowledge/relevance.py` 在**全部 active 片段**上用 BM25 打分（与 `embeddings._tokens` 共用分词器）；只有 `score > 0`（与问题至少共享一个词项）的片段才进入候选，再按分数降序截断到 `top_k`。哈希嵌入的余弦距离不再用于排序，`distance` 仅为兼容旧消费方按 `1/(1+score)` 派生。
- **无关问题返回空**：如「你好」与所有片段都无词项重合 → `retrieve_chunks` 返回 `[]`，接口 `hit=false` 并给出 `SEARCH_MISS_NOTE`，**不返回噪声命中**。
- **多 query 去重**：趋势/下钻按每个指标的 `metric_query`（code + 名称 + 公式）分别检索后合并，按 `citation` 去重，截断到 `top_k`。
- **未命中不编造**：`knowledge.hit=false` 时报告写 `MISS_NOTE`（「知识库未命中相关口径，相关定义待人工确认（HITL），报告不做推断。」），并触发 HITL `restricted`。
- **引用可追溯**：每条 citation 为 `source (vX)`，附 `effective_date`、`title`、`score`、原文摘录（报告内截断 160 字；知识检索 tab 渲染格式化 Markdown）；`GET /api/knowledge/documents/{source}` 可直接打开原文，来源为 `rag_knowledge/documents/*.md`。
- **原型限制必须保留**：`PROTOTYPE_NOTE`（本地哈希嵌入非生产语义模型）会写进报告与检索结果说明；BM25 只是词面匹配，不做同义词/语义扩展。

### 2.6 阶段 4 关键口径（审计）

- **append-only**：`record_run` 仅追加一行 JSONL（`threading.Lock` 保护），不覆盖历史；读取端跳过空行与坏行。
- **旁路、绝不阻断**：分析 `finally` 与 `POST /api/hitl/resolve` 都用 `try/except: pass` 包裹审计写入——**审计失败不得改变响应**。
- **run_id 复用**：请求可传 `run_id`（测试/复现用），否则 `new_run_id()` 生成；同一 run 的 `analysis` 与 `hitl_resolve` 共用同一 `run_id`，可用 `/api/audit?run_id=` 一次取全。
- **落盘字段**：`timestamp`（UTC ISO）+ `run_id/event/status/error/scenario/as_of/lookback_months/filters/metrics/thresholds/alert/sql/citations/knowledge_count/hitl_status/report_id/elapsed_ms`；HITL 行另有 `kind/response/human_note`。
- **路径可覆盖**：默认 `analyst_copilot/logs/cockpit_audit.jsonl`；测试与冒烟必须设 `COCKPIT_AUDIT_PATH`（配合 `COCKPIT_REPORT_DIR`）指向临时目录，**避免污染仓库**。

### 2.7 阶段 5 关键口径（HITL）

- **四态状态机**：`continue`（通过）/ `restricted`（出报告但打标，如知识未命中）/ `needs_clarification`（数据缺口、低样本，暂停结论）/ `blocked_conflict`（口径冲突，暂停结论）。`BLOCKING_STATUSES = (blocked_conflict, needs_clarification)`。
- **检查顺序**：先 `HITLInterceptor.inspect`（冲突/缺定义），`continue` 后再叠加 cockpit 数据检查——低覆盖 `attribution_low_coverage` → `needs_clarification`；否则知识未命中 → `restricted`。
- **阻断即不出结论**：阻断态下 `analysis.py` 渲染「暂停待复核」Markdown 且**不归档报告**（`payload["report"] = None`）。
- **无状态复核**：服务端不存会话，浏览器把完整 `pending` 对象（含 `references`，经 `chunk_to_dict` 序列化）回传 `POST /api/hitl/resolve`；用户答复原文只以 `human_note` 形式出现，**不代表系统采纳其口径为权威**。
- **低样本答复分流**：命中 `AFFIRMATIVE`（受限/继续/展示/确认/按现有/已知/接受）→ `continue` + `human_note`；否则继续 `needs_clarification` 追问。冲突类走 `HITLInterceptor.resolve`（必须唯一选定来源）。

### 2.8 结构监控扩展（本轮，P0 → P2）

- **数仓字段**：`dim_person` + `consumption`/`occupation`；`fact_application` + `term`(3/6/12/24)、`pricing`、`credit_limit`、`loan_amount`、`is_first_borrow`、`prev_draw_gap_months`、`prev_settle_gap_months`、`history_reject_cnt`、`ever_rejected`、`customer_type`、`new_vs_existing`、`ticket_bucket`、`pricing_bucket`、6 个模型分数；`fact_repayment` 同步冗余这些结构列，并带 `inlife_score`(MOB3)/`postloan_score`(MOB6)。
- **新老客五档**：`new/in_loan/settled_0_3/settled_3_6/settled_6p`，按申请月前状态判定；同月多笔用月前快照。
- **结构口径**：`structure.py → structure_snapshot / drawdown_matrix`；9 个维度（含件均/期限/定价）；四段式漏斗新增 `credit_limit_total / avg_credit_limit_order / credit_utilization_rate / avg_pricing / avg_term`。
- **模型监控**：`model_monitor.py → rank_inversion_snapshot / model_ordering_drift`；`detection.py → auc_score / ks_statistic / rank_inversion_pairs`；阈值在 `configs/alerts.yaml → ranking`。
- **新预警**：`kind=rank_inversion` / `model_drift`，`detector=ranking/model_drift`，仅展示不自动处置；默认配置在模拟数据上不一定触发，测试通过强制阈值覆盖验证。
- **独立性**：新增字段用独立随机源 `seed + 104729`，主随机序列不变；还款快照最多 12 期，24 期贷款右删失。
- **详见**：`docs/cockpit_structure_monitoring_design.md`（方案留档）与 `docs/cockpit_overview_caliber.md §10`（人读口径）。

### 2.9 口径词典 / 指标明细「总-分」/ 报告检索（本轮）

- **口径词典是确定性的**：`glossary.py` 只认指标目录 + `FIELD_DICTIONARY` + 由 `metric_sql` 生成的 SQL，**不调用 LLM**；`resolve_metric` 多义（如只说「FPD30」）返回 `None` 而不是猜一个。
- **入口三处一致**：`GET /api/knowledge/search`（`structured` 卡片）、`POST /api/chat`（`status=knowledge`，直接答口径并附卡片，不跑分析）、指标明细页（指标自身的口径/SQL）。三处共用同一份卡片构建逻辑。
- **口语化措辞不影响解析**：`_compact` 去空格/`+`，`_squash` 再去「的 / 是什么 / 怎么 / 请问 / 字段 / 指标」等填充词，因此「FPD 30+ 的笔数率是什么」「请问 MOB12-90+ 金额率的计算口径是什么」都能直接命中；仍保留**多义必须返回 `None`**（只说「FPD30」不猜）。
- **字段卡反向追溯**：`build_field_card` 扫描目录内全部指标的 SQL，列出「被以下指标使用」，回答「这个字段从哪来、谁在用」；引用数很多时 Markdown 只列前 6 个 + 「等 N 个指标」，前端列前 8 个 + 计数，避免刷屏。
- **总-分拆解**：`metric_breakdowns` 先给当期总量（总），再按 `customer_type` / `channel` 给分组值 + 样本基数（分）；业务指标走 `drilldown_series`，风险指标走 `metric_series(group_by=...)`，空分组点丢弃并透传 `weight`；未知维度被忽略，响应里的 `filters.dimensions` 只回显实际生效的维度（无生效维度时为 `null`）。
- **稳定性指标特殊处理**：PSI/CSI 不做 shift-share，改为「分箱贡献」= `(实际占比−期望占比)·ln(实际/期望)`，逐箱加总等于同口径 PSI/CSI；对话层在追问维度之前就解释不支持的原因（`status=needs_guidance`）。
- **归因双视角**：`top_driver`（幅度视角：组内自身变化）与 `top_contributor`（贡献视角：shift-share 结构+表现）分开叙述，避免「谁变化最大」与「谁贡献最大」混为一谈；shift-share 表附当期占比。
- **报告检索**：`search_reports` 对 id/标题/场景/期间/filters/metadata 做子串匹配 + 分页，`total/page/pages` 一并返回，前端带搜索框与翻页器（`#report-search-form` / `#report-pager`）。

### 2.10 可选 LLM 接入（本轮，P0）

**目标**：让本地 Demo 体现「AI 填槽 + AI 摘要」，但**不改变任何确定性口径**；未配置 provider 时行为与之前完全一致。

- **开关与降级**：`ANALYST_LLM_PROVIDER` 默认 `none`（可选 `doubao-1.5-pro` / `qwen-plus` / `ollama`）。云端 provider 需要对应 `ARK_API_KEY` / `DASHSCOPE_API_KEY`；`ollama` 是本地 OpenAI 兼容端点，**无需真实密钥**（默认占位 `ollama`，可用 `OLLAMA_API_KEY` 覆盖），默认模型/地址为 `qwen2.5-coder:14b-instruct-q4_K_M` + `http://127.0.0.1:11434/v1/chat/completions`，可用 `OLLAMA_MODEL` / `OLLAMA_BASE_URL` 覆盖。`api.get_llm_config()` 捕获 `ValueError` 返回 `None`，所以**任何配置错误都只降级、不报错**。
- **两条 LLM 通路，都只做「解释」，不做「执行」**：
  1. **填槽**：`dialogue_llm.extract_slots_with_llm` 让模型只输出 `SlotExtraction` JSON（`scenario/metric_code/dimension/as_of/lookback_months/thresholds/filters`）；`scenario`/`dimension` 由 `Literal` 枚举校验，`metric_code` 必须命中目录，`as_of` 必须落在可用期间，`lookback_months` 夹到 `MIN/MAX_LOOKBACK`；非法 `metric_code`/`as_of`/`thresholds`/`filters` 丢弃并记入 `meta.rejected`（`scenario`/`dimension` 静默回退基线）；模型不可用/超时/JSON 非法 → 回退 regex 基线，`meta.source="regex"` + `reason`。执行仍然走 `run_analysis`。
  2. **摘要**：`analysis.inject_llm_summary(payload, markdown, config)` 在 `render_*_markdown` 之后、`save_report` 之前调用，把模型产出插到首个 `##` 章节之前；段落固定带 `AI_NARRATIVE_MARKER`（`【本结论由AI生成…】`）+ `LLM_SUMMARY_HEADING`（`## AI 摘要与待验证猜想`）。
- **安全闸门**：模型文本若命中 `analysis._UNSAFE_NARRATIVE`（建议上线 / 直接上线 / 批准申请 / 调高阈值 / 确定导致 等指令性措辞）、为空、或调用抛异常 → **整段丢弃**，报告保持确定性版本；`payload["llm_narrative"]` 仅在成功注入时为 `True`。注意该正则比 `agent_core._UNSAFE_NARRATIVE` **更窄**，因为后者会误伤必带的标记词（`必须` / `建议`）。
- **证据可复现**：`_llm_evidence` 只从引擎已算好的 `payload` 取数（窗口/筛选/各指标 baseline→latest→change、预警、回测样本、`top_driver` / `top_contributor`、hypotheses、caveats），截断 4000 字符；模型**不接触 SQL、不接触明细数据**。
- **HITL 不变**：阻断态（`blocked_conflict` / `needs_clarification`）在渲染「暂停待复核」时就返回，**不注入 AI 摘要**，也不会归档报告。
- **可见性**：
  - `GET /api/meta` → `llm`；`POST /api/analysis` → `ai_summary` / `llm`；`POST /api/chat` → `slot_source` / `ai_summary` / `llm`（均不含 API key）。
  - `dashboard/`：对话卡片标题右侧 `#chat-llm` 徽标（`本地确定性引擎 · 未启用大模型` ↔ `AI 已启用 · 豆包/通义千问/本地 Ollama`）；消息状态角标在模型填槽时显示 `· LLM 填槽`；`#analysis-output` 顶部出现 `.llm-note`「AI 摘要由模型基于确定性指标生成，需人工复核」。
- **审计**：填槽走 `dialogue_llm._audit` → `record_run(event="dialogue_slot_extraction", status=ok|fallback, source, reason, rejected, utterance_length)`；摘要失败不留审计行（静默降级）。
- **测试**：`analyst_copilot/tests/test_cockpit_llm.py` 23 项（无 provider 时 no-op / 注入位置 / 指令性文本丢弃 / 异常与空串降级 / 证据摘要 / 报告落盘一致 / 填槽 `llm` 与 `regex` 两条路径 / 关闭时绝不调用模型 / `/api/meta`、`/api/analysis`、`/api/chat` 的 `llm`·`slot_source` 字段 / `ollama` 免密钥默认值与 env 覆盖 / `/api/meta` 对 `ollama` 报启用），全部用注入 stub 或 `patch.object(analysis, "generate_narrative")`，**不访问网络**。
- **本地启用示例**：
  ```bash
  export ANALYST_LLM_PROVIDER=doubao-1.5-pro
  export ARK_API_KEY=...            # 通义：ANALYST_LLM_PROVIDER=qwen-plus + DASHSCOPE_API_KEY
  python -m uvicorn analyst_copilot.cockpit.api:app --port 8123

  # 本地 Ollama（无需真实密钥；默认 127.0.0.1:11434 + qwen2.5-coder:14b-instruct-q4_K_M）
  export ANALYST_LLM_PROVIDER=ollama
  export OLLAMA_MODEL=qwen2.5-coder:14b-instruct-q4_K_M               # 可选，按本机 tag 调整
  export OLLAMA_BASE_URL=http://127.0.0.1:11434/v1/chat/completions  # 可选
  python -m uvicorn analyst_copilot.cockpit.api:app --port 8123
  ```

### 2.11 定额定价扩展（本轮）

**目标**：覆盖现金分期定额（额度）与定价（利率）的准入、授信、定价区分、收益近似与调额调价事件监控；对齐 DCS 卡片中心项目，用于面试演示。

- **数仓（纯增量，独立随机源 `seed + 305419`）**：`warehouse.py` 新增 `risk_grade`（双写 `fact_application` + `fact_repayment`）、`bti`、`bti_cap`、`preapproval_flag`、`limit_cap`、`cap_hit`、`utilization_pre`；新增 `fact_limit_price_event` 并注册进 `ALLOWED_TABLES`（`event_type` / `reason_code` / `before_value` / `after_value` / `delta_pct` / `outcome_bad` / `outcome_draw`）。既有字段与既有指标保持字节级可复现，`test_legacy_generation_unchanged` 锁定 19,969 申请 / 1,607 事件。
- **ABCD 风险分档**：`composite = 0.5×credit_score + 0.3×income_score − 120×debt_ratio`；A≥447 / B 415–447 / C 381–415 / D<381（模拟客群约 20/30/30/20）。`risk_grade` 同时是全局维度（`DIMENSION_COLUMNS` 与四份 yaml `dimensions` 同步）。
- **目录与指标**：新增 `configs/metrics/pricing.yaml`（域 `pricing`，13 个指标，`layer` 标记 L0/L1/L2/L4/L5）；`catalog.py` 增加 `METRIC_FILES` / `DOMAIN_LABELS` / `_expand_pricing`。指标：`preapproval_coverage`、`preapproval_pass_rate`、`bti_within_cap_rate`、`avg_limit_granted`、`avg_limit_to_income`、`cap_hit_rate`、`avg_utilization_pre`、`cd_utilization_over_rate`、`avg_pricing_disbursed`、`pricing_spread_da`、`nim_proxy`、`risk_adjusted_return_proxy`、`cd_share`。
- **计算**：`metrics.py` 新增 `pricing_metrics / pricing_snapshot / pricing_series`、`limit_price_matrix`（ABCD × 定价分档）、`adjustment_snapshot`（L7 事件回溯）；`metric_series` / `drilldown_series` / `metric_breakdowns` 支持 `pricing` 域；`analysis.metric_sql` 增加 pricing 分支；常量 `PRICING_LAYERS` / `PRICING_WEIGHT_KEYS` / `EVENT_TYPE_LABELS` / `EVENT_REASON_LABELS`。
- **总览 / 结构 / 解释**：`overview.build_overview` 增加 `pricing` 区块与 `series.pricing`；`structure.py` 增加 `risk_grade` 排序与标签；`glossary.py` 增补字段口径卡（`risk_grade` / `bti` / `bti_cap` / `preapproval_flag` / `limit_cap` / `cap_hit` / `utilization_pre` + 事件表字段）。
- **预警**：`alerts.yaml → business.metrics` 新增 6 个定价指标与 `min_sample`；新增 `adjustment` 配置（事件量偏离 ±50% 且样本 ≥20；风险回溯 `outcome_bad` 占比 ≥4% 且样本 ≥30）。事件告警 `kind=adjustment`（`detector=rule`，`metric_code=adjustment_*`），**仅提示、不自动调额/调价**；统计关闭时不附 `evidence`。
- **接口 / 前端**：`GET /api/pricing`、`GET /api/limit-price-matrix`；`/api/health` 增 `limit_price_events`；`/api/meta` 增 pricing 域与 `risk_grade` 维度；`/api/metrics/{code}`、`/breakdowns`、`/api/structure` 自动支持。新增「定额定价」tab（KPI、趋势、ABCD 结构、分档×定价矩阵、调额调价事件），指标目录新增「定额定价」分组，预警类型新增「定额定价事件」，结构/下钻维度新增「风险分档」。
- **文档**：`docs/credit_limit_pricing_methodology.md`（方法论 + DCS 映射）、`rag_knowledge/documents/credit_limit_pricing.md`（RAG 摘要，已 ingest）、`docs/cockpit_overview_caliber.md §11`。
- **测试**：`analyst_copilot/tests/test_cockpit_pricing.py` 28 项；全量基线 `315 passed, 49 subtests`。

### 2.12 历史口径查档 + 受控 Agent + SSE（Phase B/C，本轮）

- **历史口径（Phase B）**
  - `cockpit/dialogue.py`：相对时间词（`三个月前` / `上个月` / `去年12月`）按观测月轴解析（`_detect_as_of`），越界返回 `None` 不猜测；`dialogue_llm._merge` 中 LLM 不得覆盖正则已解析的 `as_of`。
  - `cockpit/reports.py`：`find_report(scenario, as_of, metric_code, filters, exclude_origins=("qa_recompute",))` 精确匹配场景/期间/筛选对与 `metadata.metrics`（兼容 `metadata.metric`），按 `created_at` 取最新。
  - `cockpit/history.py`：`is_historical` / `lookup_archived_report` / `history_payload` / `history_notice`，标签固定为「历史口径」与「当前口径重算」。
  - `dialogue_orchestrator`：`as_of` 早于最新月时先查档；命中直接返回归档报告原文（`payload.history_report` / `report_path`）；未命中在请求上置 `origin="qa_recompute"` 按当前口径重算（`run_analysis` 写入 metadata.origin），并在 Markdown 顶部加口径标识。QA 重算报告**永不作为历史返回**，也不进入报告知识库索引（`report_loader._is_searchable_report`）。
- **受控 Agent 工具循环（Phase C）**
  - `cockpit/agent_tools.py`：只读白名单 `ALLOWED_TOOLS = ("analysis","attribution","vintage","rollrate")`；`run_tool` 仅分发 attribution / vintage / rollrate 到既有确定性引擎（`build_attribution_view` / `vintage_snapshot` / `roll_rate_snapshot`），参数全部经目录与数仓校验（`ToolArgumentError`），`analysis` 仍走既有槽位/引擎链路。
  - `dialogue_orchestrator`：仅当注入 `agent_llm` 且命中工具线索（`账龄/vintage/迁移/滚动率/归因/拆解/贡献/驱动`）时进入 Agent；`AGENT_PLAN_PROMPT` 只让模型输出 `{action,tool,args}`，循环 `decide → act → observe` 最多 `AGENT_MAX_STEPS=3` 步，失败把 observation 回传重试，支持 `clarify`（`pending.kind="agent_clarify"`）与失败降级 `needs_guidance`；模型不可用/非法 JSON/返回 `analysis` 均回退确定性槽位流。工具结果附 `payload.agent{...}` 与「受控 Agent 执行回显」。
- **SSE 步骤进度**：`POST /api/chat` 在 `Accept: text/event-stream` 时返回 SSE（`start` / 多个 `step` / `done` 或 `error`），由线程 + `queue.Queue` 实时转发 `on_step` 事件；其他 `Accept` 保持原 JSON 契约。`dialogue_orchestrator` 在 intent / knowledge / clarify / agent tool_call|tool_result|tool_error / history_hit|history_recompute / analysis / analysis_done 处发出步骤。响应新增 `history` / `agent` / `tool` / `history_report`。
- **前端**：`dashboard/app.js` 改为 `fetch` + `ReadableStream` 解析 SSE 并逐步回显（`分析中…（N 步）`），渲染口径标识（`.llm-note.history-note`）与受控 Agent 工具标识（`.tool-note`），`styles.css` 增对应样式。
- **知识库与懒加载**：`rag_knowledge/report_loader.py` 新增 `ingest_report_chunks`（按 `report_id` 的 `source_mtime` 跳过未变更；`--full` 强制；`origin=qa_recompute` 报告不入索引）；`vector_store.py` `semantic_search(filters=...)` / `report_source_mtimes()`，且 `_ensure_embedding_model` 在集合非空时**拒绝**隐式切换模型（防止懒加载/增量写入误清空口径文档）；`qa.retrieve_chunks(metadata_filter=...)` 支持 `scenario/effective_date/report_id/document_id`（Chroma 预过滤）与 `metric`（Python 侧按逗号列表匹配）；`rag_retriever.retrieve_documents(include_reports=True)` 在默认报告目录下按需增量入库（`COCKPIT_REPORT_DIR` 覆盖时由 CLI 管理），`/api/knowledge/search` 新增 `scenario/metric/report_id/effective_date` 过滤参数；`rag_knowledge/cli.py ingest-reports` 走增量并新增 `--full`。
- **测试**：新增 `test_cockpit_history_phase_b.py`（相对时间、查档过滤/排序/排除 qa_recompute、标签、编排命中/重算）、`test_cockpit_agent.py`（工具校验与三大工具、工具线索门控、observation 回环重试、步数上限、clarify 续问、非法 JSON 回退）、`rag_knowledge/tests/test_report_ingest.py`（跳过/变更重入/过滤检索）、`test_cockpit_chat.py` SSE 用例、`test_dialogue_llm.py` as_of 不可覆盖用例；全量基线 `355 passed, 49 subtests`。
- **E2E 冒烟（8124，ollama）**：`放款成功率怎么算` → 口径卡（`order_disburse_rate`）；`近 6 个月放款成功率趋势` → SSE `intent→analysis→analysis_done→done`；`上个月 MOB12-90+ 金额率趋势` → `as_of=2026-10`、`history.mode=recomputed`、`origin=qa_recompute`；`看下 MOB3-30 档位迁移` → `tool=rollrate`；`看下 FPD30 账龄曲线` → `tool=vintage`。

---

## 3. 阶段 3 / 4 / 5 验收对照（已全部交付）

> 阶段 3/4/5 已于 2026-11-25 交付，实现位置与关键口径见 **2.5 / 2.6 / 2.7** 节，交付摘要见 `roadmap.md`「阶段3/4/5 交付（已完成）」。
> 下面保留原始「现状 → 待做 → 验收 → 注意」清单作为**验收对照**（逐条均已满足），改动相关代码时可据此回归。

### 阶段 3：口径 & 知识检索（模块 ⑤）

**现状**：`catalog` 已提供指标口径字段（`numerator` / `denominator` / `description`），但**知识库检索尚未接进 cockpit**；报告里也**没有真实引用（citation）**。

**已存在、可直接复用**（不要重建）：
- `rag_knowledge/`：`LocalVectorStore`（持久化在 `rag_knowledge/chroma_db`，collection `fictional_risk_knowledge`）、`retrieve_chunks`（BM25 排序 + 相关性闸门，见 `rag_knowledge/relevance.py`）、`answer_question`、`load_markdown_documents`；文档在 `rag_knowledge/documents/*.md`（front matter 必填 `document_id/title/version/status`，`status` 仅取 `active|inactive`）。
- `analyst_copilot/tools/rag_retriever.py`：`retrieve_documents(query, top_k=4)`，已加 `@audited_tool("rag_retriever.retrieve_documents")`，返回 `RetrievedChunk`（含 `text/title/source/version/effective_date/distance/score/citation`；`score` 为 BM25 相关度，`distance` 仅派生兼容字段）。
- `analyst_copilot/mcp_tools/rag_tool.py`：`retrieve_knowledge(question, top_k)`。

**待做**：
1. **新增检索端点**：`GET /api/knowledge/search?q=&top_k=`，复用 `retrieve_documents`；返回 `{query, hits:[{text,title,source,version,effective_date,citation,distance}]}`。
   - 空 `q` → 400；`chroma_db` 不存在 → 400/503 明确提示"请先 `python -m rag_knowledge ingest`"。
2. **报告真引用**：在 `analysis.py` 的 `run_*` / `render_*_markdown` 中为涉及口径的指标追加「口径与引用」章节，引用真实 chunk 的 `citation`（`source (vX)` + 生效日期）。
   - 命中为空时**写"知识库未命中"并标记待人工确认（HITL）**，**不得编造口径**。
3. **前端**：新增「口径 & 知识检索」入口（可新开 tab 或嵌入「指标明细/专题分析」），展示检索结果与引用；指标详情页展示 catalog 口径 + 检索来源。
4. **测试**（`analyst_copilot/tests/test_cockpit.py` 或新文件）：
   - 检索端点正常态、空 query、无库态；
   - 报告 payload / Markdown 含 `citation`；
   - 未命中时 `hitl`/警告字段存在且不含臆造定义。

**验收标准**：
- 检索结果带 `citation` 与 `effective_date`，可追溯到 `rag_knowledge/documents/` 源文件。
- 报告中的口径说明可回溯到真实文档；无命中则明确标注待确认。

**注意**：
- **禁止新建第二个向量库/第二个 chroma 目录**（`rag_retriever.py` 注释已明确此边界）。
- 本地哈希嵌入（`embeddings.py`，768 维）是**原型级**，不是生产语义嵌入；它仍用于 `chroma_db` 落库，但**检索排序已改为 BM25 词面相关度**（`rag_knowledge/relevance.py`），不要再把余弦 `distance` 当相关性。文档与报告需保留该说明。
- 已有 `chroma_db` 内除 demo 文档（`demo_metric_dictionary.md`、`demo_collections_sop.md`）外，已收录驾驶舱口径检索摘要 `cockpit_overview_caliber.md`（`document_id=cockpit-overview-caliber`，v1.0），报告「口径与引用」可直接命中总览口径；如需再扩充，往 `rag_knowledge/documents/` 加 `.md` 后重新 `python -m rag_knowledge ingest`。
- 口径文档有两份：`docs/cockpit_overview_caliber.md`（人读权威版）与 `rag_knowledge/documents/cockpit_overview_caliber.md`（知识库检索摘要）；改口径时两份同步，冲突以 `docs/` 版本为准。

### 阶段 4：审计留痕（模块 ⑦）

**现状**：通用审计基建已存在（JSONL 追加日志），但 **cockpit 的 API 调用没有 run_id**，也没有把 **SQL / 参数 / 引用**落盘，更没有审计查看视图。

**已存在、可直接复用**：
- `analyst_copilot/call_logger.py`：
  - `CallLogger.log(session_id, turn_number, event, details)` → 追加写 JSONL（线程锁 + `_json_safe`，DataFrame 只记 shape/columns）。
  - `audit_context(logger, session_id, turn_number)` → `ContextVar` 激活审计上下文。
  - `record_tool_call(name, inputs, operation)` → 成功/失败都记录；未激活上下文时**零开销透传**。
  - 默认路径：`analyst_copilot/logs/tool_calls.jsonl`。
- `analyst_copilot/tool_audit.py`：`@audited_tool(name)` 装饰器（`rag_retriever.retrieve_documents` 已用）。
- `analyst_copilot/logs/` 目录已存在。

**待做**：
1. **run_id**：每次 `POST /api/analysis`（以及独立归因接口如需）生成稳定 `run_id`（可复用 `reports.new_report_id(prefix="cockpit")` 或 `uuid4`），在响应中回传 `run_id`，并写入报告元数据。
2. **cockpit 审计日志**：复用 `CallLogger`，但**建议单独文件** `analyst_copilot/logs/cockpit_audit.jsonl`，每条记录至少包含：
   - `run_id`、`endpoint`、`as_of`、`lookback_months`、`scenario`、`metrics`、`dimensions`、`filters`
   - 生成的 **SQL**（`metric_sql` / `_breakdown_sql` 产物）、**指标口径**（numerator/denominator）、**引用 citations**
   - `status`（success/error）、`error` 摘要、`elapsed_ms`、`report_id`
3. **审计查看**：`GET /api/audit?run_id=`（精确）与 `GET /api/audit?limit=`（倒序列表）；只读。
4. **前端**：报告详情/列表展示 `run_id`，可展开查看该 run 的参数、SQL、引用（新增「审计」tab 或在报告中心内嵌）。
5. **测试**：
   - 写 → 读 roundtrip（`run_id` 可反查）；
   - 失败请求也落盘（`status=error`）；
   - JSONL 追加不覆盖历史；`_json_safe` 不泄露 DataFrame 全量。

**验收标准**：
- 任一生成报告可反查到 `run_id` → 参数 / SQL / 口径 / 引用 / 状态。
- 审计为 **append-only**，进程内并发不丢行。

**注意**：
- 审计**不得改变分析结果**（只读、旁路记录）。
- 日志中只出现**模拟数仓**信息，禁止写入任何真实数据或个人信息。
- 报告中展示的路径请使用相对路径，不要硬编码用户主目录。

### 阶段 5：人工复核 HITL（模块 ⑧）

**现状**：`hitl_interceptor.py` 已实现完整拦截逻辑，但 **cockpit（Web/API）尚未接入**，目前只有免责声明，没有真正的追问闭环与复核状态。

**已存在、可直接复用**：
- `analyst_copilot/hitl_interceptor.py`：
  - `HITLInterceptor.monitor_data_question(data)` → 校验监控时序数据（period/metric/value、空值、非有限值、<2 周期）。
  - `HITLInterceptor.find_conflicts(references)` → 检测同一指标多份口径（返回 `ConflictDocument(metric,title,source,citation,excerpt)`）。
  - `HITLInterceptor.inspect(request, intent, references, monitor_data)` → 返回 `HITLDecision(status, message, references, human_note, pending)`；`status ∈ {blocked_conflict, needs_clarification, continue}`；`pending.kind ∈ {conflict, missing_definition, strategy_rule, monitor_data}`。
  - `HITLInterceptor.resolve(pending, response)` → 用户答复后返回新的 `HITLDecision`（冲突必须唯一选定来源；用户补充口径会以 `human_note` 注明，仍不视为系统自动裁决）。
- `analyst_copilot/session_memory.py`：`PendingInteraction`、`SessionState`、`SessionMemory`、`_FOLLOW_UP` 正则（识别"继续/刚才/改成/分渠道"等追问）。

**待做**：
1. **分析前拦截**：`run_drilldown_analysis` / `run_analysis` 在产出结论前调用 `inspect(...)`；若 `status != "continue"`，**不生成结论**，在响应中返回结构化 `hitl: {status, message, pending:{kind, question, references[]}}`。
2. **复核接口**：`POST /api/hitl/resolve`（body：`run_id`/`pending` 标识 + `response`），调用 `resolve()`；`continue` 时把 `human_note` 写入报告与审计，并继续原分析。
3. **低样本/缺数据统一映射**：把以下既有信号汇入 HITL 状态，而不是各自为政：
   - `metrics.VINTAGE_MIN_BASE=30`
   - `alerts` 的 `business.min_sample`（`configs/alerts.yaml`，默认 100，`recovery_rate` 为 100000；金额率指标沿用同桶 `order_rate` 的 50 笔门槛）
   - `detection.series_quality` 的 `block` 级问题（缺期/空值/负值/小样本）
   - 归因的 `low_coverage`（`coverage < MIN_COVERAGE=0.90`）
4. **前端**：复核入口 + 状态徽标（`待复核 / 已复核 / 已阻断`），阻断时列出冲突文档与原文摘录。
5. **测试**：
   - 口径冲突 → `blocked_conflict` 且列出多来源；
   - 用户选定唯一来源 → `continue` 且 `human_note` 进入报告/审计；
   - 低样本 vintage / 缺期 → 触发 `needs_clarification` 或受限展示；
   - 复核后**不得**自动把用户口径标记为权威（保持 `human_note` 语义）。

**验收标准**：
- 缺数据/低样本/口径冲突时，系统**暂停给结论并提问**，而不是静默补值或猜测。
- 用户答复可追溯（报告 + 审计双留痕），且明确标注"人工提供、仍需复核"。

**注意**：
- 现有 `HitLInterceptor` 与 cockpit 的**词表/意图**不同（它面向 topic/monitor 自然语言请求）；接入时需要做**意图映射**（如 `intent="drilldown"`），不要直接复用 topic 分支的判定而破坏现有行为。
- 保持 `status` 三态语义不变，便于前端统一渲染。

---

## 4. 全局约定（不要破坏）

1. **只读 / 不自动上线 / 不作最终决策**：驾驶舱只输出分析与待验证假设。
2. **强制免责声明**：所有报告必须含 `REPORT_WARNING`；模拟数据报告另含 `SIMULATION_WARNING`。
3. **只用虚构模拟数据**（`SIM-*`），不接真实客户/账户/策略/生产库。
4. **缺数据、低样本、口径冲突 → HITL**：不插补、不补 0、不自行仲裁。
5. **数学与统计逻辑放纯函数**（`attribution.py` / `detection.py`），便于单测与复用。
6. **接口风格一致**：非法参数 → 400；未知维度/指标 → 400；关键响应附 `disclaimers`。
7. **前端零构建**：改完 `dashboard/app.js` 必跑 `node --check dashboard/app.js`。
8. **配置单一事实来源**：指标/阈值只改 `configs/metrics/*.yaml` 与 `configs/alerts.yaml`，不要在代码里硬编码业务阈值。
9. **知识未命中不得编造口径**：只能写 `MISS_NOTE` 并进 HITL（`restricted`），引用必须能回溯到 `rag_knowledge/documents/` 源文件。
10. **审计是旁路**：`record_run` 失败绝不影响响应；审计只追加、不覆盖/不回改。
11. **阻断态不出结论**：`blocked_conflict` / `needs_clarification` 时不归档报告、不给结论，只给暂停说明 + 待复核问题。
12. **测试隔离**：涉及报告/审计的测试必须把 `COCKPIT_REPORT_DIR` / `COCKPIT_AUDIT_PATH` 指向临时目录。

---

## 5. 测试与验证

```bash
cd /Users/hankkuang/Code/risk-agent
conda activate risk-agent

# 1) 全量测试（基线：331 passed, 49 subtests）
python -m pytest -q

# 2) 前端语法
node --check dashboard/app.js

# 3) 服务冒烟（另开终端；先 conda activate risk-agent）
python -m uvicorn analyst_copilot.cockpit.api:app --port 8123
curl -s localhost:8123/api/health
curl -s localhost:8123/api/meta | head -c 400
curl -s localhost:8123/api/overview | head -c 400
curl -s localhost:8123/api/structure?dimension=customer_type&row=new_vs_existing&col=tenor | head -c 600
curl -s localhost:8123/api/attribution?metric=order_pass_rate&breakdown=channel | head -c 600
curl -s localhost:8123/api/vintage?bucket=mob3_30&max_mob=6 | head -c 600
curl -s localhost:8123/api/rollrate?bucket=mob3_30&mob_from=1&mob_to=1 | head -c 600
curl -s localhost:8123/api/pricing?lookback=6 | head -c 800
curl -s "localhost:8123/api/pricing?dimension=risk_grade&value=D" | head -c 600
curl -s localhost:8123/api/limit-price-matrix | head -c 600
curl -s localhost:8123/api/metrics/order_pass_rate/breakdowns | head -c 600
curl -s "localhost:8123/api/knowledge/search?q=FPD30 笔数率怎么算&top_k=3" | head -c 600
curl -s "localhost:8123/api/knowledge/search?q=dpd 字段怎么来的&top_k=3" | head -c 600
curl -s "localhost:8123/api/reports?q=趋势&page=1&page_size=5" | head -c 400
curl -s "localhost:8123/api/knowledge/documents/demo_metric_dictionary.md" | head -c 300
curl -s -X POST localhost:8123/api/analysis -H 'Content-Type: application/json' \
  -d '{"scenario":"trend","metrics":["order_pass_rate"],"lookback_months":12}' | head -c 800
curl -s -X POST localhost:8123/api/chat -H 'Content-Type: application/json' \
  -d '{"message":"近 12 个月 MOB12-90+ 金额率的趋势"}' | head -c 800
curl -s -X POST localhost:8123/api/chat -H 'Content-Type: application/json' \
  -d '{"message":"FPD30 笔数率怎么算"}' | head -c 800
curl -s -X POST localhost:8123/api/chat -H 'Content-Type: application/json' \
  -d '{"message":"分渠道看评分 PSI"}' | head -c 800
curl -s "localhost:8123/api/audit?limit=5" | head -c 800
```

**测试文件分布**：
- `analyst_copilot/tests/test_cockpit_pricing.py`：**定额定价扩展 28 项（+2 subtests）**——数仓扩展字段/双写/事件表/独立随机流不改变既有生成、pricing 目录与 13 指标、快照/序列/分档/下钻/SQL、风险分档×定价分档矩阵、调额调价事件快照与筛选、总览 pricing 区块与筛选、`/api/health` `/api/meta` `/api/pricing` `/api/limit-price-matrix` `/api/metrics/*` `/api/structure`、`kind=adjustment` 事件告警与开关、口径卡与字段卡。
- `analyst_copilot/tests/test_cockpit.py`：数仓/指标/告警/分析/API/报告/检测（含 `test_attribution_endpoint`、`test_vintage_and_rollrate_endpoints`、`test_drilldown_matches_alert_caliber` 等）；`ApiTests` 通过 `COCKPIT_REPORT_DIR` + `COCKPIT_AUDIT_PATH` 指向临时目录。
- `analyst_copilot/tests/test_cockpit_stages.py`：**阶段 3/4/5 专项 38 项**——`KnowledgeBlockTests`（7）、`AuditTests`（6）、`HitlTests`（10）、`StageApiTests`（12：检索端点 / 无关词被闸门过滤 / 文档原文端点 / 文档缺失与路径穿越拒绝 / 分析含 knowledge+hitl+审计 / 显式 run_id / 失败审计 / 复核写审计 / 空答复 400 / 审计 404 / limit 422）、`AnalysisStageTests`（3：报告引用、回测 hitl、下钻 hitl）。`analyst_copilot/tests/test_cockpit_chat.py` 5 项（多轮补槽位并校验 `markdown`/`knowledge`、未知指标不触发引擎、歧义指标返回一键候选、空消息 400、未知字段 422）；`rag_knowledge/tests/test_rag_knowledge.py` 6 项（含「你好」闸门为空、`FPD-30`/`fpd-30+` 命中排序）。
- `analyst_copilot/tests/test_attribution.py`：16 项归因/vintage/roll-rate **纯函数**单测（含 vintage 金额口径 `amount_rates`/`principal_bases`/`amount_trend` 与缺字段回退 3 项）。
- `analyst_copilot/tests/test_cockpit_overview.py`：**总览补强 9 项**——放款规模指标、金额口径逾期率（`amount/principal_base`）、vintage 区块/趋势/筛选/金额矩阵、cohort 成熟度、`/api/overview` 新字段。
- `analyst_copilot/tests/test_cockpit_structure.py`：**结构监控扩展 28 项**——数仓扩展字段/期限与额度一致性/新老客状态机/分桶/右删失、结构快照与总额一致性/空切片/交叉矩阵、四段式指标、变量 FEATURE_SPECS 与模型 PSI、AUC/KS/倒挂纯函数、模型排序快照与漂移、强制阈值下的 `rank_inversion`/`model_drift` 预警、`/api/structure` 与 `/api/overview` 新字段。
- `analyst_copilot/tests/test_analyst_copilot.py`：Agent 编排相关。
- `analyst_copilot/tests/test_cockpit_glossary.py`：**口径词典 / 总-分 / 报告检索 25 项**——`GlossaryTests`（别名解析含 `FPD 30+` 空格与 `+` 归一、填空题式措辞「FPD 30+ 的笔数率是什么」经去噪后仍可解析、多义返回 `None`、字段卡反向引用、稳定性卡 note、卡片 Markdown 含中文维度与「等 N 个指标」截断）、`MetricBreakdownTests`（业务指标总量+分组、PSI 分箱贡献加总等于快照值、未知维度忽略且 `dimensions` 为空、非稳定性指标拒绝 `variable_contribution`）、`ReportSearchTests`（关键词过滤、分页元数据、`limit` 兼容），`GlossaryApiTests`（breakdowns 端点 + `filters.dimensions` 回显生效维度 + 404、`structured` 卡片、报告分页、PSI 下钻提前劝退、对话口径问答、去噪措辞不追问场景、分析措辞仍走分析）。
- `tests/`：独立 Agent / orchestrator / CLI / risk_metrics / shared_tools。

**每阶段完成的定义（DoD）**：新功能有测试 + 全量 pytest 通过 + 前端 `node --check` 通过 + `roadmap.md` 状态表与本文件第 5 节基线已更新。

---

## 6. 已知注意点 / 技术债

| 项 | 说明 | 建议 |
|---|---|---|
| **2026-07 cohort MOB3 离群** | 该 cohort MOB3 DPD ≈ **13.49%**，导致 vintage 趋势出现 **−12.23pp** 跳变。属数据特征，**不是 bug**。 | 当前 `vintage_summary` 的 `trend` 取「最近 3 个有值 cohort」，**未过滤 unreliable 行**。是否只保留 `reliable` 行属产品决策，改动前先确认。 |
| **归因基线固定 3 个月合并** | `/api/attribution` 的 `baseline_months` 参数已移除。 | **不要加回**该参数；如确需可配，先评估 mix/rate 闭合性。 |
| **`_breakdown_sql` 与 `metric_sql`** | 阶段 2 曾删除后重插 `_breakdown_sql`。 | 已有 `test_drilldown_matches_alert_caliber` 保护；改 SQL 时先跑该测试。 |
| **风险指标忽略 `score_band`** | `drilldown_risk_skips_score_band` 已覆盖。 | 前端提示"评分分档仅对运营类指标生效"，保持。 |
| **小样本处理** | `< min_sample`（告警）或 `< VINTAGE_MIN_BASE=30`（vintage）不进趋势/不告警。 | 不可为了让图"好看"而下调阈值。 |
| **前端指标勾选数量** | `index.html` 文案写「最多 4 个」，后端 `analysis.MAX_METRICS=6`。 | 存在文案与后端不一致；接入新功能时确认以哪个为准并统一。 |
| **git 已初始化** | 仓库已在 `main` 分支并推送远端；大改前先 `git status` / `git diff`。 | 留档/恢复见 `docs/archive_20261214_recovery.md`。 |
| **定额定价新增维度需双写** | `risk_grade` 同时存在于 `fact_application` 与 `fact_repayment`，且加入四份 `configs/metrics/*.yaml` 的 `dimensions` 与 `DIMENSION_COLUMNS`。 | 与「维度扩展需双写」同一约束；缺一会被 `test_dimension_columns_are_catalog_dimensions` 或风险筛选打穿。 |
| **定额定价扩展随机流** | 新字段与 `fact_limit_price_event` 使用 `seed + 305419` 独立随机流，不触碰 `seed` / `seed + 104729`。 | 改动生成逻辑时保持独立流；`test_legacy_generation_unchanged` 锁定既有行数与事件数。 |
| **事件告警契约** | `kind=adjustment` 告警：`metric_code=adjustment_*`（非目录指标）、`detector=rule`、统计开启时才附 `evidence`；`test_alert_payload_contract` 已允许该 kind。 | 事件告警不提供下钻按钮；若要下钻需先定义对应目录指标。 |
| **本地哈希嵌入** | `embeddings.py` 为原型级确定性哈希，不是语义模型；`chroma_db` 仍用它落库以保持存储兼容。 | **检索排序已改为 BM25**（`rag_knowledge/relevance.py`），不要再用余弦 `distance` 判断相关性；文档/报告保留原型限制说明，勿宣称生产级语义检索。 |
| **相关性闸门** | `retrieve_chunks` 在全部 active 片段上用 BM25 打分，`score=0`（无词项重合）的片段被过滤，「你好」返回空并给 `SEARCH_MISS_NOTE`。 | 换语义模型时先重跑命中回归：`FPD-30 首期逾期率` → `demo_metric_dictionary.md`、`fpd-30+` → `cockpit_overview_caliber.md` 分桶口径、`ODR-7 怎么计算` → `demo_metric_dictionary.md`。 |
| **审计默认路径落在仓库内** | `cockpit_audit.jsonl` 默认写 `analyst_copilot/logs/`，测试若不设 `COCKPIT_AUDIT_PATH` 会污染仓库。 | 新增涉及 `/api/analysis`、`/api/hitl/resolve` 的测试一律 `patch.dict` 设置 `COCKPIT_AUDIT_PATH` + `COCKPIT_REPORT_DIR`。 |
| **HITL 无状态、信任回传 payload** | `POST /api/hitl/resolve` 直接按浏览器回传的 `pending`（含 references 文本）重算决策，服务端不校验该 pending 是否真由本服务端生成。 | 原型内可接受；若要生产化，需给 pending 加签名/服务端会话存储并校验过期时间。 |
| **HITL `human_note` 语义** | 用户补的口径只进 `human_note`，**不等于**系统采纳为权威口径。 | 不要在前端或报告中把它渲染成「官方定义」；报告仍需强制人工复核。 |
| **阻断态不归档报告** | `needs_clarification` / `blocked_conflict` 时 `payload["report"] = None`，仅返回暂停用 Markdown。 | 前端不要把 `report` 为空当错误；这是设计行为。 |
| **24 期贷款右删失** | 还款快照最多生成 12 期（`MAX_REPAYMENT_MOB=12`），期限 24 期的贷款在演示窗口内只观测到 MOB12。 | 不要据此推断 24 期长期表现；如需更长账龄，先扩展观察窗口与快照生成。 |
| **新老客按计划结清** | `last_settle_idx = 放款月 + 期限`，未模拟提前结清/展期/复借叠加。 | 结构口径演示用；接真实数据时须以实际结清日重算。 |
| **贷中/贷后系数为演示值** | `inlife_score` / `postloan_score` 的 `+60/-25/-40` 与 `+40/-20/-30` 是**可调演示系数**。 | 不要宣称是生产模型；调参需同步 `docs/cockpit_structure_monitoring_design.md §3.1`。 |
| **新预警默认不必然触发** | `rank_inversion` / `model_drift` 在默认阈值下模拟数据可能不触发（模型排序仍健康）。 | 测试用 `replace(catalog, alert_config=...)` 强制阈值覆盖；不要为了"有告警"而下调生产阈值。 |
| **维度扩展需双写** | `DIMENSION_COLUMNS` 必须与 `configs/metrics/*.yaml` 的 `dimensions` 并集一致（`test_dimension_columns_are_catalog_dimensions` 强制），且新维度列必须同时存在于 `fact_application` 与 `fact_repayment`。 | 新增维度时：两表物化列 → 三份 yaml `dimensions` → `DIMENSION_COLUMNS` → 测试。 |

---

## 7. 后续可扩展方向（阶段 1–5 已收尾）

1. **HITL 服务端会话化**：给 `pending` 加签名/`run_id` 绑定与过期时间，避免完全信任浏览器回传；同时支持「复核后自动重跑原分析」。
2. **复核结果回写报告**：把 `hitl_resolve` 的 `human_note` 以附录形式写入归档报告（目前只进审计 + 前端面板）。
3. **审计可视化增强**：按 `scenario` / `status` / 时间区间筛选、导出 CSV、并展示同一 run 的 SQL 全文。
4. **知识库扩充**：`rag_knowledge/documents/` 增加真实口径 MD（含 front matter）后 `python -m rag_knowledge ingest`；当前排序是 BM25 词面匹配，若要支持同义词/语义改写，需引入语义 embedding 并重跑命中回归。
5. **收尾检查单**：全量 pytest + `node --check dashboard/app.js` + 更新 `roadmap.md` 与本文件第 5 节基线。

---

## 8. 文件索引（按"要改什么 → 改哪里"）

| 需求 | 主要文件 |
|---|---|
| 知识检索接口 / 引用 / 排序 | `rag_knowledge/relevance.py`（BM25）、`rag_knowledge/qa.py`、`rag_knowledge/vector_store.py`、`analyst_copilot/cockpit/knowledge.py`、`analyst_copilot/cockpit/api.py`、`analyst_copilot/cockpit/analysis.py`（`render_*_markdown`）、`analyst_copilot/tools/rag_retriever.py` |
| 审计落盘 / 查询 | `analyst_copilot/cockpit/audit.py`、`analyst_copilot/cockpit/analysis.py`（`run_analysis` 的 `finally`）、`analyst_copilot/cockpit/api.py` |
| HITL 拦截 / 复核 | `analyst_copilot/cockpit/hitl.py`、`analyst_copilot/hitl_interceptor.py`、`analyst_copilot/session_memory.py`、`analyst_copilot/cockpit/api.py`、`analyst_copilot/cockpit/analysis.py` |
| 前端页面 / 样式 | `dashboard/index.html`（`#tab-audit`、`#analysis-hitl`、`#chat-log`、`#chat-llm`、`#analysis-output`）、`dashboard/app.js`（含 `sendChat`/`renderChatReport`/`appendChatOptions`/`renderLlmBadge`）、`dashboard/styles.css`（`.llm-badge` / `.llm-note`） |
| 可选 LLM（填槽 / 摘要） | `analyst_copilot/config.py`（`LLMConfig` / `generate_narrative` / `SAFETY_PROMPT`）、`analyst_copilot/cockpit/dialogue_llm.py`、`analyst_copilot/cockpit/dialogue_orchestrator.py`、`analyst_copilot/cockpit/analysis.py`（`inject_llm_summary`）、`analyst_copilot/cockpit/api.py`（`get_llm_config` / `_llm_meta`）、`analyst_copilot/tests/test_cockpit_llm.py` |
| 指标与阈值配置 | `configs/metrics/operational.yaml`、`risk.yaml`、`variables.yaml`、`pricing.yaml`、`configs/alerts.yaml` |
| 定额定价域（字段/事件/矩阵/告警/前端） | `configs/metrics/pricing.yaml`、`analyst_copilot/cockpit/warehouse.py`（新字段 + `fact_limit_price_event`）、`metrics.py`（`pricing_*` / `limit_price_matrix` / `adjustment_snapshot`）、`overview.py`、`alerts.py`（`adjustment` 告警）、`glossary.py`、`api.py`（`/api/pricing`、`/api/limit-price-matrix`）、`dashboard/`（「定额定价」tab）、`analyst_copilot/tests/test_cockpit_pricing.py` |
| 定额定价方法论（人读 + RAG） | `docs/credit_limit_pricing_methodology.md`、`rag_knowledge/documents/credit_limit_pricing.md`、`docs/cockpit_overview_caliber.md §11` |
| 总览指标口径说明 | `docs/cockpit_overview_caliber.md` |
| 知识库文档 | `rag_knowledge/documents/*.md`（改后 `python -m rag_knowledge ingest`） |
| 归因 / vintage / roll-rate 数学 | `analyst_copilot/cockpit/attribution.py`、`analyst_copilot/cockpit/metrics.py` |
| 统计检测 / 质量闸门 | `analyst_copilot/cockpit/detection.py`、`analyst_copilot/cockpit/alerts.py` |
| 客群结构 / 交叉矩阵 | `analyst_copilot/cockpit/structure.py`、`metrics.py STRUCTURE_DIMENSIONS / DIMENSION_VALUE_LABELS`、`api.py /api/structure` |
| 模型分数 / 排序倒挂 / AUC-KS | `analyst_copilot/cockpit/warehouse.py`、`model_monitor.py`、`detection.py`、`configs/alerts.yaml ranking` |
| 结构监控方案留档 | `docs/cockpit_structure_monitoring_design.md` |
| 阶段 3/4/5 回归测试 | `analyst_copilot/tests/test_cockpit_stages.py`、`analyst_copilot/tests/test_cockpit.py` |

---

## 9. 中断后如何续作（给新 agent 的最短路径）

1. 读本文件 **第 0 节** 了解边界与进度（阶段 1–5 已全部完成）。
2. 跑 `python -m pytest -q`，确认基线仍为 `331 passed / 49 subtests`；若数字变了，先查清是哪次改动导致。
3. 看 `roadmap.md` 的「模块总表」与「阶段1–5 交付」确认已完成边界。
4. 需要继续演进时，从 **第 7 节「后续可扩展方向」** 选题；改阶段 3/4/5 相关代码前先读 **2.5 / 2.6 / 2.7** 的不变量与 **第 6 节** 的坑。
5. 改完按 **第 5 节** 验证，并回写 `roadmap.md` 与本文件基线。

> 本文件为**文档**，不修改任何源码；如与代码不一致，**以代码 + 测试为准**，并顺手修正本文件。

