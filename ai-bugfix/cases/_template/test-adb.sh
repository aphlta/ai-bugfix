#!/usr/bin/env bash
# test-adb.sh — 根据 Jira「测试步骤」生成的 ADB 场景复现脚本
#
# 由 Cursor Agent 在分析阶段生成（读取 test-steps.txt / issue.json）。
# test_runner.py 会在补丁安装后执行本脚本，并后台抓取 logcat。
#
# 环境变量（由 test_runner 注入）：
#   ADB_SERIAL  设备 serial（可选）
#   ADB         adb 命令前缀，默认 adb

set -euo pipefail

ADB="${ADB:-adb}"
[[ -n "${ADB_SERIAL:-}" ]] && ADB="adb -s ${ADB_SERIAL}"

# --- 在下方编写场景步骤，每步之间 sleep 等待 UI 响应 ---

# 示例：回到桌面
# ${ADB} shell input keyevent 3
# sleep 2

# 示例：启动 Activity
# ${ADB} shell am start -W -n com.example.app/.MainActivity
# sleep 5

# 示例：点击（需根据分辨率调整坐标，或用 uiautomator）
# ${ADB} shell input tap 540 960
# sleep 2

echo "test-adb.sh: 请由 Agent 根据 Jira 测试步骤填写具体命令"
