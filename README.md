# SmartAnalysisSystem

AI Bugfix 自动化分析系统（Jira → Cursor Agent → report/patch → 编译/测试 → Jira 回写）。

## 目录

| 路径 | 说明 |
|------|------|
| `ai-bugfix/` | 主程序：流水线、守护进程、看板、Jira 工具 |
| `.cursor/rules/` | Cursor Agent 约束规则 |

快速开始见 [ai-bugfix/README.md](ai-bugfix/README.md)。

## 新环境部署

```bash
# 1. 克隆仓库
git clone ssh://<user>@gerrit.senarytech.com:29418/senary-sdk/TOOL/senary-tool/SmartAnalysisSystem
cd SmartAnalysisSystem

# 2. 配置（复制示例并按本机路径修改）
cp ai-bugfix/config.env.example ai-bugfix/config.local.env
# 编辑 ANDROID_SOURCE_ROOT、ANDROID_LUNCH_TARGET 等

# 3. Jira 登录（凭证存 ~/.config/ai-bugfix/jira.json，不入库）
./ai-bugfix/jira-pull.sh login

# 4. Cursor Agent
agent login

# 5. 启动
./ai-bugfix/watch-daemon.sh          # 自动轮询
./ai-bugfix/dashboard.sh             # Web 看板 :8765
```

## 提交到 Gerrit

```bash
git add .
git commit -m "Add AI Bugfix PoC pipeline"
git push origin HEAD:refs/for/master
```

（分支名 `master`/`main` 以 Gerrit 项目默认分支为准。）
