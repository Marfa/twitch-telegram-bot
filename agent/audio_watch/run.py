"""Windows tray agent: OBS / Streamlabs meters → bot hook."""
from __future__ import annotations

import json
import os
import sys
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path

HERE = Path(__file__).resolve().parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))
if len(HERE.parents) > 1:
    ROOT = HERE.parents[1]
    if str(ROOT) not in sys.path:
        sys.path.insert(0, str(ROOT))

from audio_watch_detect import (  # noqa: E402
    AudioWatchDetector,
    peak_db_from_mul_channels,
    peak_db_from_streamlabs,
)
from obs import ObsClient, pick_defaults as obs_defaults  # noqa: E402
from streamlabs import StreamlabsClient, pick_defaults as sl_defaults  # noqa: E402

APP_DIR = Path(os.environ.get("APPDATA") or Path.home()) / "TwitchAudioWatch"
CFG_PATH = APP_DIR / "config.json"
DEFAULT_HOOK = "https://twitchbot.games/hooks/audio-watch"


def load_cfg() -> dict:
    APP_DIR.mkdir(parents=True, exist_ok=True)
    if not CFG_PATH.is_file():
        return {
            "token": "",
            "hook": DEFAULT_HOOK,
            "obs_password": "",
            "sl_token": "",
            "mic": "",
            "game": "",
            "backend": "auto",
        }
    try:
        data = json.loads(CFG_PATH.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        data = {}
    data.setdefault("token", "")
    data.setdefault("hook", DEFAULT_HOOK)
    data.setdefault("obs_password", "")
    data.setdefault("sl_token", "")
    data.setdefault("mic", "")
    data.setdefault("game", "")
    data.setdefault("backend", "auto")
    return data


def save_cfg(cfg: dict) -> None:
    APP_DIR.mkdir(parents=True, exist_ok=True)
    CFG_PATH.write_text(json.dumps(cfg, indent=2), encoding="utf-8")


class Agent:
    def __init__(self) -> None:
        self.cfg = load_cfg()
        self.status = "offline"
        self.detector = AudioWatchDetector()
        self._stop = threading.Event()
        self._lock = threading.Lock()
        self.obs: ObsClient | None = None
        self.sl: StreamlabsClient | None = None
        self.backend = ""
        self.last_post = 0.0
        self.last_beat = 0.0
        self.pending_event = ""

    def set_status(self, status: str) -> None:
        with self._lock:
            self.status = status

    def get_status(self) -> str:
        with self._lock:
            return self.status

    def post(self, event: str) -> None:
        token = str(self.cfg.get("token") or "").strip()
        hook = str(self.cfg.get("hook") or DEFAULT_HOOK).strip()
        if not token or not hook:
            return
        body = json.dumps(
            {"token": token, "event": event, "status": self.get_status()}
        ).encode("utf-8")
        req = urllib.request.Request(
            hook,
            data=body,
            method="POST",
            headers={
                "Content-Type": "application/json",
                "Authorization": f"Bearer {token}",
            },
        )
        try:
            with urllib.request.urlopen(req, timeout=12) as resp:
                resp.read()
            self.last_post = time.time()
            if event != "heartbeat":
                self.pending_event = ""
        except urllib.error.HTTPError as exc:
            self.last_post = time.time()
            if event != "heartbeat":
                self.pending_event = event
            if exc.code >= 500:
                self.set_status("offline")
        except OSError:
            self.last_post = time.time()
            if event != "heartbeat":
                self.pending_event = event
            self.set_status("offline")

    def connect(self) -> None:
        want = str(self.cfg.get("backend") or "auto")
        self.close_backends()
        errors: list[str] = []
        if want in ("auto", "obs"):
            try:
                obs = ObsClient(password=str(self.cfg.get("obs_password") or ""))
                obs.connect()
                self.obs = obs
                self.backend = "obs"
                mic, game = obs_defaults(obs.inputs)
                if not self.cfg.get("mic"):
                    self.cfg["mic"] = mic
                if not self.cfg.get("game"):
                    self.cfg["game"] = game
                save_cfg(self.cfg)
                return
            except Exception as exc:
                errors.append(type(exc).__name__)
        if want in ("auto", "streamlabs"):
            try:
                sl = StreamlabsClient(token=str(self.cfg.get("sl_token") or ""))
                sl.connect()
                self.sl = sl
                self.backend = "streamlabs"
                mic, game = sl_defaults(sl.sources)
                if not self.cfg.get("mic"):
                    self.cfg["mic"] = mic
                if not self.cfg.get("game"):
                    self.cfg["game"] = game
                save_cfg(self.cfg)
                return
            except Exception as exc:
                errors.append(type(exc).__name__)
        self.backend = ""
        self.set_status("no_obs")

    def close_backends(self) -> None:
        if self.obs is not None:
            self.obs.close()
            self.obs = None
        if self.sl is not None:
            self.sl.close()
            self.sl = None

    def sample(self) -> tuple[bool, float, float, bool] | None:
        mic_name = str(self.cfg.get("mic") or "")
        game_name = str(self.cfg.get("game") or "")
        if self.obs is not None:
            self.obs.pump(0.15)
            live = self.obs.live
            if live and (
                mic_name not in self.obs.levels or game_name not in self.obs.levels
            ):
                return None
            mic_db = peak_db_from_mul_channels(self.obs.levels.get(mic_name) or [])
            game_db = peak_db_from_mul_channels(self.obs.levels.get(game_name) or [])
            muted = self.obs.muted(game_name)
            return live, mic_db, game_db, muted
        if self.sl is not None:
            self.sl.pump(0.15)
            live = self.sl.live
            if live and (
                mic_name not in self.sl.peaks or game_name not in self.sl.peaks
            ):
                return None
            mic_db = peak_db_from_streamlabs(self.sl.peaks.get(mic_name, -120.0))
            game_db = peak_db_from_streamlabs(self.sl.peaks.get(game_name, -120.0))
            muted = bool(self.sl.muted.get(game_name))
            return live, mic_db, game_db, muted
        return False, -120.0, -120.0, False

    def loop(self) -> None:
        last_live_poll = 0.0
        last_mute_poll = 0.0
        while not self._stop.is_set():
            if self.obs is None and self.sl is None:
                self.connect()
                if self.obs is None and self.sl is None:
                    self._stop.wait(3)
                    continue
            try:
                now = time.time()
                if self.obs is not None and now - last_live_poll >= 1.0:
                    self.obs.refresh_live()
                    last_live_poll = now
                if self.sl is not None and now - last_live_poll >= 1.0:
                    self.sl.refresh_live()
                    last_live_poll = now
                sampled = self.sample()
                if self.obs is not None and now - last_mute_poll >= 1.0:
                    last_mute_poll = now
                if sampled is None:
                    self.set_status("listening")
                else:
                    live, mic_db, game_db, muted = sampled
                    if not live:
                        self.detector.reset()
                        self.set_status("waiting")
                    else:
                        event = self.detector.feed(
                            now,
                            live=True,
                            mic_db=mic_db,
                            game_db=game_db,
                            game_muted=muted,
                        )
                        if self.detector.problem:
                            self.set_status("problem")
                        else:
                            self.set_status("listening")
                        if event:
                            self.post(event)
                if self.pending_event and now - self.last_post >= 15:
                    self.post(self.pending_event)
                if now - self.last_beat >= 30:
                    self.post("heartbeat")
                    self.last_beat = now
            except Exception:
                self.close_backends()
                self.set_status("offline")
                self._stop.wait(2)

    def stop(self) -> None:
        self._stop.set()
        self.close_backends()


def run_ui(agent: Agent) -> None:
    import tkinter as tk
    from tkinter import ttk

    root = tk.Tk()
    root.title("Twitch audio watch")
    root.geometry("420x360")
    status_var = tk.StringVar(value=agent.get_status())
    token_var = tk.StringVar(value=str(agent.cfg.get("token") or ""))
    hook_var = tk.StringVar(value=str(agent.cfg.get("hook") or DEFAULT_HOOK))
    obs_pw = tk.StringVar(value=str(agent.cfg.get("obs_password") or ""))
    sl_tok = tk.StringVar(value=str(agent.cfg.get("sl_token") or ""))
    mic_var = tk.StringVar(value=str(agent.cfg.get("mic") or ""))
    game_var = tk.StringVar(value=str(agent.cfg.get("game") or ""))
    backend_var = tk.StringVar(value=str(agent.cfg.get("backend") or "auto"))

    frm = ttk.Frame(root, padding=10)
    frm.pack(fill="both", expand=True)
    ttk.Label(frm, text="Status").grid(row=0, column=0, sticky="w")
    ttk.Label(frm, textvariable=status_var).grid(row=0, column=1, sticky="w")
    ttk.Label(frm, text="Pairing code").grid(row=1, column=0, sticky="w")
    ttk.Entry(frm, textvariable=token_var, width=36).grid(row=1, column=1, sticky="ew")
    ttk.Label(frm, text="Bot URL").grid(row=2, column=0, sticky="w")
    ttk.Entry(frm, textvariable=hook_var, width=36).grid(row=2, column=1, sticky="ew")
    ttk.Label(frm, text="OBS password").grid(row=3, column=0, sticky="w")
    ttk.Entry(frm, textvariable=obs_pw, width=36, show="*").grid(row=3, column=1, sticky="ew")
    ttk.Label(frm, text="Streamlabs token").grid(row=4, column=0, sticky="w")
    ttk.Entry(frm, textvariable=sl_tok, width=36, show="*").grid(row=4, column=1, sticky="ew")
    ttk.Label(frm, text="Mic source").grid(row=5, column=0, sticky="w")
    ttk.Entry(frm, textvariable=mic_var, width=36).grid(row=5, column=1, sticky="ew")
    ttk.Label(frm, text="Game source").grid(row=6, column=0, sticky="w")
    ttk.Entry(frm, textvariable=game_var, width=36).grid(row=6, column=1, sticky="ew")
    ttk.Label(frm, text="Backend").grid(row=7, column=0, sticky="w")
    ttk.Combobox(
        frm, textvariable=backend_var, values=("auto", "obs", "streamlabs"), width=33
    ).grid(row=7, column=1, sticky="ew")

    def apply() -> None:
        agent.cfg["token"] = token_var.get().strip()
        agent.cfg["hook"] = hook_var.get().strip() or DEFAULT_HOOK
        agent.cfg["obs_password"] = obs_pw.get()
        agent.cfg["sl_token"] = sl_tok.get().strip()
        agent.cfg["mic"] = mic_var.get().strip()
        agent.cfg["game"] = game_var.get().strip()
        agent.cfg["backend"] = backend_var.get().strip() or "auto"
        save_cfg(agent.cfg)
        agent.close_backends()

    def tick() -> None:
        status_var.set(agent.get_status())
        root.after(500, tick)

    def on_close() -> None:
        root.withdraw()

    ttk.Button(frm, text="Save", command=apply).grid(row=8, column=1, sticky="e", pady=8)
    ttk.Button(frm, text="Quit", command=lambda: (agent.stop(), root.destroy())).grid(
        row=9, column=1, sticky="e"
    )
    root.protocol("WM_DELETE_WINDOW", on_close)
    _try_tray(root, agent)
    tick()
    root.mainloop()
    agent.stop()


def _try_tray(root, agent: Agent) -> None:
    if sys.platform != "win32":
        return
    try:
        import ctypes
        from ctypes import wintypes
    except Exception:
        return

    # ponytail: Win32 tray via Shell_NotifyIcon; no extra packages.
    nim_add = 0
    wm_user = 0x0400
    callback = wm_user + 20
    hwnd_holder: dict[str, int] = {}

    class NOTIFYICONDATA(ctypes.Structure):
        _fields_ = [
            ("cbSize", wintypes.DWORD),
            ("hWnd", wintypes.HWND),
            ("uID", wintypes.UINT),
            ("uFlags", wintypes.UINT),
            ("uCallbackMessage", wintypes.UINT),
            ("hIcon", wintypes.HICON),
            ("szTip", wintypes.WCHAR * 128),
        ]

    wndproc_type = ctypes.WINFUNCTYPE(
        ctypes.c_long, wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM
    )

    def show() -> None:
        root.deiconify()
        root.lift()

    @wndproc_type
    def wndproc(hwnd, msg, wparam, lparam):
        if msg == callback and lparam in (0x0202, 0x0205):  # click / rclick
            root.after(0, show)
            return 0
        return ctypes.windll.user32.DefWindowProcW(hwnd, msg, wparam, lparam)

    def setup() -> None:
        wc_name = "TwitchAudioWatchTray"
        hinst = ctypes.windll.kernel32.GetModuleHandleW(None)
        class WNDCLASS(ctypes.Structure):
            _fields_ = [
                ("style", wintypes.UINT),
                ("lpfnWndProc", wndproc_type),
                ("cbClsExtra", ctypes.c_int),
                ("cbWndExtra", ctypes.c_int),
                ("hInstance", wintypes.HINSTANCE),
                ("hIcon", wintypes.HICON),
                ("hCursor", wintypes.HANDLE),
                ("hbrBackground", wintypes.HBRUSH),
                ("lpszMenuName", wintypes.LPCWSTR),
                ("lpszClassName", wintypes.LPCWSTR),
            ]

        wc = WNDCLASS()
        wc.lpfnWndProc = wndproc
        wc.hInstance = hinst
        wc.lpszClassName = wc_name
        ctypes.windll.user32.RegisterClassW(ctypes.byref(wc))
        hwnd = ctypes.windll.user32.CreateWindowExW(
            0, wc_name, "tray", 0, 0, 0, 0, 0, None, None, hinst, None
        )
        hwnd_holder["hwnd"] = hwnd
        nid = NOTIFYICONDATA()
        nid.cbSize = ctypes.sizeof(NOTIFYICONDATA)
        nid.hWnd = hwnd
        nid.uID = 1
        nid.uFlags = 0x1 | 0x2 | 0x4  # MESSAGE | ICON | TIP
        nid.uCallbackMessage = callback
        nid.hIcon = ctypes.windll.user32.LoadIconW(None, 32512)
        nid.szTip = "Twitch audio watch"
        ctypes.windll.shell32.Shell_NotifyIconW(nim_add, ctypes.byref(nid))

        def pump() -> None:
            msg = wintypes.MSG()
            while ctypes.windll.user32.PeekMessageW(ctypes.byref(msg), hwnd, 0, 0, 1):
                ctypes.windll.user32.TranslateMessage(ctypes.byref(msg))
                ctypes.windll.user32.DispatchMessageW(ctypes.byref(msg))
            if agent._stop.is_set():
                nid_del = NOTIFYICONDATA()
                nid_del.cbSize = ctypes.sizeof(NOTIFYICONDATA)
                nid_del.hWnd = hwnd
                nid_del.uID = 1
                ctypes.windll.shell32.Shell_NotifyIconW(2, ctypes.byref(nid_del))
                return
            root.after(200, pump)

        pump()

    root.after(100, setup)
    _ = agent


def main() -> None:
    agent = Agent()
    worker = threading.Thread(target=agent.loop, name="audio-watch", daemon=True)
    worker.start()
    run_ui(agent)


if __name__ == "__main__":
    main()
