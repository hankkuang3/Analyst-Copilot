# 项目留档与重启恢复指南（2026-12-14）

> 用途：重启电脑 / 隔一段时间回来 / 换 agent 会话后，按本文档即可恢复到「可继续优化」的状态。
> 配套文档：[`docs/cockpit_handoff.md`](cockpit_handoff.md)（续作交接全文）、[`roadmap.md`](../roadmap.md)（路线图）。

## 1. 一句话状态

- 测试基线：**`287 passed, 47 subtests passed`**（`python -m pytest -q`）；`node --check dashboard/app.js` 通过。
- 功能状态：阶段 1–5 全部完成 + 总览补强 + 可选 LLM 接入。
- 本轮增量：**`ollama` provider 正式接入（Path B）** —— 无需 API Key，本地模型即可驱动对话填槽与报告 AI 摘要。
- 版本控制：本仓库已 `git init`（`main` 分支），远端 `origin` → GitHub 私有仓库（SSH）。

## 2. 环境

| 项 | 值 |
|---|---|
| 项目根 | `/Users/hankkuang/Code/risk-agent` |
| Python 解释器 | `/opt/anaconda3/envs/risk-agent/bin/python`（Python 3.12，已装依赖） |
| Conda 环境 | `risk-agent`（无需重建） |
| 本地模型服务 | Ollama，`http://127.0.0.1:11434` |
| 已安装模型 | `qwen2.5-coder:14b-instruct-q4_K_M`（默认）、`qwen2.5-coder:7b`、`deepseek-r1:7b`、`qwen2.5:7b` |

## 3. 重启后三步恢复

```bash
# ① 进入项目并激活环境
cd /Users/hankkuang/Code/risk-agent
conda activate risk-agent

# ② 启动驾驶舱（默认 provider=ollama；脚本会自动拉起 ollama serve 并等待 /api/health）
scripts/start_cockpit.sh 8124
# 浏览器打开 http://127.0.0.1:8124/

# ③ 验证基线
python -m pytest -q          # 期望: 287 passed, 47 subtests passed
```

停止：`scripts/stop_cockpit.sh 8124`

> 想回到完全确定性输出（不调用模型）：`ANALYST_LLM_PROVIDER=none scripts/start_cockpit.sh 8124`
> 换端口：`scripts/start_cockpit.sh 8123`（首参即端口）。
> 不用脚本的等价手动命令：
> ```bash
> ANALYST_LLM_PROVIDER=ollama python -m uvicorn analyst_copilot.cockpit.api:app --host 127.0.0.1 --port 8124
> ```

## 4. 本地模型（Ollama）注意事项

- 默认模型 tag 必须是 **`qwen2.5-coder:14b-instruct-q4_K_M`**；裸 tag `qwen2.5-coder:14b` 在本机会 404。
- 14B 模型首次冷加载较慢（可能看起来像超时）；预热后推理约 0.6s（本机 100% GPU）。
- 仅当 `ANALYST_LLM_PROVIDER=ollama` 时才会调用模型；未配置 provider 时全链路确定性。
- 可覆盖项：`OLLAMA_MODEL=<tag>`、`OLLAMA_BASE_URL=http://127.0.0.1:11434/v1/chat/completions`（key 用占位符 `ollama`）。

## 5. 本轮成果摘要（2026-12-14）

- **Path B：`ollama` provider 接入**
  - `config.py`：`_PROVIDERS` 增加 `ollama`；无 Key 分支；默认 `OLLAMA_MODEL=qwen2.5-coder:14b-instruct-q4_K_M`；`OLLAMA_BASE_URL=...`；占位 key `ollama`。
  - 前端：provider 徽标显示「本地 Ollama」；CLI 提示同步。
  - 测试：`analyst_copilot/tests/test_cockpit_llm.py` 增至 **23** 例（新增 3 配置/元信息 + 2 回归）。
- **Bug 修复（本轮）**
  1. `_UNSAFE_NARRATIVE` 对强制免责声明 `不可直接上线` 的误报。
  2. `SlotExtraction` 的 `thresholds`/`filters` 不接受 `null`（曾导致静默回退正则）。
  3. `_llm_evidence` 对 rate 值改用 `_evidence_number` 格式化。
  4. 当确实注入 AI 摘要时，把过时 caveat `未调用外部模型` 改写为 `规则模板与AI摘要共同生成`。
- **文档同步**：`README.md`、`docs/cockpit_handoff.md`、`docs/ai_techniques.md`、`roadmap.md`。
- **端到端验证**（端口 8124，仅设 `ANALYST_LLM_PROVIDER=ollama`）：`/api/chat` → `slot_source=llm`、`ai_summary=true`、Markdown 含 `## AI 摘要与待验证猜想` 与更新后的 caveat。

## 6. 测试与校验命令

| 用途 | 命令 |
|---|---|
| 全量测试 | `python -m pytest -q` |
| 仅 LLM 相关 | `python -m pytest -q analyst_copilot/tests/test_cockpit_llm.py` |
| 前端语法检查 | `node --check dashboard/app.js` |
| 健康检查 | `curl -fsS http://127.0.0.1:8124/api/health` |

## 7. 已知坑（务必看）

- 全量测试必须用 `python -m pytest`（直接跑 `pytest` 在本机可能出现作业控制挂起）。
- 本机 `python` 若不是 conda 环境会缺 `fastapi`/`duckdb`；务必用 `/opt/anaconda3/envs/risk-agent/bin/python` 或先 `conda activate risk-agent`。
- **写测试/冒烟脚本时必须设置** `COCKPIT_REPORT_DIR` 与 `COCKPIT_AUDIT_PATH`，否则会污染仓库的 `analyst_copilot/reports/` 与 `analyst_copilot/logs/`。
- 之前 `logs/cockpit_audit.jsonl` 曾出现空/未写入，排查时别只依赖它。
- 向量库 `rag_knowledge/chroma_db/` 已随仓库留档；如需重建：`python -m rag_knowledge ingest`。

## 8. 后续可优化方向

- 见 [`roadmap.md`](../roadmap.md)「三、统一实施路线」与 [`docs/cockpit_handoff.md`](cockpit_handoff.md) 末尾「后续可扩展点」。
- 可考虑：更多 LLM provider（保持 key-free 分支约定）、模型切换 UI、AI 摘要评估用例、快照/备份自动化。

## 9. 留档清单（2026-12-14）

| 产物 | 位置 | 说明 |
|---|---|---|
| Git 远端 | `git@github.com:hankkuang3/Analyst-Copilot.git`（`main`，私有） | 代码 / 文档 / 测试 / 配置 / 知识库 / 脚本 / 审计日志 / 驾驶舱报告；首次提交 `1f63e08` |
| 离线快照 | `/Users/hankkuang/Code/risk-agent-20261214.tar.gz` | 完整工作树（含 `analyst_copilot/logs/`、`analyst_copilot/reports/cockpit/`、`.git`），已排除缓存 / `.venv` / `.backup` |
| 恢复指南 | `docs/archive_20261214_recovery.md`（本文） | 重启后按「第 3 节」恢复 |

> 说明：运行期审计 JSONL 与驾驶舱生成报告（`analyst_copilot/logs/*.jsonl`、`analyst_copilot/reports/cockpit/`）已纳入 git 留档；仅运行期 `uvicorn_*.log` 由根目录 `.gitignore` 的 `*.log` 规则忽略。

