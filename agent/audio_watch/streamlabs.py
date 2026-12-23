"""Streamlabs Desktop Remote Control (SockJS + JSON-RPC)."""
from __future__ import annotations

import json
import math
import random
import string
import time
import urllib.request
from typing import Any

from wasapi_meter import WasapiMeters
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
        self._rpc_peak_at: dict[str, float] = {}
        self._devices: dict[str, tuple[str, str]] = {}
        self._fader_db: dict[str, float] = {}
        self._meters = WasapiMeters()
        self._model_at = 0.0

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
        self._meters.close()
        self._meters = WasapiMeters()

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
            muted = bool(model.get("muted")) or int(model.get("monitoringType") or 0) == 1
            self.muted[sid] = muted
            self._fader_db[sid] = _fader_db(model.get("fader"))
            kind, device_id = self._wasapi_device(sid)
            if kind:
                self._devices[sid] = (kind, device_id)
            else:
                self._devices.pop(sid, None)
            out.append({"id": sid, "name": name, "resource": resource, "muted": muted})
            self._subscribe_volmeter(resource, sid)
        self.sources = out
        self._model_at = time.time()
        self.poll_levels()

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
        raw = ""
        try:
            raw = ws.recv_text()
        except (TimeoutError, OSError):
            raw = ""
        finally:
            set_timeout(ws, 8.0)
        try:
            if not raw or raw in ("h", "o"):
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
        finally:
            self.poll_levels()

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
            self._rpc_peak_at[sid] = time.time()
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


    def _wasapi_device(self, sid: str) -> tuple[str, str]:
        if sid.startswith("wasapi_input_capture"):
            kind = "capture"
        elif sid.startswith("wasapi_output_capture"):
            kind = "render"
        else:
            return "", ""
        device_id = "default"
        try:
            src = self.rpc("getSource", "SourcesService", [sid])
            resource = str(src.get("resourceId") or "") if isinstance(src, dict) else ""
            if resource:
                settings = self.rpc("getSettings", resource, [])
                if isinstance(settings, dict) and settings.get("device_id"):
                    device_id = str(settings.get("device_id") or "default")
        except Exception:
            pass
        return kind, device_id

    def poll_levels(self) -> None:
        """Fill peaks from WASAPI when Streamlabs does not emit volmeter events."""
        now = time.time()
        if now - self._model_at >= 1.0:
            self._refresh_audio_models()
        for sid, (kind, device_id) in self._devices.items():
            if now - self._rpc_peak_at.get(sid, 0.0) < 1.0:
                continue
            if self.muted.get(sid):
                self.peaks[sid] = -120.0
                continue
            mul = self._meters.peak_mul(kind, device_id)
            if mul is None:
                continue
            db = _mul_to_db(mul) + self._fader_db.get(sid, 0.0)
            self.peaks[sid] = db if db > -120.0 else -120.0

    def _refresh_audio_models(self) -> None:
        self._model_at = time.time()
        for row in self.sources:
            sid = str(row.get("id") or "")
            resource = str(row.get("resource") or "")
            if not sid or not resource:
                continue
            try:
                model = self.rpc("getModel", resource, [])
            except Exception:
                continue
            if not isinstance(model, dict):
                continue
            self.muted[sid] = bool(model.get("muted")) or int(
                model.get("monitoringType") or 0
            ) == 1
            self._fader_db[sid] = _fader_db(model.get("fader"))
            row["muted"] = self.muted[sid]


def _mul_to_db(mul: float) -> float:
    if mul <= 1e-8:
        return -120.0
    return 20.0 * math.log10(mul)


def _fader_db(fader: object) -> float:
    if isinstance(fader, dict):
        try:
            return float(fader.get("db"))
        except (TypeError, ValueError):
            pass
        try:
            return _mul_to_db(float(fader.get("mul")))
        except (TypeError, ValueError):
            return 0.0
    return 0.0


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
