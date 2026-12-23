"""Streamlabs Desktop Remote Control (SockJS + JSON-RPC)."""
from __future__ import annotations

import json
import random
import string
import time
import urllib.request
from typing import Any

from ws import WsClient, set_timeout


def _rand(n: int) -> str:
    alphabet = string.ascii_letters + string.digits
    return "".join(random.choice(alphabet) for _ in range(n))


class StreamlabsClient:
    def __init__(
        self,
        host: str = "127.0.0.1",
        port: int = 59650,
        token: str = "",
    ) -> None:
        self.host = host
        self.port = port
        self.token = token
        self.ws: WsClient | None = None
        self._req = 0
        self.live = False
        self.sources: list[dict[str, Any]] = []
        self.peaks: dict[str, float] = {}
        self.muted: dict[str, bool] = {}
        self._subs: dict[str, str] = {}

    def connect(self) -> None:
        self.close()
        info_url = f"http://{self.host}:{self.port}/api/info"
        with urllib.request.urlopen(info_url, timeout=4) as resp:
            resp.read()
        server = "000"
        session = _rand(8)
        url = f"ws://{self.host}:{self.port}/api/{server}/{session}/websocket"
        ws = WsClient(url)
        ws.connect()
        opened = ws.recv_text()
        if opened != "o":
            raise ConnectionError("streamlabs sockjs open failed")
        self.ws = ws
        if not self.token:
            raise ConnectionError("streamlabs token required")
        ok = self.rpc("auth", "TcpServerService", [self.token])
        if ok is False:
            raise ConnectionError("streamlabs auth failed")
        self.refresh_sources()
        self.subscribe_status()
        self.refresh_live()

    def close(self) -> None:
        if self.ws is not None:
            self.ws.close()
            self.ws = None

    def refresh_sources(self) -> None:
        raw = self.rpc("getSources", "AudioService", [])
        items = raw if isinstance(raw, list) else []
        out: list[dict[str, Any]] = []
        for item in items:
            if not isinstance(item, dict):
                continue
            sid = str(item.get("sourceId") or item.get("id") or "")
            name = str(item.get("name") or sid)
            resource = str(item.get("resourceId") or "")
            if not resource and sid:
                resource = f'AudioSource["{sid}"]'
            model = item
            if resource:
                try:
                    got = self.rpc("getModel", resource, [])
                    if isinstance(got, dict):
                        model = got
                        name = str(got.get("name") or name)
                        sid = str(got.get("sourceId") or sid)
                except Exception:
                    pass
            if not sid:
                continue
            muted = bool(model.get("muted"))
            self.muted[sid] = muted
            out.append({"id": sid, "name": name, "resource": resource, "muted": muted})
            self._subscribe_volmeter(resource, sid)
        self.sources = out

    def subscribe_status(self) -> None:
        try:
            self.rpc(
                "streamingStatusChange",
                "StreamingService",
                [],
            )
        except Exception:
            pass

    def refresh_live(self) -> None:
        try:
            model = self.rpc("getModel", "StreamingService", [])
        except Exception:
            return
        if isinstance(model, dict):
            status = str(model.get("streamingStatus") or "")
            self.live = status == "live"

    def _subscribe_volmeter(self, resource: str, sid: str) -> None:
        if not resource:
            return
        try:
            result = self.rpc("subscribeVolmeter", resource, [])
        except Exception:
            return
        if isinstance(result, dict) and result.get("resourceId"):
            self._subs[str(result["resourceId"])] = sid

    def pump(self, timeout: float = 0.2) -> None:
        ws = self.ws
        if ws is None:
            return
        set_timeout(ws, timeout)
        try:
            raw = ws.recv_text()
        except (TimeoutError, OSError):
            return
        finally:
            set_timeout(ws, 8.0)
        if raw in ("h", "o"):
            return
        if raw.startswith("c"):
            raise ConnectionError("streamlabs sockjs closed")
        if not raw.startswith("a"):
            return
        try:
            frames = json.loads(raw[1:])
        except json.JSONDecodeError:
            return
        for item in frames:
            try:
                msg = json.loads(item) if isinstance(item, str) else item
            except json.JSONDecodeError:
                continue
            self._on_rpc(msg)

    def _on_rpc(self, msg: dict) -> None:
        result = msg.get("result")
        if not isinstance(result, dict):
            return
        if result.get("_type") != "EVENT":
            return
        resource = str(result.get("resourceId") or "")
        data = result.get("data")
        sid = self._subs.get(resource, "")
        if sid and isinstance(data, dict):
            peak = data.get("peak")
            self.peaks[sid] = _peak_db(peak)
            return
        if "streamingStatus" in resource or resource.endswith("streamingStatusChange"):
            status = data if isinstance(data, str) else str((data or {}).get("streamingStatus") or data)
            self.live = str(status) == "live"

    def rpc(self, method: str, resource: str, args: list) -> Any:
        ws = self.ws
        if ws is None:
            raise ConnectionError("streamlabs not connected")
        self._req += 1
        rid = self._req
        payload = {
            "jsonrpc": "2.0",
            "id": rid,
            "method": method,
            "params": {"resource": resource, "args": args},
        }
        ws.send_text(json.dumps([json.dumps(payload)]))
        deadline = time.time() + 8
        while time.time() < deadline:
            raw = ws.recv_text()
            if raw in ("h", "o"):
                continue
            if not raw.startswith("a"):
                continue
            frames = json.loads(raw[1:])
            for item in frames:
                msg = json.loads(item) if isinstance(item, str) else item
                if msg.get("id") == rid:
                    if msg.get("error"):
                        raise RuntimeError(str(msg.get("error")))
                    return msg.get("result")
                self._on_rpc(msg)
        raise TimeoutError("streamlabs rpc timeout")


def _peak_db(peak: object) -> float:
    vals: list[float] = []
    if isinstance(peak, list):
        for item in peak:
            try:
                vals.append(float(item))
            except (TypeError, ValueError):
                continue
    else:
        try:
            vals.append(float(peak))  # type: ignore[arg-type]
        except (TypeError, ValueError):
            return -120.0
    if not vals:
        return -120.0
    best = max(vals)
    if best <= -65000:
        return -120.0
    return best


def pick_defaults(sources: list[dict[str, Any]]) -> tuple[str, str]:
    mic = ""
    game = ""
    for row in sources:
        name = str(row.get("name") or "").lower()
        sid = str(row.get("id") or "")
        if not mic and ("mic" in name or "aux" in name):
            mic = sid
        if not game and ("desktop" in name or "game" in name or "speaker" in name):
            game = sid
    ids = [str(r.get("id") or "") for r in sources]
    if not mic and ids:
        mic = ids[0]
    if not game and len(ids) > 1:
        game = ids[1]
    elif not game and ids:
        game = ids[0]
    return mic, game
