#!/usr/bin/env bash
set -euo pipefail

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$ROOT_DIR"

# The gateway pins FastAPI/Starlette 0.4x; the MCP SDK on Python >=3.14 wants a
# newer Starlette. Keep the two test environments separate.
if [[ ! -x .venv-gateway/bin/python ]]; then
  python3 -m venv .venv-gateway
fi
.venv-gateway/bin/pip install -q -r services/llm-gateway/requirements.txt
.venv-gateway/bin/python -m pytest services/llm-gateway/tests -q

if [[ ! -x .venv-gap/bin/python ]]; then
  python3 -m venv .venv-gap
fi
.venv-gap/bin/pip install -q -r services/gap-analyser/requirements-dev.txt
.venv-gap/bin/python -m pytest services/gap-analyser/tests -q
