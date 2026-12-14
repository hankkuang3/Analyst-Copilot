import subprocess


def _quote_applescript(value: str) -> str:
    escaped = value.replace("\\", "\\\\").replace('"', '\\"')
    return f'"{escaped}"'


def send_notification(title: str, message: str) -> None:
    script = (
        f"display notification {_quote_applescript(message)} "
        f"with title {_quote_applescript(title)}"
    )
    subprocess.run(["/usr/bin/osascript", "-e", script], check=True, timeout=10)