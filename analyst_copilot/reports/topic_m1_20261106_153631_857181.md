# 风控分析报告：贷中异动分析：帮我分析近期 M1 坏账抬升的可能原因 人工补充：M1 定义：模拟观察期间 M1 逾期账户数除以该期间观察账户数。

【本结论由AI生成，仅供分析师参考，必须人工复核，不可直接上线】

> 数据说明：本报告仅使用代码生成的虚构模拟观察数据；不是生产数据、策略建议或最终风控决策。

## 任务拆解
1. 使用模拟数据集执行只读聚合查询。
2. 计算本任务相关指标并检查结果。
3. 检索现有 RAG 知识库作为口径参考，输出溯源。

## 分析摘要与待验证猜想
分析计划：比较模拟月度 M1 率及近期客群表现。；计算 score 分布 PSI、KS、分数段迁移和模拟回收率。；检索相关口径，整理待验证猜想与人工复核事项。

模拟数据中 M1 坏账率从 2026-09 的 9.0% 变化至 2026-11 的 14.0%。分数分布 PSI=0.1719，近期分数对 M1 标签的 KS=0.1262。近期分群中 travel 的观测 M1 率最高（25.0%），可作为待核查的分层方向。

分数分布变化、分群构成或模拟标签随机波动可能与近期 M1 变化相关；这些仅是待验证猜想，聚合结果不能证明因果。

复核边界：以下结果均为模拟数据上的描述性分析，不判定最终根因，不生成可直接上线的策略或最终风控决策。

人工补充/确认：用户提供的口径说明（待人工复核）：M1 定义：模拟观察期间 M1 逾期账户数除以该期间观察账户数。

## 指标结果与计算参数
M1 定义：模拟字段 m1_bad=1 的账户数 / 当期全部模拟账户数。
PSI：基期为最早月份，比较期为最近月份；基期分位数分箱 bins=10，epsilon=1e-6。
KS：最近月份，以 m1_bad 为二元标签、score 为分数。
迁移矩阵：同一合成 account_id 的最早月份与最近月份 score_band 转移计数。
回收率：最近月份 recovered_amount / bad_debt_amount = 0.3570。
- PSI（bins=10, epsilon=1e-6）：0.171886
- KS（近期 score vs m1_bad）：0.126246
- 近期回收率：35.70%
- score_band 迁移矩阵（最早月份 -> 最近月份计数）：`{'high': {'high': 65, 'low': 0, 'mid': 44}, 'low': {'high': 0, 'low': 27, 'mid': 4}, 'mid': {'high': 6, 'low': 28, 'mid': 126}}`
- 趋势图：`reports/plots/m1_trend.png`

## 知识库引用来源
- 分析师补充口径 — analyst-confirmed-input (vuser-provided)
  原文片段：M1 用户提供的指标口径（待人工复核）：M1 定义：模拟观察期间 M1 逾期账户数除以该期间观察账户数。

## 执行的只读 SQL
```sql
SELECT period, COUNT(*) AS account_count, SUM(m1_bad) AS m1_bad_accounts, AVG(m1_bad::DOUBLE) AS m1_bad_rate FROM account_performance GROUP BY period ORDER BY period
```
```sql
SELECT segment, COUNT(*) AS account_count, SUM(m1_bad) AS m1_bad_accounts, AVG(m1_bad::DOUBLE) AS m1_bad_rate FROM account_performance WHERE period = (SELECT MAX(period) FROM account_performance) GROUP BY segment ORDER BY segment
```
```sql
SELECT period, score, m1_bad FROM account_performance WHERE period IN ((SELECT MIN(period) FROM account_performance), (SELECT MAX(period) FROM account_performance)) ORDER BY period
```
```sql
SELECT account_id, period, score_band FROM account_performance WHERE period IN ((SELECT MIN(period) FROM account_performance), (SELECT MAX(period) FROM account_performance)) ORDER BY account_id, period
```
```sql
SELECT SUM(recovered_amount) AS recovered_amount, SUM(bad_debt_amount) AS bad_debt_amount FROM account_performance WHERE period = (SELECT MAX(period) FROM account_performance)
```

## 结果校验
- 模拟数据记录数：3 个聚合结果行。
- SQL 执行器只接受单条 SELECT，且数据源限定为内存模拟表 `account_performance`。
- 输出为分析猜想，不代表因果关系，不构成策略上线建议或最终风控决定。

【本结论由AI生成，仅供分析师参考，必须人工复核，不可直接上线】
