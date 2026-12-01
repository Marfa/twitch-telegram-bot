#!/usr/bin/env bash
# Optional launcher — mcp.json calls python3 mcp_pingzen_stdio.py directly
# (same as vps-db). Kept for manual runs / Windows parity docs.
set -euo pipefail
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
HDR="${ROOT}/.cursor/mcp-pingzen.headers"

if [[ ! -f "$HDR" ]]; then
  if [[ -f "${ROOT}/.cursor/mcp-env.local.sh" ]]; then
    # shellcheck disable=SC1091
    source "${ROOT}/.cursor/mcp-env.local.sh"
  elif command -v dotenvx >/dev/null 2>&1; then
    PINGZEN_MCP_TOKEN="$(
      unset PINGZEN_MCP_TOKEN 2>/dev/null || true
      dotenvx get PINGZEN_MCP_TOKEN -f "${ROOT}/.env" 2>/dev/null || true
    )"
    export PINGZEN_MCP_TOKEN
  fi
  if [[ -z "${PINGZEN_MCP_TOKEN:-}" ]]; then
    echo "mcp-pingzen: missing PINGZEN_MCP_TOKEN — run ./scripts/sync-cursor-mcp-env.sh" >&2
    exit 1
  fi
  umask 077
  mkdir -p "${ROOT}/.cursor"
  printf 'Authorization: Bearer %s\n' "$PINGZEN_MCP_TOKEN" >"$HDR"
  chmod 600 "$HDR"
fi

if command -v python3 >/dev/null 2>&1; then
  PY=python3
elif command -v python >/dev/null 2>&1; then
  PY=python
else
  echo "mcp-pingzen: python3/python not found" >&2
  exit 1
fi

exec "$PY" "${ROOT}/scripts/mcp_pingzen_stdio.py"
