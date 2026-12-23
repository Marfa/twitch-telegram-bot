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
SUPPORTED_LANGS = ("en", "ru", "uk", "it", "es")
UI: dict[str, dict[str, str]] = {
    "en": {
        "title": "Twitch audio watch",
        "status": "Status",
        "token": "Pairing code",
        "hook": "Bot URL",
        "obs_password": "OBS password",
        "sl_token": "Streamlabs token",
        "mic": "Mic source",
        "game": "Game source",
        "backend": "Backend",
        "save": "Save",
        "quit": "Quit",
        "st_offline": "offline",
        "st_waiting": "waiting for stream",
        "st_listening": "listening",
        "st_problem": "problem detected",
        "st_no_obs": "OBS/Streamlabs not found",
        "mic_level": "Mic level",
        "game_level": "Game level",
        "problem": "Problem",
        "problem_none": "none",
        "problem_game_louder": "game louder than voice",
        "problem_game_inaudible": "game inaudible",
        "hint_offline": "A problem shows after about 1 minute of imbalance. Bot alerts go to Telegram only while streaming and are deleted when the stream ends.",
    },
    "ru": {
        "title": "Мониторинг звука",
        "status": "Состояние",
        "token": "Код привязки",
        "hook": "Адрес бота",
        "obs_password": "Пароль OBS",
        "sl_token": "Токен Streamlabs",
        "mic": "Источник микрофона",
        "game": "Источник игры",
        "backend": "Программа",
        "save": "Сохранить",
        "quit": "Выход",
        "st_offline": "не в сети",
        "st_waiting": "ожидание эфира",
        "st_listening": "слушает микшер",
        "st_problem": "обнаружена проблема",
        "st_no_obs": "OBS/Streamlabs не найден",
        "mic_level": "Уровень микрофона",
        "game_level": "Уровень игры",
        "problem": "Проблема",
        "problem_none": "нет",
        "problem_game_louder": "игра громче голоса",
        "problem_game_inaudible": "игру не слышно",
        "hint_offline": "Проблема появится примерно через минуту дисбаланса. В Telegram предупреждения уходят только во время эфира и удаляются после его окончания.",
    },
    "uk": {
        "title": "Моніторинг звуку",
        "status": "Стан",
        "token": "Код прив’язки",
        "hook": "Адреса бота",
        "obs_password": "Пароль OBS",
        "sl_token": "Токен Streamlabs",
        "mic": "Джерело мікрофона",
        "game": "Джерело гри",
        "backend": "Програма",
        "save": "Зберегти",
        "quit": "Вихід",
        "st_offline": "не в мережі",
        "st_waiting": "очікування ефіру",
        "st_listening": "слухає мікшер",
        "st_problem": "виявлено проблему",
        "st_no_obs": "OBS/Streamlabs не знайдено",
        "mic_level": "Рівень мікрофона",
        "game_level": "Рівень гри",
        "problem": "Проблема",
        "problem_none": "немає",
        "problem_game_louder": "гра гучніша за голос",
        "problem_game_inaudible": "гру не чути",
        "hint_offline": "Проблема з’явиться приблизно через хвилину дисбалансу. У Telegram попередження йдуть лише під час ефіру і видаляються після його завершення.",
    },
    "it": {
        "title": "Audio watch",
        "status": "Stato",
        "token": "Codice di pairing",
        "hook": "URL bot",
        "obs_password": "Password OBS",
        "sl_token": "Token Streamlabs",
        "mic": "Sorgente microfono",
        "game": "Sorgente gioco",
        "backend": "Backend",
        "save": "Salva",
        "quit": "Esci",
        "st_offline": "offline",
        "st_waiting": "in attesa di diretta",
        "st_listening": "in ascolto",
        "st_problem": "problema rilevato",
        "st_no_obs": "OBS/Streamlabs non trovato",
        "mic_level": "Livello microfono",
        "game_level": "Livello gioco",
        "problem": "Problema",
        "problem_none": "nessuno",
        "problem_game_louder": "gioco più alto della voce",
        "problem_game_inaudible": "gioco non udibile",
        "hint_offline": "Il problema compare dopo circa un minuto di squilibrio. Gli avvisi Telegram partono solo in diretta e vengono eliminati a fine diretta.",
    },
    "es": {
        "title": "Vigilancia de audio",
        "status": "Estado",
        "token": "Código de emparejamiento",
        "hook": "URL del bot",
        "obs_password": "Contraseña OBS",
        "sl_token": "Token Streamlabs",
        "mic": "Fuente del micro",
        "game": "Fuente del juego",
        "backend": "Programa",
        "save": "Guardar",
        "quit": "Salir",
        "st_offline": "desconectado",
        "st_waiting": "esperando directo",
        "st_listening": "escuchando mezclador",
        "st_problem": "problema detectado",
        "st_no_obs": "OBS/Streamlabs no encontrado",
        "mic_level": "Nivel del micro",
        "game_level": "Nivel del juego",
        "problem": "Problema",
        "problem_none": "ninguno",
        "problem_game_louder": "juego más alto que la voz",
        "problem_game_inaudible": "no se oye el juego",
        "hint_offline": "El problema aparece tras aproximadamente un minuto de desequilibrio. Los avisos a Telegram se envían solo en directo y se borran al terminar el directo.",
    },
}


def _os_lang() -> str:
    if sys.platform == "win32":
        try:
            import ctypes

            lid = int(ctypes.windll.kernel32.GetUserDefaultUILanguage())
            primary = lid & 0x3FF
            mapping = {0x09: "en", 0x19: "ru", 0x22: "uk", 0x10: "it", 0x0A: "es"}
            if primary in mapping:
                return mapping[primary]
        except Exception:
            pass
    return "en"


def ui_text(lang: str, key: str) -> str:
    pack = UI.get(lang) or UI["en"]
    return pack.get(key) or UI["en"].get(key) or key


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
            "lang": "",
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
    data.setdefault("lang", "")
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
        saved = str(self.cfg.get("lang") or "")
        self.lang = saved if saved in SUPPORTED_LANGS else _os_lang()
        self.choices: list[tuple[str, str]] = []
        self.mic_db = -120.0
        self.game_db = -120.0
        self.preview_problem = ""
        self._was_live = False
        self._stream_watch_ready = False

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
                raw = resp.read()
            self.last_post = time.time()
            if event != "heartbeat":
                self.pending_event = ""
            self._apply_bot_lang(raw)
        except urllib.error.HTTPError as exc:
            self.last_post = time.time()
            if event != "heartbeat":
                self.pending_event = event
            try:
                self._apply_bot_lang(exc.read())
            except Exception:
                pass
            if exc.code >= 500:
                self.set_status("offline")
        except OSError:
            self.last_post = time.time()
            if event != "heartbeat":
                self.pending_event = event
            self.set_status("offline")

    def _apply_bot_lang(self, raw: bytes) -> None:
        try:
            data = json.loads(raw.decode("utf-8") or "{}")
        except (UnicodeDecodeError, json.JSONDecodeError):
            return
        if not isinstance(data, dict):
            return
        lang = str(data.get("lang") or "")
        if lang not in SUPPORTED_LANGS or lang == self.lang:
            return
        self.lang = lang
        self.cfg["lang"] = lang
        save_cfg(self.cfg)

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
                self.refresh_choices()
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
                self.refresh_choices()
                return
            except Exception as exc:
                errors.append(type(exc).__name__)
        self.backend = ""
        self.choices = []
        self.set_status("no_obs")

    def refresh_choices(self) -> None:
        rows: list[tuple[str, str]] = []
        if self.obs is not None:
            try:
                self.obs.refresh_inputs()
            except Exception:
                pass
            for item in self.obs.inputs:
                name = str(item.get("inputName") or "")
                if name:
                    rows.append((name, name))
        elif self.sl is not None:
            try:
                self.sl.refresh_sources()
            except Exception:
                pass
            for item in self.sl.sources:
                sid = str(item.get("id") or "")
                name = str(item.get("name") or sid)
                if sid:
                    rows.append((sid, name or sid))
        self.choices = rows

    def label_for(self, source_id: str) -> str:
        for sid, label in self.choices:
            if sid == source_id:
                return label
        return source_id

    def id_for_label(self, label: str) -> str:
        raw = (label or "").strip()
        for sid, name in self.choices:
            if name == raw or sid == raw:
                return sid
        return raw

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
            if mic_name and game_name and (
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
            if mic_name and game_name and (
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
        last_choice_poll = 0.0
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
                if now - last_choice_poll >= 3.0:
                    self.refresh_choices()
                    last_choice_poll = now
                live = False
                if self.obs is not None:
                    live = bool(self.obs.live)
                elif self.sl is not None:
                    live = bool(self.sl.live)
                became_live = live and not self._was_live
                if not self._stream_watch_ready:
                    self._stream_watch_ready = True
                    if not live:
                        self.post("stream_ended")
                elif self._was_live and not live:
                    self.pending_event = ""
                    self.post("stream_ended")
                self._was_live = live
                sampled = self.sample()
                if sampled is None:
                    self.set_status("listening")
                else:
                    _live, mic_db, game_db, muted = sampled
                    self.mic_db = mic_db
                    self.game_db = game_db
                    event = self.detector.feed(
                        now,
                        live=True,
                        mic_db=mic_db,
                        game_db=game_db,
                        game_muted=muted,
                    )
                    self.preview_problem = self.detector.problem
                    if self.detector.problem:
                        self.set_status("problem")
                    else:
                        self.set_status("listening")
                    if event and live:
                        self.post(event)
                    elif became_live and self.detector.problem:
                        self.post(self.detector.problem)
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


def _bind_clipboard(widget) -> None:
    """Ctrl+C/V/X/A by physical key so paste works on Russian/Ukrainian layouts."""

    def on_ctrl(event):
        code = int(getattr(event, "keycode", 0) or 0)
        target = event.widget
        if code == 86:  # V
            target.event_generate("<<Paste>>")
            return "break"
        if code == 67:  # C
            target.event_generate("<<Copy>>")
            return "break"
        if code == 88:  # X
            target.event_generate("<<Cut>>")
            return "break"
        if code == 65:  # A
            try:
                target.select_range(0, "end")
                target.icursor("end")
            except Exception:
                try:
                    target.selection_range(0, "end")
                except Exception:
                    pass
            return "break"
        return None

    widget.bind("<Control-KeyPress>", on_ctrl)
    widget.bind("<Shift-Insert>", lambda e: e.widget.event_generate("<<Paste>>") or "break")


def run_ui(agent: Agent) -> None:
    import tkinter as tk
    from tkinter import ttk

    root = tk.Tk()
    root.geometry("540x460")
    status_var = tk.StringVar(value="")
    token_var = tk.StringVar(value=str(agent.cfg.get("token") or ""))
    hook_var = tk.StringVar(value=str(agent.cfg.get("hook") or DEFAULT_HOOK))
    obs_pw = tk.StringVar(value=str(agent.cfg.get("obs_password") or ""))
    sl_tok = tk.StringVar(value=str(agent.cfg.get("sl_token") or ""))
    mic_var = tk.StringVar(value=str(agent.cfg.get("mic") or ""))
    game_var = tk.StringVar(value=str(agent.cfg.get("game") or ""))
    backend_var = tk.StringVar(value=str(agent.cfg.get("backend") or "auto"))
    shown_lang = {"v": ""}

    frm = ttk.Frame(root, padding=10)
    frm.pack(fill="both", expand=True)
    labels = {
        "status": ttk.Label(frm),
        "token": ttk.Label(frm),
        "hook": ttk.Label(frm),
        "obs_password": ttk.Label(frm),
        "sl_token": ttk.Label(frm),
        "mic": ttk.Label(frm),
        "game": ttk.Label(frm),
        "backend": ttk.Label(frm),
        "mic_level": ttk.Label(frm),
        "game_level": ttk.Label(frm),
        "problem": ttk.Label(frm),
    }
    mic_level_var = tk.StringVar(value="—")
    game_level_var = tk.StringVar(value="—")
    problem_var = tk.StringVar(value="")
    hint_var = tk.StringVar(value="")
    labels["status"].grid(row=0, column=0, sticky="w")
    ttk.Label(frm, textvariable=status_var).grid(row=0, column=1, sticky="w")
    labels["token"].grid(row=1, column=0, sticky="w")
    token_entry = ttk.Entry(frm, textvariable=token_var, width=36)
    token_entry.grid(row=1, column=1, sticky="ew")
    labels["hook"].grid(row=2, column=0, sticky="w")
    hook_entry = ttk.Entry(frm, textvariable=hook_var, width=36)
    hook_entry.grid(row=2, column=1, sticky="ew")
    labels["obs_password"].grid(row=3, column=0, sticky="w")
    obs_entry = ttk.Entry(frm, textvariable=obs_pw, width=36, show="*")
    obs_entry.grid(row=3, column=1, sticky="ew")
    labels["sl_token"].grid(row=4, column=0, sticky="w")
    sl_entry = ttk.Entry(frm, textvariable=sl_tok, width=36, show="*")
    sl_entry.grid(row=4, column=1, sticky="ew")
    labels["mic"].grid(row=5, column=0, sticky="w")
    mic_box = ttk.Combobox(frm, textvariable=mic_var, width=33, state="readonly")
    mic_box.grid(row=5, column=1, sticky="ew")
    labels["game"].grid(row=6, column=0, sticky="w")
    game_box = ttk.Combobox(frm, textvariable=game_var, width=33, state="readonly")
    game_box.grid(row=6, column=1, sticky="ew")
    labels["mic_level"].grid(row=7, column=0, sticky="w")
    ttk.Label(frm, textvariable=mic_level_var).grid(row=7, column=1, sticky="w")
    labels["game_level"].grid(row=8, column=0, sticky="w")
    ttk.Label(frm, textvariable=game_level_var).grid(row=8, column=1, sticky="w")
    labels["problem"].grid(row=9, column=0, sticky="w")
    ttk.Label(frm, textvariable=problem_var).grid(row=9, column=1, sticky="w")
    labels["backend"].grid(row=10, column=0, sticky="w")
    backend_box = ttk.Combobox(
        frm, textvariable=backend_var, values=("auto", "obs", "streamlabs"), width=33
    )
    backend_box.grid(row=10, column=1, sticky="ew")
    ttk.Label(frm, textvariable=hint_var, wraplength=500).grid(
        row=11, column=0, columnspan=2, sticky="w", pady=(8, 0)
    )
    for widget in (
        token_entry,
        hook_entry,
        obs_entry,
        sl_entry,
        backend_box,
    ):
        _bind_clipboard(widget)
    save_btn = ttk.Button(frm)
    quit_btn = ttk.Button(frm)
    save_btn.grid(row=12, column=1, sticky="e", pady=8)
    quit_btn.grid(row=13, column=1, sticky="e")
    shown_choices = {"v": ()}

    def apply_lang() -> None:
        lang = agent.lang if agent.lang in SUPPORTED_LANGS else "en"
        if shown_lang["v"] == lang:
            return
        shown_lang["v"] = lang
        root.title(ui_text(lang, "title"))
        for key, widget in labels.items():
            widget.configure(text=ui_text(lang, key))
        save_btn.configure(text=ui_text(lang, "save"))
        quit_btn.configure(text=ui_text(lang, "quit"))
        hint_var.set(ui_text(lang, "hint_offline"))

    def apply() -> None:
        agent.cfg["token"] = token_var.get().strip()
        agent.cfg["hook"] = hook_var.get().strip() or DEFAULT_HOOK
        agent.cfg["obs_password"] = obs_pw.get()
        agent.cfg["sl_token"] = sl_tok.get().strip()
        agent.cfg["mic"] = agent.id_for_label(mic_var.get())
        agent.cfg["game"] = agent.id_for_label(game_var.get())
        agent.cfg["backend"] = backend_var.get().strip() or "auto"
        save_cfg(agent.cfg)
        agent.close_backends()
        threading.Thread(
            target=lambda: agent.post("heartbeat"),
            name="audio-watch-pair",
            daemon=True,
        ).start()

    def refresh_source_boxes() -> None:
        labels_now = tuple(label for _sid, label in agent.choices)
        if labels_now == shown_choices["v"] and mic_box["values"]:
            return
        shown_choices["v"] = labels_now
        mic_box.configure(values=labels_now)
        game_box.configure(values=labels_now)
        if agent.cfg.get("mic"):
            mic_var.set(agent.label_for(str(agent.cfg.get("mic") or "")))
        if agent.cfg.get("game"):
            game_var.set(agent.label_for(str(agent.cfg.get("game") or "")))

    def tick() -> None:
        apply_lang()
        refresh_source_boxes()
        raw = agent.get_status()
        status_var.set(ui_text(agent.lang, f"st_{raw}") if raw else raw)
        if agent.obs is not None or agent.sl is not None:
            mic_level_var.set(f"{agent.mic_db:.0f} dB")
            game_level_var.set(f"{agent.game_db:.0f} dB")
        else:
            mic_level_var.set("—")
            game_level_var.set("—")
        prob = agent.preview_problem or agent.detector.problem
        if prob:
            problem_var.set(ui_text(agent.lang, f"problem_{prob}"))
        else:
            problem_var.set(ui_text(agent.lang, "problem_none"))
        root.after(500, tick)

    def on_close() -> None:
        root.withdraw()

    save_btn.configure(command=apply)
    quit_btn.configure(command=lambda: (agent.stop(), root.destroy()))
    apply_lang()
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

    LRESULT = ctypes.c_ssize_t
    WPARAM = ctypes.c_size_t
    LPARAM = ctypes.c_ssize_t
    wndproc_type = ctypes.WINFUNCTYPE(
        LRESULT, wintypes.HWND, wintypes.UINT, WPARAM, LPARAM
    )
    user32 = ctypes.windll.user32
    user32.DefWindowProcW.argtypes = [wintypes.HWND, wintypes.UINT, WPARAM, LPARAM]
    user32.DefWindowProcW.restype = LRESULT

    def show() -> None:
        root.deiconify()
        root.lift()

    @wndproc_type
    def wndproc(hwnd, msg, wparam, lparam):
        if msg == callback and lparam in (0x0202, 0x0205):  # click / rclick
            root.after(0, show)
            return 0
        return user32.DefWindowProcW(hwnd, msg, wparam, lparam)

    _try_tray._wndproc = wndproc  # keep callback alive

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
        nid.szTip = ui_text(agent.lang, "title")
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
