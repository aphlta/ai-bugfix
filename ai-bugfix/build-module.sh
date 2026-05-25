#!/usr/bin/env bash
# 编译 patch 涉及的 Android 模块并 adb install
#
# 用法：
#   ./ai-bugfix/build-module.sh STSAE-11021
#   ./ai-bugfix/build-module.sh STSAE-11021 packages/apps/Bluetooth

set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

load_config() {
  local f
  for f in "$SCRIPT_DIR/config.env" "$SCRIPT_DIR/config.local.env"; do
    if [[ -f "$f" ]]; then
      # shellcheck disable=SC1090
      source "$f"
    fi
  done
}

load_config

ISSUE_KEY="${1:-}"
MODULE_PATH="${2:-${BUILD_MODULE_PATH:-}}"

if [[ -z "$ISSUE_KEY" ]]; then
  echo "用法: build-module.sh <ISSUE_KEY> [module_path]" >&2
  exit 1
fi

ANDROID_ROOT="${ANDROID_SOURCE_ROOT:-}"
CASE_DIR="$SCRIPT_DIR/cases/$ISSUE_KEY"
APPLY_RESULT="$CASE_DIR/apply-result.json"

if [[ -z "$ANDROID_ROOT" || ! -d "$ANDROID_ROOT" ]]; then
  echo "错误: ANDROID_SOURCE_ROOT 未配置或不存在" >&2
  exit 1
fi

# 从 apply-result.json 推断模块路径
if [[ -z "$MODULE_PATH" && -f "$APPLY_RESULT" ]]; then
  MODULE_PATH="$(python3 - <<'PY' "$APPLY_RESULT"
import json, sys
data = json.load(open(sys.argv[1]))
mods = data.get("modules") or []
print(mods[0] if mods else "")
PY
)"
fi

if [[ -z "$MODULE_PATH" ]]; then
  echo "错误: 无法推断模块路径，请传参或设置 BUILD_MODULE_PATH" >&2
  exit 1
fi

LUNCH_TARGET="${ANDROID_LUNCH_TARGET:-}"
JOBS="${BUILD_JOBS:-$(nproc)}"
ADB_SERIAL="${ADB_SERIAL:-}"

echo "→ 编译模块: $MODULE_PATH"
echo "  Android: $ANDROID_ROOT"
echo "  Lunch:   ${LUNCH_TARGET:-（未设置，依赖当前 shell 环境）}"

BUILD_LOG="$CASE_DIR/build.log"
{
  echo "# build log — $ISSUE_KEY"
  echo "# module: $MODULE_PATH"
  echo "# started: $(date -Iseconds)"
  echo "---"
} > "$BUILD_LOG"

set +e
(
  cd "$ANDROID_ROOT"
  # shellcheck disable=SC1091
  [[ -f build/envsetup.sh ]] && source build/envsetup.sh
  if [[ -n "$LUNCH_TARGET" ]]; then
    lunch "$LUNCH_TARGET"
  fi
  cd "$MODULE_PATH"
  mm -j"$JOBS"
) >> "$BUILD_LOG" 2>&1
BUILD_RC=$?
set -e

if [[ "$BUILD_RC" -ne 0 ]]; then
  echo "✗ 编译失败，见 $BUILD_LOG" >&2
  exit 1
fi

echo "→ 查找 APK..."
APK="$(find "$ANDROID_ROOT/out" -name '*.apk' -newer "$BUILD_LOG" 2>/dev/null | head -1)"
if [[ -z "$APK" ]]; then
  # 按模块名模糊找
  MOD_NAME="$(basename "$MODULE_PATH")"
  APK="$(find "$ANDROID_ROOT/out/target/product" -iname "*${MOD_NAME}*.apk" 2>/dev/null | head -1)"
fi

if [[ -z "$APK" ]]; then
  echo "警告: 未找到 APK，跳过 adb install（可能需整编镜像）" | tee -a "$BUILD_LOG"
  exit 0
fi

echo "→ 安装 APK: $APK"
ADB=(adb)
[[ -n "$ADB_SERIAL" ]] && ADB=(adb -s "$ADB_SERIAL")

if "${ADB[@]}" get-state >/dev/null 2>&1; then
  "${ADB[@]}" install -r "$APK" >> "$BUILD_LOG" 2>&1
  echo "✓ 已安装到设备"
else
  echo "警告: adb 设备未就绪，APK 已编译: $APK" | tee -a "$BUILD_LOG"
fi

echo "✓ 编译完成: $BUILD_LOG"
