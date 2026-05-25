#!/usr/bin/env python3
"""
自动化流水线编排 — Jira 拉取 → AI 分析 → 补丁 → 编译 → ADB 测试。

用法：
  python3 pipeline.py STSAE-11021              # 跑单个 Issue 全流程
  python3 pipeline.py STSAE-11021 --from analyze # 从某步开始
  python3 watcher.py poll                      # 轮询 Jira 新 Bug
  python3 watcher.py poll --once                 # 只 poll 一次
"""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional

SCRIPT_DIR = Path(__file__).resolve().parent
AI_BUGFIX_DIR = SCRIPT_DIR.parent
CASES_DIR = AI_BUGFIX_DIR / "cases"
STATE_DIR = AI_BUGFIX_DIR / "state"
STATE_FILE = STATE_DIR / "watcher-state.json"


def load_config() -> Dict[str, str]:
    cfg: Dict[str, str] = {}
    for name in ("config.env", "config.local.env"):
        path = AI_BUGFIX_DIR / name
        if not path.exists():
            continue
        for line in path.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            k, v = line.split("=", 1)
            cfg[k.strip()] = v.strip().strip('"').strip("'")
    return cfg


def load_state() -> Dict[str, Any]:
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    if STATE_FILE.exists():
        return json.loads(STATE_FILE.read_text(encoding="utf-8"))
    return {"issues": {}, "last_poll": None}


def save_state(state: Dict[str, Any]) -> None:
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    STATE_FILE.write_text(
        json.dumps(state, indent=2, ensure_ascii=False) + "\n",
        encoding="utf-8",
    )


def run_cmd(cmd: List[str], cwd: Optional[Path] = None) -> int:
    print(f"\n→ {' '.join(cmd)}")
    env = os.environ.copy()
    env["PATH"] = f"{Path.home()}/.local/bin:{env.get('PATH', '')}"
    r = subprocess.run(cmd, cwd=str(cwd) if cwd else None, env=env)
    return r.returncode


def update_pipeline_status(case_dir: Path, step: str, status: str, detail: str = "") -> None:
    path = case_dir / "pipeline.json"
    data: Dict[str, Any] = {}
    if path.exists():
        data = json.loads(path.read_text(encoding="utf-8"))
    data.setdefault("steps", {})[step] = {
        "status": status,
        "at": datetime.now(timezone.utc).isoformat(),
        "detail": detail,
    }
    data["updated_at"] = datetime.now(timezone.utc).isoformat()
    path.write_text(json.dumps(data, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")


def _is_report_complete(case_dir: Path) -> bool:
    """report.md 已有实质内容（非模板占位）。"""
    report = case_dir / "report.md"
    if not report.is_file():
        return False
    text = report.read_text(encoding="utf-8", errors="replace")
    return "待填写" not in text and len(text.strip()) > 300


def _is_patch_actionable(case_dir: Path) -> bool:
    """patch.diff 含真实 git diff，可 apply。"""
    patch = case_dir / "patch.diff"
    if not patch.is_file() or patch.stat().st_size == 0:
        return False
    return "diff --git" in patch.read_text(encoding="utf-8", errors="replace")


def _should_process_issue(
    key: str,
    issues: Dict[str, Any],
    case_dir: Path,
    reprocess: bool,
) -> bool:
    rec = issues.get(key, {})
    status = rec.get("status", "")

    if status == "completed" and not reprocess:
        return False
    # 分析+回写已完成：不再每轮重复 force 重跑（此前会阻塞队列里其他 Issue）
    if _is_report_complete(case_dir) and not reprocess:
        return False
    if status == "in_progress":
        return False
    return True


def _issue_sort_key(item: Dict[str, Any], state: Dict[str, Any]) -> tuple:
    """优先处理：从未处理的 > 失败未完成的 > 其余。"""
    key = (item.get("key") or "").upper()
    case_dir = CASES_DIR / key
    if _is_report_complete(case_dir):
        return (2, key)
    if key not in state.get("issues", {}):
        return (0, key)
    if state["issues"][key].get("status") == "failed":
        return (1, key)
    return (0, key)


def run_pipeline(issue_key: str, start_from: str, cfg: Dict[str, str]) -> int:
    issue_key = issue_key.upper()
    case_dir = CASES_DIR / issue_key
    # 勿在此 mkdir：空目录会导致 jira pull 跳过模板复制（缺 task.txt）

    steps = ["pull", "analyze", "apply", "build", "test"]
    if start_from not in steps:
        print(f"错误: --from 必须是 {steps} 之一", file=sys.stderr)
        return 1
    start_idx = steps.index(start_from)

    pipeline_log = case_dir / "pipeline.log"
    case_dir.mkdir(parents=True, exist_ok=True)
    with pipeline_log.open("a", encoding="utf-8") as log:
        log.write(f"\n=== pipeline {issue_key} from={start_from} {datetime.now(timezone.utc).isoformat()} ===\n")

    def do_step(name: str, cmd: List[str], cwd: Optional[Path] = None) -> bool:
        update_pipeline_status(case_dir, name, "running")
        rc = run_cmd(cmd, cwd=cwd)
        if rc != 0:
            update_pipeline_status(case_dir, name, "failed", f"exit={rc}")
            return False
        update_pipeline_status(case_dir, name, "ok")
        return True

    # 1. Jira 拉取（禁止自动 --force，避免每轮覆盖已有分析成果）
    if start_idx <= 0:
        cmd = [str(AI_BUGFIX_DIR / "jira-pull.sh"), "pull", issue_key]
        if not do_step("pull", cmd):
            return 1

    # 2. AI 分析 + 补丁
    if start_idx <= 1:
        if not do_step("analyze", [str(AI_BUGFIX_DIR / "run-bugfix.sh"), issue_key]):
            return 1
        patch_file = case_dir / "patch.diff"
        if not patch_file.exists():
            update_pipeline_status(case_dir, "analyze", "failed", "patch.diff 缺失")
            print("错误: patch.diff 未生成", file=sys.stderr)
            return 1
        # 允许「说明性空 patch」（无源码可改时 Agent 仍会写 report）
        if patch_file.stat().st_size == 0 and not _is_report_complete(case_dir):
            update_pipeline_status(case_dir, "analyze", "failed", "patch.diff 为空")
            print("错误: patch.diff 为空且 report 未完成", file=sys.stderr)
            return 1

    # 3. 应用补丁（无 diff --git 的说明性 patch 跳过）
    if start_idx <= 2:
        if _is_patch_actionable(case_dir):
            if not do_step(
                "apply",
                ["python3", str(SCRIPT_DIR / "apply_patch.py"), issue_key],
            ):
                if cfg.get("APPLY_REQUIRED", "0") != "1":
                    update_pipeline_status(case_dir, "apply", "skipped", "apply 失败但 APPLY_REQUIRED=0")
                else:
                    return 1
        else:
            update_pipeline_status(case_dir, "apply", "skipped", "无代码 patch（说明性 patch.diff）")

    # 4. 编译 + 安装
    if start_idx <= 3 and cfg.get("AUTO_BUILD", "1") == "1":
        if not do_step("build", [str(AI_BUGFIX_DIR / "build-module.sh"), issue_key]):
            if cfg.get("BUILD_REQUIRED", "0") != "1":
                update_pipeline_status(case_dir, "build", "skipped", "编译失败但 BUILD_REQUIRED=0")
                print("→ 编译失败，继续 ADB 测试（BUILD_REQUIRED=0）")
            else:
                return 1
    else:
        update_pipeline_status(case_dir, "build", "skipped", "AUTO_BUILD=0")

    # 5. ADB 测试
    if start_idx <= 4 and cfg.get("AUTO_ADB_TEST", "1") == "1":
        if not do_step("test", ["python3", str(SCRIPT_DIR / "adb_test.py"), issue_key]):
            return 1
    else:
        update_pipeline_status(case_dir, "test", "skipped", "AUTO_ADB_TEST=0")

    # 6. Jira 回写（若 analyze 阶段未回写或需 force，run-bugfix 已默认回写）
    # 流水线末尾确保回写（run-bugfix 可能已写过，post-report 会自动跳过）
    if cfg.get("AUTO_JIRA_POST", "1") == "1":
        post_cmd = [
            str(AI_BUGFIX_DIR / "jira-pull.sh"),
            "post-report", issue_key,
            "--mode", cfg.get("JIRA_POST_MODE", "full"),
        ]
        if cfg.get("JIRA_POST_ATTACH", "1") != "1":
            post_cmd.append("--no-attach")
        do_step("jira_post", post_cmd)

    print(f"\n✓ 流水线完成: {issue_key}")
    return 0


def cmd_pipeline(args: argparse.Namespace) -> int:
    cfg = load_config()
    return run_pipeline(args.issue_key, args.from_step, cfg)


def cmd_poll(args: argparse.Namespace) -> int:
    cfg = load_config()
    jql = args.jql or cfg.get("WATCH_JQL", "")
    if not jql:
        print("错误: 请配置 WATCH_JQL 或传 --jql", file=sys.stderr)
        return 1

    max_per = int(cfg.get("WATCH_MAX_PER_CYCLE", "1"))
    cred = str(Path.home() / ".config/ai-bugfix/jira.json")
    if cfg.get("JIRA_CREDENTIALS"):
        cred = cfg["JIRA_CREDENTIALS"]

    # 调用 jira search 获取 JSON
    proc = subprocess.run(
        [
            "python3",
            str(SCRIPT_DIR / "jira_pull.py"),
            "--credentials", cred,
            "search", jql,
            "--max-results", str(max_per * 5),
            "--json",
        ],
        capture_output=True,
        text=True,
    )
    if proc.returncode != 0:
        print(proc.stderr or proc.stdout, file=sys.stderr)
        return 1

    result = json.loads(proc.stdout)
    issues = result.get("issues") or []
    issues.sort(key=lambda it: _issue_sort_key(it, load_state()))

    state = load_state()
    state["last_poll"] = datetime.now(timezone.utc).isoformat()
    processed = 0
    skipped = 0

    for item in issues:
        if processed >= max_per:
            break
        key = (item.get("key") or "").upper()
        if not key:
            continue

        case_dir = CASES_DIR / key

        if not _should_process_issue(key, state.get("issues", {}), case_dir, args.reprocess):
            # 分析已完成但未标记 completed 的，自动补标记
            if _is_report_complete(case_dir) and state.get("issues", {}).get(key, {}).get("status") != "completed":
                state.setdefault("issues", {})[key] = {
                    **state.get("issues", {}).get(key, {}),
                    "status": "completed",
                    "summary": (item.get("fields") or {}).get("summary", ""),
                    "finished_at": datetime.now(timezone.utc).isoformat(),
                    "note": "auto-marked: report complete",
                }
                save_state(state)
                print(f"→ 跳过 {key}（分析已完成，已标记 completed）")
            skipped += 1
            continue

        print(f"\n{'='*50}")
        print(f"发现待处理 Bug: {key}")
        fields = item.get("fields") or {}
        print(f"  {fields.get('summary', '')}")

        state.setdefault("issues", {})[key] = {
            "status": "in_progress",
            "summary": fields.get("summary", ""),
            "started_at": datetime.now(timezone.utc).isoformat(),
        }
        save_state(state)

        rc = run_pipeline(key, "pull", cfg)
        if rc == 0:
            state["issues"][key].update({
                "status": "completed",
                "finished_at": datetime.now(timezone.utc).isoformat(),
            })
        else:
            state["issues"][key].update({
                "status": "failed",
                "finished_at": datetime.now(timezone.utc).isoformat(),
                "exit_code": rc,
            })
        save_state(state)
        processed += 1

    if processed == 0:
        print(f"✓ 无新 Bug 需处理（JQL: {jql}，跳过 {skipped} 条已完成/进行中）")
    else:
        print(f"\n✓ 本轮处理 {processed} 个 Issue")
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description="AI Bugfix 自动化流水线")
    sub = parser.add_subparsers(dest="command", required=True)

    p_pipe = sub.add_parser("run", help="运行单个 Issue 全流程")
    p_pipe.add_argument("issue_key")
    p_pipe.add_argument(
        "--from", dest="from_step", default="pull",
        choices=["pull", "analyze", "apply", "build", "test"],
    )
    p_pipe.set_defaults(func=cmd_pipeline)

    p_poll = sub.add_parser("poll", help="轮询 Jira 并处理新 Bug")
    p_poll.add_argument("--jql", default="")
    p_poll.add_argument("--force", action="store_true", help="包括 in_progress 的 Issue")
    p_poll.add_argument("--reprocess", action="store_true", help="重新处理 completed")
    p_poll.add_argument("--once", action="store_true", help="兼容参数（poll 本身只执行一轮）")
    p_poll.set_defaults(func=cmd_poll)

    args = parser.parse_args()
    return args.func(args)


if __name__ == "__main__":
    sys.exit(main())
