#!/usr/bin/env bash
# 自动化守护进程 — 定期轮询 Jira，发现新 Bug 后自动跑完整流水线
#
# 用法：
#   ./ai-bugfix/watch-daemon.sh              # 前台运行（Ctrl+C 停止）
#   ./ai-bugfix/watch-daemon.sh --once       # 只 poll 一次
#   ./ai-bugfix/watch-daemon.sh status       # 查看运行状态
#   nohup ./ai-bugfix/watch-daemon.sh &      # 后台运行

set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PIPELINE="$SCRIPT_DIR/tools/pipeline.py"
LOG_DIR="$SCRIPT_DIR/state"
LOG_FILE="$LOG_DIR/watch-daemon.log"
PID_FILE="$LOG_DIR/watch-daemon.pid"
STATE_FILE="$LOG_DIR/watcher-state.json"

# 注意：set -e 下不能用 [[ -f f ]] && source f（文件不存在会误退出）
load_config() {
  local f
  for f in "$SCRIPT_DIR/config.env" "$SCRIPT_DIR/config.local.env"; do
    if [[ -f "$f" ]]; then
      # shellcheck disable=SC1090
      source "$f"
    fi
  done
}

usage() {
  cat <<EOF
用法: watch-daemon.sh [选项|命令]

命令:
  (无)        前台守护运行，每 WATCH_INTERVAL_SEC 秒轮询 Jira
  --once      只 poll 一次后退出
  status      查看是否在运行、最近日志、已处理 Issue
  --help      显示帮助

查看运行情况:
  ./ai-bugfix/watch-daemon.sh status
  tail -f ai-bugfix/state/watch-daemon.log
  cat ai-bugfix/state/watcher-state.json

后台运行:
  nohup ./ai-bugfix/watch-daemon.sh >> ai-bugfix/state/watch-daemon.log 2>&1 &
  echo \$! > ai-bugfix/state/watch-daemon.pid

配置: ai-bugfix/config.env
  WATCH_JQL            Jira 查询
  WATCH_INTERVAL_SEC   轮询间隔（默认 300）
EOF
}

log() {
  mkdir -p "$LOG_DIR"
  echo "[$(date '+%Y-%m-%d %H:%M:%S')] $*" | tee -a "$LOG_FILE"
}

cmd_status() {
  mkdir -p "$LOG_DIR"
  echo "=== AI Bugfix Watch Daemon 状态 ==="
  echo ""

  if [[ -f "$PID_FILE" ]]; then
    local pid
    pid="$(cat "$PID_FILE")"
    if kill -0 "$pid" 2>/dev/null; then
      echo "状态:   运行中"
      echo "PID:    $pid"
      ps -p "$pid" -o pid,etime,cmd --no-headers 2>/dev/null || true
    else
      echo "状态:   未运行（PID 文件过期: $pid）"
    fi
  else
    echo "状态:   未运行（无 PID 文件）"
  fi

  echo ""
  echo "配置 JQL: ${WATCH_JQL:-未配置}"
  echo "轮询间隔: ${WATCH_INTERVAL_SEC:-300}s"
  echo "日志文件: $LOG_FILE"
  echo ""

  if [[ -f "$STATE_FILE" ]]; then
    echo "--- watcher-state.json（最近处理）---"
    python3 - <<PY 2>/dev/null || cat "$STATE_FILE"
import json
from pathlib import Path
p = Path("$STATE_FILE")
d = json.loads(p.read_text())
print("last_poll:", d.get("last_poll", "—"))
issues = d.get("issues") or {}
if not issues:
    print("issues: （空）")
else:
    for k, v in list(issues.items())[-5:]:
        print(f"  {k}: {v.get('status','?')}  {v.get('summary','')[:50]}")
PY
    echo ""
  fi

  if [[ -f "$LOG_FILE" ]]; then
    echo "--- 最近 15 行日志 ---"
    tail -15 "$LOG_FILE"
  else
    echo "（尚无日志，请先运行 watch-daemon.sh）"
  fi
}

check_adb() {
  if [[ "${AUTO_ADB_TEST:-1}" != "1" ]]; then
    return 0
  fi
  local adb_args=()
  [[ -n "${ADB_SERIAL:-}" ]] && adb_args=(-s "$ADB_SERIAL")
  if adb "${adb_args[@]}" get-state >/dev/null 2>&1; then
    log "adb 设备就绪: $(adb "${adb_args[@]}" shell getprop ro.product.model 2>/dev/null || echo unknown)"
    return 0
  fi
  log "警告: adb 设备未连接，测试步骤可能失败"
  return 0
}

run_poll() {
  log "开始 Jira 轮询..."
  set +e
  python3 "$PIPELINE" poll --once 2>&1 | tee -a "$LOG_FILE"
  local rc=${PIPESTATUS[0]}
  set -e
  if [[ "$rc" -eq 0 ]]; then
    log "轮询完成 (exit=0)"
  else
    log "轮询出错 exit=$rc（详见上方日志）"
  fi
  return 0
}

# --- 主流程 ---
load_config

INTERVAL="${WATCH_INTERVAL_SEC:-300}"
MODE="daemon"

for arg in "$@"; do
  case "$arg" in
    --once) MODE="once" ;;
    status) MODE="status" ;;
    -h|--help) usage; exit 0 ;;
  esac
done

if [[ "$MODE" == "status" ]]; then
  cmd_status
  exit 0
fi

mkdir -p "$LOG_DIR"
export PATH="$HOME/.local/bin:$PATH"

echo $$ > "$PID_FILE"
log "watch-daemon 启动 (PID=$$, mode=$MODE, interval=${INTERVAL}s)"
log "JQL: ${WATCH_JQL:-未配置}"
log "日志: tail -f $LOG_FILE"
check_adb

if [[ "$MODE" == "once" ]]; then
  run_poll
  log "watch-daemon --once 结束"
  exit 0
fi

echo ""
echo ">>> watch-daemon 前台运行中，每 ${INTERVAL}s 轮询一次"
echo ">>> 另开终端查看: tail -f $LOG_FILE"
echo ">>> 或: ./ai-bugfix/watch-daemon.sh status"
echo ">>> Ctrl+C 停止"
echo ""

while true; do
  run_poll
  log "下次轮询: ${INTERVAL}s 后 ($(date '+%H:%M:%S'))"
  sleep "$INTERVAL"
done
