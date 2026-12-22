#!/usr/bin/env bash
set -euo pipefail

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$ROOT_DIR"

if [[ ! -f .env ]]; then
  echo "ERROR: .env not found. Copy .env.example to .env and set JARVISLABS_API_KEY (or run python3 scripts/setup_env.py --key-file <path>)." >&2
  exit 1
fi

PYTHON_BIN="python3"
if [[ -x ".venv/bin/python" ]]; then
  PYTHON_BIN=".venv/bin/python"
elif ! python3 -c "import yaml" >/dev/null 2>&1; then
  python3 -m venv .venv
  .venv/bin/pip install -q pyyaml
  PYTHON_BIN=".venv/bin/python"
fi

ANALYSE=0
BOOTSTRAP_ARGS=()
for arg in "$@"; do
  case "$arg" in
    --analyse)
      ANALYSE=1
      ;;
    --all)
      ANALYSE=1
      BOOTSTRAP_ARGS+=(--wait)
      ;;
    *)
      BOOTSTRAP_ARGS+=("$arg")
      ;;
  esac
done

DOCKER=(docker)
if ! docker info >/dev/null 2>&1; then
  DOCKER=(sudo docker)
fi

mkdir -p data/gateway data/gap-analysis
if [[ "$(id -u)" -eq 0 ]]; then
  GATEWAY_UID_VALUE="$(awk -F= '/^GATEWAY_UID=/{print $2}' .env | tail -1)"
  GATEWAY_GID_VALUE="$(awk -F= '/^GATEWAY_GID=/{print $2}' .env | tail -1)"
  GAP_UID_VALUE="$(awk -F= '/^GAP_UID=/{print $2}' .env | tail -1)"
  GAP_GID_VALUE="$(awk -F= '/^GAP_GID=/{print $2}' .env | tail -1)"
  if [[ -n "${GATEWAY_UID_VALUE}" && -n "${GATEWAY_GID_VALUE}" ]]; then
    chown -R "${GATEWAY_UID_VALUE}:${GATEWAY_GID_VALUE}" data/gateway
  fi
  if [[ -n "${GAP_UID_VALUE}" && -n "${GAP_GID_VALUE}" ]]; then
    chown -R "${GAP_UID_VALUE}:${GAP_GID_VALUE}" data/gap-analysis
  fi
fi
"${DOCKER[@]}" compose up -d --build
"$PYTHON_BIN" scripts/bootstrap_elmo.py "${BOOTSTRAP_ARGS[@]}"

if [[ "$ANALYSE" -eq 1 ]]; then
  echo "Running the Phase 2 gap analysis (draft-only)..."
  "${DOCKER[@]}" compose run --rm gap-run
  echo "Report: data/gap-analysis/latest/report.md"
  echo "Actions: data/gap-analysis/latest/actions.json"
fi
