from datetime import datetime

from apscheduler.schedulers.blocking import BlockingScheduler

from notifications import send_notification


def create_scheduler() -> BlockingScheduler:
    scheduler = BlockingScheduler()
    scheduler.add_job(
        send_notification,
        trigger="interval",
        seconds=10,
        args=["读书提醒", "该读书啦，花一点时间读几页。"],
        id="reading-reminder",
        name="读书提醒",
        next_run_time=datetime.now(),
    )
    scheduler.add_job(
        send_notification,
        trigger="interval",
        seconds=15,
        args=["AI开发练习提醒", "该做今天的 AI 开发练习啦。"],
        id="ai-practice-reminder",
        name="AI开发练习提醒",
        next_run_time=datetime.now(),
    )
    return scheduler