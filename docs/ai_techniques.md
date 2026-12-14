# 风控分析师驾驶舱 · AI 技术全景（AI Techniques）

> 用途：说明 `analyst_copilot/` + `rag_knowledge/` 这套风控副驾驶**用了哪些 AI / 统计技术、落在哪个文件、边界在哪**，供新会话、评审与交接快速定位。
> 数据说明：全部基于**虚构模拟数据（SIM-\*）**，仅供分析师参考、必须人工复核，**不可直接用于真实业务决策**。
> 配套：`docs/cockpit_handoff.md`（工程交接）、`docs/cockpit_overview_caliber.md`（口径说明）、`roadmap.md`（阶段计划）。
> 最近更新：2026-11-27

---

## 0. 一句话定位

这是一套 **「规则 + 统计 + 可选 LLM」的混合副驾驶（copilot）**。它**不训练任何机器学习模型**（无 GBDT / 逻辑回归 / 深度网络），"AI 能力"由四块组成：

1. **LLM 叙事生成**（可选、可插拔、默认关闭）
2. **RAG 知识检索**（本地哈希 embedding + ChromaDB）
3. **多智能体编排 + 工具调用 + HITL**
4. **偏"智能统计"的建模**（稳健漂移检测、FDR、PSI/KS/迁移矩阵、shift-share 归因、vintage/roll-rate）

贯穿始终的设计原则：**确定性优先、AI 只做辅助表述、一切可审计可回退、AI 不替人决策**。

---

## 1. AI 能力分层总览

| # | 能力 | 主要模块 | 是否"真模型" | 关键约束 |
|---|---|---|---|---|
| 1 | LLM 叙事生成 | `analyst_copilot/config.py` | ✅ 可选（doubao / qwen） | 输出过安全正则，违规即回退本地文本 |
| 2 | RAG 问答 | `rag_knowledge/` | ⚠️ 检索是真 RAG，embedding 是哈希而非神经网络 | 只读既有向量库，不建第二索引 |
| 3 | 多智能体编排 + 工具调用 | `orchestrator.py`、`agents/*`、`mcp_tools/*` | ⚠️ 意图/规划是正则规则，非 LLM 自主规划 | 出结论前强制 HITL |
| 4 | 人在回路 HITL | `hitl_interceptor.py`、`cockpit/hitl.py` | ✅ 规则驱动 | 口径冲突/缺数据/低样本必须阻断 |
| 5 | 统计漂移检测 | `cockpit/detection.py`、`mcp_tools/metric_tool.py` | ⚠️ 经典统计，非 ML | 小样本/空值/负值直接抑制 |
| 6 | 可解释归因 | `cockpit/attribution.py` | ⚠️ 计量经济学方法 | 不插补缺失分组，进 residual/coverage |
| 7 | Text-to-SQL | `cockpit/analysis.py` | ❌ 规则模板，非 LLM | 只读、白名单表、单条 SELECT |
| 8 | 安全护栏 + 审计 | `agent_core.py`、`report_renderer.py`、`call_logger.py`、`cockpit/audit.py` | — | 免责声明强制、全链路留痕 |

---

## 2. LLM 大模型叙事生成（可选、可插拔）

**位置**：`analyst_copilot/config.py`

- `LLMConfig.from_env()`：provider 由 `ANALYST_LLM_PROVIDER` 控制，取值 `none`（默认，纯离线）/ `doubao-1.5-pro`（火山方舟 Ark）/ `qwen-plus`（阿里 DashScope）/ `ollama`（本地 Ollama，OpenAI 兼容，**无需真实密钥**，默认 `qwen2.5-coder:14b-instruct-q4_K_M` + `http://127.0.0.1:11434/v1/chat/completions`，读 `OLLAMA_MODEL` / `OLLAMA_BASE_URL`）；云端对应密钥 `ARK_API_KEY` / `DASHSCOPE_API_KEY`，模型与 base_url 可用 `ARK_MODEL` / `QWEN_MODEL` 等环境变量覆盖。provider 非 `none` / `ollama` 但缺密钥会直接报错，不做静默降级。
- `SAFETY_PROMPT`：system 层强约束——只能分析模拟数据、只能提待验证猜想，**不得生成可上线策略、不得替分析师做最终决策、不得把猜想表述为已证实因果、不得编造指标或引用**，并要求包含固定免责标记。
- `generate_narrative(config, evidence)`：走 OpenAI 兼容 `/chat/completions`（`urllib`，timeout 45s，`temperature=0.1`），把已算好的指标证据渲染成"分析摘要 + 待验证猜想"。

**RAG 侧 LLM**：`rag_knowledge/qa.py::_anthropic_answer()` 在设置 `ANTHROPIC_API_KEY` 时用 **Anthropic Claude**（`ANTHROPIC_MODEL`，默认 `claude-3-5-haiku-latest`，`max_tokens=500`）基于检索片段作答；未设密钥时回退 `_local_answer()`（纯摘录，绝不生成）。

> **护栏**：`analyst_copilot/agent_core.py::_UNSAFE_NARRATIVE` 正则。模型输出只要命中"建议 / 应该 / 必须 / 推荐 / 上线 / 决策 / 策略 / 批准 / 收紧 / 调整 / 实施 / 证明因果"等词，就**丢弃并回退本地确定性文本**（`run_analysis` 中判断）。即 LLM 只负责措辞，不负责结论。

---

## 3. RAG 检索增强生成（`rag_knowledge/`）

| 环节 | 文件 | 实现要点 |
|---|---|---|
| 文档加载 | `document_loader.py` | 仅收 Markdown；要求 YAML front matter（`document_id`/`title`/`version`/`status` 必填，`status ∈ {active, inactive}`）；按空行分段后滑窗切块，默认 `chunk_size=1000`、`overlap=120`；chunk_id = `document_id:version:index` |
| 向量化 | `embeddings.py` | **本地特征哈希嵌入（feature hashing）**：ASCII 词 + 中文二元组 → BLAKE2b(`digest_size=8`) → 取模映射到 **768 维**，按哈希位做 ±1 符号散列，最后 L2 归一。确定性、无需外部模型 |
| 向量库 | `vector_store.py` | ChromaDB `PersistentClient`，集合 `fictional_risk_knowledge`，`hnsw:space=cosine`；`upsert_chunks` 先按 `document_id` 删除旧块再写入（天然幂等）；`search` 只在 `status=active` 上检索 |
| 检索 + 引用 | `qa.py` | `retrieve_chunks(top_k=4, max_distance=1.0)` 过滤过远结果；`_format_citations` 输出来源+版本+生效日期；`answer_question` 组装答复 |

**接入点**：`cockpit/knowledge.py`（驾驶舱检索）、`analyst_copilot/tools/rag_retriever.py::retrieve_documents`、`analyst_copilot/mcp_tools/rag_tool.py::retrieve_knowledge`。三者**共用同一个 `rag_knowledge/chroma_db` 集合**，禁止另建索引。

> 诚实说明：embedding 是**哈希技巧**而非语义神经网络 embedding，召回偏词面匹配，属原型期确定性替代；换成真实 embedding 模型只需替换 `embed_text` 实现并重建索引。

---

## 4. 多智能体编排与工具调用（Agent / Tool Use）

**入口**：`analyst_copilot/orchestrator.py`

- `Orchestrator.classify_intent(request)`：**正则意图分类**——命中 `_CASE_ALIASES` 或"m1 / 坏账抬升 / 贷中 / 回测 / 准入 / 通过率 / 策略评估 / 风控分析"→ `topic`；命中 `_MONITOR_INTENT` → `monitor`；否则返回 `None` 触发澄清。
- `Orchestrator.handle()`：路由到子 agent，串联 `session_memory`（多轮补参）与 `hitl_interceptor`（待确认项），出结论前强制人工复核；`_handle_pending` 处理上一轮挂起的 HITL 交互。

| Agent | 文件 | 职责 |
|---|---|---|
| `BaseAgent` | `agents/base_agent.py` | 共享工具调用、RAG 上下文注入、报告校验（必备章节 + 免责声明） |
| `TopicAgent` | `agents/topic_agent.py` | 两段式：`plan()` 产出有界分析计划 → `analyze()` 执行（SQL/指标/报告/校验），`_strategy_threshold` 解析阈值 |
| `MonitorAgent` | `agents/monitor_agent.py` | `analyze()` 比较最近两期：组均值跳变（相对 0.2 / 绝对 0.02）+ 分布 PSI（0.1），输出 **待验证假设** 与**人工复核清单**，不给最终根因 |

**工具层**（`mcp_tools/`，全部经 `@audited_tool` 审计）：

- `duckdb_tool.py`：只读 SQL 执行，仅允许 `account_performance` 单表、单条 SELECT、禁子查询作表源、禁写/文件/网络函数（`_FORBIDDEN_SQL` 黑名单）。
- `metric_tool.py`：`population_stability_index` / `ks_statistic` / `migration_matrix` / `bad_debt_recovery_rate`。
- `plot_tool.py`：matplotlib（Agg 后端）出趋势图与策略评估图。
- `rag_tool.py`：复用 `rag_knowledge` 检索。

**审计**：`tool_audit.py::audited_tool` 包装入参/出参/异常 → `call_logger.py::record_tool_call` 落 JSONL；驾驶舱侧另有 `cockpit/audit.py`（run_id + SQL/参数/引用落盘）。

---

## 5. HITL 人在回路（Human-in-the-Loop）

**位置**：`analyst_copilot/hitl_interceptor.py`、`cockpit/hitl.py`

- `HITLInterceptor.find_conflicts()`：抽取指标键、比对多来源（文档/SOP/配置）定义，发现**同一指标口径冲突**即挂起。
- `HITLInterceptor.inspect()` / `resolve()`：把「口径冲突 / 缺定义 / 缺数据 / 策略规则待确认」转成结构化追问，`HITLDecision` 记录决策；`monitor_data_question()` 处理监控数据缺口。
- `cockpit/hitl.py`：把驾驶舱侧的**低覆盖、vintage 小样本、知识未命中**统一汇入 HITL 状态，前端展示复核入口。

> 原则：**口径冲突、缺数据、低样本一律进 HITL，系统不自行补值、不自行仲裁**。

---

## 6. 统计异常检测与漂移监测

### 6.1 驾驶舱告警引擎（`cockpit/detection.py`，纯函数、可单测）

| 技术 | 函数 | 说明 |
|---|---|---|
| 稳健 z-score | `robust_zscore` | `(x - median) / (1.4826 × MAD)`；历史 < 3 点返回 `None`；MAD=0 时不变=0、变动=±`Z_CAP`(10) |
| 中位数绝对偏差 | `median_absolute_deviation` | 抗单点尖峰，避免一次历史 spike 抬高尺度掩盖下一次异常 |
| EWMA | `ewma` / `ewma_last` | 指数滑动平均，`alpha` 默认 0.3，用于趋势平滑 |
| 滚动分位 | `percentile` / `empirical_percentile` | 线性插值分位 + 经验分位，取 P1/P99 捕捉固定阈值漏掉的 regime shift |
| p 值 | `two_sided_p_value` | 基于 `NormalDist` 的正态近似双侧 p 值 |
| 多重检验校正 | `benjamini_hochberg` | BH step-up FDR（默认 `q=0.1`），一次扫多指标×多月时控假阳性 |
| 综合证据 | `statistical_evidence` | 对某点回溯 `window=6` 期，聚合 z/p/分位/EWMA/median/MAD/上下界 |
| 数据质量闸门 | `series_quality` / `blocked_periods` / `worst_severity` | 缺期 / 空值 / 负值 / 小样本（`min_sample`）→ `block`，该期不产生告警 |

调用方：`cockpit/alerts.py` 组合 **阈值规则 + 统计证据（rule+stat / stat）**，并把 `summary.stat` / `stat_only` / `suppressed` 暴露给前端。

### 6.2 指标级统计工具（`mcp_tools/metric_tool.py`）

- **PSI（Population Stability Index）**：基线分位切 10 箱、比例下限 clip `1e-6`，衡量分数分布漂移。
- **KS 统计量**：正负样本累计分布最大差，衡量分数区分度。
- **迁移矩阵**：分数档位跨期转移计数（配合 `tools/risk_metrics.py` 的账户匹配）。
- **回收率**：坏账回收 / 坏账金额。

`tools/risk_metrics.py` 把这些能力包装成带业务口径与校验的审计工具（`calculate_psi` / `calculate_ks` / `calculate_score_migration_matrix` / `calculate_simulated_recovery_rate` / `calculate_m1_bad_rate`）。

---

## 7. 可解释归因建模（`cockpit/attribution.py`）

全部为**纯函数**（不碰数仓），便于单测与复用。

- **Shift-share（Bennet 对称分解）** `shift_share()`：对 `R = Σ w_g·r_g`，`ΔR = 结构效应 Σ(w1−w0)·r̄ + 表现效应 Σ w̄·(r1−r0)`，两项**严格相加等于总变化、无交互项**；`GroupEffect.driver` 按 |mix| vs |rate|（1.05 容差）判定 `mix/rate/mixed`。
- **Volume 加性分解** `volume_contribution()`：量级指标按加性贡献排序。
- **统一入口** `attribute(rate=...)`：比率走 shift-share，量级走 volume。
- **缺失处理**：单侧缺失分组**不插补**，进入 `dropped` 与 `residual`，`coverage < MIN_COVERAGE(0.90)` 时报低覆盖提示。
- **Vintage 双口径矩阵** `vintage_matrix()`：cohort × MOB 网格，同时导出笔数口径（`rates`/`bases`/`counts`）与金额口径（`amount_rates`/`principal_bases`），渲染层按指标口径择一使用。
- **Roll-rate**：DPD 档位跨 MOB 迁移（同一笔贷款 MOB m→m+1 自连接，见 `cockpit/metrics.py`）。

---

## 8. 规则化 Text-to-SQL 与报告渲染（`cockpit/analysis.py`）

- `metric_sql()`：按指标 domain（运营 / 风险 / 变量 / 回收）与口径（order / person / amount）**确定性生成 SQL**——这是**规则模板，不是 LLM 的 text-to-SQL**，因此 API 数值与 Markdown 报告永远一致。
- `run_trend_analysis()` / `run_backtest_analysis()` / `build_attribution_view()`：分别产出趋势分析、准入回测、异动归因的有效载荷；`render_trend_markdown` / `render_backtest_markdown` 附 SQL 便于复核。
- `hypotheses` / `caveats`：显式输出"待验证假设"与"口径提示"，不把结论写成因果。

---

## 9. 安全护栏与可审计（贯穿全栈）

| 护栏 | 位置 | 作用 |
|---|---|---|
| 系统安全提示 | `config.py::SAFETY_PROMPT` | 约束 LLM 定位与语气 |
| 输出正则拦截 | `agent_core.py::_UNSAFE_NARRATIVE` | 命中"建议/上线/决策/策略…"即回退确定性文本 |
| 强制免责声明 | `tools/report_renderer.py::REPORT_WARNING` | `【本结论由AI生成，仅供分析师参考，必须人工复核，不可直接上线】`，报告头尾各一次 |
| 报告完整性校验 | `agents/base_agent.py` | 必备章节 + 免责声明缺失即判失败 |
| 只读 SQL 沙箱 | `mcp_tools/duckdb_tool.py` | 单表白名单 + 语句类型 + 黑名单函数 + 禁子查询表源 |
| 工具审计 | `tool_audit.py` + `call_logger.py` | 入参/出参/异常 JSONL 留痕 |
| 驾驶舱审计 | `cockpit/audit.py` | run_id + SQL/参数/引用落盘并可查询 |

---

## 10. 技术边界（它"不是"什么）

- **没有训练模型**：无监督/有监督模型训练、无特征工程 pipeline、无模型评估曲线；"KS/PSI/迁移矩阵"是**评估指标计算**，不是模型本身。
- **没有 LLM 自主规划**：意图分类、分析计划、报告结构都是**确定性规则/模板**；LLM 仅在"叙事措辞"与"检索问答"两处可选启用。
- **embedding 非神经网络**：哈希特征，词面级召回。
- **不做因果推断**：归因是**会计式分解（shift-share）**，报告只给"待验证假设"，必须人工复核。

---

## 11. 快速索引（能力 → 文件）

| 想找… | 看这里 |
|---|---|
| LLM 配置 / 安全提示 / 叙事生成 | `analyst_copilot/config.py` |
| LLM 输出拦截 | `analyst_copilot/agent_core.py::_UNSAFE_NARRATIVE` |
| RAG 全链路 | `rag_knowledge/document_loader.py` → `embeddings.py` → `vector_store.py` → `qa.py` |
| 驾驶舱 RAG 桥接 | `analyst_copilot/cockpit/knowledge.py` |
| 智能体编排 | `analyst_copilot/orchestrator.py`、`analyst_copilot/agents/` |
| 工具（SQL/指标/图/检索） | `analyst_copilot/mcp_tools/` |
| HITL | `analyst_copilot/hitl_interceptor.py`、`analyst_copilot/cockpit/hitl.py` |
| 漂移检测 / 质量闸门 | `analyst_copilot/cockpit/detection.py` |
| 告警组合逻辑 | `analyst_copilot/cockpit/alerts.py` |
| 归因 / vintage / roll-rate | `analyst_copilot/cockpit/attribution.py`、`analyst_copilot/cockpit/metrics.py` |
| PSI / KS / 迁移 / 回收 | `analyst_copilot/mcp_tools/metric_tool.py`、`analyst_copilot/tools/risk_metrics.py` |
| SQL 生成 / 报告 | `analyst_copilot/cockpit/analysis.py` |
| 免责声明 / 报告模板 | `analyst_copilot/tools/report_renderer.py` |
| 审计 | `analyst_copilot/tool_audit.py`、`analyst_copilot/call_logger.py`、`analyst_copilot/cockpit/audit.py` |
