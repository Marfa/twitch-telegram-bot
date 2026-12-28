#!/usr/bin/env python3
"""stdio Infisical MCP bridge for Cursor.

Remote https://app.infisical.com/api/mcp needs OAuth Client ID Metadata Document;
Cursor only does Dynamic Client Registration → "offers no sign-in".

This runs the official local server (`npx -y @infisical/mcp`) with creds from
encrypted `.env` via dotenvx (same custody as VIADUCT / PingZen tokens).

Required in `.env` (universal-auth, recommended):
  INFISICAL_UNIVERSAL_AUTH_CLIENT_ID
  INFISICAL_UNIVERSAL_AUTH_CLIENT_SECRET

Or access-token:
  INFISICAL_AUTH_METHOD=access-token
  INFISICAL_TOKEN=…

Optional: INFISICAL_HOST_URL, INFISICAL_ENABLED_TOOLS, INFISICAL_MASK_SECRET_VALUES
"""
from __future__ import annotations

import os
import shutil
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
# Cursor/Grok MCP PATH is often minimal; Node was installed under ~/.local.
os.environ["PATH"] = (
    str(Path.home() / ".local" / "bin")
    + os.pathsep
    + os.environ.get("PATH", "")
)
ENV_KEYS = (
    "INFISICAL_AUTH_METHOD",
    "INFISICAL_UNIVERSAL_AUTH_CLIENT_ID",
    "INFISICAL_UNIVERSAL_AUTH_CLIENT_SECRET",
    "INFISICAL_TOKEN",
    "INFISICAL_HOST_URL",
    "INFISICAL_ENABLED_TOOLS",
    "INFISICAL_MASK_SECRET_VALUES",
)


def _dotenvx_get(key: str) -> str:
    if not shutil.which("dotenvx"):
        return ""
    env = os.environ.copy()
    env.pop(key, None)
    try:
        out = subprocess.check_output(
            ["dotenvx", "get", key, "-f", str(ROOT / ".env")],
            cwd=str(ROOT),
            env=env,
            stderr=subprocess.DEVNULL,
            text=True,
        ).strip()
    except (subprocess.CalledProcessError, OSError):
        return ""
    if not out or "missing" in out.lower():
        return ""
    return out


def main() -> int:
    for key in ENV_KEYS:
        if os.environ.get(key):
            continue
        val = _dotenvx_get(key)
        if val:
            os.environ[key] = val

    method = (os.environ.get("INFISICAL_AUTH_METHOD") or "universal-auth").strip().lower()
    if method == "access-token":
        if not os.environ.get("INFISICAL_TOKEN"):
            print(
                "mcp_infisical_stdio: INFISICAL_TOKEN missing "
                "(dotenvx set INFISICAL_AUTH_METHOD access-token + INFISICAL_TOKEN)",
                file=sys.stderr,
            )
            return 1
    else:
        if not (
            os.environ.get("INFISICAL_UNIVERSAL_AUTH_CLIENT_ID")
            and os.environ.get("INFISICAL_UNIVERSAL_AUTH_CLIENT_SECRET")
        ):
            print(
                "mcp_infisical_stdio: set INFISICAL_UNIVERSAL_AUTH_CLIENT_ID + "
                "INFISICAL_UNIVERSAL_AUTH_CLIENT_SECRET in encrypted .env "
                "(Machine Identity → Universal Auth)",
                file=sys.stderr,
            )
            return 1

    npx = shutil.which("npx")
    if not npx:
        print("mcp_infisical_stdio: npx not found (install Node.js)", file=sys.stderr)
        return 1

    os.environ.setdefault("INFISICAL_HOST_URL", "https://app.infisical.com")
    os.execvp(npx, [npx, "-y", "@infisical/mcp"])
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
