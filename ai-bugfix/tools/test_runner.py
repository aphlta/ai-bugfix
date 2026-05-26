#!/usr/bin/env python3
"""
Jira「测试步骤」→ ADB 场景复现 + logcat 抓取。

加载优先级：
  1. test-adb.sh（Agent 生成的可执行脚本，推荐）
  2. test-plan.json（结构化步骤）
  3. test-steps.txt / issue.json（从 Jira 解析的文本 + 内嵌 adb 命令）

用法：
  python3 test_runner.py STSAE-11021
  python3 test_runner.py STSAE-11021 --dry-run
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional

SCRIPT_DIR = Path(__file__).resolve().parent
AI_BUGFIX_DIR = SCRIPT_DIR.parent
CASES_DIR = AI_BUGFIX_DIR / "cases"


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


def adb_cmd(cfg: Dict[str, str], *args: str) -> List[str]:
    serial = cfg.get("ADB_SERIAL", "")
    base = ["adb"]
    if serial:
        base += ["-s", serial]
    return base + list(args)


def run_adb(cfg: Dict[str, str], *args: str, timeout: int = 120) -> subprocess.CompletedProcess:
    return subprocess.run(
        adb_cmd(cfg, *args),
        capture_output=True,
        text=True,
        timeout=timeout,
    )


def check_device(cfg: Dict[str, str]) -> bool:
    r = run_adb(cfg, "get-state", timeout=15)
    return r.returncode == 0 and "device" in (r.stdout or r.stderr)


def load_signature(case_dir: Path) -> Dict[str, Any]:
    path = case_dir / "signatures" / "current.json"
    if path.is_file():
        return json.loads(path.read_text(encoding="utf-8"))
    return {}


def build_forbidden_patterns(sig: Dict[str, Any]) -> List[str]:
    patterns: List[str] = []
    primary = sig.get("primary_signature") or {}
    for key in ("exception", "message"):
        if primary.get(key):
            patterns.append(primary[key])
    for rel in sig.get("related_signatures") or []:
        if rel.get("exception"):
            patterns.append(rel["exception"])
    seen: set = set()
    out: List[str] = []
    for p in patterns:
        if p and p not in seen:
            seen.add(p)
            out.append(p)
    return out


def extract_adb_lines(text: str) -> List[str]:
    """从文本中提取可执行的 adb 命令行。"""
    cmds: List[str] = []
    for line in text.splitlines():
        s = line.strip()
        if not s or s.startswith("#"):
            continue
        # 完整 adb 命令
        if s.startswith("adb "):
            if "<" not in s:
                cmds.append(s)
            continue
        # 常见 shell 子命令（补 adb shell 前缀）
        if re.match(r"^(shell|am|pm|input|settings|dumpsys|logcat)\s", s):
            if "<" not in s:
                cmds.append(f"adb shell {s}" if not s.startswith("shell ") else f"adb {s}")
    return cmds


def parse_inline_adb_steps(text: str, default_wait: float = 3.0) -> List[Dict[str, Any]]:
    """将文本中的 adb 命令转为 test-plan 步骤。"""
    steps: List[Dict[str, Any]] = []
    for cmd in extract_adb_lines(text):
        steps.append({"type": "adb", "cmd": cmd, "wait_sec": default_wait})
    return steps


class LogcatCapture:
    """后台抓取 logcat 到文件。"""

    def __init__(self, cfg: Dict[str, str], out_path: Path) -> None:
        self.cfg = cfg
        self.out_path = out_path
        self._proc: Optional[subprocess.Popen] = None
        self._thread: Optional[threading.Thread] = None
        self.lines: List[str] = []

    def start(self) -> None:
        run_adb(self.cfg, "logcat", "-c", timeout=15)
        time.sleep(0.5)
        self._proc = subprocess.Popen(
            adb_cmd(self.cfg, "logcat", "-v", "time"),
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        self.out_path.parent.mkdir(parents=True, exist_ok=True)
        assert self._proc.stdout is not None

        def _reader() -> None:
            for line in self._proc.stdout:
                self.lines.append(line)

        self._thread = threading.Thread(target=_reader, daemon=True)
        self._thread.start()

    def stop(self) -> None:
        if self._proc and self._proc.poll() is None:
            self._proc.terminate()
            try:
                self._proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                self._proc.kill()
        if self._thread:
            self._thread.join(timeout=3)
        self.out_path.write_text("".join(self.lines), encoding="utf-8", errors="replace")


def load_test_plan(case_dir: Path) -> Dict[str, Any]:
    """
    合并各来源的测试计划。
    返回 {source, steps[], expect_keywords[], notes[]}
    """
    plan: Dict[str, Any] = {
        "source": "none",
        "steps": [],
        "expect_keywords": [],
        "notes": [],
    }

    # 1. test-plan.json
    tp = case_dir / "test-plan.json"
    if tp.is_file():
        data = json.loads(tp.read_text(encoding="utf-8"))
        plan["source"] = data.get("source", "test-plan.json")
        plan["steps"] = data.get("steps") or []
        plan["expect_keywords"] = data.get("expect_keywords") or []
        plan["notes"] = data.get("notes") or []
        return plan

    # 2. test-adb.sh 存在 → 用 shell_script 步骤
    sh = case_dir / "test-adb.sh"
    if sh.is_file() and sh.stat().st_size > 0:
        plan["source"] = "test-adb.sh"
        plan["steps"] = [{"type": "shell_script", "path": "test-adb.sh", "wait_sec": 0}]
        return plan

    # 3. test-steps.txt（Jira 提取）
    texts: List[str] = []
    tst = case_dir / "test-steps.txt"
    if tst.is_file():
        texts.append(tst.read_text(encoding="utf-8", errors="replace"))
        plan["source"] = "test-steps.txt"

    issue_path = case_dir / "issue.json"
    if issue_path.is_file():
        issue = json.loads(issue_path.read_text(encoding="utf-8"))
        for key in ("test_steps", "description"):
            block = issue.get(key) or ""
            if block and block not in texts:
                texts.append(block)
        expected = issue.get("expected") or ""
        if expected:
            plan["expect_keywords"].append(expected[:80])

    # 4. report 验证步骤
    report = case_dir / "report.md"
    if report.is_file():
        text = report.read_text(encoding="utf-8", errors="replace")
        in_verify = False
        for line in text.splitlines():
            if re.match(r"^(##\s*验证步骤|【验证步骤】)", line):
                in_verify = True
                continue
            if in_verify and (line.startswith("## ") or re.match(r"^【", line)):
                break
            if in_verify:
                texts.append(line)

    merged = "\n".join(texts)
    steps = parse_inline_adb_steps(merged)
    if steps:
        if plan["source"] == "none":
            plan["source"] = "parsed_adb_from_text"
        plan["steps"] = steps
    elif merged.strip():
        plan["notes"].append(
            "Jira 测试步骤中未找到可执行 adb 命令；请由 Agent 生成 test-adb.sh"
        )
        plan["source"] = "manual_required"

    return plan


def _split_adb_command(cmd: str, cfg: Dict[str, str]) -> List[str]:
    """adb shell input keyevent 3 → ['shell', 'input', 'keyevent', '3']"""
    parts = cmd.strip().split()
    if not parts:
        return []
    if parts[0] == "adb":
        parts = parts[1:]
    serial = cfg.get("ADB_SERIAL", "")
    if serial and parts[:2] == ["-s", serial]:
        parts = parts[2:]
    return parts


def execute_step(cfg: Dict[str, str], step: Dict[str, Any], case_dir: Path) -> Dict[str, Any]:
    stype = step.get("type", "adb")
    entry: Dict[str, Any] = {"type": stype, "step": step}

    if stype == "shell_script":
        script = case_dir / step.get("path", "test-adb.sh")
        env = {**os.environ}
        if cfg.get("ADB_SERIAL"):
            env["ADB_SERIAL"] = cfg["ADB_SERIAL"]
        env["ADB"] = " ".join(adb_cmd(cfg)[:1] + (["-s", cfg["ADB_SERIAL"]] if cfg.get("ADB_SERIAL") else []))
        r = subprocess.run(
            ["bash", str(script)],
            cwd=str(case_dir),
            capture_output=True,
            text=True,
            timeout=int(step.get("timeout_sec", 300)),
            env=env,
        )
        entry.update({
            "cmd": f"bash {script.name}",
            "returncode": r.returncode,
            "stdout": (r.stdout or "")[:2000],
            "stderr": (r.stderr or "")[:1000],
        })
        return entry

    if stype == "adb":
        cmd = step.get("cmd", "")
        parts = _split_adb_command(cmd, cfg)
        if not parts:
            entry["error"] = "empty adb command"
            return entry
        # 跳过长驻 logcat
        if "logcat" in parts and len(parts) <= 3:
            entry["skipped"] = "use background logcat capture instead"
            return entry
        r = run_adb(cfg, *parts, timeout=int(step.get("timeout_sec", 120)))
        entry.update({
            "cmd": cmd,
            "returncode": r.returncode,
            "stdout": (r.stdout or "")[:1000],
            "stderr": (r.stderr or "")[:500],
        })
        return entry

    if stype == "wait":
        sec = float(step.get("wait_sec", 1))
        time.sleep(sec)
        entry["wait_sec"] = sec
        return entry

    entry["skipped"] = f"unknown step type: {stype}"
    return entry


def analyze_logcat(
    log_text: str,
    forbidden: List[str],
    expect_keywords: List[str],
) -> Dict[str, Any]:
    hits: List[Dict[str, str]] = []
    for line in log_text.splitlines():
        for pat in forbidden:
            if pat and pat in line:
                hits.append({"pattern": pat, "line": line.strip()[:500]})

    expect_hits: List[str] = []
    for kw in expect_keywords:
        if kw and kw in log_text:
            expect_hits.append(kw)

    return {
        "forbidden_hits": hits,
        "forbidden_passed": len(hits) == 0,
        "expect_keyword_hits": expect_hits,
        "line_count": len(log_text.splitlines()),
    }


def run_issue_test(
    issue_key: str,
    cfg: Optional[Dict[str, str]] = None,
    dry_run: bool = False,
    post_monitor_sec: int = 0,
) -> Dict[str, Any]:
    cfg = cfg or load_config()
    case_dir = (CASES_DIR / issue_key).resolve()
    duration = post_monitor_sec or int(cfg.get("ADB_TEST_DURATION", "90"))

    result: Dict[str, Any] = {
        "issue_key": issue_key,
        "started_at": datetime.now(timezone.utc).isoformat(),
        "device_ok": False,
        "test_plan_source": "none",
        "steps_executed": [],
        "passed": False,
        "notes": [],
    }

    if not case_dir.is_dir():
        result["error"] = f"工单目录不存在: {case_dir}"
        return result

    plan = load_test_plan(case_dir)
    result["test_plan_source"] = plan.get("source", "none")
    result["test_plan_notes"] = plan.get("notes") or []

    if not plan.get("steps") and plan.get("source") == "manual_required":
        result["error"] = "测试步骤无法自动执行，需 Agent 生成 test-adb.sh"
        result["notes"].append(result["error"])

    sig = load_signature(case_dir)
    forbidden = build_forbidden_patterns(sig)
    result["forbidden_patterns"] = forbidden
    result["expect_keywords"] = plan.get("expect_keywords") or []

    if dry_run:
        result["dry_run"] = True
        result["planned_steps"] = plan.get("steps") or []
        result["passed"] = bool(plan.get("steps"))
        return result

    if not check_device(cfg):
        result["error"] = "adb 设备未就绪"
        return result

    result["device_ok"] = True
    props = run_adb(cfg, "shell", "getprop", "ro.build.description", timeout=15)
    result["device_build"] = (props.stdout or "").strip()

    if cfg.get("ADB_TEST_REBOOT", "0") == "1":
        result["notes"].append("adb reboot before test")
        run_adb(cfg, "reboot", timeout=30)
        run_adb(cfg, "wait-for-device", timeout=180)
        time.sleep(int(cfg.get("ADB_BOOT_WAIT", "30")))

    log_path = case_dir / "logs" / "test_logcat.txt"
    capture = LogcatCapture(cfg, log_path)
    capture.start()

    try:
        for step in plan.get("steps") or []:
            entry = execute_step(cfg, step, case_dir)
            result["steps_executed"].append(entry)
            wait = float(step.get("wait_sec", 0))
            if wait > 0:
                time.sleep(wait)

        # 步骤执行完后再监控一段时间（捕获异步崩溃/ANR）
        if duration > 0:
            result["notes"].append(f"post-step logcat monitor {duration}s")
            time.sleep(duration)
    finally:
        capture.stop()

    log_text = log_path.read_text(encoding="utf-8", errors="replace") if log_path.is_file() else ""
    analysis = analyze_logcat(log_text, forbidden, result["expect_keywords"])
    result["logcat_analysis"] = analysis
    result["logcat_path"] = str(log_path)

    steps_ok = all(
        s.get("returncode", 0) == 0 or s.get("skipped") or s.get("type") == "wait"
        for s in result["steps_executed"]
    )
    result["passed"] = steps_ok and analysis["forbidden_passed"]

    if not plan.get("steps"):
        result["passed"] = analysis["forbidden_passed"] and not result.get("error")

    result["finished_at"] = datetime.now(timezone.utc).isoformat()
    return result


def main() -> int:
    import argparse

    parser = argparse.ArgumentParser(description="Jira 测试步骤 ADB 场景复现")
    parser.add_argument("issue_key")
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--duration", type=int, default=0)
    args = parser.parse_args()

    cfg = load_config()
    post = args.duration or int(cfg.get("ADB_TEST_DURATION", "90"))
    result = run_issue_test(args.issue_key, cfg, dry_run=args.dry_run, post_monitor_sec=post)

    case_dir = CASES_DIR / args.issue_key
    out = case_dir / "test-result.json"
    out.write_text(json.dumps(result, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")

    print(json.dumps(result, indent=2, ensure_ascii=False))
    if result.get("passed"):
        print(f"✓ 测试通过: {args.issue_key}")
        return 0
    print(f"✗ 测试未通过: {args.issue_key}", file=sys.stderr)
    return 1


if __name__ == "__main__":
    sys.exit(main())
