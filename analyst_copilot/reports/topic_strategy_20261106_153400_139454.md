# 风控分析报告：策略回测评估：评估准入规则 score >= 620 的通过率和坏账表现 人工补充：M1 定义：模拟观察期间 M1 逾期账户数除以该期间观察账户数。

【本结论由AI生成，仅供分析师参考，必须人工复核，不可直接上线】

> 数据说明：本报告仅使用代码生成的虚构模拟观察数据；不是生产数据、策略建议或最终风控决策。

## 任务拆解
1. 使用模拟数据集执行只读聚合查询。
2. 计算本任务相关指标并检查结果。
3. 检索现有 RAG 知识库作为口径参考，输出溯源。

## 分析摘要与待验证猜想
分析计划：使用固定模拟准入规则汇总通过率和通过客群 M1 表现。；计算通过客群的模拟回收率并核对 SQL 结果。；检索相关口径，整理分析结论与人工复核事项。

模拟准入规则 `score >= 620` 共通过 709/900 条观察记录，通过率 78.8%；通过群体的 M1 观测率 9.0%，模拟坏账回收率 37.1%。

复核边界：以下结果均为模拟数据上的描述性分析，不判定最终根因，不生成可直接上线的策略或最终风控决策。

人工补充/确认：用户提供的口径说明（待人工复核）：M1 定义：模拟观察期间 M1 逾期账户数除以该期间观察账户数。

## 指标结果与计算参数
准入规则：score >= 620（仅用于模拟评估，不是上线建议）。
通过率：规则通过的模拟观察记录数 / 全部模拟观察记录数。
坏账表现：通过群体 m1_bad=1 的观察记录率。
回收率：通过群体 recovered_amount / bad_debt_amount。
计算结果：通过 709/900，M1=0.090268，回收率=0.371325。
- 总体通过率：78.78%
- 通过群体 M1 观测率：9.03%
- 通过群体模拟回收率：37.13%
- 评估图：`reports/plots/strategy_performance.png`

## 知识库引用来源
- 分析师补充口径 — analyst-confirmed-input (vuser-provided)
  原文片段：M1 用户提供的指标口径（待人工复核）：M1 定义：模拟观察期间 M1 逾期账户数除以该期间观察账户数。

## 执行的只读 SQL
```sql
SELECT period, COUNT(*) AS applicant_count, SUM(CASE WHEN score >= 620 THEN 1 ELSE 0 END) AS passed_accounts, AVG(CASE WHEN score >= 620 THEN m1_bad::DOUBLE ELSE NULL END) AS m1_bad_rate, SUM(CASE WHEN score >= 620 THEN bad_debt_amount ELSE 0 END) AS bad_debt_amount, SUM(CASE WHEN score >= 620 THEN recovered_amount ELSE 0 END) AS recovered_amount FROM account_performance GROUP BY period ORDER BY period
```
```sql
SELECT COUNT(*) AS applicant_count, SUM(CASE WHEN score >= 620 THEN 1 ELSE 0 END) AS passed_accounts FROM account_performance
```
```sql
SELECT SUM(CASE WHEN score >= 620 THEN 1 ELSE 0 END)::DOUBLE / COUNT(*) AS pass_rate, AVG(CASE WHEN score >= 620 THEN m1_bad::DOUBLE ELSE NULL END) AS m1_bad_rate, SUM(CASE WHEN score >= 620 THEN bad_debt_amount ELSE 0 END) AS bad_debt_amount, SUM(CASE WHEN score >= 620 THEN recovered_amount ELSE 0 END) AS recovered_amount FROM account_performance
```

## 结果校验
- 模拟数据记录数：3 个聚合结果行。
- SQL 执行器只接受单条 SELECT，且数据源限定为内存模拟表 `account_performance`。
- 输出为分析猜想，不代表因果关系，不构成策略上线建议或最终风控决定。

【本结论由AI生成，仅供分析师参考，必须人工复核，不可直接上线】
