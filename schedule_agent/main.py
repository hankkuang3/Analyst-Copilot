import logging

from reminders import create_scheduler


def main() -> None:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(message)s",
    )
    scheduler = create_scheduler()
    print("提醒程序已启动：读书每 10 秒，AI 开发练习每 15 秒。按 Ctrl+C 停止。")
    try:
        scheduler.start()
    except KeyboardInterrupt:
        scheduler.shutdown(wait=False)
        print("提醒程序已停止。")


if __name__ == "__main__":
    main()