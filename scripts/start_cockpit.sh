#!/usr/bin/env bash
# 一键启动风控分析师驾驶舱（Cockpit API + 前端）
# 用法: scripts/start_cockpit.sh [port]
# 环境变量:
#   ANALYST_LLM_PROVIDER  默认 ollama（设为 none 则完全走确定性输出）
#   RISK_AGENT_PYTHON     默认 /opt/anaconda3/envs/risk-agent/bin/python
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
PORT="${1:-8124}"
PY="${RISK_AGENT_PYTHON:-/opt/anaconda3/envs/risk-agent/bin/python}"
PROVIDER="${ANALYST_LLM_PROVIDER:-ollama}"
LOG_DIR="${ROOT}/analyst_copilot/logs"
LOG_FILE="${LOG_DIR}/uvicorn_${PORT}.log"
mkdir -p "$LOG_DIR"

# 1) provider=ollama 时确保本地 Ollama 服务可用
if [[ "$PROVIDER" == "ollama" ]]; then
  if ! curl -fsS --max-time 2 http://127.0.0.1:11434/api/tags >/dev/null 2>&1; then
    echo "[start] Ollama 未响应，尝试后台启动 ollama serve ..."
    ( nohup ollama serve >/dev/null 2>&1 </dev/null & ) || true
    for _ in $(seq 1 20); do
      curl -fsS --max-time 2 http://127.0.0.1:11434/api/tags >/dev/null 2>&1 && break
      sleep 0.5
    done
  fi
  if ! curl -fsS --max-time 2 http://127.0.0.1:11434/api/tags >/dev/null 2>&1; then
    echo "[start] 警告: Ollama 仍未就绪，驾驶舱会降级为确定性输出（不影响启动）。"
  fi
fi

# 2) 端口占用检查
if lsof -nP -iTCP:"$PORT" -sTCP:LISTEN >/dev/null 2>&1; then
  echo "[start] 端口 ${PORT} 已被占用（服务可能已在运行）: http://127.0.0.1:${PORT}/"
  exit 1
fi

# 3) 后台启动（脱离终端，日志落盘）
#    provider=ollama 时默认用本地 bge-m3 语义嵌入（检索混合召回）与 qwen2.5:14b-instruct
#    生成式作答；否则用哈希嵌入 / 确定性输出。
EXTRA_ENV=()
if [[ "$PROVIDER" == "ollama" ]]; then
  EMBED_MODEL="${RAG_EMBEDDING_MODEL:-bge-m3}"
  EXTRA_ENV+=("OLLAMA_MODEL=${OLLAMA_MODEL:-qwen2.5:14b-instruct}")
else
  EMBED_MODEL="${RAG_EMBEDDING_MODEL:-hash}"
fi
echo "[start] provider=${PROVIDER} embedding=${EMBED_MODEL} port=${PORT} log=${LOG_FILE}"
( cd "$ROOT" && ANALYST_LLM_PROVIDER="$PROVIDER" RAG_EMBEDDING_MODEL="$EMBED_MODEL" \
  nohup env "${EXTRA_ENV[@]}" "$PY" -m uvicorn analyst_copilot.cockpit.api:app \
    --host 127.0.0.1 --port "$PORT" \
    </dev/null >>"$LOG_FILE" 2>&1 & )

# 4) 等待 /api/health 就绪
for _ in $(seq 1 40); do
  if curl -fsS --max-time 2 "http://127.0.0.1:${PORT}/api/health" >/dev/null 2>&1; then
    echo "[start] 就绪: http://127.0.0.1:${PORT}/"
    exit 0
  fi
  sleep 0.5
done
echo "[start] 等待超时，请查看日志: ${LOG_FILE}"
exit 1
