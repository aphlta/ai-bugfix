#!/usr/bin/env bash
# 一键运行 Cursor Agent 分析/修复 Jira 工单
#
# 用法：
#   ./ai-bugfix/run-bugfix.sh ABC-123              # 完整流程：分析 + 补丁
#   ./ai-bugfix/run-bugfix.sh ABC-123 --analyze    # 仅分析（plan 模式，不改代码）
#   ./ai-bugfix/run-bugfix.sh ABC-123 --dry-run    # 打印将要执行的命令

set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "$SCRIPT_DIR/.." && pwd)"

# 加载可选配置
load_config() {
  local f
  for f in "$SCRIPT_DIR/config.env" "$SCRIPT_DIR/config.local.env"; do
    if [[ -f "$f" ]]; then
      # shellcheck disable=SC1090
      source "$f"
    fi
  done
}

find_agent_bin() {
  if [[ -n "${AGENT_BIN:-}" && -x "$AGENT_BIN" ]]; then
    echo "$AGENT_BIN"
    return
  fi
  if command -v agent >/dev/null 2>&1; then
    command -v agent
    return
  fi
  if [[ -x "$HOME/.local/bin/agent" ]]; then
    echo "$HOME/.local/bin/agent"
    return
  fi
  echo ""
}

usage() {
  cat <<'EOF'
用法: run-bugfix.sh <ISSUE_KEY> [选项]

使用 Cursor Agent CLI 一键分析 Jira 工单并产出补丁。

选项:
  --analyze       仅分析（plan 模式，不修改业务代码）
  --no-branch     不自动创建 git 分支
  --dry-run       只打印命令，不实际运行
  -h, --help      显示帮助

必须产物（完整模式）:
  ai-bugfix/cases/<ISSUE>/signatures/current.json
  ai-bugfix/cases/<ISSUE>/report.md
  ai-bugfix/cases/<ISSUE>/patch.diff

示例:
  ./ai-bugfix/new-case.sh PROJ-456
  # ... 填入日志和复现步骤 ...
  ./ai-bugfix/run-bugfix.sh PROJ-456
EOF
}

load_config

ISSUE_KEY=""
MODE="full"          # full | analyze
DRY_RUN=0
NO_BRANCH=0

while [[ $# -gt 0 ]]; do
  case "$1" in
    -h|--help) usage; exit 0 ;;
    --analyze) MODE="analyze"; shift ;;
    --dry-run) DRY_RUN=1; shift ;;
    --no-branch) NO_BRANCH=1; shift ;;
    -*) echo "未知选项: $1" >&2; usage; exit 1 ;;
    *)
      if [[ -z "$ISSUE_KEY" ]]; then
        ISSUE_KEY="$1"
      else
        echo "多余参数: $1" >&2; usage; exit 1
      fi
      shift
      ;;
  esac
done

if [[ -z "$ISSUE_KEY" ]]; then
  echo "错误: 请提供 ISSUE_KEY" >&2
  usage
  exit 1
fi

CASE_DIR="$SCRIPT_DIR/cases/$ISSUE_KEY"
CASE_DIR_ABS="$(cd "$CASE_DIR" && pwd)"
TASK_FILE="$CASE_DIR/task.txt"
OUTPUT_FORMAT="${OUTPUT_FORMAT:-text}"
BASE_BRANCH="${BASE_BRANCH:-main}"
AUTO_BRANCH="${AUTO_BRANCH:-1}"
SAVE_RUN_LOG="${SAVE_RUN_LOG:-1}"

# Android 源码根目录：Agent 在此搜索/改码；工单目录仍在本仓库
ANDROID_SOURCE_ROOT="${ANDROID_SOURCE_ROOT:-}"
CODE_WORKSPACE="${AGENT_WORKSPACE:-${ANDROID_SOURCE_ROOT:-$REPO_ROOT}}"

AGENT_BIN="$(find_agent_bin)"
if [[ -z "$AGENT_BIN" ]]; then
  echo "错误: 未找到 Cursor Agent CLI（agent）。" >&2
  echo "请先安装: curl https://cursor.com/install -fsS | bash" >&2
  echo "并确保 ~/.local/bin 在 PATH 中。" >&2
  exit 1
fi

if [[ ! -d "$CASE_DIR" ]]; then
  echo "错误: 工单目录不存在: $CASE_DIR" >&2
  echo "请先运行: $SCRIPT_DIR/new-case.sh $ISSUE_KEY" >&2
  exit 1
fi

if [[ ! -f "$TASK_FILE" ]]; then
  echo "错误: 任务文件不存在: $TASK_FILE" >&2
  exit 1
fi

# 检查 Agent 登录状态
if ! "$AGENT_BIN" status >/dev/null 2>&1; then
  echo "错误: Cursor Agent 未登录。请运行: agent login" >&2
  exit 1
fi

BRANCH_NAME="ai-bugfix/${ISSUE_KEY}-$(date +%Y%m%d)"
RUN_LOG="$CASE_DIR/run.log"

# 构建 Agent 命令
AGENT_ARGS=(
  -p
  --force
  --trust
  --workspace "$CODE_WORKSPACE"
  --output-format "$OUTPUT_FORMAT"
)

if [[ -n "${AGENT_MODEL:-}" ]]; then
  AGENT_ARGS+=(--model "${AGENT_MODEL:-}")
fi

if [[ "$MODE" == "analyze" ]]; then
  AGENT_ARGS+=(--plan)
fi

# 读取 task.txt 作为 prompt；注入 Android 源码路径等环境信息
PROMPT="$(cat "$TASK_FILE")"

PATH_CONTEXT="## 环境路径（必须遵守）

- Android 源码根目录（在此搜索和修改代码）: ${CODE_WORKSPACE}
- 工单目录（读写 report/signatures/patch）: ${CASE_DIR_ABS}
- 约束规则: ${SCRIPT_DIR}/AGENT_RULES.md
- SmartAnalysisSystem 根目录: ${REPO_ROOT}

说明：
- 业务代码修改限定在 Android 源码根目录及其子目录内
- 工单产物（report.md、signatures/、patch.diff）写入工单目录
- 这是 Android repo 工程；若需 git 分支请在具体子项目中操作
"

PROMPT="${PATH_CONTEXT}
${PROMPT}"
if [[ "$MODE" == "analyze" ]]; then
  PROMPT="${PROMPT}

---
【本次为仅分析模式】
- 不要修改任何业务代码文件
- 只产出 signatures/current.json 和 report.md（含签名、根因、修复建议）
- 不要生成 patch.diff，不要创建 git 分支"
fi

echo "========================================"
echo " AI Bugfix — Cursor Agent 一键运行"
echo "========================================"
echo " Issue:     $ISSUE_KEY"
echo " 模式:      $MODE"
echo " Agent:     $AGENT_BIN"
echo " 工作区:    $CODE_WORKSPACE"
if [[ -n "$ANDROID_SOURCE_ROOT" ]]; then
  echo " Android:   $ANDROID_SOURCE_ROOT"
fi
echo " 工单目录:  $CASE_DIR_ABS"
echo "========================================"

if [[ "$DRY_RUN" -eq 1 ]]; then
  echo "[dry-run] 将要执行:"
  echo "  cd $CODE_WORKSPACE"
  if [[ "$NO_BRANCH" -eq 0 && "$AUTO_BRANCH" -eq 1 && "$MODE" == "full" ]]; then
    echo "  git checkout -b $BRANCH_NAME  # 仅当 CODE_WORKSPACE 为 git 仓库时"
  fi
  printf '  %q ' "$AGENT_BIN" "${AGENT_ARGS[@]}" "$PROMPT"
  echo ""
  exit 0
fi

cd "$CODE_WORKSPACE"

# 创建 git 分支（完整模式且 CODE_WORKSPACE 是 git 仓库时；repo 根目录跳过）
if [[ "$NO_BRANCH" -eq 0 && "$AUTO_BRANCH" -eq 1 && "$MODE" == "full" ]]; then
  if [[ -d "$CODE_WORKSPACE/.repo" ]]; then
    echo "→ Android repo 工程：跳过根目录分支创建（请在具体子项目仓库中管理分支）"
  elif git -C "$CODE_WORKSPACE" rev-parse --git-dir >/dev/null 2>&1; then
    if git -C "$CODE_WORKSPACE" show-ref --verify --quiet "refs/heads/$BRANCH_NAME"; then
      echo "→ 切换到已有分支: $BRANCH_NAME"
      git -C "$CODE_WORKSPACE" checkout "$BRANCH_NAME"
    else
      echo "→ 创建分支: $BRANCH_NAME"
      git -C "$CODE_WORKSPACE" checkout -b "$BRANCH_NAME"
    fi
  else
    echo "→ 警告: CODE_WORKSPACE 不是 git 仓库，跳过分支创建"
  fi
fi

echo "→ 启动 Cursor Agent..."
echo "  提示: text 模式下 Agent 结束前可能长时间无输出（Android 大仓库常见 10~30 分钟）"
echo "  另开终端实时查看: tail -f $RUN_LOG"
echo ""

RUN_START=$(date -Iseconds)
EXIT_CODE=0

# 后台心跳：每分钟写一行，避免误以为卡死
start_heartbeat() {
  (
    while true; do
      sleep 60
      msg="[$(date '+%H:%M:%S')] Agent 仍在运行... (issue=$ISSUE_KEY)"
      echo "$msg"
      echo "$msg" >> "$RUN_LOG"
    done
  ) &
  HEARTBEAT_PID=$!
}

stop_heartbeat() {
  if [[ -n "${HEARTBEAT_PID:-}" ]]; then
    kill "$HEARTBEAT_PID" 2>/dev/null || true
    wait "$HEARTBEAT_PID" 2>/dev/null || true
  fi
}

# 可选流式输出（config: AGENT_STREAM_LOG=1）
if [[ "${AGENT_STREAM_LOG:-0}" == "1" ]]; then
  for i in "${!AGENT_ARGS[@]}"; do
    if [[ "${AGENT_ARGS[$i]}" == "--output-format" ]]; then
      AGENT_ARGS[$((i + 1))]="stream-json"
    fi
  done
  AGENT_ARGS+=(--stream-partial-output)
fi

if [[ "$SAVE_RUN_LOG" -eq 1 ]]; then
  {
    echo "# Cursor Agent run log"
    echo "# issue: $ISSUE_KEY"
    echo "# mode: $MODE"
    echo "# started: $RUN_START"
    echo "# command: $AGENT_BIN ${AGENT_ARGS[*]}"
    echo "---"
    echo ""
  } > "$RUN_LOG"

  start_heartbeat
  trap stop_heartbeat EXIT

  # 同时输出到终端和 run.log（line-buffered 尽量及时刷出）
  set +e
  stdbuf -oL -eL "$AGENT_BIN" "${AGENT_ARGS[@]}" "$PROMPT" 2>&1 | stdbuf -oL tee -a "$RUN_LOG"
  EXIT_CODE=${PIPESTATUS[0]}
  stop_heartbeat
  trap - EXIT
  set -e

  {
    echo ""
    echo "---"
    echo "# finished: $(date -Iseconds)"
    echo "# exit_code: $EXIT_CODE"
  } >> "$RUN_LOG"
else
  start_heartbeat
  trap stop_heartbeat EXIT
  set +e
  stdbuf -oL -eL "$AGENT_BIN" "${AGENT_ARGS[@]}" "$PROMPT"
  EXIT_CODE=$?
  stop_heartbeat
  trap - EXIT
  set -e
fi

echo ""

# 完整模式下：若 Agent 未生成 patch.diff，尝试从 repo diff / git diff 补全
if [[ "$MODE" == "full" && "$EXIT_CODE" -eq 0 ]]; then
  PATCH_FILE="$CASE_DIR_ABS/patch.diff"
  if [[ ! -s "$PATCH_FILE" ]]; then
    echo "→ 生成 patch.diff ..."
    if [[ -d "$CODE_WORKSPACE/.repo" ]] && command -v repo >/dev/null 2>&1; then
      (cd "$CODE_WORKSPACE" && repo diff) > "$PATCH_FILE" 2>/dev/null || true
    elif git -C "$CODE_WORKSPACE" rev-parse --git-dir >/dev/null 2>&1; then
      git -C "$CODE_WORKSPACE" diff > "$PATCH_FILE" 2>/dev/null || true
    fi
    if [[ ! -s "$PATCH_FILE" ]]; then
      echo "→ 提示: 未能自动生成 patch.diff，请在 Android 源码目录手动执行:"
      echo "    cd $CODE_WORKSPACE && repo diff > $PATCH_FILE"
    fi
  fi
fi

# 验收检查
echo "========================================"
echo " 产物验收"
echo "========================================"

check_file() {
  local path="$1"
  local label="$2"
  if [[ -s "$path" ]]; then
    echo " ✓ $label"
    return 0
  else
    echo " ✗ $label （缺失或为空: $path）"
    return 1
  fi
}

PASS=1
check_file "$CASE_DIR_ABS/signatures/current.json" "signatures/current.json" || PASS=0
check_file "$CASE_DIR_ABS/report.md" "report.md" || PASS=0

if [[ "$MODE" == "full" ]]; then
  check_file "$CASE_DIR_ABS/patch.diff" "patch.diff" || PASS=0
fi

if [[ "$SAVE_RUN_LOG" -eq 1 && -s "$RUN_LOG" ]]; then
  echo " ✓ run.log"
fi

echo "========================================"

if [[ "$EXIT_CODE" -ne 0 ]]; then
  echo "Agent 退出码: $EXIT_CODE"
  exit "$EXIT_CODE"
fi

if [[ "$PASS" -eq 0 ]]; then
  echo "警告: 部分必须产物未生成，请检查 run.log 或手动补跑。"
  exit 2
fi

# 闭环：自动将 report.md 回写到 Jira 评论
if [[ "${AUTO_JIRA_POST:-1}" == "1" ]]; then
  echo ""
  echo "→ 回写 report.md 到 Jira..."
  POST_ARGS=(post-report "$ISSUE_KEY" --mode "${JIRA_POST_MODE:-full}")
  if [[ "${JIRA_POST_ATTACH:-1}" != "1" ]]; then
    POST_ARGS+=(--no-attach)
  fi
  if ! "$SCRIPT_DIR/jira-pull.sh" "${POST_ARGS[@]}"; then
    echo "警告: Jira 回写失败，可稍后手动执行:"
    echo "  $SCRIPT_DIR/jira-pull.sh post-report $ISSUE_KEY"
  fi
fi

echo "完成！"
echo ""
echo "工单目录: $CASE_DIR_ABS"
