#!/usr/bin/env python3
"""
Jira 工单拉取工具 — 登录、下载 Issue 信息与日志附件，填充 ai-bugfix 工单包。

支持：
  - Jira Cloud：邮箱 + API Token（Basic Auth）
  - Jira Server/Data Center：用户名 + Personal Access Token 或密码

用法：
  python3 jira_pull.py login
  python3 jira_pull.py test
  python3 jira_pull.py pull ABC-123
  python3 jira_pull.py show ABC-123
"""

from __future__ import annotations

import argparse
import base64
import getpass
import json
import os
import re
import shutil
import sys
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple
from urllib.error import HTTPError, URLError
from urllib.parse import urljoin
from urllib.request import Request, urlopen

# ---------------------------------------------------------------------------
# 路径与常量
# ---------------------------------------------------------------------------

SCRIPT_DIR = Path(__file__).resolve().parent
AI_BUGFIX_DIR = SCRIPT_DIR.parent
CASES_DIR = AI_BUGFIX_DIR / "cases"
TEMPLATE_DIR = CASES_DIR / "_template"

# 凭证默认存用户目录，避免误提交到 git
DEFAULT_CREDENTIAL_PATH = Path.home() / ".config" / "ai-bugfix" / "jira.json"

# 日志附件文件名启发式规则（按优先级匹配主 logcat）
LOGCAT_PATTERNS = [
    re.compile(r"logcat", re.I),
    re.compile(r"main\.log", re.I),
    re.compile(r"system\.log", re.I),
    re.compile(r"\.log$", re.I),
    re.compile(r"\.txt$", re.I),
]
TOMBSTONE_PATTERN = re.compile(r"tombstone", re.I)
ANR_PATTERN = re.compile(r"(^anr|anr_|traces\.txt|/anr/)", re.I)
DUMPSYS_PATTERN = re.compile(r"dumpsys", re.I)

# key_snippet 自动提取：从 logcat 中截取崩溃/ANR 关键段
CRASH_MARKERS = [
    "FATAL EXCEPTION",
    "AndroidRuntime",
    "Fatal signal",
    "DEBUG   : *** *** *** *** *** *** ***",
    "CRASH:",
]
ANR_MARKERS = [
    "ANR in",
    "am_anr",
    "ActivityManager: ANR",
    "not responding",
]


# ---------------------------------------------------------------------------
# 凭证管理
# ---------------------------------------------------------------------------

def normalize_credentials(data: Dict[str, Any]) -> Dict[str, Any]:
    """
    规范化凭证格式。
    Jira Server/DC 9.x 的 Personal Access Token 必须使用 Bearer，Basic 会 403。
    """
    auth_type = data.get("auth_type", "cloud")
    if auth_type == "server":
        # 旧版凭证未指定 auth_method 时，默认按 PAT Bearer 处理
        if data.get("auth_method") not in ("basic", "bearer"):
            data["auth_method"] = "bearer"
    else:
        data["auth_method"] = "basic"
    return data


def load_credentials(path: Path) -> Dict[str, Any]:
    if not path.exists():
        raise FileNotFoundError(
            f"未找到 Jira 凭证: {path}\n请先运行: ./ai-bugfix/jira-pull.sh login"
        )
    with path.open(encoding="utf-8") as f:
        data = normalize_credentials(json.load(f))
    required = ["url", "auth_type"]
    for key in required:
        if not data.get(key):
            raise ValueError(f"凭证文件缺少字段: {key}")
    return data


def save_credentials(path: Path, data: Dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8") as f:
        json.dump(data, f, indent=2, ensure_ascii=False)
    os.chmod(path, 0o600)


def prompt_login(cred_path: Path) -> Dict[str, Any]:
    print("=== Jira 登录配置 ===")
    print("Jira Cloud 示例 URL: https://your-company.atlassian.net")
    print("Jira Server 示例 URL: https://jira.your-company.com")
    print()

    url = input("Jira URL（不要带末尾 /）: ").strip().rstrip("/")
    if not url:
        raise SystemExit("URL 不能为空")

    print()
    print("认证方式:")
    print("  1) Cloud — 邮箱 + API Token（Basic Auth）")
    print("  2) Server/DC — Personal Access Token（Bearer，推荐）")
    print("  3) Server/DC — 用户名 + 密码（Basic Auth，需管理员开启）")
    choice = input("选择 [1/2/3]（默认 2）: ").strip() or "2"

    if choice == "1":
        email = input("邮箱: ").strip()
        token = getpass.getpass("API Token: ").strip()
        if not email or not token:
            raise SystemExit("邮箱和 API Token 不能为空")
        data = {
            "url": url,
            "auth_type": "cloud",
            "auth_method": "basic",
            "email": email,
            "api_token": token,
        }
    elif choice == "3":
        username = input("用户名: ").strip()
        password = getpass.getpass("密码: ").strip()
        if not username or not password:
            raise SystemExit("用户名和密码不能为空")
        data = {
            "url": url,
            "auth_type": "server",
            "auth_method": "basic",
            "username": username,
            "api_token": password,
        }
    else:
        # Server/DC PAT — 必须用 Bearer，不能用 username:token Basic
        username = input("用户名（仅作记录，Bearer 认证不发送）: ").strip()
        token = getpass.getpass("Personal Access Token: ").strip()
        if not token:
            raise SystemExit("Personal Access Token 不能为空")
        data = {
            "url": url,
            "auth_type": "server",
            "auth_method": "bearer",
            "username": username or "pat-user",
            "api_token": token,
        }

    save_credentials(cred_path, data)
    print(f"\n✓ 凭证已保存到: {cred_path}")
    return data


# ---------------------------------------------------------------------------
# HTTP 客户端
# ---------------------------------------------------------------------------

class JiraClient:
    """Jira REST API 轻量客户端，自动探测 v3/v2。"""

    def __init__(self, creds: Dict[str, Any]):
        self.creds = normalize_credentials(creds)
        self.base_url = self.creds["url"].rstrip("/")
        self.auth_header = self._build_auth_header(self.creds)
        self.api_version = self._detect_api_version()

    def _build_auth_header(self, creds: Dict[str, Any]) -> str:
        token = creds["api_token"]
        auth_method = creds.get("auth_method", "basic")

        # Jira Server/DC 的 PAT 必须走 Bearer
        if auth_method == "bearer":
            return f"Bearer {token}"

        if creds.get("auth_type") == "cloud":
            user = creds["email"]
        else:
            user = creds["username"]
        raw = f"{user}:{token}".encode("utf-8")
        return "Basic " + base64.b64encode(raw).decode("ascii")

    @staticmethod
    def _format_http_error(code: int, detail: str) -> str:
        """从 HTML 错误页中提取可读信息，避免打印整页 HTML。"""
        if "AUTHENTICATION_DENIED" in detail:
            return (
                f"Jira API 错误 {code}: 认证被拒绝 (AUTHENTICATION_DENIED)。"
                " Jira Server/DC 的 Personal Access Token 需使用 Bearer 认证，"
                " 请重新运行: ./ai-bugfix/jira-pull.sh login 并选择选项 2。"
            )
        if "Basic Authentication Failure" in detail:
            return (
                f"Jira API 错误 {code}: Basic 认证失败。"
                " 若使用 API Token，请选 Server/DC 的 Bearer(PAT) 方式登录。"
            )
        if detail.lstrip().startswith("<"):
            title = re.search(r"<title>([^<]+)</title>", detail, re.I)
            if title:
                return f"Jira API 错误 {code}: {title.group(1).strip()}"
            return f"Jira API 错误 {code}: 服务器返回 HTML 错误页（非 JSON）"
        if len(detail) > 500:
            return f"Jira API 错误 {code}: {detail[:500]}..."
        return f"Jira API 错误 {code}: {detail}"

    def _request(
        self,
        path: str,
        method: str = "GET",
        data: Optional[Dict[str, Any]] = None,
        extra_headers: Optional[Dict[str, str]] = None,
        raw_body: Optional[bytes] = None,
    ) -> Any:
        url = urljoin(self.base_url + "/", path.lstrip("/"))
        headers: Dict[str, str] = {
            "Authorization": self.auth_header,
            "Accept": "application/json",
        }
        if extra_headers:
            headers.update(extra_headers)
        body_bytes: Optional[bytes] = raw_body
        if data is not None:
            body_bytes = json.dumps(data).encode("utf-8")
            headers["Content-Type"] = "application/json"
        req = Request(url, data=body_bytes, method=method, headers=headers)
        try:
            with urlopen(req, timeout=120) as resp:
                body = resp.read().decode("utf-8")
                if not body:
                    return None
                return json.loads(body)
        except HTTPError as e:
            detail = e.read().decode("utf-8", errors="replace")
            raise RuntimeError(self._format_http_error(e.code, detail)) from e
        except URLError as e:
            raise RuntimeError(f"网络错误: {e}") from e

    def _request_legacy_get(self, path: str) -> Any:
        """兼容旧调用。"""
        return self._request(path, method="GET")

    def _detect_api_version(self) -> str:
        for version in ("2", "3"):
            try:
                self._request_legacy_get(f"/rest/api/{version}/myself")
                return version
            except RuntimeError:
                continue
        # 部分 Server 无 myself 权限，默认 v2
        return "2"

    def get_issue(self, issue_key: str) -> Dict[str, Any]:
        # 仅请求通用字段，避免 customfield 不存在导致 400
        fields = (
            "summary,description,status,priority,labels,components,reporter,"
            "attachment,comment,created,updated,environment"
        )
        last_error: Optional[RuntimeError] = None
        for version in (self.api_version, "2", "3"):
            try:
                return self._request_legacy_get(
                    f"/rest/api/{version}/issue/{issue_key}?fields={fields}"
                )
            except RuntimeError as e:
                last_error = e
                continue
        if last_error:
            raise RuntimeError(
                f"无法获取 Issue {issue_key}: {last_error}"
            ) from last_error
        raise RuntimeError(f"无法获取 Issue: {issue_key}")

    def search_issues(
        self,
        jql: str,
        max_results: int = 50,
        start_at: int = 0,
    ) -> Dict[str, Any]:
        """JQL 搜索 Issue 列表。"""
        from urllib.parse import quote

        encoded = quote(jql, safe="")
        last_error: Optional[RuntimeError] = None
        for version in (self.api_version, "2", "3"):
            try:
                path = (
                    f"/rest/api/{version}/search?"
                    f"jql={encoded}&maxResults={max_results}&startAt={start_at}"
                    f"&fields=key,summary,status,updated,created,labels,priority"
                )
                return self._request_legacy_get(path)
            except RuntimeError as e:
                last_error = e
                continue
        if last_error:
            raise RuntimeError(f"JQL 搜索失败: {last_error}") from last_error
        raise RuntimeError("JQL 搜索失败")

    def download_attachment(self, content_url: str) -> bytes:
        req = Request(
            content_url,
            headers={"Authorization": self.auth_header},
        )
        with urlopen(req, timeout=120) as resp:
            return resp.read()

    def add_comment(self, issue_key: str, body: str) -> Dict[str, Any]:
        """在 Issue 下添加评论（Jira Server 使用 Wiki 标记）。"""
        payload = {"body": body}
        last_error: Optional[RuntimeError] = None
        for version in (self.api_version, "2", "3"):
            try:
                if version == "3":
                    # Cloud/新版：简化为 plain paragraph ADF
                    payload = {
                        "body": {
                            "type": "doc",
                            "version": 1,
                            "content": [{
                                "type": "paragraph",
                                "content": [{
                                    "type": "text",
                                    "text": body[:32000],
                                }],
                            }],
                        }
                    }
                result = self._request(
                    f"/rest/api/{version}/issue/{issue_key}/comment",
                    method="POST",
                    data=payload,
                )
                return result or {}
            except RuntimeError as e:
                last_error = e
                continue
        if last_error:
            raise RuntimeError(f"添加评论失败: {last_error}") from last_error
        raise RuntimeError("添加评论失败")

    def upload_attachment(self, issue_key: str, file_path: Path) -> List[Dict[str, Any]]:
        """上传附件到 Issue。"""
        if not file_path.is_file():
            raise FileNotFoundError(f"附件不存在: {file_path}")

        boundary = f"----AiBugfix{uuid.uuid4().hex}"
        filename = file_path.name
        file_data = file_path.read_bytes()

        # 手工构造 multipart/form-data
        parts: List[bytes] = [
            f"--{boundary}\r\n".encode(),
            f'Content-Disposition: form-data; name="file"; filename="{filename}"\r\n'.encode(),
            b"Content-Type: application/octet-stream\r\n\r\n",
            file_data,
            f"\r\n--{boundary}--\r\n".encode(),
        ]
        body = b"".join(parts)

        last_error: Optional[RuntimeError] = None
        for version in (self.api_version, "2", "3"):
            try:
                result = self._request(
                    f"/rest/api/{version}/issue/{issue_key}/attachments",
                    method="POST",
                    raw_body=body,
                    extra_headers={
                        "X-Atlassian-Token": "no-check",
                        "Content-Type": f"multipart/form-data; boundary={boundary}",
                    },
                )
                return result if isinstance(result, list) else [result or {}]
            except RuntimeError as e:
                last_error = e
                continue
        if last_error:
            raise RuntimeError(f"上传附件失败: {last_error}") from last_error
        raise RuntimeError("上传附件失败")


# ---------------------------------------------------------------------------
# Jira 回写（report.md → 评论）
# ---------------------------------------------------------------------------

JIRA_POST_MARKER = "AI Bugfix 分析报告"


def extract_report_section(report_text: str, mode: str) -> str:
    """从 report 提取全文或「摘要」章节（兼容纯文本【摘要】与旧版 Markdown ## 摘要）。"""
    if mode != "summary":
        return report_text.strip()

    # 纯文本：【摘要】
    plain = re.compile(
        r"^【(摘要|Summary)】\s*$([\s\S]*?)(?=^【|\Z)",
        re.MULTILINE | re.IGNORECASE,
    )
    match = plain.search(report_text)
    if match:
        return match.group(2).strip()

    # 旧版 Markdown：## 摘要
    md = re.compile(
        r"^##\s*(摘要|Summary)\s*$([\s\S]*?)(?=^##\s|\Z)",
        re.MULTILINE | re.IGNORECASE,
    )
    match = md.search(report_text)
    if match:
        return match.group(2).strip()

    # fallback：取前 80 行
    lines = report_text.strip().splitlines()[:80]
    return "\n".join(lines).strip()


def format_jira_comment(issue_key: str, report_text: str) -> str:
    """
    格式化为 Jira Wiki 评论。
    report 为纯文本时用 {noformat} 原样展示；旧版 Markdown 报告同样兼容。
    """
    ts = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")
    header = (
        f"h3. {JIRA_POST_MARKER} — {issue_key}\n"
        f"_自动生成于 {ts}_\n\n"
    )
    body = report_text.strip()
    if len(body) > 30000:
        body = body[:30000] + "\n\n...(内容过长已截断)"
    return f"{header}{{noformat}}\n{body}\n{{noformat}}"


def post_report_to_jira(
    client: JiraClient,
    issue_key: str,
    case_dir: Path,
    mode: str = "full",
    attach: bool = True,
    force: bool = False,
) -> Dict[str, Any]:
    """将 report.md 提交到 Jira 评论，可选上传 patch/signatures。"""
    post_record = case_dir / "jira-post.json"
    if post_record.exists() and not force:
        existing = json.loads(post_record.read_text(encoding="utf-8"))
        if existing.get("comment_id"):
            print(f"→ 已回写过 Jira（comment_id={existing['comment_id']}），跳过。用 --force 重发")
            return existing

    report_path = case_dir / "report.md"
    if not report_path.is_file() or report_path.stat().st_size == 0:
        raise FileNotFoundError(f"report.md 不存在或为空: {report_path}")

    report_text = extract_report_section(
        report_path.read_text(encoding="utf-8"), mode
    )
    comment_body = format_jira_comment(issue_key, report_text)

    print(f"→ 提交 Jira 评论: {issue_key}（mode={mode}）")
    comment = client.add_comment(issue_key, comment_body)
    comment_id = comment.get("id", "")

    attachments: List[Dict[str, Any]] = []
    if attach:
        for name in ("patch.diff", "signatures/current.json"):
            fpath = case_dir / name
            if fpath.is_file() and fpath.stat().st_size > 0:
                print(f"  ↑ 附件: {name}")
                try:
                    att = client.upload_attachment(issue_key, fpath)
                    attachments.extend(att if isinstance(att, list) else [att])
                except RuntimeError as e:
                    print(f"  警告: 上传 {name} 失败: {e}", file=sys.stderr)

    result = {
        "issue_key": issue_key,
        "comment_id": comment_id,
        "comment_url": f"{client.base_url}/browse/{issue_key}",
        "mode": mode,
        "posted_at": datetime.now(timezone.utc).isoformat(),
        "attachments_count": len(attachments),
    }
    post_record.write_text(
        json.dumps(result, indent=2, ensure_ascii=False) + "\n",
        encoding="utf-8",
    )
    print(f"✓ 已回写 Jira 评论 (id={comment_id})")
    return result


def cmd_post_report(args: argparse.Namespace) -> int:
    cred_path = Path(args.credentials).expanduser()
    creds = load_credentials(cred_path)
    client = JiraClient(creds)
    issue_key = args.issue_key.upper()
    case_dir = CASES_DIR / issue_key

    if not case_dir.is_dir():
        print(f"错误: 工单目录不存在: {case_dir}", file=sys.stderr)
        return 1

    try:
        result = post_report_to_jira(
            client,
            issue_key,
            case_dir,
            mode=args.mode,
            attach=args.attach,
            force=args.force,
        )
        print(json.dumps(result, indent=2, ensure_ascii=False))
        return 0
    except (RuntimeError, FileNotFoundError) as e:
        print(f"错误: {e}", file=sys.stderr)
        return 1



def adf_to_text(node: Any) -> str:
    """将 Atlassian Document Format (ADF) 转为纯文本。"""
    if node is None:
        return ""
    if isinstance(node, str):
        return node
    if isinstance(node, list):
        return "".join(adf_to_text(n) for n in node)

    if not isinstance(node, dict):
        return str(node)

    node_type = node.get("type", "")
    text = node.get("text", "")

    if node_type == "text":
        return text
    if node_type == "hardBreak":
        return "\n"

    content = node.get("content", [])
    inner = adf_to_text(content)

    if node_type in ("paragraph", "heading", "listItem"):
        return inner + "\n"
    if node_type in ("bulletList", "orderedList", "blockquote"):
        return inner + "\n"
    if node_type == "codeBlock":
        return "```\n" + inner + "\n```\n"
    return inner


def parse_description(description: Any) -> str:
    if description is None:
        return ""
    if isinstance(description, str):
        return description.strip()
    if isinstance(description, dict):
        return adf_to_text(description).strip()
    return str(description).strip()


# Jira 描述中常见章节标题（【测试步骤】等）
_JIRA_SECTION_RULES: List[tuple] = [
    ("test_steps", [
        r"【测试步骤】", r"【复现步骤】", r"【操作步骤】",
        r"测试步骤\s*[:：]", r"复现步骤\s*[:：]",
        r"##\s*测试步骤", r"##\s*复现步骤",
    ]),
    ("actual", [
        r"【结果】", r"【实际结果】", r"【实际】",
        r"实际结果\s*[:：]", r"##\s*实际结果",
    ]),
    ("expected", [
        r"【预期】", r"【期望】", r"【期望结果】",
        r"预期结果\s*[:：]", r"##\s*期望结果", r"##\s*预期",
    ]),
]


def extract_jira_sections(text: str) -> Dict[str, str]:
    """
    从 Jira 描述文本中切分「测试步骤 / 结果 / 预期」等章节。
    便于 adb 测试阶段读取 test-steps.txt。
    """
    if not text or not text.strip():
        return {}

    # 找所有章节起点
    markers: List[tuple] = []  # (pos, key, marker_len)
    for key, patterns in _JIRA_SECTION_RULES:
        for pat in patterns:
            for m in re.finditer(pat, text, re.IGNORECASE):
                markers.append((m.start(), key, len(m.group(0))))

    if not markers:
        return {}

    markers.sort(key=lambda x: x[0])
    sections: Dict[str, str] = {}
    for i, (pos, key, mlen) in enumerate(markers):
        start = pos + mlen
        end = markers[i + 1][0] if i + 1 < len(markers) else len(text)
        body = text[start:end].strip()
        if body and key not in sections:
            sections[key] = body
    return sections


def write_test_steps_files(case_dir: Path, sections: Dict[str, str]) -> None:
    """写入 test-steps.txt，供 test_runner / Agent 使用。"""
    test_steps = sections.get("test_steps", "")
    if not test_steps:
        return
    header = (
        f"# 测试步骤 — {case_dir.name}\n"
        f"# 从 Jira 描述自动提取，Agent 可据此生成 test-adb.sh\n\n"
    )
    (case_dir / "test-steps.txt").write_text(
        header + test_steps + "\n", encoding="utf-8"
    )


def extract_reporter(issue: Dict[str, Any]) -> str:
    reporter = issue.get("fields", {}).get("reporter") or {}
    return reporter.get("emailAddress") or reporter.get("displayName") or ""


def extract_components(issue: Dict[str, Any]) -> List[str]:
    components = issue.get("fields", {}).get("components") or []
    return [c.get("name", "") for c in components if c.get("name")]


def extract_comments_text(issue: Dict[str, Any], max_comments: int = 5) -> str:
    """提取最近几条评论，有时复现步骤在评论里。"""
    comments = (
        issue.get("fields", {}).get("comment", {}).get("comments") or []
    )
    if not comments:
        return ""

    parts: List[str] = []
    for c in comments[-max_comments:]:
        author = (c.get("author") or {}).get("displayName", "unknown")
        created = c.get("created", "")
        body = parse_description(c.get("body"))
        if body:
            parts.append(f"### 评论 by {author} ({created})\n\n{body}")

    return "\n\n".join(parts)


# ---------------------------------------------------------------------------
# 附件分类与 key_snippet 提取
# ---------------------------------------------------------------------------

def classify_attachment(filename: str) -> str:
    name = filename.lower()
    if TOMBSTONE_PATTERN.search(name):
        return "tombstone"
    if ANR_PATTERN.search(name):
        return "anr"
    if DUMPSYS_PATTERN.search(name):
        return "dumpsys"
    if any(p.search(name) for p in LOGCAT_PATTERNS):
        return "logcat"
    return "other"


def pick_primary_logcat(files: List[Dict[str, Any]]) -> Optional[str]:
    """选出最可能的主 logcat 文件，用于复制为 after.logcat.txt。"""
    logcats = [f for f in files if f["type"] == "logcat"]
    if not logcats:
        return None

    def score(item: Dict[str, Any]) -> Tuple[int, int]:
        name = item["name"].lower()
        s = 0
        if "logcat" in name:
            s += 100
        if "main" in name:
            s += 50
        if "after" in name or "crash" in name:
            s += 30
        if name.endswith(".txt"):
            s += 10
        return (s, item.get("size", 0))

    logcats.sort(key=score, reverse=True)
    return logcats[0]["name"]


def extract_key_snippet(text: str, max_lines: int = 80) -> str:
    """
    从 logcat 文本中自动截取崩溃/ANR 关键片段。
    若找不到标记，返回空字符串（需人工填写）。
    """
    lines = text.splitlines()
    if not lines:
        return ""

    markers = CRASH_MARKERS + ANR_MARKERS
    hit_indices: List[int] = []
    for i, line in enumerate(lines):
        for marker in markers:
            if marker in line:
                hit_indices.append(i)
                break

    if not hit_indices:
        return ""

    start = max(0, hit_indices[0] - 5)
    end = min(len(lines), hit_indices[0] + max_lines)
    snippet_lines = lines[start:end]

    header = (
        "# 自动从 logcat 提取的关键片段（请核对/补充）\n"
        f"# 提取时间: {datetime.now(timezone.utc).isoformat()}\n\n"
    )
    return header + "\n".join(snippet_lines) + "\n"


# ---------------------------------------------------------------------------
# 工单包生成
# ---------------------------------------------------------------------------

def replace_issue_key_in_tree(case_dir: Path, issue_key: str) -> None:
    for path in case_dir.rglob("*"):
        if path.is_file() and path.suffix in (".json", ".md", ".txt"):
            content = path.read_text(encoding="utf-8")
            if "ABC-123" in content:
                path.write_text(
                    content.replace("ABC-123", issue_key), encoding="utf-8"
                )


def bootstrap_missing_files(case_dir: Path, issue_key: str) -> None:
    """
    补全工单目录缺失的模板文件（不覆盖已有 logs/issue.json 等）。
    修复 pipeline 先 mkdir 空目录导致 task.txt 未复制的问题。
    """
    template_files = [
        "task.txt",
        "report.md",
        "key_snippet.txt",
        "signatures/current.json",
    ]
    for rel in template_files:
        dst = case_dir / rel
        src = TEMPLATE_DIR / rel
        if dst.is_file() or not src.is_file():
            continue
        dst.parent.mkdir(parents=True, exist_ok=True)
        content = src.read_text(encoding="utf-8").replace("ABC-123", issue_key)
        dst.write_text(content, encoding="utf-8")


def ensure_case_dir(issue_key: str, force: bool = False) -> Path:
    case_dir = CASES_DIR / issue_key
    if case_dir.exists() and force:
        shutil.rmtree(case_dir)
    if not case_dir.exists():
        if not TEMPLATE_DIR.exists():
            raise FileNotFoundError(f"模板目录不存在: {TEMPLATE_DIR}")
        shutil.copytree(TEMPLATE_DIR, case_dir)
        replace_issue_key_in_tree(case_dir, issue_key)
    else:
        bootstrap_missing_files(case_dir, issue_key)
    return case_dir


def replace_issue_key_in_file(path: Path, issue_key: str) -> None:
    if path.is_file():
        content = path.read_text(encoding="utf-8")
        path.write_text(content.replace("ABC-123", issue_key), encoding="utf-8")


def build_issue_json(issue: Dict[str, Any], attachments_meta: List[Dict]) -> Dict:
    fields = issue.get("fields", {})
    key = issue.get("key", "")
    description = parse_description(fields.get("description"))

    env_raw = fields.get("environment") or ""
    if isinstance(env_raw, dict):
        env_text = adf_to_text(env_raw)
    else:
        env_text = str(env_raw) if env_raw else ""

    sections = extract_jira_sections(description)

    payload = {
        "key": key,
        "summary": fields.get("summary", ""),
        "description": description,
        "test_steps": sections.get("test_steps", ""),
        "actual": sections.get("actual", ""),
        "expected": sections.get("expected", ""),
        "status": (fields.get("status") or {}).get("name", ""),
        "priority": (fields.get("priority") or {}).get("name", ""),
        "components": extract_components(issue),
        "labels": fields.get("labels") or [],
        "reporter": extract_reporter(issue),
        "created": fields.get("created", ""),
        "updated": fields.get("updated", ""),
        "attachments": attachments_meta,
        "environment": {
            "raw": env_text,
        },
        "jira_url": f"{issue.get('_jira_base', '')}/browse/{key}",
    }
    return payload


def build_steps_md(issue: Dict[str, Any]) -> str:
    fields = issue.get("fields", {})
    key = issue.get("key", "")
    description = parse_description(fields.get("description"))
    sections = extract_jira_sections(description)
    comments = extract_comments_text(issue)
    env_raw = fields.get("environment") or ""
    if isinstance(env_raw, dict):
        env_text = adf_to_text(env_raw)
    else:
        env_text = str(env_raw) if env_raw else ""

    lines = [
        f"# 复现步骤 — {key}",
        "",
        "> 以下内容从 Jira 自动拉取，请核对并按需补充。",
        "",
        "## Jira 摘要",
        "",
        fields.get("summary", ""),
        "",
    ]

    if env_text.strip():
        lines.extend(["## 环境信息（Jira Environment 字段）", "", env_text.strip(), ""])

    if sections.get("test_steps"):
        lines.extend(["## 测试步骤（Jira 提取）", "", sections["test_steps"], ""])
    if sections.get("expected"):
        lines.extend(["## 期望结果（Jira 提取）", "", sections["expected"], ""])

    lines.extend(["## Jira 描述（原文）", ""])
    if description:
        lines.append(description)
    else:
        lines.append("（无描述）")

    if comments:
        lines.extend(["", "## Jira 评论（最近几条）", "", comments])

    lines.extend([
        "",
        "## 复现步骤（人工补充）",
        "",
        "1. ",
        "2. ",
        "3. ",
        "",
        "## 实际结果",
        "",
        "（崩溃 / ANR / 功能不符合预期）",
        "",
        "## 期望结果",
        "",
        "（正常行为描述）",
    ])
    return "\n".join(lines) + "\n"


def download_attachments(
    client: JiraClient,
    issue: Dict[str, Any],
    logs_dir: Path,
) -> List[Dict[str, Any]]:
    attachments = issue.get("fields", {}).get("attachment") or []
    results: List[Dict[str, Any]] = []

    for att in attachments:
        filename = att.get("filename", "unknown")
        content_url = att.get("content", "")
        size = att.get("size", 0)
        if not content_url:
            continue

        safe_name = re.sub(r"[^\w.\-]+", "_", filename)
        dest = logs_dir / safe_name

        print(f"  ↓ {filename} ({size} bytes)")
        data = client.download_attachment(content_url)
        dest.write_bytes(data)

        file_type = classify_attachment(filename)
        results.append({
            "name": safe_name,
            "original_name": filename,
            "path": f"logs/{safe_name}",
            "type": file_type,
            "size": len(data),
            "jira_attachment_id": att.get("id"),
        })

    return results


def build_manifest(issue_key: str, files: List[Dict[str, Any]]) -> Dict:
    primary = pick_primary_logcat(files)
    manifest_files = []
    for f in files:
        manifest_files.append({
            "name": f["name"],
            "type": f["type"],
            "size": f["size"],
            "description": f"从 Jira 附件下载: {f.get('original_name', f['name'])}",
        })

    optional = [f["name"] for f in files if f["name"] != primary and f["type"] != "logcat"]
    optional += [
        name for name in ("tombstone_01.txt", "anr_01.txt", "dumpsys_activity.txt")
        if not any(f["name"] == name for f in files)
    ]

    return {
        "issue_key": issue_key,
        "collected_at": datetime.now(timezone.utc).isoformat(),
        "source": "jira",
        "primary_logcat": primary,
        "files": manifest_files,
        "optional_files": optional,
        "key_snippet": "../key_snippet.txt",
    }


# ---------------------------------------------------------------------------
# 子命令
# ---------------------------------------------------------------------------

def cmd_login(args: argparse.Namespace) -> int:
    cred_path = Path(args.credentials).expanduser()
    prompt_login(cred_path)
    if args.test:
        args.credentials = str(cred_path)
        return cmd_test(args)
    return 0


def cmd_test(args: argparse.Namespace) -> int:
    cred_path = Path(args.credentials).expanduser()
    creds = load_credentials(cred_path)
    client = JiraClient(creds)
    user = client._request(f"/rest/api/{client.api_version}/myself")
    print(f"✓ 连接成功 (API v{client.api_version})")
    print(f"  URL:   {creds['url']}")
    print(f"  用户:  {user.get('displayName', user.get('emailAddress', 'unknown'))}")
    return 0


def cmd_show(args: argparse.Namespace) -> int:
    cred_path = Path(args.credentials).expanduser()
    creds = load_credentials(cred_path)
    client = JiraClient(creds)
    issue = client.get_issue(args.issue_key)
    fields = issue.get("fields", {})
    attachments = fields.get("attachment") or []

    print(f"Issue:    {issue.get('key')}")
    print(f"Summary:  {fields.get('summary', '')}")
    print(f"Status:   {(fields.get('status') or {}).get('name', '')}")
    print(f"Priority: {(fields.get('priority') or {}).get('name', '')}")
    print(f"附件 ({len(attachments)}):")
    for att in attachments:
        print(f"  - {att.get('filename')} ({att.get('size', 0)} bytes)")
    return 0


def cmd_pull(args: argparse.Namespace) -> int:
    cred_path = Path(args.credentials).expanduser()
    creds = load_credentials(cred_path)
    client = JiraClient(creds)
    issue_key = args.issue_key.upper()

    print(f"→ 拉取 Jira Issue: {issue_key}")
    issue = client.get_issue(issue_key)
    issue["_jira_base"] = creds["url"]

    case_dir = ensure_case_dir(issue_key, force=args.force)
    logs_dir = case_dir / "logs"
    logs_dir.mkdir(parents=True, exist_ok=True)

    # 清空旧日志（保留 00_manifest.json 占位会被覆盖）
    for f in logs_dir.iterdir():
        if f.is_file():
            f.unlink()

    print("→ 下载附件...")
    files_meta = download_attachments(client, issue, logs_dir)

    # 主 logcat → after.logcat.txt
    primary = pick_primary_logcat(files_meta)
    if primary:
        src = logs_dir / primary
        dst = logs_dir / "after.logcat.txt"
        if primary != "after.logcat.txt":
            shutil.copy2(src, dst)
        print(f"→ 主 logcat: {primary} → after.logcat.txt")
    else:
        print("→ 警告: 未识别到 logcat 类附件，请手动放入 logs/after.logcat.txt")

    # 写 issue.json / steps.md / manifest
    attachments_for_issue = [
        {
            "name": f["name"],
            "path": f["path"],
            "type": f["type"],
            "description": f"Jira 附件: {f.get('original_name', f['name'])}",
        }
        for f in files_meta
    ]
    issue_json = build_issue_json(issue, attachments_for_issue)
    (case_dir / "issue.json").write_text(
        json.dumps(issue_json, indent=2, ensure_ascii=False) + "\n",
        encoding="utf-8",
    )
    (case_dir / "steps.md").write_text(build_steps_md(issue), encoding="utf-8")

    sections = extract_jira_sections(issue_json.get("description", ""))
    write_test_steps_files(case_dir, sections)
    if sections.get("test_steps"):
        print("→ 已提取 Jira 测试步骤 → test-steps.txt")

    manifest = build_manifest(issue_key, files_meta)
    (logs_dir / "00_manifest.json").write_text(
        json.dumps(manifest, indent=2, ensure_ascii=False) + "\n",
        encoding="utf-8",
    )

    # 自动提取 key_snippet
    after_logcat = logs_dir / "after.logcat.txt"
    if after_logcat.exists() and not args.skip_snippet:
        text = after_logcat.read_text(encoding="utf-8", errors="replace")
        snippet = extract_key_snippet(text)
        snippet_path = case_dir / "key_snippet.txt"
        if snippet:
            snippet_path.write_text(snippet, encoding="utf-8")
            print("→ 已自动生成 key_snippet.txt")
        else:
            print("→ 未能自动提取 key_snippet，请手动填写 key_snippet.txt")

    print()
    print(f"✓ 工单包已就绪: {case_dir}")
    print(f"  附件: {len(files_meta)} 个")
    bootstrap_missing_files(case_dir, issue_key)
    print(f"  下一步: ./ai-bugfix/run-bugfix.sh {issue_key}")
    return 0


def cmd_search(args: argparse.Namespace) -> int:
    cred_path = Path(args.credentials).expanduser()
    creds = load_credentials(cred_path)
    client = JiraClient(creds)
    result = client.search_issues(args.jql, max_results=args.max_results)
    if args.json:
        print(json.dumps(result, indent=2, ensure_ascii=False))
        return 0
    issues = result.get("issues") or []
    print(f"共 {result.get('total', len(issues))} 条，返回 {len(issues)} 条")
    for item in issues:
        fields = item.get("fields") or {}
        status = (fields.get("status") or {}).get("name", "")
        summary = fields.get("summary", "")
        print(f"{item.get('key')}\t{status}\t{summary}")
    return 0


# ---------------------------------------------------------------------------
# CLI 入口
# ---------------------------------------------------------------------------

def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Jira 工单拉取工具 — 登录并下载 Issue + 日志附件",
    )
    parser.add_argument(
        "--credentials", "-c",
        default=str(DEFAULT_CREDENTIAL_PATH),
        help=f"凭证文件路径（默认: {DEFAULT_CREDENTIAL_PATH}）",
    )

    sub = parser.add_subparsers(dest="command", required=True)

    p_login = sub.add_parser("login", help="交互式登录并保存凭证")
    p_login.add_argument("--test", action="store_true", help="登录后立即测试连接")
    p_login.set_defaults(func=cmd_login)

    p_test = sub.add_parser("test", help="测试 Jira 连接")
    p_test.set_defaults(func=cmd_test)

    p_show = sub.add_parser("show", help="查看 Issue 摘要（不下载）")
    p_show.add_argument("issue_key", help="Jira Issue Key，如 ABC-123")
    p_show.set_defaults(func=cmd_show)

    p_pull = sub.add_parser("pull", help="拉取 Issue 并填充工单包")
    p_pull.add_argument("issue_key", help="Jira Issue Key，如 ABC-123")
    p_pull.add_argument(
        "--force", action="store_true",
        help="若工单目录已存在则删除重建",
    )
    p_pull.add_argument(
        "--skip-snippet", action="store_true",
        help="跳过 key_snippet 自动提取",
    )
    p_pull.set_defaults(func=cmd_pull)

    p_search = sub.add_parser("search", help="JQL 搜索 Issue 列表")
    p_search.add_argument("jql", help='JQL 查询，如 project=STSAE AND status=Open')
    p_search.add_argument("--max-results", type=int, default=50)
    p_search.add_argument("--json", action="store_true", help="输出完整 JSON")
    p_search.set_defaults(func=cmd_search)

    p_post = sub.add_parser("post-report", help="将 report.md 回写到 Jira 评论")
    p_post.add_argument("issue_key", help="Jira Issue Key")
    p_post.add_argument(
        "--mode", choices=["full", "summary"], default="full",
        help="full=完整 report；summary=仅摘要章节",
    )
    p_post.add_argument(
        "--attach", action="store_true", default=True,
        help="同时上传 patch.diff 和 signatures/current.json（默认开启）",
    )
    p_post.add_argument(
        "--no-attach", dest="attach", action="store_false",
        help="不上传附件",
    )
    p_post.add_argument("--force", action="store_true", help="重复回写（忽略 jira-post.json）")
    p_post.set_defaults(func=cmd_post_report)

    return parser


def main() -> int:
    parser = build_parser()
    args = parser.parse_args()
    try:
        return args.func(args)
    except FileNotFoundError as e:
        print(f"错误: {e}", file=sys.stderr)
        return 1
    except (RuntimeError, ValueError) as e:
        print(f"错误: {e}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
