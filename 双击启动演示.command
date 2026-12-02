#!/bin/zsh
set -e
cd "$(dirname "$0")"
export PATH="$HOME/.local/bin:/opt/homebrew/bin:/usr/local/bin:$PATH"
export EMBEDDING_BACKEND=local GATEWAY_MANAGED_ACTIONS=false
export UPSTREAM_MODE=mock LANGSMITH_TRACING=false LANGCHAIN_TRACING_V2=false
if ! command -v uv >/dev/null; then
  echo "请先安装 uv，然后重新双击此文件。"
  exit 1
fi
if ! uv sync --locked --offline; then
  echo "本机缺少锁定依赖，正在准备首次运行环境。"
  uv sync --locked
fi
exec .venv/bin/python scripts/launch_demo.py
