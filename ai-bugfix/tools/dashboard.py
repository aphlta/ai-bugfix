#!/usr/bin/env python3
"""
AI Bugfix 看板 — 聚合 cases/ 与守护进程状态，提供 Web 可视化。

用法:
  python3 ai-bugfix/tools/dashboard.py
  python3 ai-bugfix/tools/dashboard.py --port 8765
"""

from __future__ import annotations

import argparse
import json
import re
import subprocess
import sys
import threading
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Dict, List, Optional
from urllib.parse import urlparse

# Python 3.8 无 zoneinfo，固定东八区
LOCAL_TZ = timezone(timedelta(hours=8))

SCRIPT_DIR = Path(__file__).resolve().parent
AI_BUGFIX_DIR = SCRIPT_DIR.parent
CASES_DIR = AI_BUGFIX_DIR / "cases"
STATE_DIR = AI_BUGFIX_DIR / "state"
DASHBOARD_DIR = AI_BUGFIX_DIR / "dashboard"
PID_FILE = STATE_DIR / "watch-daemon.pid"
WATCHER_STATE = STATE_DIR / "watcher-state.json"

# 测试/模板目录，不在看板展示
SKIP_CASES = {"_template", "ABC-123", "TEST-001"}

POLL_LOCK = STATE_DIR / "manual-poll.json"
POLL_LOG = STATE_DIR / "manual-poll.log"
PIPELINE_PY = SCRIPT_DIR / "pipeline.py"
REPO_ROOT = AI_BUGFIX_DIR.parent


def load_json(path: Path) -> Optional[Dict[str, Any]]:
    if not path.is_file():
        return None
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, OSError):
        return None


def is_agent_running(issue_key: str) -> bool:
    """检测 Cursor Agent 是否正在分析该 Issue。"""
    try:
        proc = subprocess.run(
            ["pgrep", "-f", f"run-bugfix.sh {issue_key.upper()}"],
            capture_output=True,
            text=True,
        )
        return proc.returncode == 0
    except OSError:
        return False


def is_report_complete(case_dir: Path) -> bool:
    report = case_dir / "report.md"
    if not report.is_file():
        return False
    text = report.read_text(encoding="utf-8", errors="replace")
    return "待填写" not in text and len(text.strip()) > 300


def extract_summary(report_text: str, max_len: int = 220) -> str:
    """从 report 提取摘要（兼容纯文本【摘要】与旧版 Markdown ## 摘要）。"""
    patterns = [
        re.compile(r"^【(摘要|Summary)】\s*$([\s\S]*?)(?=^【|\Z)", re.MULTILINE | re.IGNORECASE),
        re.compile(r"^##\s*(摘要|Summary)\s*$([\s\S]*?)(?=^##\s|\Z)", re.MULTILINE | re.IGNORECASE),
    ]
    for pat in patterns:
        m = pat.search(report_text)
        if m:
            text = m.group(2).strip()
            text = re.sub(r"^>\s*", "", text, flags=re.MULTILINE)
            text = re.sub(r"\n{3,}", "\n\n", text)
            if text and "待填写" not in text:
                return text[:max_len] + ("…" if len(text) > max_len else "")
    # fallback：跳过标题取首段
    lines = []
    for line in report_text.splitlines():
        s = line.strip()
        if not s or s.startswith("#") or s.startswith("=") or s.startswith("-"):
            continue
        if s.startswith(">") or s.startswith("【") or s.startswith("|"):
            continue
        if "待填写" in s:
            continue
        lines.append(s)
        if len(" ".join(lines)) > 80:
            break
    text = " ".join(lines).strip()
    if not text:
        return ""
    return text[:max_len] + ("…" if len(text) > max_len else "")


def parse_iso(ts: Optional[str]) -> Optional[datetime]:
    if not ts:
        return None
    try:
        dt = datetime.fromisoformat(ts.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt
    except ValueError:
        return None


def to_local(dt: Optional[datetime]) -> Optional[datetime]:
    if dt is None:
        return None
    return dt.astimezone(LOCAL_TZ)


def format_dt(dt: Optional[datetime]) -> str:
    if dt is None:
        return "—"
    return dt.strftime("%Y-%m-%d %H:%M")


def date_label(dt: Optional[datetime], today: datetime.date) -> str:
    if dt is None:
        return "未知日期"
    d = dt.date()
    if d == today:
        return "今天"
    if (today - d).days == 1:
        return "昨天"
    return d.strftime("%Y-%m-%d")


def get_daemon_status() -> Dict[str, Any]:
    info: Dict[str, Any] = {
        "running": False,
        "pid": None,
        "uptime_hint": None,
    }
    if PID_FILE.is_file():
        try:
            pid = int(PID_FILE.read_text().strip())
            info["pid"] = pid
            proc = subprocess.run(
                ["kill", "-0", str(pid)],
                capture_output=True,
            )
            info["running"] = proc.returncode == 0
            if info["running"]:
                ps = subprocess.run(
                    ["ps", "-p", str(pid), "-o", "etime=", "--no-headers"],
                    capture_output=True,
                    text=True,
                )
                if ps.stdout.strip():
                    info["uptime_hint"] = ps.stdout.strip()
        except (ValueError, OSError):
            pass

    watcher = load_json(WATCHER_STATE) or {}
    info["last_poll"] = watcher.get("last_poll")
    info["last_poll_local"] = format_dt(
        to_local(parse_iso(watcher.get("last_poll")))
    )
    return info


def get_current_pipeline_step(case_dir: Path) -> Optional[str]:
    pipe = load_json(case_dir / "pipeline.json")
    if not pipe:
        return None
    steps = pipe.get("steps") or {}
    for name in ("pull", "analyze", "apply", "build", "test", "jira_post"):
        st = steps.get(name, {})
        if st.get("status") == "running":
            return name
    # 最近一步
    last = None
    last_at = ""
    for name, st in steps.items():
        if st.get("at", "") > last_at:
            last_at = st.get("at", "")
            last = name
    if last:
        status = steps[last].get("status", "")
        return f"{last} ({status})"
    return None


def resolve_status(
    key: str,
    case_dir: Path,
    watcher_rec: Dict[str, Any],
) -> str:
    """综合判断 Issue 当前状态。"""
    if is_agent_running(key):
        return "analyzing"

    run_log = case_dir / "run.log"
    if run_log.is_file():
        text = run_log.read_text(encoding="utf-8", errors="replace")
        if "# started:" in text and "# finished:" not in text and "Agent 仍在运行" in text[-2000:]:
            # run.log 有心跳但可能 agent 已退出 — 以 pgrep 为准，此处仅作辅助
            pass

    watcher_st = watcher_rec.get("status", "")
    if watcher_st == "in_progress":
        return "analyzing"

    pipe = load_json(case_dir / "pipeline.json") or {}
    steps = pipe.get("steps") or {}
    analyze = steps.get("analyze", {})
    if analyze.get("status") == "running":
        return "analyzing"

    if is_report_complete(case_dir):
        jira = load_json(case_dir / "jira-post.json")
        if jira and jira.get("comment_id"):
            return "completed"
        if watcher_st == "completed":
            return "completed"
        return "done_no_jira"

    if watcher_st == "failed" or analyze.get("status") == "failed":
        return "failed"

    if case_dir.is_dir() and (case_dir / "issue.json").is_file():
        return "pulled"

    return "unknown"


def collect_issue(
    key: str,
    case_dir: Path,
    watcher_rec: Dict[str, Any],
    today: datetime.date,
) -> Dict[str, Any]:
    issue = load_json(case_dir / "issue.json") or {}
    jira_post = load_json(case_dir / "jira-post.json") or {}
    pipe = load_json(case_dir / "pipeline.json") or {}

    summary_title = issue.get("summary") or watcher_rec.get("summary") or key
    status = resolve_status(key, case_dir, watcher_rec)

    report_path = case_dir / "report.md"
    conclusion = ""
    if report_path.is_file():
        conclusion = extract_summary(report_path.read_text(encoding="utf-8", errors="replace"))

    # 分析完成时间：优先 Jira 回写 > pipeline analyze > watcher finished > report mtime
    analyzed_at: Optional[datetime] = None
    for src in (
        jira_post.get("posted_at"),
        (pipe.get("steps") or {}).get("analyze", {}).get("at"),
        watcher_rec.get("finished_at"),
        watcher_rec.get("started_at"),
    ):
        analyzed_at = parse_iso(src)
        if analyzed_at:
            break
    if analyzed_at is None and report_path.is_file() and is_report_complete(case_dir):
        analyzed_at = datetime.fromtimestamp(report_path.stat().st_mtime, tz=timezone.utc)

    analyzed_local = to_local(analyzed_at)
    started_at = to_local(parse_iso(watcher_rec.get("started_at")))

    patch = case_dir / "patch.diff"
    has_patch = patch.is_file() and patch.stat().st_size > 0
    has_code_patch = has_patch and "diff --git" in patch.read_text(encoding="utf-8", errors="replace")

    jira_base = "https://jiraserver.senarytech.com:8010/browse"
    jira_url = jira_post.get("comment_url") or f"{jira_base}/{key}"

    return {
        "key": key,
        "summary": summary_title,
        "status": status,
        "status_label": {
            "analyzing": "分析中",
            "completed": "已完成",
            "done_no_jira": "已分析（未回写 Jira）",
            "failed": "失败",
            "pulled": "已拉取",
            "unknown": "未知",
        }.get(status, status),
        "conclusion": conclusion or "（尚无分析结论）",
        "current_step": get_current_pipeline_step(case_dir) if status == "analyzing" else None,
        "analyzed_at": analyzed_at.isoformat() if analyzed_at else None,
        "analyzed_at_local": format_dt(analyzed_local),
        "started_at_local": format_dt(started_at),
        "date_group": date_label(analyzed_local, today) if status in ("completed", "done_no_jira", "failed") else None,
        "is_today": analyzed_local.date() == today if analyzed_local else False,
        "has_patch": has_code_patch,
        "jira_posted": bool(jira_post.get("comment_id")),
        "jira_url": jira_url,
        "labels": issue.get("labels") or [],
    }


def collect_dashboard_data() -> Dict[str, Any]:
    now = datetime.now(LOCAL_TZ)
    today = now.date()

    watcher = load_json(WATCHER_STATE) or {}
    watcher_issues = watcher.get("issues") or {}

    all_keys = set(watcher_issues.keys())
    if CASES_DIR.is_dir():
        for d in CASES_DIR.iterdir():
            if d.is_dir() and d.name not in SKIP_CASES:
                all_keys.add(d.name.upper())

    issues: List[Dict[str, Any]] = []
    for key in sorted(all_keys, reverse=True):
        case_dir = CASES_DIR / key
        if not case_dir.is_dir():
            continue
        rec = watcher_issues.get(key, {})
        issues.append(collect_issue(key, case_dir, rec, today))

    analyzing = [i for i in issues if i["status"] == "analyzing"]
    completed_today = [
        i for i in issues
        if i["status"] in ("completed", "done_no_jira", "failed") and i.get("is_today")
    ]
    completed_earlier = [
        i for i in issues
        if i["status"] in ("completed", "done_no_jira", "failed") and not i.get("is_today")
    ]

    # 按日期分组（较早完成的）
    by_date: Dict[str, List[Dict[str, Any]]] = {}
    for item in completed_earlier:
        grp = item.get("date_group") or "未知日期"
        by_date.setdefault(grp, []).append(item)
    # 日期降序
    date_groups = [
        {"label": label, "issues": by_date[label]}
        for label in sorted(by_date.keys(), reverse=True)
    ]

    completed_all = [i for i in issues if i["status"] in ("completed", "done_no_jira")]
    failed_all = [i for i in issues if i["status"] == "failed"]

    return {
        "generated_at": now.isoformat(),
        "generated_at_local": now.strftime("%Y-%m-%d %H:%M:%S"),
        "daemon": get_daemon_status(),
        "stats": {
            "analyzing": len(analyzing),
            "completed_today": len(completed_today),
            "completed_total": len(completed_all),
            "failed_total": len(failed_all),
            "cases_total": len(issues),
        },
        "analyzing": analyzing,
        "completed_today": sorted(
            completed_today,
            key=lambda x: x.get("analyzed_at") or "",
            reverse=True,
        ),
        "date_groups": date_groups,
        "all_issues": sorted(issues, key=lambda x: x.get("analyzed_at") or x["key"], reverse=True),
        "poll": get_poll_trigger_info(),
    }


def is_poll_running() -> bool:
    """是否有 Jira 轮询/流水线正在执行。"""
    patterns = (
        r"pipeline\.py poll",
        r"watch-daemon\.sh --once",
    )
    for pat in patterns:
        try:
            proc = subprocess.run(
                ["pgrep", "-f", pat],
                capture_output=True,
                text=True,
            )
            if proc.returncode == 0:
                return True
        except OSError:
            pass
    return False


def get_poll_trigger_info() -> Dict[str, Any]:
    """读取最近一次手动触发记录。"""
    info = load_json(POLL_LOCK) or {}
    info["running"] = is_poll_running()
    triggered = parse_iso(info.get("triggered_at"))
    info["triggered_at_local"] = format_dt(to_local(triggered))
    finished = parse_iso(info.get("finished_at"))
    info["finished_at_local"] = format_dt(to_local(finished))
    return info


def _run_poll_background() -> None:
    """后台执行 poll --once，完成后更新 manual-poll.json。"""
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    with POLL_LOG.open("a", encoding="utf-8") as log:
        log.write(f"\n=== manual poll {datetime.now(timezone.utc).isoformat()} ===\n")
        log.flush()
        proc = subprocess.run(
            [sys.executable, str(PIPELINE_PY), "poll", "--once"],
            cwd=str(REPO_ROOT),
            stdout=log,
            stderr=subprocess.STDOUT,
        )
    record = load_json(POLL_LOCK) or {}
    record.update({
        "status": "done" if proc.returncode == 0 else "failed",
        "exit_code": proc.returncode,
        "finished_at": datetime.now(timezone.utc).isoformat(),
    })
    POLL_LOCK.write_text(
        json.dumps(record, indent=2, ensure_ascii=False) + "\n",
        encoding="utf-8",
    )


def trigger_manual_poll() -> Dict[str, Any]:
    """
    后台启动一次 Jira poll（等同 watch-daemon.sh --once）。
    若已有轮询在跑则拒绝，避免并发冲突。
    """
    if is_poll_running():
        return {
            "ok": False,
            "running": True,
            "message": "已有 Jira 检查任务在进行中，请稍后再试",
        }

    STATE_DIR.mkdir(parents=True, exist_ok=True)
    started = datetime.now(timezone.utc)
    record = {
        "triggered_at": started.isoformat(),
        "triggered_by": "dashboard",
        "status": "running",
    }
    POLL_LOCK.write_text(
        json.dumps(record, indent=2, ensure_ascii=False) + "\n",
        encoding="utf-8",
    )

    thread = threading.Thread(target=_run_poll_background, daemon=True)
    thread.start()

    return {
        "ok": True,
        "running": True,
        "message": "已触发 Jira 检查，分析可能需要数分钟，页面将自动刷新",
        "triggered_at": record["triggered_at"],
        "triggered_at_local": format_dt(to_local(started)),
    }


class DashboardHandler(BaseHTTPRequestHandler):
    """静态页面 + /api/status JSON API。"""

    def log_message(self, fmt: str, *args: Any) -> None:
        # 减少访问日志噪音
        if args and str(args[0]).startswith("GET /api"):
            sys.stderr.write(f"[dashboard] {args[0]}\n")

    def _send_json(self, data: Dict[str, Any], code: int = 200) -> None:
        body = json.dumps(data, ensure_ascii=False, indent=2).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _send_file(self, path: Path, content_type: str) -> None:
        if not path.is_file():
            self.send_error(404)
            return
        data = path.read_bytes()
        self.send_response(200)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self) -> None:
        parsed = urlparse(self.path)
        route = parsed.path

        if route == "/api/status":
            self._send_json(collect_dashboard_data())
            return

        if route in ("/", "/index.html"):
            self._send_file(DASHBOARD_DIR / "index.html", "text/html; charset=utf-8")
            return

        if route == "/style.css":
            self._send_file(DASHBOARD_DIR / "style.css", "text/css; charset=utf-8")
            return

        self.send_error(404)

    def do_POST(self) -> None:
        parsed = urlparse(self.path)
        route = parsed.path

        if route == "/api/poll/trigger":
            result = trigger_manual_poll()
            code = 200 if result.get("ok") else 409
            self._send_json(result, code=code)
            return

        self.send_error(404)


def main() -> int:
    parser = argparse.ArgumentParser(description="AI Bugfix 看板 Web 服务")
    parser.add_argument("--host", default="0.0.0.0", help="监听地址（默认 0.0.0.0）")
    parser.add_argument("--port", type=int, default=8765, help="端口（默认 8765）")
    args = parser.parse_args()

    if not DASHBOARD_DIR.is_dir():
        print(f"错误: 看板目录不存在: {DASHBOARD_DIR}", file=sys.stderr)
        return 1

    server = ThreadingHTTPServer((args.host, args.port), DashboardHandler)
    print(f"AI Bugfix 看板已启动: http://127.0.0.1:{args.port}/")
    print(f"  API: http://127.0.0.1:{args.port}/api/status")
    print("  Ctrl+C 停止")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\n看板已停止")
    return 0


if __name__ == "__main__":
    sys.exit(main())
