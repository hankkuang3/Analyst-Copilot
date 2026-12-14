# Singapore Credit Risk Analyst Copilot

一个面向招聘面试与工程演示的本地风控分析师副驾驶原型。项目模拟新加坡信用卡业务的贷中 M1 异动、贷后指标监控和准入规则离线回测，展示从知识检索、只读数据分析、指标测算到人工复核报告的完整流程。

> **数据与安全声明：** 仓库内的文档、记录、阈值及输出均为虚构示例。禁止接入真实企业内部指标、策略、SOP、客户资料或生产数据库。

## 项目背景与定位

风控分析师通常需要对指标口径、数据切片、变化趋势和规则表现进行交叉核查。本项目将这些分析步骤封装为一个可本地运行的 Agent 原型，用于演示：

- 如何复用 RAG 知识库检索风控指标定义，并呈现来源；
- 如何通过 DuckDB 对模拟数据执行只读查询及 PSI、KS、迁移矩阵、坏账率和回收率测算；
- 如何分别处理专题分析和时序监控任务，并输出带 SQL、参数和引用的 Markdown 报告；
- 如何在口径冲突或输入缺失时暂停，向分析师发起 HITL（Human-in-the-Loop）确认；
- 如何记录会话、检索与工具调用，支持过程追溯。

这是**分析师副驾驶原型**，不是自动化授信、催收或策略执行系统。系统只给出模拟数据上的描述性分析与待验证假设。

## 能力范围

| 能力 | 示例 |
|---|---|
| 专题分析（topic） | 贷中 M1 变化、准入规则离线回测 |
| 监控异动（monitor） | 按周期并按可用的渠道、分数段、客群维度拆分指标变化 |
| RAG 知识检索 | 检索虚构指标字典、催收流程样例并附引用 |
| 风险指标工具 | PSI、KS、分数迁移矩阵、M1 率、模拟回收率 |
| 驾驶舱定额定价监控 | 现金分期额度/定价域：ABCD 风险分档、BTI、预授信、盖帽、风险分档×定价分档矩阵、调额调价事件（仅描述性，不自动调额/调价） |
| 可追溯报告 | Markdown 摘要、计算参数、引用来源、只读 SQL、人工复核事项 |
| HITL | 冲突口径暂停；缺数据、定义或规则时追问，不自行裁定或补值 |

项目复用 [rag_knowledge/](./rag_knowledge/) 的既有 Chroma 向量库；不创建第二个知识库。`schedule_agent/` 是隔离的独立示例，不属于风控副驾驶的运行链路。

## 硬性边界

1. Agent 只做数据分析并提出待验证的分析猜想；**绝不生成可直接上线的策略，也不作最终风控决策**。
2. 每份分析报告必须包含：`【本结论由AI生成，仅供分析师参考，必须人工复核，不可直接上线】`。
3. 所有演示仅使用虚构、脱敏模拟的新加坡信用卡风控文档和数据；不应接入真实企业敏感材料。
4. DuckDB 工具限定为模拟表上的只读查询；SQL、指标参数、RAG 来源和工具调用会记录以供审查。
5. 知识库检索到冲突口径时不做仲裁；所需数据或定义缺失时先等待人工输入。

## 本地启动

使用 Python 3.12 和已有 `risk-agent` Conda 环境（不需要创建 Conda 环境）。在项目根目录执行：

```bash
conda activate risk-agent
```

### 一键运行整套演示

```bash
python -m demo.run_demo
```

脚本会把仓库内的虚构 Markdown 导入现有 `rag_knowledge/chroma_db/`，再依次经统一调度器和 HITL 流程生成 M1 专题、准入回测、监控异动三份报告到 `demo/outputs/`。无需 API Key 或外部模型服务。

### 统一 CLI

自动按自然语言路由，或显式指定模式：

```bash
# 自动路由
python -m analyst_copilot "帮我分析近期 M1 坏账抬升的可能原因"

# 显式专题分析
python -m analyst_copilot --mode topic "评估准入规则 score >= 620 的通过率和坏账表现"

# 显式监控异动；选择内置模拟时序数据
python -m analyst_copilot --mode monitor "使用模拟数据监控近期 M1 指标异动"

# 启动交互模式
python -m analyst_copilot
```

如果知识库没有返回足够明确的 M1 口径，CLI 会追问并等待人工确认；监控任务也会在缺少时序数据时要求用户补充或明确选择内置模拟数据。可用 `exit` 退出交互模式。

### 历史演示别名

`case1`、`case2` 继续可用，并经过相同的编排与 HITL 检查：

```bash
python -m analyst_copilot case1
python -m analyst_copilot case2
```

历史别名意图为贷中 M1 异动分析和 `score >= 620` 的离线准入回测。示例阈值仅为虚构演示条件，不构成策略建议。

## 项目结构

```text
analyst_copilot/
  agents/             专题分析与监控 Agent
  tools/              共享 RAG、DuckDB、指标及报告工具
  orchestrator.py     自然语言路由、HITL 和 Agent 编排
  hitl_interceptor.py 冲突口径/缺失输入拦截
  session_memory.py   进程内会话上下文
  call_logger.py      工具及检索审计日志
rag_knowledge/        虚构 Markdown 文档、加载器及共享 Chroma 知识库
tests/                风险指标、共享工具、Agent、编排及 CLI 测试
demo/
  run_demo.py         一键生成演示报告
  outputs/            样例输入流程生成的 Markdown 报告
```

本地运行生成的工具日志位于 `analyst_copilot/logs/`；分析报告和图表位于 `analyst_copilot/reports/`。演示报告样例见 [demo/](./demo/)。

## 测试

```bash
conda activate risk-agent
pytest -q
```

## 文档索引

- [零售信贷风险监控智能体技术方案](./docs/retail_credit_monitoring_agent.md)
- [作品集演示样例与报告说明](./demo/README.md)
- [开发路线图](./roadmap.md)
- [Analyst Copilot 模块与运行细节](./analyst_copilot/README.md)
- [RAG 知识库格式、导入和查询说明](./rag_knowledge/README.md)
- [风控指标测试说明](./tests/README.md)
- [独立日程 Agent 说明](./schedule_agent/README.md)
