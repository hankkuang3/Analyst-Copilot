# 风控指标测试

测试使用固定的极简模拟样本，人工推导 KS、PSI、分数迁移矩阵、M1 坏账率和模拟回收率的预期值。样本仅用于测试，不包含真实账户或企业数据。

在项目根目录运行指定的全部指标测试：

```bash
pytest tests/ -v
```

`pyproject.toml` 已将项目根目录加入 pytest 的 Python 搜索路径，因此不需要手动设置 `PYTHONPATH`。

若要运行仓库中全部 pytest 测试并输出 `risk_metrics.py` 的覆盖率：

```bash
pytest -q --cov=analyst_copilot.tools.risk_metrics --cov-report=term-missing
```

覆盖率报告会列出 `risk_metrics.py` 尚未覆盖的代码行。若当前环境没有 pytest 或 pytest-cov，请在已有 `risk-agent` 环境中安装：`python -m pip install pytest pytest-cov`；不需要创建 Conda 环境。
