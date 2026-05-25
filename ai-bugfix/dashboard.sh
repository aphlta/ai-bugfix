#!/usr/bin/env bash
# AI Bugfix 看板 — 启动 Web 可视化服务
#
# 用法:
#   ./ai-bugfix/dashboard.sh              # 前台运行，默认端口 8765
#   ./ai-bugfix/dashboard.sh --port 9000
#   nohup ./ai-bugfix/dashboard.sh &      # 后台运行

set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PORT=8765

for arg in "$@"; do
  case "$arg" in
    --port=*) PORT="${arg#*=}" ;;
    --port) shift; PORT="${1:-8765}" ;;
    -h|--help)
      cat <<EOF
用法: dashboard.sh [--port PORT]

默认: http://127.0.0.1:8765/

API:  /api/status
EOF
      exit 0
      ;;
  esac
done

# 可选本地配置
if [[ -f "$SCRIPT_DIR/config.local.env" ]]; then
  # shellcheck disable=SC1091
  source "$SCRIPT_DIR/config.local.env"
fi
PORT="${DASHBOARD_PORT:-$PORT}"

exec python3 "$SCRIPT_DIR/tools/dashboard.py" --host 0.0.0.0 --port "$PORT"
