#!/usr/bin/env python3
"""
将 patch.diff 应用到 Android 源码树（自动定位 repo 子项目并 git apply）。

用法：
  python3 apply_patch.py STSAE-11021
  python3 apply_patch.py /path/to/cases/STSAE-11021
"""

from __future__ import annotations

import argparse
import json
import re
import subprocess
import sys
from pathlib import Path
from typing import Dict, List, Optional, Set, Tuple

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


def parse_patch_files(patch_text: str) -> List[str]:
    files: List[str] = []
    for line in patch_text.splitlines():
        if line.startswith("diff --git "):
            parts = line.split()
            if len(parts) >= 4:
                files.append(parts[3][2:])  # b/path
        elif line.startswith("+++ b/"):
            path = line[6:].strip()
            if path != "/dev/null" and path not in files:
                files.append(path)
    return files


def find_file_in_android(android_root: Path, rel_path: str) -> Optional[Path]:
    direct = android_root / rel_path
    if direct.is_file():
        return direct
    basename = Path(rel_path).name
    # patch 可能只有 src/... 相对路径，在 android 树中搜索
    candidates: List[Path] = []
    for hit in android_root.glob(f"**/{basename}"):
        if hit.is_file() and str(rel_path).replace("\\", "/") in str(hit).replace("\\", "/"):
            candidates.append(hit)
        elif hit.is_file() and hit.as_posix().endswith(rel_path.replace("\\", "/")):
            candidates.append(hit)
    if len(candidates) == 1:
        return candidates[0]
    if candidates:
        # 优先 packages/ 路径
        pkg = [c for c in candidates if "/packages/" in c.as_posix()]
        return pkg[0] if pkg else candidates[0]
    return None


def git_root_for(path: Path) -> Optional[Path]:
    try:
        out = subprocess.check_output(
            ["git", "-C", str(path.parent), "rev-parse", "--show-toplevel"],
            stderr=subprocess.DEVNULL,
            text=True,
        ).strip()
        return Path(out)
    except subprocess.CalledProcessError:
        return None


def rewrite_patch_for_subdir(patch_text: str, prefix: str) -> str:
    """将 patch 内路径加上子项目前缀（如 packages/apps/Bluetooth/）。"""
    lines = []
    for line in patch_text.splitlines():
        if line.startswith("diff --git a/"):
            line = re.sub(
                r"diff --git a/(\S+) b/(\S+)",
                lambda m: f"diff --git a/{prefix}/{m.group(1)} b/{prefix}/{m.group(2)}",
                line,
            )
        elif line.startswith("--- a/") or line.startswith("+++ b/"):
            prefix_tag = "---" if line.startswith("---") else "+++"
            rest = line.split(" ", 2)[-1]
            if rest != "/dev/null" and not rest.startswith(prefix + "/"):
                line = f"{prefix_tag} {prefix_tag[0]}/{prefix}/{rest[2:]}"
        lines.append(line)
    return "\n".join(lines) + "\n"


def apply_in_repo(repo_root: Path, patch_text: str, dry_run: bool) -> Tuple[bool, str]:
    patch_file = repo_root / ".ai-bugfix-apply.patch"
    patch_file.write_text(patch_text, encoding="utf-8")
    try:
        subprocess.run(
            ["git", "-C", str(repo_root), "apply", "--check", str(patch_file)],
            check=True,
            capture_output=True,
            text=True,
        )
        if dry_run:
            return True, "dry-run: patch 校验通过"
        subprocess.run(
            ["git", "-C", str(repo_root), "apply", str(patch_file)],
            check=True,
            capture_output=True,
            text=True,
        )
        return True, "git apply 成功"
    except subprocess.CalledProcessError as e:
        err = (e.stderr or e.stdout or str(e)).strip()
        return False, err
    finally:
        if patch_file.exists():
            patch_file.unlink()


def infer_module_paths(android_root: Path, patch_files: List[str]) -> Set[str]:
    modules: Set[str] = set()
    for rel in patch_files:
        found = find_file_in_android(android_root, rel)
        if not found:
            continue
        parts = found.relative_to(android_root).parts
        if "packages" in parts:
            idx = parts.index("packages")
            if idx + 2 < len(parts):
                modules.add("/".join(parts[: idx + 3]))
        elif "frameworks" in parts:
            idx = parts.index("frameworks")
            if idx + 2 < len(parts):
                modules.add("/".join(parts[: idx + 3]))
    return modules


def main() -> int:
    parser = argparse.ArgumentParser(description="应用 patch.diff 到 Android 源码")
    parser.add_argument("issue_or_case", help="Issue Key 或 case 目录路径")
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--android-root", default="")
    args = parser.parse_args()

    cfg = load_config()
    android_root = Path(args.android_root or cfg.get("ANDROID_SOURCE_ROOT", "")).resolve()
    if not android_root.is_dir():
        print(f"错误: Android 源码目录不存在: {android_root}", file=sys.stderr)
        return 1

    arg = args.issue_or_case
    case_dir = Path(arg) if "/" in arg else CASES_DIR / arg
    case_dir = case_dir.resolve()
    patch_path = case_dir / "patch.diff"
    if not patch_path.is_file():
        print(f"错误: 未找到 patch.diff: {patch_path}", file=sys.stderr)
        return 1

    patch_text = patch_path.read_text(encoding="utf-8", errors="replace")
    if not patch_text.strip():
        print("错误: patch.diff 为空", file=sys.stderr)
        return 1

    patch_files = parse_patch_files(patch_text)
    if not patch_files:
        print("错误: 无法解析 patch 文件列表", file=sys.stderr)
        return 1

    # 按 git 子仓库分组
    groups: Dict[Path, List[Path]] = {}
    unresolved: List[str] = []
    for rel in patch_files:
        found = find_file_in_android(android_root, rel)
        if not found:
            unresolved.append(rel)
            continue
        root = git_root_for(found)
        if root:
            groups.setdefault(root, []).append(found)
        else:
            unresolved.append(rel)

    result = {
        "issue_key": case_dir.name,
        "android_root": str(android_root),
        "patch_files": patch_files,
        "modules": sorted(infer_module_paths(android_root, patch_files)),
        "applied": [],
        "failed": [],
        "unresolved": unresolved,
    }

    if unresolved and not groups:
        # 尝试直接用 patch（路径可能已含 packages/ 前缀）
        root = android_root
        if (android_root / ".repo").exists():
            # repo 工程：尝试在推断的 module 目录 apply
            modules = infer_module_paths(android_root, patch_files)
            if modules:
                for mod in modules:
                    mod_path = android_root / mod
                    gr = git_root_for(mod_path / "Android.bp") or git_root_for(mod_path)
                    if gr:
                        ok, msg = apply_in_repo(gr, patch_text, args.dry_run)
                        entry = {"repo": str(gr), "module": mod, "message": msg}
                        (result["applied"] if ok else result["failed"]).append(entry)
            else:
                print(f"错误: 无法定位 patch 目标文件: {unresolved}", file=sys.stderr)
                return 1
        else:
            ok, msg = apply_in_repo(android_root, patch_text, args.dry_run)
            entry = {"repo": str(android_root), "message": msg}
            (result["applied"] if ok else result["failed"]).append(entry)
    else:
        for repo_root, files in groups.items():
            ok, msg = apply_in_repo(repo_root, patch_text, args.dry_run)
            entry = {
                "repo": str(repo_root),
                "files": [str(f) for f in files],
                "message": msg,
            }
            (result["applied"] if ok else result["failed"]).append(entry)

    out_path = case_dir / "apply-result.json"
    out_path.write_text(json.dumps(result, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")

    print(json.dumps(result, indent=2, ensure_ascii=False))
    if result["failed"] or (unresolved and not result["applied"]):
        return 1
    print(f"✓ 补丁已应用，详情: {out_path}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
