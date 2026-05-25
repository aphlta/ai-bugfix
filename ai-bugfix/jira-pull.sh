#!/usr/bin/env bash
# Jira 工单拉取 — 登录、测试、下载 Issue 与日志附件
#
# 用法：
#   ./ai-bugfix/jira-pull.sh login          # 首次配置 Jira 凭证
#   ./ai-bugfix/jira-pull.sh test           # 测试连接
#   ./ai-bugfix/jira-pull.sh show ABC-123   # 查看 Issue 摘要
#   ./ai-bugfix/jira-pull.sh pull ABC-123   # 拉取并填充 ai-bugfix/cases/ABC-123/

set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
JIRA_TOOL="$SCRIPT_DIR/tools/jira_pull.py"

# 可选：从 config.local.env 读取 JIRA_CREDENTIALS 覆盖默认路径
if [[ -f "$SCRIPT_DIR/config.local.env" ]]; then
  # shellcheck disable=SC1090
  source "$SCRIPT_DIR/config.local.env"
fi

CREDENTIALS="${JIRA_CREDENTIALS:-$HOME/.config/ai-bugfix/jira.json}"

usage() {
  cat <<'EOF'
用法: jira-pull.sh <command> [args]

命令:
  login              交互式登录 Jira（保存 API Token）
  test               测试 Jira 连接
  show <ISSUE_KEY>   查看 Issue 摘要与附件列表
  pull <ISSUE_KEY>   拉取 Issue，下载日志，填充工单包
  post-report <KEY>  将 report.md 回写到 Jira 评论（可带附件）

post-report 选项:
  --mode full|summary   回写全文或仅摘要（默认 full）
  --no-attach           不上传 patch.diff / signatures
  --force               重复回写

示例:
  ./ai-bugfix/jira-pull.sh post-report STSAE-11021
  ./ai-bugfix/jira-pull.sh post-report YLIAN-192 --mode summary
EOF
}

if [[ ! -f "$JIRA_TOOL" ]]; then
  echo "错误: 找不到 $JIRA_TOOL" >&2
  exit 1
fi

if [[ $# -lt 1 ]]; then
  usage
  exit 1
fi

CMD="$1"
shift

case "$CMD" in
  -h|--help)
    usage
    exit 0
    ;;
  login|test|show|pull|search|post-report)
    exec python3 "$JIRA_TOOL" --credentials "$CREDENTIALS" "$CMD" "$@"
    ;;
  *)
    echo "未知命令: $CMD" >&2
    usage
    exit 1
    ;;
esac
