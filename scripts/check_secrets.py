#!/usr/bin/env python3
"""Inspect the publishable tree, or the actual added/modified index blobs for pre-commit."""
import argparse
import re
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
RULES = {
    "密钥格式": rb"(?<![\w-])(?:sk-(?:proj-|ant-)?[A-Za-z0-9_-]{16,}|gh[pousr]_[A-Za-z0-9]{20,}|AKIA[A-Z0-9]{16}|xox[bpas]-[\w-]{16,})",
    "私钥": rb"-----BEGIN (?:RSA |EC |OPENSSH |DSA )?PRIVATE KEY-----",
    "凭据赋值": rb"""(?i)\b(?:api[_-]?key|access[_-]?token|client[_-]?secret|password)\s*["']?\s*[:=]\s*["']?(?!example\b|placeholder\b|changeme\b)[a-z0-9_+/-]{16,}""",
    "本机用户路径": rb"(?:/(?:Users|home)/[^/\s]+|[A-Za-z]:\\Users\\[^\\\s]+)",
    "临时隧道域名": rb"(?i)\b[a-z0-9-]+\.(?:trycloudflare\.com|ngrok(?:-free)?\.(?:app|io|dev)|loca\.lt|loclx\.io)\b",
    "邮箱地址": rb"(?i)\b[a-z0-9._%+-]+@[a-z0-9.-]+\.[a-z]{2,}\b",
}
PATTERNS = {label: re.compile(pattern) for label, pattern in RULES.items()}


def git(root, *args):
    return subprocess.check_output(["git", "-C", str(root), *args])


def scan(root, staged=False):
    names = (git(root, "diff", "--cached", "--name-only", "--diff-filter=ACMRT", "-z")
             if staged else git(root, "ls-files", "--cached", "--others", "--exclude-standard", "-z"))
    count, findings = 0, []
    for raw in sorted(set(names.split(b"\0")) - {b""}):
        name = raw.decode("utf-8", "surrogateescape")
        path = root / name
        if staged:
            data = git(root, "show", ":" + name)
        elif path.is_symlink():
            data = bytes(path.readlink())
        elif path.is_file():
            data = path.read_bytes()
        else:
            continue
        count += 1
        for label, pattern in PATTERNS.items():
            for match in pattern.finditer(data):
                findings.append((name, data.count(b"\n", 0, match.start()) + 1, label))
    return count, findings


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--staged", action="store_true")
    args = parser.parse_args()
    count, findings = scan(ROOT, args.staged)
    for name, line, label in findings:
        print(f"{name}:{line} [{label}]")
    print(f"扫描 {count} 个文件，发现 {len(findings)} 处。")
    sys.exit(bool(findings))
