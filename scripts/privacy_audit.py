# -*- coding: utf-8 -*-
"""强制隐私审计脚本：推送仓库前扫描所有 Git 追踪文件，确保零个人隐私或密钥泄露。"""

import base64
from pathlib import Path
import re
import subprocess
import sys

ROOT = Path(__file__).resolve().parent.parent

# 使用编码形式存放个人敏感特征，避免审计脚本自身包含明文个人词
_ENCODED_LITERALS = [
    b"QzpcVXNlcnNccGM=",
    b"QzovVXNlcnMvcGM=",
    b"MTUxMQ==",
    b"MDkyNQ==",
    b"MzI2",
    b"5aSc54We5LqR",
    b"6IuP6I+y",
    b"c3VmZWk=",
    b"eWVzaGF5dW4=",
    b"5rqQ6b6Z",
    b"Z295bw==",
    b"R295bw==",
    b"Z21haWwuY29t",
    b"NDcuMTc4Lg==",
    b"MTIyLjEzMy4=",
    b"MjE5LjEwNC4=",
    b"MTM4LjY0Lg==",
    b"UnJtdXlnQ0hxVlNV",
]

_SECRET_PATTERNS = [
    re.compile(r"ghp_[A-Za-z0-9]{20,}"),
    re.compile(r"github_pat_[A-Za-z0-9_]{20,}"),
    re.compile(r"(?i)[\"']?(password|passwd|uuid|secret|token|api_key)[\"']?\s*[:=]\s*[\"']?[A-Za-z0-9_\-+/=]{12,}"),
]

_PLACEHOLDER_WORDS = (
    "your_token_here",
    "example",
    "placeholder",
    "change_me",
    "dummy",
    "fake_",
    "00000000-0000-0000",
    "demo_pass",
)


def has_secret_leak(line: str) -> str:
    """检查单行文本是否命中高风险凭据模式（自动跳过文档示例占位词）。"""
    low = line.lower()
    if any(w in low for w in _PLACEHOLDER_WORDS):
        return ""
    for pat in _SECRET_PATTERNS:
        if pat.search(line):
            return pat.pattern
    return ""


def _tracked_files() -> list[Path]:
    out = subprocess.check_output(
        ["git", "ls-files", "-z"],
        cwd=str(ROOT),
    )
    items = [x for x in out.decode("utf-8", errors="ignore").split("\0") if x]
    return [ROOT / item for item in items]


def main() -> int:
    literals = [base64.b64decode(item).decode("utf-8") for item in _ENCODED_LITERALS]
    violations: list[str] = []

    for fpath in _tracked_files():
        if not fpath.is_file():
            continue
        rel = fpath.relative_to(ROOT).as_posix()
        if rel in ("config.local.json", "state.json") or rel.startswith(("runtime/", "logs/", "archive/")):
            violations.append(f"[FORBIDDEN_TRACKED_FILE] {rel}")
            continue
        try:
            text = fpath.read_text(encoding="utf-8")
        except UnicodeDecodeError:
            continue

        for idx, line in enumerate(text.splitlines(), start=1):
            for lit in literals:
                if lit in line:
                    violations.append(f"[PERSONAL_LITERAL] {rel}:{idx} matched sensitive token")
            hit_pat = has_secret_leak(line)
            if hit_pat:
                violations.append(f"[SECRET_PATTERN] {rel}:{idx} matched {hit_pat}")

    if violations:
        print("PRIVACY AUDIT FAILED! Found violations:")
        for v in violations:
            print("  -", v)
        return 1

    print("PRIVACY AUDIT PASSED: 0 personal or secret leaks in tracked files.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
