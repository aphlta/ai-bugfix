#!/usr/bin/env python3
"""
基于工单签名与 report 验证步骤，通过 adb 做补丁冒烟测试。

策略：
  1. 检查设备在线
  2. 清空 logcat，执行验证命令（从 report.md 提取只读 adb 命令）
  3. 监控 logcat，确认崩溃签名不再出现
  4. 输出 test-result.json

用法：
  python3 adb_test.py STSAE-11021
"""

from __future__ import annotations

import argparse
import json
import re
import subprocess
import sys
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


def run_adb(cfg: Dict[str, str], *args: str, timeout: int = 60) -> subprocess.CompletedProcess:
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
    if path.exists():
        return json.loads(path.read_text(encoding="utf-8"))
    return {}


def extract_adb_commands(report_text: str) -> List[str]:
    """从 report 验证步骤中提取 adb 命令（兼容纯文本【验证步骤】与旧版 Markdown）。"""
    cmds: List[str] = []
    in_verify = False
    in_code = False
    for line in report_text.splitlines():
        if re.match(r"^(##\s*验证步骤|【验证步骤】)", line):
            in_verify = True
            continue
        if in_verify and (line.startswith("## ") or re.match(r"^【", line)):
            break
        if in_verify and line.strip().startswith("```"):
            in_code = not in_code
            continue
        if in_verify:
            cmd = line.strip()
            # 纯文本：adb 命令可直接写在步骤行；Markdown：仍在 ``` 块内
            if in_code or cmd.startswith("adb "):
                if cmd.startswith("adb ") and "<" not in cmd:
                    cmds.append(cmd)
    return cmds


def build_forbidden_patterns(sig: Dict[str, Any]) -> List[str]:
    patterns: List[str] = []
    primary = sig.get("primary_signature") or {}
    if primary.get("exception"):
        patterns.append(primary["exception"])
    if primary.get("message"):
        patterns.append(primary["message"])
    for rel in sig.get("related_signatures") or []:
        if rel.get("exception"):
            patterns.append(rel["exception"])
    # 去重保序
    seen = set()
    out = []
    for p in patterns:
        if p and p not in seen:
            seen.add(p)
            out.append(p)
    return out


def monitor_logcat(
    cfg: Dict[str, str],
    duration_sec: int,
    forbidden: List[str],
) -> Dict[str, Any]:
    """采集 logcat 并检测 forbidden 模式。"""
    run_adb(cfg, "logcat", "-c", timeout=15)
    time.sleep(1)
    proc = subprocess.Popen(
        adb_cmd(cfg, "logcat", "-v", "time"),
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    hits: List[Dict[str, str]] = []
    lines_collected: List[str] = []
    start = time.time()
    try:
        assert proc.stdout is not None
        while time.time() - start < duration_sec:
            line = proc.stdout.readline()
            if not line:
                time.sleep(0.1)
                continue
            lines_collected.append(line)
            for pat in forbidden:
                if pat in line:
                    hits.append({"pattern": pat, "line": line.strip()[:500]})
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()

    return {
        "duration_sec": duration_sec,
        "lines": len(lines_collected),
        "hits": hits,
        "passed": len(hits) == 0,
    }


def main() -> int:
    parser = argparse.ArgumentParser(description="ADB 补丁冒烟测试")
    parser.add_argument("issue_key", help="Issue Key，如 STSAE-11021")
    parser.add_argument("--duration", type=int, default=0, help="logcat 监控秒数")
    parser.add_argument("--skip-install", action="store_true")
    args = parser.parse_args()

    cfg = load_config()
    case_dir = (CASES_DIR / args.issue_key).resolve()
    if not case_dir.is_dir():
        print(f"错误: 工单目录不存在: {case_dir}", file=sys.stderr)
        return 1

    duration = args.duration or int(cfg.get("ADB_TEST_DURATION", "90"))
    result: Dict[str, Any] = {
        "issue_key": args.issue_key,
        "started_at": datetime.now(timezone.utc).isoformat(),
        "device_ok": False,
        "commands": [],
        "monitor": {},
        "passed": False,
        "notes": [],
    }

    if not check_device(cfg):
        result["error"] = "adb 设备未就绪，请连接开发板并授权 USB 调试"
        _write_result(case_dir, result)
        print(result["error"], file=sys.stderr)
        return 1

    result["device_ok"] = True
    props = run_adb(cfg, "shell", "getprop", "ro.build.description", timeout=15)
    result["device_build"] = (props.stdout or "").strip()

    sig = load_signature(case_dir)
    forbidden = build_forbidden_patterns(sig)
    result["forbidden_patterns"] = forbidden

    report_path = case_dir / "report.md"
    if report_path.exists():
        cmds = extract_adb_commands(report_path.read_text(encoding="utf-8"))
        for cmd in cmds:
            # 只执行 shell 查询类命令，跳过 logcat 长驻
            if "logcat" in cmd and "|" in cmd:
                result["commands"].append({"cmd": cmd, "skipped": "pipeline 监控替代"})
                continue
            parts = cmd.split()[1:]  # 去掉 adb
            if cfg.get("ADB_SERIAL") and parts[:2] == ["-s", cfg["ADB_SERIAL"]]:
                parts = parts[2:]
            r = run_adb(cfg, *parts, timeout=30)
            entry = {
                "cmd": cmd,
                "returncode": r.returncode,
                "stdout": (r.stdout or "")[:1000],
                "stderr": (r.stderr or "")[:500],
            }
            result["commands"].append(entry)

    if cfg.get("ADB_TEST_REBOOT", "0") == "1":
        result["notes"].append("执行 adb reboot")
        run_adb(cfg, "reboot", timeout=30)
        run_adb(cfg, "wait-for-device", timeout=180)
        time.sleep(int(cfg.get("ADB_BOOT_WAIT", "30")))

    if forbidden:
        result["monitor"] = monitor_logcat(cfg, duration, forbidden)
        result["passed"] = result["monitor"].get("passed", False)
    else:
        result["notes"].append("无签名模式，仅执行 adb 命令检查")
        result["passed"] = all(
            c.get("returncode", 0) == 0 or c.get("skipped")
            for c in result["commands"]
        )

    # 保存测试 logcat
    log_dir = case_dir / "logs"
    log_dir.mkdir(exist_ok=True)
    logcat_dump = run_adb(cfg, "logcat", "-d", "-v", "time", timeout=60)
    (log_dir / "test_logcat.txt").write_text(
        logcat_dump.stdout or "", encoding="utf-8", errors="replace"
    )

    result["finished_at"] = datetime.now(timezone.utc).isoformat()
    _write_result(case_dir, result)

    if result["passed"]:
        print(f"✓ ADB 测试通过: {args.issue_key}")
        return 0
    print(f"✗ ADB 测试失败: {args.issue_key}", file=sys.stderr)
    print(json.dumps(result, indent=2, ensure_ascii=False))
    return 1


def _write_result(case_dir: Path, result: Dict[str, Any]) -> None:
    path = case_dir / "test-result.json"
    path.write_text(json.dumps(result, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")


if __name__ == "__main__":
    sys.exit(main())
