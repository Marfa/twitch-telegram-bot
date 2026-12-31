"""Local ASR sidecar: tinylid + GigaAM-v4. Bind inside compose network only."""
from __future__ import annotations

import json
import logging
import os
import subprocess
import tempfile
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.request import urlretrieve

from tinylid import TinyLid

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger("asr_sidecar")

HOST = os.getenv("ASR_BIND", "0.0.0.0")
PORT = int(os.getenv("ASR_PORT", "8090"))
MODEL_DIR = Path(os.getenv("ASR_MODEL_DIR", "/models"))
MAX_BODY = 2 * 1024 * 1024
TINYASR_HF_REV = "0b8ad96c026b90e3d47e20fa2b3d7b0c87a68239"
_HF = (
    "https://huggingface.co/TelegramMessenger/TinyASR/resolve/"
    f"{TINYASR_HF_REV}/models"
)

_ready = threading.Event()
_lock = threading.Lock()
_lid: TinyLid | None = None
_giga: Any = None
_load_error = ""


def _download_gz(url: str, dest: Path) -> None:
    if dest.is_file() and dest.stat().st_size > 0:
        return
    dest.parent.mkdir(parents=True, exist_ok=True)
    gz_path = dest.with_suffix(dest.suffix + ".gz")
    log.info("download %s", url)
    urlretrieve(url, gz_path)
    subprocess.run(["gzip", "-df", str(gz_path)], check=True)
    unpacked = gz_path.with_suffix("")
    if unpacked != dest and unpacked.is_file():
        unpacked.replace(dest)


def _load_models() -> None:
    global _lid, _giga, _load_error
    try:
        lid_bin = MODEL_DIR / "tinylid.bin"
        vad = MODEL_DIR / "silero_vad.onnx"
        _download_gz(f"{_HF}/tinylid.bin.gz", lid_bin)
        _download_gz(f"{_HF}/silero_vad.onnx.gz", vad)
        lib_path = Path(os.getenv("TINYLID_LIB", "/usr/local/lib/libtinyasr.so"))
        _lid = TinyLid(lib_path, lid_bin, vad)
        import gigaam

        giga_dir = MODEL_DIR / "gigaam"
        giga_dir.mkdir(parents=True, exist_ok=True)
        log.info("loading GigaAM-v4 rnnt on CPU")
        _giga = gigaam.load_model(
            "v4_rnnt",
            fp16_encoder=False,
            device="cpu",
            download_root=str(giga_dir),
        )
        _ready.set()
        log.info("asr sidecar ready")
    except Exception as exc:
        _load_error = type(exc).__name__
        log.exception("asr sidecar failed to load models")


def _decode_f32(audio: bytes) -> bytes:
    proc = subprocess.run(
        [
            "ffmpeg",
            "-hide_banner",
            "-loglevel",
            "error",
            "-i",
            "pipe:0",
            "-ac",
            "1",
            "-ar",
            "16000",
            "-f",
            "f32le",
            "pipe:1",
        ],
        input=audio,
        capture_output=True,
        check=False,
    )
    if proc.returncode != 0 or not proc.stdout:
        raise RuntimeError("ffmpeg_decode_failed")
    return proc.stdout


def _transcribe_gigaam(audio: bytes) -> str:
    if _giga is None:
        raise RuntimeError("gigaam_not_loaded")
    with tempfile.NamedTemporaryFile(suffix=".mp3", delete=True) as fh:
        fh.write(audio)
        fh.flush()
        result = _giga.transcribe(fh.name)
    e2e = result.get("e2e") if isinstance(result, dict) else None
    text = getattr(e2e, "text", None)
    if text is None and e2e is not None:
        text = str(e2e)
    return str(text or "").strip()


class Handler(BaseHTTPRequestHandler):
    def log_message(self, fmt: str, *args: object) -> None:
        log.info("%s " + fmt, self.address_string(), *args)

    def _send(self, code: int, payload: dict[str, Any] | bytes, ctype: str) -> None:
        body = payload if isinstance(payload, bytes) else json.dumps(payload).encode()
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self) -> None:  # noqa: N802
        if self.path.split("?", 1)[0] != "/health":
            self._send(404, {"error": "not_found"}, "application/json")
            return
        if _ready.is_set():
            self._send(200, b"ok", "text/plain")
            return
        self._send(
            503,
            {"error": _load_error or "loading"},
            "application/json",
        )

    def do_POST(self) -> None:  # noqa: N802
        path = self.path.split("?", 1)[0]
        if path not in {"/lid", "/transcribe"}:
            self._send(404, {"error": "not_found"}, "application/json")
            return
        if not _ready.is_set():
            self._send(503, {"error": _load_error or "loading"}, "application/json")
            return
        length = int(self.headers.get("Content-Length") or 0)
        if length <= 0 or length > MAX_BODY:
            self._send(400, {"error": "bad_body"}, "application/json")
            return
        audio = self.rfile.read(length)
        try:
            with _lock:
                if path == "/lid":
                    assert _lid is not None
                    payload = _lid.identify(_decode_f32(audio))
                else:
                    payload = {"text": _transcribe_gigaam(audio)}
        except Exception:
            log.exception("asr %s failed", path)
            self._send(500, {"error": "infer_failed"}, "application/json")
            return
        self._send(200, payload, "application/json")


def main() -> None:
    MODEL_DIR.mkdir(parents=True, exist_ok=True)
    threading.Thread(target=_load_models, name="asr-load", daemon=True).start()
    httpd = ThreadingHTTPServer((HOST, PORT), Handler)
    log.info("asr sidecar listen %s:%s", HOST, PORT)
    httpd.serve_forever()


if __name__ == "__main__":
    main()
