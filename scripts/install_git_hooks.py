#!/usr/bin/env python3
import stat
import subprocess
from pathlib import Path

HOOK = """#!/bin/sh
set -eu
cd "$(git rev-parse --show-toplevel)"
exec python3 scripts/check_secrets.py --staged
"""


def install(root):
    result = subprocess.check_output(["git", "-C", str(root), "rev-parse", "--git-path", "hooks"], text=True)
    path = root / result.strip() / "pre-commit"
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.exists() and path.read_text() != HOOK:
        raise SystemExit("已有不同的 pre-commit 钩子，请保留并手动串联扫描命令。")
    path.write_text(HOOK)
    path.chmod(path.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    print("pre-commit 泄密扫描钩子已安装。")


if __name__ == "__main__":
    install(Path(__file__).resolve().parents[1])
