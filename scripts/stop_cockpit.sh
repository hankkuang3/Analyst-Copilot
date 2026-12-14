#!/usr/bin/env bash
# 停止风控分析师驾驶舱（按监听端口）
# 用法: scripts/stop_cockpit.sh [port]
set -euo pipefail

PORT="${1:-8124}"

PIDS="$(lsof -nP -tiTCP:"$PORT" -sTCP:LISTEN 2>/dev/null || true)"
if [[ -z "$PIDS" ]]; then
  echo "[stop] 端口 ${PORT} 没有监听进程。"
  exit 0
fi

echo "[stop] 停止 PID: ${PIDS}"
# shellcheck disable=SC2086
kill $PIDS 2>/dev/null || true
sleep 1

PIDS_LEFT="$(lsof -nP -tiTCP:"$PORT" -sTCP:LISTEN 2>/dev/null || true)"
if [[ -n "$PIDS_LEFT" ]]; then
  echo "[stop] 仍未退出，强制结束: ${PIDS_LEFT}"
  # shellcheck disable=SC2086
  kill -9 $PIDS_LEFT 2>/dev/null || true
fi

echo "[stop] 已停止端口 ${PORT} 上的进程。"
