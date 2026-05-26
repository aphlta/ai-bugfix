# AI Bugfix Agent 约束规则（PoC 最小版）

> 本文件定义 Cursor Agent / OpenHands 等 AI Agent 在本仓库执行 bugfix 任务时必须遵守的边界。
> 违反任一条规则视为任务失败，应停止改码并更新 report.md 说明原因。

## 1. 读写范围

**允许读写：**
- Android 源码树：`ANDROID_SOURCE_ROOT` 及其子目录（默认 `/ssdhome/maoweiming/wtwd/android`）
- 当前工单目录：`ai-bugfix/cases/<ISSUE_KEY>/` 及其子目录（可用绝对路径）

**禁止读写：**
- 其他 `ai-bugfix/cases/<OTHER_ISSUE>/` 目录
- 与本 issue 无关的日志、附件、临时文件
- 未在 issue.json / steps.md / logs/ 中引用的外部路径

## 2. 工作流程（强制顺序）

1. **阅读工单包**：issue.json、steps.md、logs/、key_snippet.txt（若存在）
2. **提取签名**：从日志中识别崩溃/ANR/异常的关键 stack trace，写入 signatures/
3. **定位根因**：在代码库中搜索相关模块，给出证据链（日志行 ↔ 代码位置）
4. **提出方案**：在 report.md 中写清根因假设与修复思路，**未写完分析前禁止改代码**
5. **最小补丁**：仅做能修复该 issue 的最小改动
6. **输出产物**：report.md、patch.diff、signatures/current.json

## 3. 改动规模限制

| 约束项 | 上限 |
|--------|------|
| 每轮修改文件数 | ≤ 3 |
| 每轮 diff 行数 | ≤ 200（含增删） |
| 单次任务总文件数 | ≤ 5（多轮累计） |

超出上限时：停止改码，在 report.md 说明原因，等待人工确认后再继续。

## 4. 必须输出的产物

任务结束时，`ai-bugfix/cases/<ISSUE_KEY>/` 下必须存在：

```
report.md                  # 分析报告：签名、根因、方案、验证建议（纯文本，非 Markdown）
patch.diff                 # 相对当前分支的 unified diff
signatures/current.json    # 结构化签名（见 cases/_template/signatures/current.json 示例）
```

### report.md 格式（Jira 友好纯文本）

- **禁止 Markdown**：不要用 `#`/`##` 标题、`|表格|`、`` ` `` 行内码、`` ``` `` 代码块
- **章节标题**：用 `【摘要】`、`【根因分析】` 等，参照 `cases/_template/report.md`
- **日志摘录**：每行前加 4 空格缩进，直接列出原文
- **adb 命令**：在【验证步骤】中单独成行，以 `adb ` 开头

### Jira 测试步骤 → test-adb.sh

- Jira 描述中请使用 `【测试步骤】` 章节；pull 时会提取到 `test-steps.txt`
- Agent 必须生成 `test-adb.sh`，供 `test_runner.py` 在编译安装后执行并抓 logcat
- 纯 UI 描述（无 adb 命令）必须由 Agent 转换为可执行 adb 脚本

## 5. 禁止事项

- **禁止大重构**：不得借机重命名、搬目录、改架构
- **禁止无关改动**：不得顺手修其他 bug、改格式、升依赖
- **禁止 silent fix**：每个改动必须在 report.md 中有对应说明
- **构建系统 / third_party**：除非日志中有明确证据指向，否则不得修改
  - CMakeLists.txt / BUILD / Makefile / gradle 等
  - third_party/、vendor/、external/ 目录

## 6. Git 分支策略

- 每次任务在**新分支**上操作，命名：`ai-bugfix/<ISSUE_KEY>-<YYYYMMDD>`
- 失败可直接 `git checkout` 回滚，不得 force push
- patch.diff 必须对应当前分支相对 base 分支（通常是 main/master）的 diff

## 7. 日志分析优先级

若存在 `key_snippet.txt`：
- **优先**围绕该片段提取签名和定位代码
- 不要在海量 logcat 中分散注意力
- 全量日志仅作交叉验证

## 8. 验收自检清单

任务提交前自检：

- [ ] signatures/current.json 格式合法且与日志一致
- [ ] report.md 包含：摘要、签名、根因、改动说明、验证步骤
- [ ] patch.diff 可 `git apply` 且改动 ≤ 约束上限
- [ ] 未修改禁止范围外的文件
- [ ] 当前在正确的 ai-bugfix 分支上
