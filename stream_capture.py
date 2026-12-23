"""Capture ~30s of a live Twitch stream to a local MP4 for video preview.

Uses streamlink + ffmpeg (record-forward from live HLS). Not Helix Create Clip.
ponytail: Twitch ToS / unofficial HLS; upgrade path = Helix Create Clip if Delete Clip
appears, or an official short preview API.

Connection lifecycle (must not "sit" on the stream):
- Prefer streamlink --stdout (ad-filtered) piped into ffmpeg for ~duration, then exit.
- Fallback: streamlink --stream-url + ffmpeg -c:v copy (low RAM; bot mem_limit 768m).
- Kill process groups on timeout/failure so no orphan keeps the CDN session open.
"""
from __future__ import annotations

import logging
import os
import re
import shutil
import signal
import subprocess
import threading
import time
from dataclasses import dataclass
from pathlib import Path

from config import DATABASE_PATH

logger = logging.getLogger(__name__)

DEFAULT_DURATION_SEC = 30.0
# Reuse one capture across all video-preview alerts for the same streamer
# until the stream ends (purge_for_streamer) or a forced refresh replaces it.
# Prefer 720p: 480p is visibly soft in Telegram. 720p60 is accepted before
# dropping to 480p; the re-encode below caps it at 30 fps and _MAX_BYTES.
_QUALITY = "720p,720p60,480p,360p,worst"
_LOGIN_RE = re.compile(r"^[a-zA-Z0-9_]{4,25}$")
_LOCK = threading.Lock()
# One libx264 job at a time: the bot cgroup is 0.75 CPU, two re-encodes miss the timeout.
_ENCODE_LOCK = threading.Lock()
# path_str -> twitch_user_id
_PENDING: dict[str, str] = {}
# twitch_user_id -> shared capture (reused until invalidate / purge)
_SHARED: dict[str, "_SharedEntry"] = {}
# twitch_user_id -> Event set when in-flight capture finishes (fan-out coalescing)
_INFLIGHT: dict[str, threading.Event] = {}
# Reject near-static / truncated captures (Telegram shows them as a frozen GIF).
_MIN_DURATION_SEC = 4.0
_MIN_PACKETS = 40
# Telegram animations stay snappy under ~6–8MB; larger files often fail editMessageMedia.
_MAX_BYTES = 8_000_000
# Animation frame is capped at 720p; a lower-quality capture is never upscaled.
_ANIM_MAX_WIDTH = 1280
# 720p captures almost always exceed _MAX_BYTES, so every refresh re-encodes.
# veryfast on the bot's 0.75 vCPU pushed refreshes past two minutes; superfast
# is ~40% faster at the same bitrate cap with a small quality cost.
_REENCODE_PRESET = "superfast"
# Per pass; a stuck encode should fail this refresh, not hold the preview job.
_REENCODE_TIMEOUT_SEC = 90.0


@dataclass(frozen=True)
class _SharedEntry:
    path: Path
    data: bytes
    mono: float


def preview_dir() -> Path:
    """Temp MP4s live next to the DB under /data/stream_preview on VPS."""
    return Path(DATABASE_PATH).resolve().parent / "stream_preview"


def video_preview_ready() -> bool:
    """True when streamlink and ffmpeg are on PATH."""
    return bool(shutil.which("streamlink") and shutil.which("ffmpeg"))


def placeholder_preview_ready() -> bool:
    """True when ffmpeg can build a thumbnail placeholder MP4 (no streamlink)."""
    return bool(shutil.which("ffmpeg"))


@dataclass(frozen=True)
class CapturedPreview:
    path: Path
    data: bytes
    twitch_user_id: str


def peek_shared_preview(twitch_user_id: str) -> CapturedPreview | None:
    """Return an already-cached capture without starting a new recording."""
    uid = str(twitch_user_id or "").strip()
    if not uid:
        return None
    hit = _shared_get(uid)
    if hit is None:
        return None
    return CapturedPreview(path=hit.path, data=hit.data, twitch_user_id=uid)


def build_thumbnail_placeholder_mp4(thumbnail_url: str) -> bytes | None:
    """Muted H.264 MP4 from a still Helix thumbnail — same media type as live preview.

    Used for instant first-send; background capture later replaces via editMessageMedia.
    Needs ffmpeg only (not streamlink).
    """
    if not placeholder_preview_ready():
        return None
    url = str(thumbnail_url or "").strip()
    if not url.startswith(("http://", "https://")):
        return None
    out_dir = preview_dir()
    try:
        out_dir.mkdir(parents=True, exist_ok=True)
    except OSError:
        logger.exception("Cannot create stream preview dir %s", out_dir)
        return None
    stem = f"placeholder_{int(time.time())}_{os.getpid()}"
    img_path = out_dir / f"{stem}.jpg"
    out_path = out_dir / f"{stem}.mp4"
    try:
        try:
            import requests

            resp = requests.get(url, timeout=12)
            if resp.status_code != 200 or not resp.content:
                logger.warning(
                    "Thumbnail placeholder download failed status=%s",
                    resp.status_code,
                )
                return None
            img_path.write_bytes(resp.content)
        except OSError:
            logger.exception("Thumbnail placeholder write failed")
            return None
        except Exception as exc:
            logger.warning("Thumbnail placeholder download error: %s", exc)
            return None
        # Short still → MP4 so send_animation/send_video keep a stable media type.
        cmd = [
            "ffmpeg",
            "-y",
            "-hide_banner",
            "-loglevel",
            "error",
            "-loop",
            "1",
            "-i",
            str(img_path),
            "-t",
            "1.5",
            "-an",
            "-c:v",
            "libx264",
            "-pix_fmt",
            "yuv420p",
            "-profile:v",
            "high",
            "-level",
            "3.1",
            "-preset",
            "veryfast",
            "-threads",
            "1",
            "-crf",
            "20",
            "-vf",
            (
                "fps=10,scale=1280:720:force_original_aspect_ratio=decrease,"
                "pad=1280:720:(ow-iw)/2:(oh-ih)/2"
            ),
            "-movflags",
            "+faststart",
            str(out_path),
        ]
        try:
            with _ENCODE_LOCK:
                proc = _run_killable(cmd, timeout=45.0)
        except (OSError, subprocess.TimeoutExpired) as exc:
            logger.warning("Thumbnail placeholder ffmpeg failed: %s", exc)
            return None
        if proc.returncode != 0 or not out_path.is_file() or out_path.stat().st_size <= 0:
            err = (proc.stderr or "")[:400]
            logger.warning(
                "Thumbnail placeholder ffmpeg failed code=%s: %s",
                proc.returncode,
                err,
            )
            return None
        try:
            data = out_path.read_bytes()
        except OSError:
            logger.exception("Failed to read placeholder MP4 %s", out_path)
            return None
        return data or None
    finally:
        _safe_unlink(img_path)
        _safe_unlink(out_path)


def capture_live_preview_mp4(
    login: str,
    *,
    twitch_user_id: str,
    duration: float = DEFAULT_DURATION_SEC,
    force: bool = False,
) -> CapturedPreview | None:
    """Record ~duration seconds of live stream; one shared file per streamer until offline.

    force=True bypasses the shared cache (periodic refresh wants a fresh clip).
    Any concurrent caller for the same uid, including force=True, waits on the
    in-flight capture and reuses its result instead of starting a second encode.
    """
    if not video_preview_ready():
        return None
    user = str(login or "").strip().lstrip("@").lower()
    if not _LOGIN_RE.match(user):
        logger.warning("Invalid Twitch login for stream capture: %r", login)
        return None
    uid = str(twitch_user_id or "").strip()
    if not uid:
        return None
    if not force:
        hit = _shared_get(uid)
        if hit is not None:
            return CapturedPreview(
                path=hit.path, data=hit.data, twitch_user_id=uid
            )
    wait_ev: threading.Event | None = None
    start_capture = False
    with _LOCK:
        existing = _INFLIGHT.get(uid)
        if existing is not None:
            wait_ev = existing
        else:
            wait_ev = threading.Event()
            _INFLIGHT[uid] = wait_ev
            start_capture = True
    if not start_capture and wait_ev is not None:
        wait_ev.wait(timeout=_capture_wait_timeout(duration))
        hit = _shared_get(uid)
        if hit is not None:
            return CapturedPreview(
                path=hit.path, data=hit.data, twitch_user_id=uid
            )
        return None
    dur = max(5.0, min(60.0, float(duration)))
    out_dir = preview_dir()
    try:
        out_dir.mkdir(parents=True, exist_ok=True)
    except OSError:
        logger.exception("Cannot create stream preview dir %s", out_dir)
        _finish_inflight(uid)
        return None
    out_path = out_dir / f"preview_{user}_{int(time.time())}_{os.getpid()}.mp4"
    try:
        ok = _record_streamlink_pipe(user, out_path, duration=dur)
        if not ok:
            _safe_unlink(out_path)
            ok = _record_hls_copy(user, out_path, duration=dur)
        if not ok:
            _safe_unlink(out_path)
            return None
        if not _mp4_looks_animated(out_path):
            logger.warning(
                "Rejecting static/short stream preview login=%s path=%s",
                user,
                out_path.name,
            )
            _safe_unlink(out_path)
            return None
        try:
            size = out_path.stat().st_size
        except OSError:
            size = 0
        if size > _MAX_BYTES:
            logger.info(
                "Preview too large (%s bytes), re-encoding at 720p login=%s",
                size,
                user,
            )
            light = out_dir / f"preview_{user}_{int(time.time())}_{os.getpid()}_lite.mp4"
            if not _ffmpeg_reencode_light(out_path, light, duration=dur):
                _safe_unlink(out_path)
                _safe_unlink(light)
                return None
            _safe_unlink(out_path)
            out_path = light
            if not _mp4_looks_animated(out_path):
                _safe_unlink(out_path)
                return None
        try:
            data = out_path.read_bytes()
        except OSError:
            logger.exception("Failed to read captured preview %s", out_path)
            _safe_unlink(out_path)
            return None
        if not data:
            _safe_unlink(out_path)
            return None
        register_pending(out_path, uid)
        _shared_put(uid, out_path, data)
        return CapturedPreview(path=out_path, data=data, twitch_user_id=uid)
    finally:
        _finish_inflight(uid)


def _capture_wait_timeout(duration: float) -> float:
    """Cover record + two re-encode passes, plus a wait behind another encode."""
    dur = max(5.0, min(60.0, float(duration)))
    return dur + 90.0 + (_REENCODE_TIMEOUT_SEC * 2.0) + 90.0


def _finish_inflight(uid: str) -> None:
    with _LOCK:
        ev = _INFLIGHT.pop(uid, None)
    if ev is not None:
        ev.set()


def register_pending(path: Path | str, twitch_user_id: str) -> None:
    key = str(Path(path).resolve())
    uid = str(twitch_user_id or "").strip()
    with _LOCK:
        _PENDING[key] = uid


def forget_and_unlink(path: Path | str | None) -> None:
    """Unlink unless the path is still the active shared capture for a streamer."""
    if not path:
        return
    key = str(Path(path).resolve())
    with _LOCK:
        for entry in _SHARED.values():
            if str(entry.path.resolve()) == key:
                return
        _PENDING.pop(key, None)
    _safe_unlink(Path(key))


def invalidate_shared(twitch_user_id: str) -> None:
    """Drop shared cache for a streamer (next capture is forced fresh).

    Leave an in-flight capture registered so a concurrent refresh waits for it
    instead of starting a second record/encode of the same streamer.
    """
    uid = str(twitch_user_id or "").strip()
    if not uid:
        return
    with _LOCK:
        old = _SHARED.pop(uid, None)
        if old is not None:
            _PENDING.pop(str(old.path.resolve()), None)
    if old is not None:
        _safe_unlink(old.path)


def purge_for_streamer(twitch_user_id: str) -> int:
    """Force-delete pending + shared preview files for a streamer (stream ended)."""
    uid = str(twitch_user_id or "").strip()
    if not uid:
        return 0
    with _LOCK:
        shared = _SHARED.pop(uid, None)
        ev = _INFLIGHT.pop(uid, None)
        victims = [p for p, owner in _PENDING.items() if owner == uid]
        for p in victims:
            _PENDING.pop(p, None)
        if shared is not None:
            sp = str(shared.path.resolve())
            if sp not in victims:
                victims.append(sp)
    if ev is not None:
        ev.set()
    n = 0
    for p in victims:
        if _safe_unlink(Path(p)):
            n += 1
    return n


def purge_stale_on_startup() -> int:
    """Clear registry/cache and delete leftover MP4s in the preview dir."""
    with _LOCK:
        _PENDING.clear()
        _SHARED.clear()
        for ev in _INFLIGHT.values():
            ev.set()
        _INFLIGHT.clear()
    out_dir = preview_dir()
    if not out_dir.is_dir():
        return 0
    n = 0
    try:
        for path in out_dir.glob("preview_*.mp4"):
            if _safe_unlink(path):
                n += 1
    except OSError:
        logger.exception("Failed scanning stream preview dir %s", out_dir)
    if n:
        logger.info("Purged %s stale stream preview file(s) on startup", n)
    return n


def _shared_get(uid: str) -> _SharedEntry | None:
    """Return stream-lifetime shared capture; drop only if the file vanished."""
    with _LOCK:
        hit = _SHARED.get(uid)
        if hit is None:
            return None
        if not hit.path.is_file():
            _SHARED.pop(uid, None)
            _PENDING.pop(str(hit.path.resolve()), None)
            return None
        return hit


def _shared_put(uid: str, path: Path, data: bytes) -> None:
    with _LOCK:
        old = _SHARED.pop(uid, None)
        _SHARED[uid] = _SharedEntry(
            path=path, data=data, mono=time.monotonic()
        )
        if old is not None and str(old.path.resolve()) != str(path.resolve()):
            _PENDING.pop(str(old.path.resolve()), None)
            prev = old
        else:
            prev = None
    if prev is not None:
        _safe_unlink(prev.path)


def _record_streamlink_pipe(login: str, out_path: Path, *, duration: float) -> bool:
    """Ad-filtered live pipe → MP4 (stream copy, low RAM)."""
    sl = shutil.which("streamlink")
    ff = shutil.which("ffmpeg")
    if not sl or not ff:
        return False
    sl_cmd = [
        sl,
        "--stdout",
        "--twitch-disable-ads",
        f"https://www.twitch.tv/{login}",
        _QUALITY,
    ]
    ff_cmd = _ffmpeg_copy_cmd(out_path, duration=duration, input_arg="pipe:0")
    timeout = float(duration) + 90.0
    sl_proc: subprocess.Popen[bytes] | None = None
    ff_proc: subprocess.Popen[bytes] | None = None
    try:
        sl_proc = subprocess.Popen(
            sl_cmd,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            start_new_session=True,
        )
        ff_proc = subprocess.Popen(
            ff_cmd,
            stdin=sl_proc.stdout,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
            start_new_session=True,
        )
        if sl_proc.stdout is not None:
            sl_proc.stdout.close()
        try:
            _ff_err = ff_proc.communicate(timeout=timeout)[1]
        except subprocess.TimeoutExpired:
            _kill_process_group(ff_proc)
            _kill_process_group(sl_proc)
            try:
                ff_proc.communicate(timeout=10)
            except subprocess.TimeoutExpired:
                pass
            logger.warning("streamlink|ffmpeg pipe timed out login=%s", login)
            return False
        _kill_process_group(sl_proc)
        try:
            sl_proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            _kill_process_group(sl_proc)
        if ff_proc.returncode != 0 or not out_path.is_file() or out_path.stat().st_size <= 0:
            err = (_ff_err or b"")[:400].decode("utf-8", errors="replace")
            logger.warning(
                "streamlink|ffmpeg pipe failed login=%s code=%s: %s",
                login,
                ff_proc.returncode,
                err,
            )
            return False
        return True
    except OSError as exc:
        logger.warning("streamlink|ffmpeg pipe error login=%s: %s", login, exc)
        return False
    finally:
        if ff_proc is not None and ff_proc.poll() is None:
            _kill_process_group(ff_proc)
        if sl_proc is not None and sl_proc.poll() is None:
            _kill_process_group(sl_proc)


def _record_hls_copy(login: str, out_path: Path, *, duration: float) -> bool:
    """Fallback: resolve HLS URL, stream-copy without re-encode."""
    hls_url = _streamlink_url(login)
    if not hls_url:
        return False
    cmd = [
        "ffmpeg",
        "-y",
        "-hide_banner",
        "-loglevel",
        "error",
        "-rw_timeout",
        "20000000",
        "-http_persistent",
        "0",
        "-i",
        hls_url,
        "-t",
        f"{duration:.1f}",
        "-map",
        "0:v:0",
        "-an",
        "-c:v",
        "copy",
        "-movflags",
        "+faststart",
        str(out_path),
    ]
    timeout = float(duration) + 90.0
    try:
        proc = _run_killable(cmd, timeout=timeout)
    except (OSError, subprocess.TimeoutExpired) as exc:
        logger.warning("ffmpeg HLS copy failed login=%s: %s", login, exc)
        return False
    if proc.returncode != 0 or not out_path.is_file() or out_path.stat().st_size <= 0:
        err = (proc.stderr or "")[:400]
        logger.warning(
            "ffmpeg HLS copy failed login=%s code=%s: %s",
            login,
            proc.returncode,
            err,
        )
        return False
    return True


def _ffmpeg_copy_cmd(
    out_path: Path, *, duration: float, input_arg: str
) -> list[str]:
    """Muted H.264 MP4 via stream copy — Telegram Animation autoplay (no audio)."""
    return [
        "ffmpeg",
        "-y",
        "-hide_banner",
        "-loglevel",
        "error",
        "-i",
        input_arg,
        "-t",
        f"{duration:.1f}",
        "-map",
        "0:v:0",
        "-an",
        "-c:v",
        "copy",
        "-movflags",
        "+faststart",
        str(out_path),
    ]


def _ffmpeg_reencode_light(src: Path, dest: Path, *, duration: float) -> bool:
    """Muted H.264 re-encode when the stream-copy file is too large.

    Keeps the source resolution up to 720p (never downscaling to 640p and never
    upscaling a soft 480p capture), caps at 30 fps and spends the whole ~8 MB
    Telegram budget, so the animation stays sharp at editMessageMedia sizes.
    Retries at a lower bitrate only if the first pass still exceeds the budget.
    """
    dur = max(1.0, float(duration))
    # 0.88 leaves room for the VBV burst so a 30 s clip lands under _MAX_BYTES
    # on the first pass instead of falling back to a lower bitrate.
    budget_kbps = max(900, int((_MAX_BYTES * 0.88 * 8) / dur / 1000))
    with _ENCODE_LOCK:
        for maxrate_kbps in (budget_kbps, max(700, budget_kbps * 6 // 10)):
            cmd = [
                "ffmpeg",
                "-y",
                "-hide_banner",
                "-loglevel",
                "error",
                "-i",
                str(src),
                "-map",
                "0:v:0",
                "-an",
                "-c:v",
                "libx264",
                "-pix_fmt",
                "yuv420p",
                "-profile:v",
                "high",
                "-level",
                "3.1",
                "-preset",
                _REENCODE_PRESET,
                "-threads",
                "1",
                "-crf",
                "22",
                "-maxrate",
                f"{maxrate_kbps}k",
                "-bufsize",
                f"{maxrate_kbps}k",
                "-vf",
                f"fps=30,scale=w='min({_ANIM_MAX_WIDTH},iw)':h=-2:flags=lanczos",
                "-g",
                "60",
                "-movflags",
                "+faststart",
                str(dest),
            ]
            try:
                proc = _run_killable(cmd, timeout=_REENCODE_TIMEOUT_SEC)
            except (OSError, subprocess.TimeoutExpired) as exc:
                logger.warning("ffmpeg light re-encode failed: %s", exc)
                return False
            if proc.returncode != 0 or not dest.is_file() or dest.stat().st_size <= 0:
                err = (proc.stderr or "")[:400]
                logger.warning(
                    "ffmpeg light re-encode failed code=%s: %s", proc.returncode, err
                )
                return False
            size = dest.stat().st_size
            if size <= _MAX_BYTES:
                return True
            logger.info(
                "Stream preview still %s bytes at %sk, retrying lower bitrate",
                size,
                maxrate_kbps,
            )
            _safe_unlink(dest)
        return False


def _streamlink_url(login: str) -> str | None:
    """Resolve HLS URL only — streamlink must exit immediately (no player / no pipe)."""
    cmd = [
        "streamlink",
        "--stream-url",
        "--twitch-disable-ads",
        f"https://www.twitch.tv/{login}",
        _QUALITY,
    ]
    try:
        proc = _run_killable(cmd, timeout=45.0)
    except (OSError, subprocess.TimeoutExpired) as exc:
        logger.warning("streamlink failed for %s: %s", login, exc)
        return None
    url = (proc.stdout or "").strip().splitlines()
    url = url[-1].strip() if url else ""
    if proc.returncode != 0 or not url.startswith("http"):
        err = ((proc.stderr or "") + (proc.stdout or ""))[:400]
        logger.warning(
            "streamlink --stream-url failed login=%s code=%s: %s",
            login,
            proc.returncode,
            err,
        )
        return None
    return url


def _mp4_looks_animated(path: Path) -> bool:
    """True when the file has enough duration/packets to play as a Telegram GIF."""
    if not shutil.which("ffprobe"):
        # No probe — accept non-empty file (Docker image includes ffprobe via ffmpeg).
        try:
            return path.is_file() and path.stat().st_size > 50_000
        except OSError:
            return False
    cmd = [
        "ffprobe",
        "-v",
        "error",
        "-select_streams",
        "v:0",
        "-count_packets",
        "-show_entries",
        "stream=nb_read_packets,duration",
        "-show_entries",
        "format=duration",
        "-of",
        "json",
        str(path),
    ]
    try:
        proc = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            timeout=60,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return False
    if proc.returncode != 0 or not proc.stdout:
        return False
    import json

    try:
        data = json.loads(proc.stdout)
    except json.JSONDecodeError:
        return False
    duration = 0.0
    packets = 0
    for stream in data.get("streams") or []:
        try:
            packets = max(packets, int(stream.get("nb_read_packets") or 0))
        except (TypeError, ValueError):
            pass
        try:
            duration = max(duration, float(stream.get("duration") or 0))
        except (TypeError, ValueError):
            pass
    fmt = data.get("format") or {}
    try:
        duration = max(duration, float(fmt.get("duration") or 0))
    except (TypeError, ValueError):
        pass
    ok = duration >= _MIN_DURATION_SEC and packets >= _MIN_PACKETS
    if not ok:
        logger.info(
            "Preview probe weak duration=%.2f packets=%s file=%s",
            duration,
            packets,
            path.name,
        )
    return ok


def _run_killable(
    cmd: list[str], *, timeout: float
) -> subprocess.CompletedProcess[str]:
    """Run a subprocess; on timeout/error kill the whole process group (no orphans)."""
    proc = subprocess.Popen(
        cmd,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        start_new_session=True,
    )
    try:
        stdout, stderr = proc.communicate(timeout=timeout)
    except subprocess.TimeoutExpired:
        _kill_process_group(proc)
        try:
            stdout, stderr = proc.communicate(timeout=10)
        except subprocess.TimeoutExpired:
            _kill_process_group(proc)
            stdout, stderr = proc.communicate(timeout=5)
        raise
    except Exception:
        _kill_process_group(proc)
        raise
    return subprocess.CompletedProcess(
        cmd, int(proc.returncode or 0), stdout or "", stderr or ""
    )


def _kill_process_group(proc: subprocess.Popen) -> None:
    if proc.poll() is not None:
        return
    try:
        os.killpg(proc.pid, signal.SIGKILL)
    except (ProcessLookupError, PermissionError, OSError):
        try:
            proc.kill()
        except OSError:
            pass
    try:
        proc.wait(timeout=5)
    except (subprocess.TimeoutExpired, OSError):
        pass


def _safe_unlink(path: Path) -> bool:
    try:
        if path.is_file():
            path.unlink()
            return True
    except OSError:
        logger.warning("Failed to delete stream preview file %s", path, exc_info=True)
    return False
