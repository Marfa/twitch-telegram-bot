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
        "sec_connection": "Connection",
        "sec_sources": "Sources",
        "sec_levels": "Levels",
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
        "sec_connection": "Подключение",
        "sec_sources": "Источники",
        "sec_levels": "Уровни",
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
        "sec_connection": "Підключення",
        "sec_sources": "Джерела",
        "sec_levels": "Рівні",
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
        "sec_connection": "Connessione",
        "sec_sources": "Sorgenti",
        "sec_levels": "Livelli",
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
        "sec_connection": "Conexión",
        "sec_sources": "Fuentes",
        "sec_levels": "Niveles",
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

    bg = "#F3F4F8"
    card_bg = "#FFFFFF"
    border = "#E3E5EC"
    text = "#1C1E2B"
    muted = "#70748A"
    accent = "#7C4DFF"
    accent_hover = "#6A3DE8"
    field = "#FFFFFF"
    field_border = "#D7DAE4"
    track = "#E9EAF1"
    ok = "#16A34A"
    warn = "#DC2626"
    wait = "#D97706"
    idle = "#8A8FA3"
    family = "Segoe UI" if sys.platform == "win32" else "Helvetica"

    root = tk.Tk()
    root.configure(bg=bg)
    root.resizable(False, False)

    style = ttk.Style(root)
    try:
        style.theme_use("clam")
    except tk.TclError:
        pass
    style.configure(
        "Modern.TEntry",
        fieldbackground=field,
        foreground=text,
        bordercolor=field_border,
        lightcolor=field_border,
        darkcolor=field_border,
        insertcolor=text,
        padding=(8, 6),
        relief="flat",
    )
    style.map(
        "Modern.TEntry",
        bordercolor=[("focus", accent)],
        lightcolor=[("focus", accent)],
        darkcolor=[("focus", accent)],
    )
    style.configure(
        "Modern.TCombobox",
        fieldbackground=field,
        background=field,
        foreground=text,
        bordercolor=field_border,
        lightcolor=field_border,
        darkcolor=field_border,
        arrowcolor=muted,
        padding=(8, 6),
        relief="flat",
    )
    style.map(
        "Modern.TCombobox",
        fieldbackground=[
            ("readonly", field),
            ("disabled", field),
        ],
        foreground=[("readonly", text)],
        bordercolor=[("focus", accent)],
        lightcolor=[("focus", accent)],
        darkcolor=[("focus", accent)],
        arrowcolor=[("active", accent)],
        selectbackground=[("readonly", field)],
        selectforeground=[("readonly", text)],
    )
    root.option_add("*TCombobox*Listbox.background", card_bg)
    root.option_add("*TCombobox*Listbox.foreground", text)
    root.option_add("*TCombobox*Listbox.selectBackground", accent)
    root.option_add("*TCombobox*Listbox.selectForeground", "#FFFFFF")
    root.option_add("*TCombobox*Listbox.font", (family, 10))
    style.configure(
        "Accent.TButton",
        background=accent,
        foreground="#FFFFFF",
        bordercolor=accent,
        lightcolor=accent,
        darkcolor=accent,
        focuscolor=accent,
        padding=(18, 8),
        relief="flat",
        font=(family, 10, "bold"),
    )
    style.map(
        "Accent.TButton",
        background=[
            ("active", accent_hover),
            ("pressed", accent_hover),
        ],
        bordercolor=[("active", accent_hover)],
        lightcolor=[("active", accent_hover)],
        darkcolor=[("active", accent_hover)],
    )
    style.configure(
        "Ghost.TButton",
        background=card_bg,
        foreground=text,
        bordercolor=field_border,
        lightcolor=field_border,
        darkcolor=field_border,
        padding=(18, 8),
        relief="flat",
        font=(family, 10),
    )
    style.map(
        "Ghost.TButton",
        background=[
            ("active", "#F0F1F6"),
            ("pressed", "#E7E9F0"),
        ],
        bordercolor=[("active", field_border)],
        lightcolor=[("active", field_border)],
        darkcolor=[("active", field_border)],
    )

    token_var = tk.StringVar(value=str(agent.cfg.get("token") or ""))
    hook_var = tk.StringVar(value=str(agent.cfg.get("hook") or DEFAULT_HOOK))
    obs_pw = tk.StringVar(value=str(agent.cfg.get("obs_password") or ""))
    sl_tok = tk.StringVar(value=str(agent.cfg.get("sl_token") or ""))
    mic_var = tk.StringVar(value=str(agent.cfg.get("mic") or ""))
    game_var = tk.StringVar(value=str(agent.cfg.get("game") or ""))
    backend_var = tk.StringVar(value=str(agent.cfg.get("backend") or "auto"))
    shown_lang = {"v": ""}

    container = tk.Frame(root, bg=bg)
    container.pack(fill="both", expand=True, padx=20, pady=18)

    header = tk.Frame(container, bg=bg)
    header.pack(fill="x", pady=(0, 14))
    title_label = tk.Label(
        header, bg=bg, fg=text, font=(family, 15, "bold"), anchor="w"
    )
    title_label.pack(side="left")
    pill = tk.Label(
        header, bg=idle, fg="#FFFFFF", font=(family, 9, "bold"), padx=10, pady=4
    )
    pill.pack(side="right")

    def make_card(title_key: str) -> tuple[tk.Frame, tk.Label]:
        card = tk.Frame(
            container,
            bg=card_bg,
            highlightbackground=border,
            highlightthickness=1,
        )
        card.pack(fill="x", pady=(0, 10))
        card.grid_columnconfigure(1, weight=1)
        title = tk.Label(
            card,
            text=ui_text("en", title_key),
            bg=card_bg,
            fg=muted,
            font=(family, 9, "bold"),
            anchor="w",
        )
        title.grid(row=0, column=0, columnspan=2, sticky="w", padx=16, pady=(12, 6))
        return card, title

    def row_label(parent: tk.Frame) -> tk.Label:
        return tk.Label(
            parent, bg=card_bg, fg=text, font=(family, 10), anchor="w"
        )

    sections: dict[str, tk.Label] = {}
    labels: dict[str, tk.Label] = {}

    conn_card, sections["sec_connection"] = make_card("sec_connection")
    labels["token"] = row_label(conn_card)
    labels["token"].grid(row=1, column=0, sticky="w", padx=(16, 12), pady=5)
    token_entry = ttk.Entry(
        conn_card, textvariable=token_var, width=34, style="Modern.TEntry"
    )
    token_entry.grid(row=1, column=1, sticky="ew", padx=(0, 16), pady=5)
    labels["obs_password"] = row_label(conn_card)
    labels["obs_password"].grid(row=2, column=0, sticky="w", padx=(16, 12), pady=5)
    obs_entry = ttk.Entry(
        conn_card, textvariable=obs_pw, width=34, show="*", style="Modern.TEntry"
    )
    obs_entry.grid(row=2, column=1, sticky="ew", padx=(0, 16), pady=5)
    labels["sl_token"] = row_label(conn_card)
    labels["sl_token"].grid(row=3, column=0, sticky="w", padx=(16, 12), pady=5)
    sl_entry = ttk.Entry(
        conn_card, textvariable=sl_tok, width=34, show="*", style="Modern.TEntry"
    )
    sl_entry.grid(row=3, column=1, sticky="ew", padx=(0, 16), pady=5)
    labels["hook"] = row_label(conn_card)
    labels["hook"].grid(row=4, column=0, sticky="w", padx=(16, 12), pady=(5, 14))
    hook_entry = ttk.Entry(
        conn_card, textvariable=hook_var, width=34, style="Modern.TEntry"
    )
    hook_entry.grid(row=4, column=1, sticky="ew", padx=(0, 16), pady=(5, 14))

    src_card, sections["sec_sources"] = make_card("sec_sources")
    labels["backend"] = row_label(src_card)
    labels["backend"].grid(row=1, column=0, sticky="w", padx=(16, 12), pady=5)
    backend_box = ttk.Combobox(
        src_card,
        textvariable=backend_var,
        values=("auto", "obs", "streamlabs"),
        width=32,
        style="Modern.TCombobox",
    )
    backend_box.grid(row=1, column=1, sticky="ew", padx=(0, 16), pady=5)
    labels["mic"] = row_label(src_card)
    labels["mic"].grid(row=2, column=0, sticky="w", padx=(16, 12), pady=5)
    mic_box = ttk.Combobox(
        src_card,
        textvariable=mic_var,
        width=32,
        state="readonly",
        style="Modern.TCombobox",
    )
    mic_box.grid(row=2, column=1, sticky="ew", padx=(0, 16), pady=5)
    labels["game"] = row_label(src_card)
    labels["game"].grid(row=3, column=0, sticky="w", padx=(16, 12), pady=(5, 14))
    game_box = ttk.Combobox(
        src_card,
        textvariable=game_var,
        width=32,
        state="readonly",
        style="Modern.TCombobox",
    )
    game_box.grid(row=3, column=1, sticky="ew", padx=(0, 16), pady=(5, 14))

    lvl_card, sections["sec_levels"] = make_card("sec_levels")
    mic_level_var = tk.StringVar(value="—")
    game_level_var = tk.StringVar(value="—")
    problem_var = tk.StringVar(value="")
    hint_var = tk.StringVar(value="")

    def level_row(row: int, key: str) -> tuple[tk.Label, tk.Canvas, tk.Label]:
        lbl = row_label(lvl_card)
        lbl.grid(row=row, column=0, sticky="w", padx=(16, 12), pady=5)
        bar = tk.Canvas(lvl_card, width=150, height=8, bg=card_bg, highlightthickness=0)
        bar.grid(row=row, column=1, sticky="w", pady=5)
        val = tk.Label(
            lvl_card,
            bg=card_bg,
            fg=muted,
            font=(family, 10),
            width=7,
            anchor="e",
        )
        val.grid(row=row, column=2, sticky="e", padx=(12, 16), pady=5)
        return lbl, bar, val

    labels["mic_level"], mic_bar, mic_val = level_row(1, "mic_level")
    mic_val.configure(textvariable=mic_level_var)
    labels["game_level"], game_bar, game_val = level_row(2, "game_level")
    game_val.configure(textvariable=game_level_var)
    labels["problem"] = row_label(lvl_card)
    labels["problem"].grid(row=3, column=0, sticky="w", padx=(16, 12), pady=(5, 14))
    problem_val = tk.Label(
        lvl_card,
        textvariable=problem_var,
        bg=card_bg,
        fg=muted,
        font=(family, 10),
        anchor="w",
    )
    problem_val.grid(
        row=3, column=1, columnspan=2, sticky="w", padx=(0, 16), pady=(5, 14)
    )

    hint_label = tk.Label(
        container,
        textvariable=hint_var,
        bg=bg,
        fg=muted,
        font=(family, 9),
        justify="left",
        anchor="w",
        wraplength=430,
    )
    hint_label.pack(fill="x", pady=(2, 0))

    btns = tk.Frame(container, bg=bg)
    btns.pack(fill="x", pady=(14, 0))
    quit_btn = ttk.Button(btns, style="Ghost.TButton")
    quit_btn.pack(side="left")
    save_btn = ttk.Button(btns, style="Accent.TButton")
    save_btn.pack(side="right")

    for widget in (
        token_entry,
        hook_entry,
        obs_entry,
        sl_entry,
        backend_box,
    ):
        _bind_clipboard(widget)

    shown_choices = {"v": ()}

    def apply_lang() -> None:
        lang = agent.lang if agent.lang in SUPPORTED_LANGS else "en"
        if shown_lang["v"] == lang:
            return
        shown_lang["v"] = lang
        root.title(ui_text(lang, "title"))
        title_label.configure(text=ui_text(lang, "title"))
        for key, widget in labels.items():
            widget.configure(text=ui_text(lang, key))
        for key, widget in sections.items():
            widget.configure(text=ui_text(lang, key))
        save_btn.configure(text=ui_text(lang, "save"))
        quit_btn.configure(text=ui_text(lang, "quit"))
        hint_var.set(ui_text(lang, "hint_offline"))
        root.after_idle(fit)

    centered = {"v": False}

    def fit() -> None:
        root.minsize(1, 1)
        root.maxsize(10000, 10000)
        root.update_idletasks()
        card_w = conn_card.winfo_reqwidth()
        if card_w > 1:
            hint_label.configure(wraplength=max(300, card_w - 4))
            root.update_idletasks()
        w = root.winfo_reqwidth()
        h = root.winfo_reqheight()
        if not centered["v"]:
            centered["v"] = True
            sw = root.winfo_screenwidth()
            sh = root.winfo_screenheight()
            x = max(0, (sw - w) // 2)
            y = max(0, (sh - h) // 3)
            root.geometry(f"{w}x{h}+{x}+{y}")
        else:
            root.geometry(f"{w}x{h}")
        root.minsize(w, h)
        root.maxsize(w, h)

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

    def draw_bar(canvas: tk.Canvas, db: float, active: bool) -> None:
        canvas.delete("all")
        w = int(canvas["width"])
        h = int(canvas["height"])
        mid = h / 2
        canvas.create_line(0, mid, w, mid, width=h, fill=track, capstyle="round")
        frac = max(0.0, min(1.0, (db + 60.0) / 60.0))
        x = int(w * frac)
        if active and x >= h:
            canvas.create_line(0, mid, x, mid, width=h, fill=accent, capstyle="round")

    def tick() -> None:
        apply_lang()
        refresh_source_boxes()
        lang = agent.lang if agent.lang in SUPPORTED_LANGS else "en"
        raw = agent.get_status()
        pill.configure(
            text="● " + (ui_text(lang, f"st_{raw}") if raw else ""),
            bg={"listening": ok, "problem": warn, "waiting": wait}.get(raw, idle),
        )
        meters = agent.obs is not None or agent.sl is not None
        if meters:
            mic_level_var.set(f"{agent.mic_db:.0f} dB")
            game_level_var.set(f"{agent.game_db:.0f} dB")
            draw_bar(mic_bar, agent.mic_db, raw != "problem")
            draw_bar(game_bar, agent.game_db, raw != "problem")
        else:
            mic_level_var.set("—")
            game_level_var.set("—")
            draw_bar(mic_bar, -120.0, False)
            draw_bar(game_bar, -120.0, False)
        prob = agent.preview_problem or agent.detector.problem
        if prob:
            problem_var.set(ui_text(lang, f"problem_{prob}"))
            problem_val.configure(fg=warn)
        else:
            problem_var.set(ui_text(lang, "problem_none"))
            problem_val.configure(fg=muted)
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
