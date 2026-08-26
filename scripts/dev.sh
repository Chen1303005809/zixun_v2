#!/usr/bin/env bash
set -euo pipefail

PROJECT_DIR="$(cd "$(dirname "$0")/.." && pwd)"
PYTHON="$PROJECT_DIR/.venv/bin/python"

if [[ ! -x "$PYTHON" ]]; then
  echo "Python 3.12 virtual environment is missing: $PROJECT_DIR/.venv" >&2
  echo "Create it with: python3.12 -m venv .venv && .venv/bin/python -m pip install -e '.[dev]'" >&2
  exit 1
fi

cleanup() {
  kill "${API_PID:-}" "${WORKER_PID:-}" "${VITE_PID:-}" 2>/dev/null || true
}
trap cleanup EXIT INT TERM

cd "$PROJECT_DIR"
"$PYTHON" -m zixun_v2.cli init
"$PYTHON" -m uvicorn zixun_v2.api.app:app --host 127.0.0.1 --port 8000 &
API_PID=$!
"$PYTHON" -m zixun_v2.cli worker &
WORKER_PID=$!
if [[ ! -x "$PROJECT_DIR/frontend/node_modules/.bin/vite" ]]; then
  echo "Frontend dependencies are missing. Run: cd frontend && npm install" >&2
  exit 1
fi
(cd "$PROJECT_DIR/frontend" && npm run dev -- --host 127.0.0.1 --port 5173) &
VITE_PID=$!
wait
