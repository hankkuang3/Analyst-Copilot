# 演示样例

所有输入、数据和报告都基于虚构的模拟风控场景。运行脚本会先将仓库内的 Markdown 文档导入已有的 `rag_knowledge/chroma_db/`，不会创建第二套向量库；随后通过统一 Orchestrator 和 HITL 流程生成三份报告。

从项目根目录执行：

```bash
conda activate risk-agent
python -m demo.run_demo
```

脚本内置的样例输入：

| 场景 | 输入 | HITL 补充 |
|---|---|---|
| 贷中异动专题 | `case1`（M1 坏账抬升分析） | M1 模拟定义 |
| 准入规则回测 | `case2`（通过率和坏账表现） | M1 模拟定义；演示规则阈值为 620 |
| 监控异动 | 使用模拟数据监控近期 M1 指标异动 | M1 模拟定义 |

生成的样例输出：

- [M1 贷中异动专题报告](./outputs/m1_topic_report.md)
- [准入规则回测报告](./outputs/strategy_backtest_report.md)
- [M1 监控异动简报](./outputs/monitor_report.md)

每次运行会用当前代码结果覆盖上述样例报告。报告始终附带 AI 免责声明；所有数值仅为虚构示例，不构成策略建议或最终风控决策。
