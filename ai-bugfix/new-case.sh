#!/usr/bin/env bash
# 从模板创建新工单目录，并替换 Issue Key
#
# 用法：
#   ./ai-bugfix/new-case.sh ABC-123
#   ./ai-bugfix/new-case.sh ABC-123 --from-jira   # 从 Jira 拉取并填充

set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "$SCRIPT_DIR/.." && pwd)"
TEMPLATE_DIR="$SCRIPT_DIR/cases/_template"
JIRA_PULL="$SCRIPT_DIR/jira-pull.sh"

usage() {
  cat <<'EOF'
用法: new-case.sh <ISSUE_KEY> [选项]

从 _template 复制并创建 ai-bugfix/cases/<ISSUE_KEY>/ 工单包。

选项:
  --from-jira   从 Jira 拉取 Issue 信息与日志附件（需先 jira-pull.sh login）
  --force       与 --from-jira 联用：覆盖已存在的工单目录
  -h, --help    显示帮助

手动模式 — 创建后请填入：
  - issue.json / steps.md
  - logs/after.logcat.txt（Jira 附件）
  - key_snippet.txt（强烈建议）

然后运行：
  ./ai-bugfix/run-bugfix.sh <ISSUE_KEY>
EOF
}

ISSUE_KEY=""
FROM_JIRA=0
FORCE=0

for arg in "$@"; do
  case "$arg" in
    -h|--help) usage; exit 0 ;;
    --from-jira) FROM_JIRA=1 ;;
    --force) FORCE=1 ;;
    -*) echo "未知选项: $arg" >&2; usage; exit 1 ;;
    *)
      if [[ -z "$ISSUE_KEY" ]]; then
        ISSUE_KEY="$arg"
      else
        echo "多余参数: $arg" >&2; usage; exit 1
      fi
      ;;
  esac
done

if [[ -z "$ISSUE_KEY" ]]; then
  echo "错误: 请提供 ISSUE_KEY，例如 ABC-123" >&2
  usage
  exit 1
fi

# Jira Issue Key 基本格式校验
if [[ ! "$ISSUE_KEY" =~ ^[A-Z][A-Z0-9]+-[0-9]+$ ]]; then
  echo "警告: '$ISSUE_KEY' 不符合常见 Jira Key 格式（如 ABC-123），继续..." >&2
fi

if [[ "$FROM_JIRA" -eq 1 ]]; then
  if [[ ! -x "$JIRA_PULL" ]]; then
    echo "错误: 找不到 Jira 拉取脚本: $JIRA_PULL" >&2
    exit 1
  fi
  PULL_ARGS=("$ISSUE_KEY")
  if [[ "$FORCE" -eq 1 ]]; then
    PULL_ARGS+=(--force)
  fi
  exec "$JIRA_PULL" pull "${PULL_ARGS[@]}"
fi

CASE_DIR="$SCRIPT_DIR/cases/$ISSUE_KEY"
if [[ -e "$CASE_DIR" ]]; then
  echo "错误: 目录已存在: $CASE_DIR" >&2
  echo "提示: 使用 --from-jira --force 从 Jira 重新拉取" >&2
  exit 1
fi

if [[ ! -d "$TEMPLATE_DIR" ]]; then
  echo "错误: 模板目录不存在: $TEMPLATE_DIR" >&2
  exit 1
fi

cp -r "$TEMPLATE_DIR" "$CASE_DIR"

# 将模板占位符 ABC-123 替换为实际 Issue Key
replace_in_file() {
  local file="$1"
  if [[ -f "$file" ]]; then
    sed -i "s/ABC-123/${ISSUE_KEY}/g" "$file"
  fi
}

replace_in_file "$CASE_DIR/issue.json"
replace_in_file "$CASE_DIR/task.txt"
replace_in_file "$CASE_DIR/report.md"
replace_in_file "$CASE_DIR/signatures/current.json"
replace_in_file "$CASE_DIR/logs/00_manifest.json"

echo "✓ 已创建工单目录: $CASE_DIR"
echo ""
echo "下一步："
echo "  1. 编辑 issue.json、steps.md"
echo "  2. 放入 logs/after.logcat.txt"
echo "  3. 填写 key_snippet.txt（推荐）"
echo "  4. 运行: $SCRIPT_DIR/run-bugfix.sh $ISSUE_KEY"
