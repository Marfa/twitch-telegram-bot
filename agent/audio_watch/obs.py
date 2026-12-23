"""OBS Studio 28+ websocket: meters, mute, stream status."""
from __future__ import annotations

import base64
import hashlib
import json
import time
from typing import Any

from ws import WsClient, set_timeout

EVENT_ALL = (1 << 11) - 1
EVENT_METERS = 1 << 16


def _auth(password: str, salt: str, challenge: str) -> str:
    # obs-websocket 5 Identify: SHA256(password+salt) then SHA256(secret+challenge).
    secret = base64.b64encode(
        hashlib.sha256((password + salt).encode("utf-8")).digest()
    ).decode("ascii")
    return base64.b64encode(
        hashlib.sha256((secret + challenge).encode("utf-8")).digest()
    ).decode("ascii")


class ObsClient:
    def __init__(
        self,
        url: str = "ws://127.0.0.1:4455",
        password: str = "",
    ) -> None:
        self.url = url
        self.password = password
        self.ws: WsClient | None = None
        self._req = 0
        self.inputs: list[dict[str, Any]] = []
        self.levels: dict[str, list] = {}
        self.live = False

    def connect(self) -> None:
        self.close()
        ws = WsClient(self.url)
        ws.connect()
        hello = json.loads(ws.recv_text())
        if int(hello.get("op") or -1) != 0:
            raise ConnectionError("obs hello missing")
        ident: dict[str, Any] = {
            "rpcVersion": 1,
            "eventSubscriptions": EVENT_ALL | EVENT_METERS,
        }
        auth = (hello.get("d") or {}).get("authentication")
        if auth:
            if not self.password:
                raise ConnectionError("obs password required")
            ident["authentication"] = _auth(
                self.password, str(auth.get("salt") or ""), str(auth.get("challenge") or "")
            )
        ws.send_text(json.dumps({"op": 1, "d": ident}))
        identified = json.loads(ws.recv_text())
        if int(identified.get("op") or -1) != 2:
            raise ConnectionError("obs identify failed")
        self.ws = ws
        self.refresh_inputs()
        self.refresh_live()

    def close(self) -> None:
        if self.ws is not None:
            self.ws.close()
            self.ws = None

    def refresh_inputs(self) -> None:
        data = self.request("GetInputList")
        self.inputs = list(data.get("inputs") or [])

    def refresh_live(self) -> None:
        data = self.request("GetStreamStatus")
        self.live = bool(data.get("outputActive"))

    def muted(self, name: str) -> bool:
        if not name:
            return False
        try:
            data = self.request("GetInputMute", {"inputName": name})
        except Exception:
            return False
        return bool(data.get("inputMuted"))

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
        msg = json.loads(raw)
        op = int(msg.get("op") or -1)
        if op != 5:
            return
        d = msg.get("d") or {}
        kind = d.get("eventType")
        data = d.get("eventData") or {}
        if kind == "InputVolumeMeters":
            for row in data.get("inputs") or []:
                name = str(row.get("inputName") or "")
                if name:
                    self.levels[name] = list(row.get("inputLevelsMul") or [])
        elif kind in ("StreamStateChanged",):
            self.live = bool(data.get("outputActive"))

    def request(self, request_type: str, request_data: dict | None = None) -> dict:
        ws = self.ws
        if ws is None:
            raise ConnectionError("obs not connected")
        self._req += 1
        rid = str(self._req)
        payload = {
            "op": 6,
            "d": {
                "requestType": request_type,
                "requestId": rid,
                "requestData": request_data or {},
            },
        }
        ws.send_text(json.dumps(payload))
        deadline = time.time() + 8
        while time.time() < deadline:
            msg = json.loads(ws.recv_text())
            op = int(msg.get("op") or -1)
            if op == 5:
                d = msg.get("d") or {}
                if d.get("eventType") == "InputVolumeMeters":
                    for row in (d.get("eventData") or {}).get("inputs") or []:
                        name = str(row.get("inputName") or "")
                        if name:
                            self.levels[name] = list(row.get("inputLevelsMul") or [])
                continue
            if op != 7:
                continue
            d = msg.get("d") or {}
            if str(d.get("requestId") or "") != rid:
                continue
            status = d.get("requestStatus") or {}
            if not status.get("result"):
                raise RuntimeError(str(status.get("comment") or "obs request failed"))
            return dict(d.get("responseData") or {})
        raise TimeoutError("obs request timeout")


def pick_defaults(inputs: list[dict[str, Any]]) -> tuple[str, str]:
    mic = ""
    game = ""
    for row in inputs:
        kind = str(row.get("inputKind") or "")
        name = str(row.get("inputName") or "")
        if not mic and kind == "wasapi_input_capture":
            mic = name
        if not game and kind == "wasapi_output_capture":
            game = name
    names = [str(r.get("inputName") or "") for r in inputs]
    if not mic:
        for cand in ("Mic/Aux", "Mic", "Microphone"):
            if cand in names:
                mic = cand
                break
    if not game:
        for cand in ("Desktop Audio", "Desktop Audio 2"):
            if cand in names:
                game = cand
                break
    return mic, game
