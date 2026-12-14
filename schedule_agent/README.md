# 定时提醒 Demo

启动后会立即各弹出一次通知，之后读书提醒每 10 秒、AI 开发练习提醒每 15 秒弹出一次。测试完成后按 `Ctrl+C` 停止。

```bash
cd /Users/hankkuang/Code/risk-agent/schedule_agent
conda activate risk-agent
python main.py
```

通知由 macOS `osascript` 发出。如果没有弹窗，请检查系统设置中的通知权限和专注模式。