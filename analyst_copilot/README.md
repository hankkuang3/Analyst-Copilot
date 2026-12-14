# Analyst Copilot 风控分析师副驾驶

新加坡信用卡风控场景的本地分析原型，覆盖贷中 M1 异动分析和准入规则回测。**所有数据均由程序生成，仅为模拟数据。**不读取真实账户或企业数据。

> **硬性边界：** Agent 只做数据分析和提出待验证的分析猜想，绝对不能生成可直接上线的策略，也不能作最终风控决策。每份报告都强制附带 `【本结论由AI生成，仅供分析师参考，必须人工复核，不可直接上线】`。

## 运行

从项目根目录执行，使用已有 `risk-agent` Conda 环境（Python 3.12）：

```bash
cd /Users/hankkuang/Code/risk-agent
conda activate risk-agent
python -m analyst_copilot --mode topic "帮我分析近期 M1 坏账抬升的可能原因"
python -m analyst_copilot --mode monitor "使用模拟数据监控近期 M1 指标异动"
```

不指定模式时由自然语言自动路由；`case1` / `case2` 历史演示别名继续可用：

```bash
python -m analyst_copilot "评估准入规则 score >= 620 的通过率和坏账表现"
python -m analyst_copilot case1
python -m analyst_copilot case2
```

完整生成专题、回测和监控样例报告（自动导入现有 Chroma 知识库）：

```bash
python -m demo.run_demo
```

演示输入与输出见 [demo/](../demo/)。报告和图表保存在 `analyst_copilot/reports/`；样例任务无需额外 API Key，默认在本地使用模板生成分析摘要。

## 可选 LLM 摘要

LLM 仅对程序已计算的模拟数据聚合结果进行文字归纳，不能执行 SQL、改变分析结果或作最终决策。仅发送模拟数据和知识库片段。

豆包（火山方舟 OpenAI-compatible API）：

```bash
export ANALYST_LLM_PROVIDER=doubao-1.5-pro
export ARK_API_KEY="你的方舟 API Key"
# 可选：按火山方舟控制台中的实际模型/Endpoint 配置
export ARK_MODEL="doubao-1.5-pro-32k-250115"
export ARK_BASE_URL="https://ark.cn-beijing.volces.com/api/v3/chat/completions"
python -m analyst_copilot case1
```

通义千问：

```bash
export ANALYST_LLM_PROVIDER=qwen-plus
export DASHSCOPE_API_KEY="你的 DashScope API Key"
export QWEN_MODEL=qwen-plus
python -m analyst_copilot case2
```

本地 Ollama（OpenAI 兼容端点，无需真实密钥）：

```bash
export ANALYST_LLM_PROVIDER=ollama
# 可选：默认 http://127.0.0.1:11434/v1/chat/completions + qwen2.5-coder:14b-instruct-q4_K_M
export OLLAMA_MODEL="qwen2.5-coder:14b-instruct-q4_K_M"
export OLLAMA_BASE_URL="http://127.0.0.1:11434/v1/chat/completions"
python -m analyst_copilot case2
```

切回本地模板：`export ANALYST_LLM_PROVIDER=none`。

## 阶段 3：自然语言编排与 HITL

在项目根目录执行以下命令进入统一交互入口；直接输入自然语言，无需指定 Agent：

```bash
conda activate risk-agent
python -m analyst_copilot
```

也可以通过 `--mode topic` 或 `--mode monitor` 显式指定模式；不提供 `--mode` 时按自然语言自动路由。

示例：

```text
你> 帮我分析近期 M1 坏账抬升的可能原因
你> 监控 M1 指标异动
```

当任务缺少回测阈值、监控时序数据或所需指标口径时，系统会询问补充条件；同一进程中的后续回答会保留会话上下文。若检索到同一指标的不同定义，系统会暂停报告生成，列出相关文档和原文，需用户明确选定来源后才继续。用户补充的定义会作为人工输入注明，仍需人工复核，不会被系统自动认证为权威口径。

通过自然语言使用内置模拟监控数据时，请明确说“使用模拟数据”；也可以由 Python 调用方通过 `Orchestrator.handle(..., monitor_data=...)` 提供符合 `period`、`metric`、`value` 结构的模拟 DataFrame。缺少任一必要字段、周期或指标定义时不会自行填充。

`SessionMemory` 在同一个 Orchestrator 进程中保存多轮上下文；工具、SQL、RAG 查询及检索到的来源片段记录为 JSONL，默认路径为 `analyst_copilot/logs/tool_calls.jsonl`。请仅对模拟/脱敏数据启用调用日志。日志目录已加入 `.gitignore`。

原 `case1` / `case2` 仍可从统一入口作为演示别名运行；若缺少必要指标口径，会按同样的 HITL 规则暂停并提问。

## 案例

1. **贷中异动分析：** `python -m analyst_copilot case1`  
   对比模拟月份 M1 率和分群，计算分数 PSI、KS、score band 迁移矩阵和模拟回收率，生成趋势图。
2. **策略回测评估：** `python -m analyst_copilot case2`  
   用演示准入规则 `score >= 620` 计算模拟通过率、通过群体 M1 率和回收率，生成评估图。该规则只用于离线演示，不是上线策略。

## 阶段 2：双 Agent

专题 Agent 和监控 Agent 可独立启动，不影响原有 `case1` / `case2` 演示入口：

```bash
# 专题分析：输入自然语言任务，生成完整报告并保存到 reports/
python -m analyst_copilot.agents topic "帮我分析近期 M1 坏账抬升的可能原因"

# 监控异动：使用内置确定性模拟时序数据，输出异动简报
python -m analyst_copilot.agents monitor

# 运行可复用示例脚本
python -m analyst_copilot.examples.topic_agent_example
python -m analyst_copilot.examples.monitor_agent_example

# 运行全量测试
pytest tests/ -v
```

- `agents/base_agent.py`：统一工具调用、RAG 检索和输出结构校验。
- `agents/topic_agent.py`：识别 M1 异动或准入回测需求，形成分析计划，调用现有专题分析、指标、DuckDB、RAG 和报告工具。多条相关文档原文会保留并提示人工确认，不裁决口径。
- `agents/monitor_agent.py`：输入 `period`、`metric`、`value` DataFrame；自动使用存在的 `channel`、`score_band`、`segment`、`customer_segment` 做分组，比较最近两个周期的均值变化和 PSI，输出异动简报、待验证假设及人工复核事项。

Monitor Agent 的阈值仅用于提示人工复核，不是业务风险阈值。Agent 不确定最终根因，不生成策略上线指令、不作最终风控决策。示例时序数据全部为程序生成的虚构值。

## 代码结构与数据溯源

- `agent_core.py`：任务识别/拆解、工具编排、结果校验、Markdown 报告。
- `agents/`：专题分析 Agent、监控异动 Agent 和通用 Agent 基类。
- `tools/`：共享报告渲染、RAG 检索、DuckDB 查询及指标纯函数。
- `tools/report_renderer.py`：独立渲染专题分析和监控异动两类 Markdown 报告，不计算指标。
- `tools/rag_retriever.py`：返回现有 Chroma 集合中按 BM25 相关度排序的片段原文，不合并或裁决冲突口径。
- `tools/duckdb_query.py`：通过只读守卫查询内存模拟表，并返回 pandas DataFrame。
- `orchestrator.py`、`hitl_interceptor.py`、`session_memory.py`、`call_logger.py`：统一路由、人工拦截、进程内会话上下文和调用审计。
- `mcp_tools/rag_tool.py`：直接调用 `rag_knowledge.qa.retrieve_chunks`，复用 `rag_knowledge/chroma_db/` 既有 Chroma 集合，不创建第二套向量库。
- `mcp_tools/duckdb_tool.py`：使用内存中的确定性虚构数据；只允许针对 `account_performance` 的单条只读 `SELECT`，拒绝 DDL/DML、外部文件读取和其他表。
- `mcp_tools/metric_tool.py`：PSI、KS、迁移矩阵、坏账回收率。
- `mcp_tools/plot_tool.py`：本地生成图表。
- `config.py`：豆包-1.5-pro、qwen-plus、本地 Ollama 的可选 API 配置和强制安全 Prompt。

报告包括知识库引用来源、实际执行的 SQL、指标口径和计算参数、生成的图表路径及固定 AI 分析免责声明。PSI 分箱、回收率定义等仅为模拟演示口径；真实业务使用前必须由分析师审定。

## 分析师看板（Cockpit）

`analyst_copilot/cockpit/` 提供一个只读的分析师看板：内存 DuckDB 星型模型（`SIM-*` 虚构数据）+ FastAPI 接口 + 原生 JavaScript 前端（`dashboard/`）。看板只做描述性分析与待验证假设，不生成策略、不做风控决策。

```bash
cd /Users/hankkuang/Code/risk-agent
conda activate risk-agent          # 必须激活：uvicorn 只装在该环境，未激活会报 command not found
# 启动后端，同时把 dashboard/ 挂载到 /（端口统一用 8123）
python -m uvicorn analyst_copilot.cockpit.api:app --port 8123
# 浏览器打开 http://127.0.0.1:8123/

# 不想激活环境时，可用该环境的绝对路径（等价）：
# /opt/anaconda3/envs/risk-agent/bin/uvicorn analyst_copilot.cockpit.api:app --port 8123
```

- 主要接口：`/api/health`、`/api/meta`、`/api/overview`、`/api/metrics/{code}`、`/api/alerts`、`/api/migration`、`POST /api/analysis`、`POST /api/chat`（对话式专题分析）、`/api/knowledge/search`（BM25 相关度检索）、`/api/knowledge/documents/{source}`（查看引用原文）、`/api/reports`、`/api/reports/{id}`、`/api/reports/{id}/download`。
- 分析报告默认写入 `analyst_copilot/reports/cockpit/`（Markdown + JSON sidecar），可用 `COCKPIT_REPORT_DIR` 覆盖；该目录已加入 `.gitignore`。
- 前端每个页面都渲染两条固定声明：`【本结论由AI生成，仅供分析师参考，必须人工复核，不可直接上线】` 与虚构模拟数据声明。
- 迁移矩阵、回收率、预警阈值均基于虚构模拟口径，仅用于方法演示。

前后端联调测试：

```bash
pytest analyst_copilot/tests/test_cockpit.py -v
```

## 测试

```bash
conda activate risk-agent
pytest tests/ -v
```
