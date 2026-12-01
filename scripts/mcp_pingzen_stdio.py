#!/usr/bin/env python3
"""Local stdio MCP (NDJSON) for PingZen maintenance tools.

Discovery uses bundled schemas (no network). tools/call hits PingZen HTTP
with Bearer from .cursor/mcp-pingzen.headers.

mcp.json must use /usr/bin/python3 — MCP spawn PATH is often /usr/bin:/bin
and has no `python`. Server key should stay off historical OAuth URL identity
when possible (see mcp.json name).
"""
from __future__ import annotations

import json
import os
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

PINGZEN_URL = os.environ.get("PINGZEN_MCP_URL", "https://pingzen.dev/mcp/").rstrip("/") + "/"
ROOT = Path(__file__).resolve().parents[1]
HEADERS_FILE = ROOT / ".cursor" / "mcp-pingzen.headers"
ENV_FILE = ROOT / ".cursor" / "mcp-env.local.sh"
SCHEMAS_FILE = Path(__file__).resolve().parent / "pingzen_tool_schemas.json"
LOG_FILE = ROOT / ".cursor" / "mcp-pingzen-stdio.log"
SERVER_NAME = "pingzen-local"
SERVER_VERSION = "1.3.0"
PROTOCOL_VERSION = "2024-11-05"


def _log(msg: str) -> None:
    try:
        LOG_FILE.parent.mkdir(parents=True, exist_ok=True)
        with LOG_FILE.open("a", encoding="utf-8") as fh:
            fh.write(f"{time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime())} {msg}\n")
    except OSError:
        pass


def _token() -> str:
    tok = (os.environ.get("PINGZEN_MCP_TOKEN") or "").strip()
    if tok and not tok.startswith("${"):
        return tok
    if HEADERS_FILE.is_file():
        for line in HEADERS_FILE.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if not line or line.startswith("#"):
                continue
            if line.lower().startswith("authorization:"):
                val = line.split(":", 1)[1].strip()
                if val.lower().startswith("bearer "):
                    val = val[7:].strip()
                if val and not val.startswith("${"):
                    return val
    if ENV_FILE.is_file():
        for line in ENV_FILE.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if line.startswith("export PINGZEN_MCP_TOKEN="):
                raw = line.split("=", 1)[1].strip().strip("'").strip('"')
                if raw and not raw.startswith("${"):
                    return raw
    _log("missing token")
    sys.stderr.write(
        "mcp_pingzen_stdio: missing PINGZEN_MCP_TOKEN — "
        "run ./scripts/sync-cursor-mcp-env.sh\n"
    )
    sys.stderr.flush()
    sys.exit(1)


def _tools() -> list[dict[str, Any]]:
    return json.loads(SCHEMAS_FILE.read_text(encoding="utf-8"))


def _parse_http_body(raw: bytes, content_type: str) -> dict | None:
    text = raw.decode("utf-8", errors="replace").strip()
    if not text:
        return None
    if "text/event-stream" in (content_type or ""):
        last = None
        for line in text.splitlines():
            if line.startswith("data:"):
                payload = line[5:].strip()
                if payload and payload != "[DONE]":
                    last = json.loads(payload)
        return last
    return json.loads(text)


def _http(msg: dict[str, Any], token: str) -> dict[str, Any] | None:
    data = json.dumps(msg, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(
        PINGZEN_URL,
        data=data,
        method="POST",
        headers={
            "Authorization": f"Bearer {token}",
            "Content-Type": "application/json",
            "Accept": "application/json, text/event-stream",
            "User-Agent": f"twitch-telegram-mcp-pingzen-stdio/{SERVER_VERSION}",
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=120) as resp:
            return _parse_http_body(resp.read(), resp.headers.get("Content-Type", ""))
    except urllib.error.HTTPError as e:
        err_body = e.read().decode("utf-8", errors="replace")
        payload: dict[str, Any] = {
            "jsonrpc": "2.0",
            "error": {
                "code": -32000,
                "message": f"PingZen HTTP {e.code}: {err_body[:500]}",
            },
        }
        if "id" in msg:
            payload["id"] = msg["id"]
        return payload
    except Exception as exc:  # noqa: BLE001
        payload = {
            "jsonrpc": "2.0",
            "error": {"code": -32000, "message": f"PingZen request failed: {exc}"},
        }
        if "id" in msg:
            payload["id"] = msg["id"]
        return payload


def _dispatch(msg: dict[str, Any], token: str, tools: list[dict[str, Any]]) -> dict[str, Any] | None:
    method = msg.get("method")
    req_id = msg.get("id", None)
    if req_id is None and method and not str(method).startswith("rpc."):
        return None

    if method == "initialize":
        return {
            "jsonrpc": "2.0",
            "id": req_id,
            "result": {
                "protocolVersion": PROTOCOL_VERSION,
                "capabilities": {"tools": {}},
                "serverInfo": {"name": SERVER_NAME, "version": SERVER_VERSION},
            },
        }
    if method == "notifications/initialized":
        return None
    if method == "ping":
        return {"jsonrpc": "2.0", "id": req_id, "result": {}}
    if method == "tools/list":
        return {"jsonrpc": "2.0", "id": req_id, "result": {"tools": tools}}
    if method == "tools/call":
        params = msg.get("params") or {}
        name = params.get("name") or ""
        allowed = {t.get("name") for t in tools}
        if name not in allowed:
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {
                    "content": [{"type": "text", "text": f"unknown tool: {name}"}],
                    "isError": True,
                },
            }
        return _http(msg, token)
    if method is None and "result" in msg:
        return None
    return {
        "jsonrpc": "2.0",
        "id": req_id,
        "error": {"code": -32601, "message": f"Method not found: {method}"},
    }


def main() -> None:
    _log(f"start pid={os.getpid()} argv={sys.argv!r} cwd={os.getcwd()!r}")
    token = _token()
    tools = _tools()
    _log(f"ready tools={len(tools)} token_len={len(token)}")
    for raw in sys.stdin:
        line = raw.strip()
        if not line:
            continue
        try:
            msg = json.loads(line)
        except json.JSONDecodeError as exc:
            sys.stdout.write(
                json.dumps(
                    {
                        "jsonrpc": "2.0",
                        "id": None,
                        "error": {"code": -32700, "message": f"Parse error: {exc}"},
                    }
                )
                + "\n"
            )
            sys.stdout.flush()
            continue
        if not isinstance(msg, dict):
            continue
        method = msg.get("method")
        _log(f"recv method={method!r} id={msg.get('id')!r}")
        resp = _dispatch(msg, token, tools)
        if resp is not None:
            sys.stdout.write(json.dumps(resp, ensure_ascii=False) + "\n")
            sys.stdout.flush()
            _log(f"sent method={method!r} keys={list(resp.keys())}")


if __name__ == "__main__":
    try:
        main()
    except Exception as exc:  # noqa: BLE001
        _log(f"fatal {exc!r}")
        raise
