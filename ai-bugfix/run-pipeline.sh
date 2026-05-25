#!/usr/bin/env bash
# 单个 Issue 全流程：Jira 拉取 → AI 分析 → 打补丁 → 编译 → ADB 测试
#
# 用法：
#   ./ai-bugfix/run-pipeline.sh STSAE-11021
#   ./ai-bugfix/run-pipeline.sh STSAE-11021 --from apply

set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
export PATH="$HOME/.local/bin:$PATH"

ISSUE="${1:-}"
FROM_STEP="pull"
shift || true

while [[ $# -gt 0 ]]; do
  case "$1" in
    --from) FROM_STEP="$2"; shift 2 ;;
    -h|--help)
      echo "用法: run-pipeline.sh <ISSUE_KEY> [--from pull|analyze|apply|build|test]"
      exit 0
      ;;
    *) echo "未知参数: $1" >&2; exit 1 ;;
  esac
done

if [[ -z "$ISSUE" ]]; then
  echo "用法: run-pipeline.sh <ISSUE_KEY>" >&2
  exit 1
fi

exec python3 "$SCRIPT_DIR/tools/pipeline.py" run "$ISSUE" --from "$FROM_STEP"
