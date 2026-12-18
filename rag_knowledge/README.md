# 虚构信用卡风控 RAG 知识库原型

本目录是独立的本地 RAG demo，不修改或依赖同级的 `schedule_agent`。知识库只能放入**虚构、脱敏的模拟文档**；禁止导入真实企业内部指标、策略、SOP 或个人信息。

## 功能

- 批量加载 Markdown，支持 YAML 风格 front matter、切片和版本/状态元数据。
- 使用 Chroma 持久化向量索引；默认内置本地特征哈希嵌入（离线、确定性），设置 `RAG_EMBEDDING_MODEL=bge-m3` 后可改用本地 Ollama 语义嵌入（1024 维，检索自动切换为混合召回）。
- 检索 = BM25 词项重合 + 语义向量候选，用 RRF（Reciprocal Rank Fusion）融合；纯语义命中必须达到相似度阈值 `SEMANTIC_MIN_SIMILARITY`（默认 0.55）才进入结果，因此像「你好」这类无词项重合的问题仍返回未命中，而「放款成功率怎么算」这类改写可以命中对应文档。
- 仅检索 `status: active` 的文档；将某文档标记为 `inactive` 后重新导入即可让旧片段退出检索。
- 设置 `ANALYST_LLM_PROVIDER`（如 `ollama`，模型 `qwen2.5:14b-instruct`）后，问答会给出发言带 `[n]` 引用编号的生成式回答；未配置 provider 时退化为确定性的原文摘录。设置 `ANTHROPIC_API_KEY` 时仍支持 Anthropic 生成。
- 支持把历史驾驶舱报告（`analyst_copilot/reports/cockpit/*.md` + `.json` 侧车）索引进同一集合，答案可引用历史报告（来源记为 `report:<id>`，可点开查看）。
- 附有完全虚构的指标字典、催收 SOP、业务术语别名、产品流程、利率定价与策略留档等样例。

此为原型：哈希嵌入不带语义，默认离线可用；启用 bge-m3 后才有语义召回。生成式作答只依据检索片段，不编造资料外的数字或政策，且需人工复核。

## 环境和启动

使用已配置的 `risk-agent` Conda 环境（Python 3.12）；不需要新建环境或安装额外依赖。终端每次运行前先激活环境：

```bash
cd /Users/hankkuang/Code/risk-agent
conda activate risk-agent
```

批量导入默认示例文档：

```bash
python -m rag_knowledge ingest
```

导入自己的**虚构模拟 Markdown**目录：

```bash
python -m rag_knowledge ingest --docs rag_knowledge/documents
```

在终端提问或启动交互模式：

```bash
python -m rag_knowledge ask "ODR-7 如何计算？"
python -m rag_knowledge ask
```

可选 Anthropic 答案生成（未设置时只使用本地检索摘录）：

```bash
export ANTHROPIC_API_KEY="你的 API Key"
export ANTHROPIC_MODEL="claude-3-5-haiku-latest"  # 可选
python -m rag_knowledge ask "催收沟通前需要检查什么？"
```

Chroma 数据默认保存在 `rag_knowledge/chroma_db/`。需要将文档库或数据库放到其他目录时，可在子命令前传 `--store`，例如：

```bash
python -m rag_knowledge --store /tmp/risk-rag-db ingest
python -m rag_knowledge --store /tmp/risk-rag-db ask "ODR-7 如何计算？"
```

## 文档格式与版本

每个 `.md` 文件在开头提供以下 front matter：

```yaml
---
document_id: demo-risk-metric-dictionary
title: 虚构风控指标字典
version: "1.0"
status: active
effective_date: "2026-01-01"
---
```

`document_id` 是逻辑文档标识，`version` 用于展示版本，`status` 仅支持 `active` 或 `inactive`。导入同一个 `document_id` 会替换该文档之前已入库的片段；失效版本请设为 `inactive` 并重新导入。每次导入都以所选 Markdown 目录为准。

## 测试

```bash
conda activate risk-agent
python -m unittest discover -s rag_knowledge/tests -v
```

## 示例提问

- `ODR-7 的分子和分母分别是什么？`
- `ODR-7 达到示例阈值后应该怎么做？`
- `催收联系前需要检查哪些事项？`
- `身份无法核实时，沟通人员应该怎么处理？`
