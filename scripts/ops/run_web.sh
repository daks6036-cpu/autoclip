#!/usr/bin/env bash
# AutoClip Web 部署入口（队列拓扑：Redis + Celery worker）。
#
# 单进程部署请用 scripts/ops/serve_all.py：一个进程同时跑 API、前端和任务，不需要 Redis/worker。
# 这个脚本是「队列模式」的启动器：一个监听端口同时提供 API 和构建好的前端（与 Dockerfile 的 CMD 一致）。
#
#   ./scripts/ops/run_web.sh            # 监听 0.0.0.0:8000
#   PORT=8080 ./scripts/ops/run_web.sh  # 换端口
#
# 前置条件：
#   1) .venv 已装 requirements.txt（见 DEPLOY.md）
#   2) frontend/dist 已构建（cd frontend && npm ci && npm run build）
#   3) Redis 在跑，且 Celery worker 已启动（否则项目会停在 pending）
#      —— 不想跑这两个就用 serve_all.py 的单进程模式
set -euo pipefail

ROOT="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/../.." && pwd)"
cd "$ROOT"

PORT="${PORT:-8000}"
HOST="${HOST:-0.0.0.0}"
PYTHON="${PYTHON:-$ROOT/.venv/bin/python}"

if [[ ! -x "$PYTHON" ]]; then
  echo "找不到 $PYTHON；先创建虚拟环境并安装 requirements.txt" >&2
  exit 1
fi
if [[ ! -f "$ROOT/frontend/dist/index.html" ]]; then
  echo "frontend/dist 不存在：先执行 (cd frontend && npm ci && npm run build)" >&2
  exit 1
fi

# Linux 下异步 DNS / 多进程 worker 更稳；Windows 不支持 uvloop，由 uvicorn 自己忽略。
export REDIS_URL="${REDIS_URL:-redis://127.0.0.1:6379/0}"
export DATABASE_URL="${DATABASE_URL:-sqlite:///./data/autoclip.db}"
export AUTOCLIP_DATA_DIR="${AUTOCLIP_DATA_DIR:-$ROOT/data}"
export ENVIRONMENT="${ENVIRONMENT:-production}"
export DEBUG="${DEBUG:-false}"
# 反代/预览域名每次都变时，用它放行来源（支持 https://*.example.com 通配）。
export AUTOCLIP_ALLOWED_ORIGINS="${AUTOCLIP_ALLOWED_ORIGINS:-}"

mkdir -p "$AUTOCLIP_DATA_DIR"/{projects,uploads,temp,output,logs}

exec "$PYTHON" -m uvicorn backend.main:app \
  --host "$HOST" --port "$PORT" \
  --proxy-headers --forwarded-allow-ips '*'
