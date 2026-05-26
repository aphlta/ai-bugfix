# AI Bugfix PoC — Cursor CLI 一键分析

基于 Cursor Agent CLI 的 Jira 工单自动分析 + 最小补丁产出流程。

## 前置条件

- 已安装 Cursor Agent CLI：`curl https://cursor.com/install -fsS | bash`
- 已登录：`agent login`（或设置 `CURSOR_API_KEY`）
- 确保 `~/.local/bin` 在 PATH 中

验证：

```bash
agent --version
agent status
```

## 快速开始

### 方式 A：从 Jira 一键拉取（推荐）

```bash
# 1. 首次配置 Jira 登录（交互式，凭证存 ~/.config/ai-bugfix/jira.json）
./ai-bugfix/jira-pull.sh login

# 2. 测试连接
./ai-bugfix/jira-pull.sh test

# 3. 拉取 Issue + 日志附件 → 自动填充工单包
./ai-bugfix/jira-pull.sh pull ABC-123
# 或
./ai-bugfix/new-case.sh ABC-123 --from-jira

# 4. 一键分析
./ai-bugfix/run-bugfix.sh ABC-123
```

Jira Cloud 需使用 [API Token](https://id.atlassian.com/manage-profile/security/api-tokens)（邮箱 + Token，不是登录密码）。

### 方式 B：手动创建工单

```bash
# 1. 创建工单目录
./ai-bugfix/new-case.sh ABC-123
```

### 2. 填入 Jira 资料（手动模式）

编辑 `ai-bugfix/cases/ABC-123/`：

| 文件 | 说明 |
|------|------|
| `issue.json` | 工单摘要、描述、附件列表 |
| `steps.md` | 复现步骤 |
| `logs/after.logcat.txt` | 从 Jira 下载的 logcat |
| `key_snippet.txt` | **强烈建议**：最关键崩溃/ANR 片段 |

### 3. 一键运行

```bash
# 完整流程：分析 + 定位 + 最小补丁
./ai-bugfix/run-bugfix.sh ABC-123

# 仅分析（不改代码，适合先看报告）
./ai-bugfix/run-bugfix.sh ABC-123 --analyze
```

## 必须产物

运行成功后，`ai-bugfix/cases/ABC-123/` 下应有：

```
signatures/current.json   # 结构化崩溃/ANR 签名
report.md                 # 分析报告（纯文本，非 Markdown，便于 Jira 阅读）
patch.diff                # 代码补丁（完整模式）
run.log                   # Agent 运行日志
```

`report.md` 使用 `【摘要】`、`【根因分析】` 等纯文本章节标题，**禁止** `#` 标题、Markdown 表格和 `` ``` `` 代码块。模板见 `cases/_template/report.md`。

## 回写 Jira（自动）

分析成功后 `run-bugfix.sh` / `run-pipeline.sh` 会**自动**将 `report.md` 提交为 Jira 评论，并上传 `patch.diff`、`signatures/current.json` 附件。

```bash
# 手动回写
./ai-bugfix/jira-pull.sh post-report STSAE-11021

# 仅回写摘要章节
./ai-bugfix/jira-pull.sh post-report STSAE-11021 --mode summary

# 重复回写（默认同一 Issue 只发一次，记录于 cases/<KEY>/jira-post.json）
./ai-bugfix/jira-pull.sh post-report STSAE-11021 --force
```

配置（`config.env`）：

```bash
AUTO_JIRA_POST=1        # 0=关闭自动回写
JIRA_POST_MODE=full     # full | summary
JIRA_POST_ATTACH=1      # 是否上传 patch/signatures 附件
```

## Jira 拉取工具

| 命令 | 说明 |
|------|------|
| `./ai-bugfix/jira-pull.sh login` | 交互式保存 Jira URL + API Token |
| `./ai-bugfix/jira-pull.sh test` | 测试连接 |
| `./ai-bugfix/jira-pull.sh show ABC-123` | 查看 Issue 摘要与附件列表 |
| `./ai-bugfix/jira-pull.sh pull ABC-123` | 下载 Issue + 附件，填充 `cases/ABC-123/` |

`pull` 会自动：
- 生成 `issue.json`、`steps.md`
- 下载所有 Jira 附件到 `logs/`
- 识别主 logcat 并复制为 `after.logcat.txt`
- 尝试从 logcat 提取 `key_snippet.txt`（崩溃/ANR 关键段）

凭证默认保存在 `~/.config/ai-bugfix/jira.json`（权限 600，不入 git）。

## 配置

可选配置文件（复制 `config.env` → `config.local.env`）：

```bash
# Android 源码根目录（Agent 工作区）
ANDROID_SOURCE_ROOT=/ssdhome/maoweiming/wtwd/android

# AGENT_MODEL=sonnet-4
BASE_BRANCH=main
AUTO_BRANCH=0   # repo 工程建议关闭根目录自动分支
SAVE_RUN_LOG=1
```

### Android 源码目录

| 路径 | 用途 |
|------|------|
| `/ssdhome/maoweiming/wtwd/android` | Agent 工作区，搜索和修改代码 |
| `SmartAnalysisSystem/ai-bugfix/cases/` | 工单、日志、report、patch 产物 |

repo 工程生成补丁：`cd android && repo diff > <工单目录>/patch.diff`

## 全自动流水线（Jira 轮询 → 分析 → 补丁 → 编译 → ADB 测试）

### 架构

```
watch-daemon.sh（每 N 分钟）
  └─ JQL 搜索新 Bug
       └─ run-pipeline.sh
            1. jira-pull      拉取 Issue + 日志
            2. run-bugfix     Cursor Agent 分析 + patch.diff
            3. apply_patch    git apply 到 Android 子仓库
            4. build-module   mm 编译 + adb install
            5. adb_test       logcat 监控，验证崩溃签名不再出现
```

### 首次配置

1. **Jira 凭证**（已完成可跳过）：`./ai-bugfix/jira-pull.sh login`

2. **配置 JQL**（`config.env` 或 `config.local.env`）：
   ```bash
   # 建议加 label 限定自动处理的 Bug，避免扫全部 Open Issue
   WATCH_JQL='labels = ai-bugfix-auto ORDER BY created DESC'
   WATCH_INTERVAL_SEC=300
   ```

3. **连接开发板**：
   ```bash
   adb devices
   # 多设备时设置 ADB_SERIAL=xxxx
   ```

4. **编译环境**（需要自动编译时）：
   ```bash
   # 在 config.local.env 中设置你们产品的 lunch target
   ANDROID_LUNCH_TARGET=your_product-userdebug
   ```

### 启动守护进程

```bash
# 前台运行（调试）
./ai-bugfix/watch-daemon.sh

# 只 poll 一次
./ai-bugfix/watch-daemon.sh --once

# 后台运行
nohup ./ai-bugfix/watch-daemon.sh >> ai-bugfix/state/watch-daemon.log 2>&1 &

# 或使用 systemd（见 ai-bugfix/systemd/ai-bugfix-watcher.service.example）
```

### 分析看板（Web）

直观查看：**正在分析哪些 Bug**、**今天/历史完成了哪些**、**简要结论**。

```bash
# 启动看板（默认 http://127.0.0.1:8765/）
./ai-bugfix/dashboard.sh

# 指定端口 / 后台运行
./ai-bugfix/dashboard.sh --port 9000
nohup ./ai-bugfix/dashboard.sh >> ai-bugfix/state/dashboard.log 2>&1 &
```

页面每 15 秒自动刷新；数据来自 `cases/`、`state/watcher-state.json` 及运行中的 Agent 进程。

看板顶部 **「立即检查 Jira」** 按钮可手动触发一次轮询（等同 `watch-daemon.sh --once`），无需等待 5 分钟间隔。

### 手动跑单个 Issue 全流程

```bash
./ai-bugfix/run-pipeline.sh STSAE-11021

# 从某步续跑（例如已有 patch，只测 adb）
./ai-bugfix/run-pipeline.sh STSAE-11021 --from test
```

### 流水线产物

```
ai-bugfix/cases/<KEY>/
  pipeline.json      # 各步骤状态
  apply-result.json  # 补丁应用结果
  test-result.json   # ADB 测试结果
  logs/test_logcat.txt
ai-bugfix/state/
  watcher-state.json # 已处理 Issue 记录
```

### ADB 测试说明（Jira 测试步骤驱动）

**Jira 描述格式（推荐）：**
```
【测试步骤】
1、进入设置->WiFi->关闭再开启
2、点击已保存热点

【结果】
无法连接

【预期】
自动连接成功
```

**流水线：**
1. `jira-pull` 自动提取【测试步骤】→ `test-steps.txt` + `issue.json`
2. Agent 分析时生成 `test-adb.sh`（把 UI 操作转成 adb 命令）
3. 编译安装后 `test_runner.py` 执行：
   - 后台抓取 logcat → `logs/test_logcat.txt`
   - 运行 `test-adb.sh` 或内嵌 adb 命令
   - 步骤后再监控 N 秒（`ADB_TEST_DURATION`）
   - 检查 `signatures/current.json` 中的崩溃签名是否复现

**手动测试：**
```bash
python3 ai-bugfix/tools/test_runner.py STSAE-11021 --dry-run   # 预览计划
python3 ai-bugfix/tools/test_runner.py STSAE-11021             # 执行
```

**加载优先级：** `test-adb.sh` > `test-plan.json` > `test-steps.txt` 内 adb 命令 > report【验证步骤】

## 命令参考

```bash
# 预览将要执行的命令（不实际运行）
./ai-bugfix/run-bugfix.sh ABC-123 --dry-run

# 不自动创建 git 分支
./ai-bugfix/run-bugfix.sh ABC-123 --no-branch
```

## 约束规则

Agent 必须遵守 `ai-bugfix/AGENT_RULES.md`，Cursor 会通过 `.cursor/rules/ai-bugfix.mdc` 自动加载。

## 故障排查

| 问题 | 处理 |
|------|------|
| `未找到 agent` | `export PATH="$HOME/.local/bin:$PATH"` |
| `未登录` | `agent login` |
| 产物缺失 | 查看 `cases/<KEY>/run.log`，或先用 `--analyze` |
| Jira 401/403 | Server/DC 的 PAT 需 Bearer 认证；重新 `login` 选选项 2 |
| 无 logcat 附件 | 手动放入 `logs/after.logcat.txt` |
| Agent 改太多文件 | 在 task.txt 中强调「≤3 文件、≤200 行」 |
