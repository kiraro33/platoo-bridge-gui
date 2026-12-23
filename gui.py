"""PlaToo Bridge GUI: a window around platoo_bridge.py, the bridge script from the PlaToo site (unchanged)."""

import collections
import ctypes
import json
import os
import queue
import re
import subprocess
import sys
import threading
import time
import tkinter as tk
import webbrowser
from argparse import Namespace
from pathlib import Path
from tkinter import filedialog, font, messagebox, scrolledtext, ttk

import platoo_bridge as pb
import updater
from texts import T, set_language

LEVELS = ("easy", "medium", "pro", "promax")  # shown as T("level.<id>")
COLORS = ("alt", "w", "b", "random")
MINUTES = (3, 5, 10, 20)
MAX_GAMES = 1000  # the site's highest daily limit; each bot has its own, see App.show_quota
GAME_URL_RE = re.compile(r"https?://\S+/g/\S+")
SERIES_RE = re.compile(r"challenge \d+: (\d+) game")
WAITING_RE = re.compile(r"challenge not started: (\w+)")
LIVE_URL_RE = re.compile(r"watch live: (https?://\S+/bots/\S+/live)")  # bridge 1.0.3: the bot's permanent live page
HERE = Path(getattr(sys, "_MEIPASS", Path(__file__).parent))  # PyInstaller unpacks bundled files to _MEIPASS
DATA_DIR = Path(os.environ.get("APPDATA", Path.home())) / "PlatooBridge"
TOKEN_FILE = DATA_DIR / "token.bin"
SETTINGS_FILE = DATA_DIR / "settings.json"  # the form as last used; never the token
TOKEN_RE = re.compile(r"ptb_[A-Za-z0-9_-]{40,60}")
LOG_LINES = 5000
CAN_REMEMBER = sys.platform == "win32"
EDIT_KEYS = {65: "<<SelectAll>>", 67: "<<Copy>>", 86: "<<Paste>>", 88: "<<Cut>>"}  # Windows keycodes of A C V X


class _Blob(ctypes.Structure):
    _fields_ = [("size", ctypes.c_ulong), ("data", ctypes.POINTER(ctypes.c_char))]


def _dpapi(data, protect):
    """Windows DPAPI: the result can only be decrypted by this Windows user on this computer."""
    buf = ctypes.create_string_buffer(data, len(data))
    src, out = _Blob(len(data), ctypes.cast(buf, ctypes.POINTER(ctypes.c_char))), _Blob()
    fn = ctypes.windll.crypt32.CryptProtectData if protect else ctypes.windll.crypt32.CryptUnprotectData
    if not fn(ctypes.byref(src), None, None, None, None, 0, ctypes.byref(out)):
        raise OSError("Windows could not encrypt or decrypt the saved token")
    try:
        return ctypes.string_at(out.data, out.size)
    finally:
        ctypes.windll.kernel32.LocalFree(out.data)


def save_token(token):
    TOKEN_FILE.parent.mkdir(parents=True, exist_ok=True)
    TOKEN_FILE.write_bytes(_dpapi(token.encode(), True))


def load_token():
    try:
        data = TOKEN_FILE.read_bytes() if CAN_REMEMBER else b""
        return _dpapi(data, False).decode() if data else ""
    except OSError:  # no saved token, or saved by another Windows user
        return ""


def forget_token():
    """Leaves an empty file: the user unticked "Remember", which then stays off at the next start."""
    TOKEN_FILE.parent.mkdir(parents=True, exist_ok=True)
    TOKEN_FILE.write_bytes(b"")


def remember_by_default():
    try:
        return CAN_REMEMBER and TOKEN_FILE.stat().st_size > 0
    except OSError:  # never used before
        return CAN_REMEMBER


def quota_text(quota):
    """A pb.Quota as the line in the window."""
    hours, minutes = quota.reset_in
    return T("quota", left=quota.left, per_day=quota.per_day, hours=hours, minutes=minutes)


def load_settings():
    try:
        data = json.loads(SETTINGS_FILE.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def save_settings(data):
    try:
        SETTINGS_FILE.parent.mkdir(parents=True, exist_ok=True)
        SETTINGS_FILE.write_text(json.dumps(data, ensure_ascii=False, indent=1), encoding="utf-8")
    except OSError:
        pass  # a full or read-only disk must not stop a game


def error_text(exc):
    """What went wrong, for the user; the log has the original."""
    text = str(exc)
    for part, key in (("bad_token", "err.token"), ("bots_off", "err.bots_off"), ("bots are off", "err.token"),
                      ("too_many_attempts", "err.attempts"), ("engine exited", "err.engine_run"),
                      ("engine closed", "err.engine_run"), ("engine did not answer", "err.engine_run"),
                      ("WinError", "err.engine_run")):
        if part in text:
            return T(key)
    return T("err.network") if isinstance(exc, pb.NetError) else text


# A windowed exe has no console: without this flag Windows opens one for the engine.
_popen = subprocess.Popen
pb.subprocess.Popen = lambda *a, **kw: _popen(*a, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0), **kw)


def make_args(engine, options, level, minutes, color, games, evalfile="", threads=1, hash_mb=64, ponder=True,
              no_bonus=True, open_live=True):
    """Form values -> the argparse namespace pb.Bridge expects. ValueError carries the message for the user."""
    if not Path(engine).is_file():
        raise ValueError(T("err.engine"))
    if evalfile and not Path(evalfile).is_file():
        raise ValueError(T("err.evalfile", path=evalfile))
    if not (1 <= threads <= 1024 and 1 <= hash_mb <= 65536):
        raise ValueError(T("err.sizes"))
    opts = [f"Threads={threads}", f"Hash={hash_mb}", f"Ponder={'true' if ponder else 'false'}"]
    if evalfile:  # empty: the engine keeps its own built-in net
        opts.append(f"EvalFile={evalfile}")
    extra = [line.strip() for line in options.splitlines() if line.strip()]
    for opt in extra:
        if "=" not in opt or not opt.partition("=")[0].strip():
            raise ValueError(T("err.option", option=opt))
    if not 1 <= games <= MAX_GAMES:
        raise ValueError(T("err.games", max=MAX_GAMES))
    return Namespace(engine=engine, engine_arg=None, option=opts + extra, server=pb.DEFAULT_SERVER,
                     challenge=(level, minutes, color), games=games, no_bonus=no_bonus,
                     exit_after_series=True, overhead_ms=300, log=None, quiet=False,
                     # draw offers (bridge 1.0.2): the bridge's own defaults
                     no_draw_offer=False, draw_after=250, draw_cp=15, draw_moves=8,
                     # bridge 1.0.3: open the bot's live page (always its newest game) once connected
                     open_live=open_live)


def _is_bestmove(line):
    return line.startswith("bestmove")


class PonderEngine(pb.Engine):
    """pb.Engine plus pondering: after its move the engine keeps thinking on the reply it expects (go ponder);
    when PlaToo plays that reply the search goes on (ponderhit), otherwise it is stopped and started afresh."""

    ponder_on = None  # (start_fen, moves) of the position being pondered

    def start(self):
        self.ponder_on = None
        return super().start()

    def stop_ponder(self):
        if self.ponder_on and self.alive:
            self.ponder_on = None
            self.send("stop")
            self.read_until(_is_bestmove, 5)  # the pondering search's move, not wanted
        self.ponder_on = None

    def new_game(self):
        self.stop_ponder()
        super().new_game()

    def think(self, start_fen, moves, go, timeout):
        if self.ponder_on == (start_fen, moves):
            self.ponder_on = None
            self.send("ponderhit")
        else:
            self.stop_ponder()
            self.send(pb.position_line(start_fen, moves))
            self.send(go)
        try:
            lines = self.read_until(_is_bestmove, timeout)
        except pb.BridgeError as exc:  # as pb.Engine.think: stop a search that runs too long
            if "did not answer" not in str(exc):
                raise
            self.send("stop")
            lines = self.read_until(_is_bestmove, 3)
        best = lines[-1].split()
        move = best[1] if len(best) > 1 else ""
        info = next((pb.parse_info(l) for l in reversed(lines)
                     if l.startswith("info ") and " score " in l and " pv " in l), {})
        reply = best[3] if len(best) > 3 and best[2] == "ponder" else ""
        if "Ponder=true" in self.options and pb.MOVE_RE.fullmatch(move) and pb.MOVE_RE.fullmatch(reply):
            line = moves + [move, reply]
            self.send(pb.position_line(start_fen, line))
            self.send(go.replace("go", "go ponder", 1))  # PlaToo's clock runs now, ours does not
            self.ponder_on = (start_fen, line)
        return move, info


pb.Engine = PonderEngine  # pb.Bridge builds its engine from this name


class GuiBridge(pb.Bridge):
    error = None  # the exception that ended the series
    stopped = False  # the user pressed Stop (the script's own `stop` is also set after a finished series)

    def on_finish(self, ev):
        try:
            self.engine.stop_ponder()  # no pondering on a finished game
        except pb.BridgeError:
            pass  # a dead engine is restarted at the next move
        super().on_finish(ev)


def _stopped(*_args, **_kw):
    raise pb.BridgeError("stopped")


class App(tk.Tk):
    def __init__(self):
        super().__init__()
        self.lines = queue.Queue()
        self.calls = queue.Queue()  # functions other threads want run in the window's thread
        self.log_lines = collections.deque(maxlen=LOG_LINES)  # kept to fill the log again after a language change
        self.bridge = None
        self.thread = None
        self.url = None  # the game being played (/g/...)
        self.live_url = None  # the bot's permanent live page (/bots/<name>/live), from bridge 1.0.3
        self.series = 0  # games in the series, as the server accepted it
        self.waiting = None  # why the series did not start (a server code)
        self.quota = None  # pb.Quota: the bot's games today, asked before a series; then the bridge's own
        self.token_state = ("", "")  # (text key, bot name) of the last token check
        self.checked = None  # the token it was for
        self.release = None  # a newer release (updater.check)
        self.updating = False
        self.closing = False  # closed while updating: the download stops first
        self.closed = False
        self.body = None
        pb.log_line = lambda msg: self.lines.put(time.strftime("%H:%M:%S ") + msg)

        self.scale = self.winfo_fpixels("1i") / 96
        self.logo = tk.PhotoImage(file=str(HERE / "logo.png"))
        self.iconphoto(True, self.logo)
        self.small_logo = self.logo.subsample(max(1, round(self.logo.width() / (56 * self.scale))))
        if "Leelawadee UI" in font.families():  # Segoe UI with Thai letters: Windows' own UI font for Thai
            for name in ("TkDefaultFont", "TkTextFont", "TkMenuFont", "TkHeadingFont"):
                font.nametofont(name).configure(family="Leelawadee UI", size=10)
        self.title_font = font.nametofont("TkDefaultFont").copy()
        self.title_font.configure(size=15, weight="bold")
        self.bold_font = font.nametofont("TkDefaultFont").copy()
        self.bold_font.configure(weight="bold")
        ttk.Style(self).configure("Start.TButton", font=self.bold_font, padding=(18, 5))

        # The form's values live here, not in the widgets: a language change builds the widgets anew.
        saved = load_settings()

        def text(key, default, allowed=None):
            v = saved.get(key)
            return tk.StringVar(self, v if isinstance(v, str) and (not allowed or v in allowed) else default)

        def flag(key, default):
            v = saved.get(key)
            return tk.BooleanVar(self, v if isinstance(v, bool) else default)
        self.values = {
            "language": text("language", "th", ("th", "en")),
            "engine": text("engine", ""), "evalfile": text("evalfile", ""),
            "threads": text("threads", "1"), "hash": text("hash", "64"), "options": text("options", ""),
            "level": text("level", "promax", LEVELS),  # promax: PlaToo at full strength
            "minutes": text("minutes", "5", tuple(map(str, MINUTES))), "color": text("color", "alt", COLORS),
            "games": text("games", "4"),
            "ponder": flag("ponder", True), "no_bonus": flag("no_bonus", True), "open_live": flag("open_live", True),
        }
        token = load_token()
        self.token = tk.StringVar(self, token)
        self.remember = tk.BooleanVar(self, remember_by_default())
        self.show = tk.BooleanVar(self, False)

        self.bind_all("<Control-KeyPress>", self.edit_key)
        for cls in ("TEntry", "Text"):
            self.bind_class(cls, "<Button-3>", self.context_menu, add=True)
        self.build()
        self.protocol("WM_DELETE_WINDOW", self.on_close)
        self.poll()
        if updater.FROZEN:
            threading.Thread(target=updater.remove_old, args=(sys.executable,), daemon=True).start()
        self.background(lambda: updater.check(pb.VERSION), self.found_release)
        if token:
            self.check_token(quiet=True)

    # ---- The window ------------------------------------------------------------------------------------

    def build(self):
        """All widgets, in the chosen language."""
        v = self.values
        set_language(v["language"].get())
        page = self.tabs.index("current") if self.body else 0
        if self.body:
            self.body.destroy()
        self.title("PlaToo Bridge")
        self.build_menu()
        self.body = ttk.Frame(self)
        self.body.pack(fill="both", expand=True)

        status = ttk.Frame(self.body)  # the status bar, as in other Windows programs
        status.pack(side="bottom", fill="x")
        ttk.Separator(status).pack(fill="x")
        self.quota_label = ttk.Label(status, padding=(12, 4))
        self.quota_label.pack(side="left")
        ttk.Label(status, text=T("version", version=pb.VERSION), padding=(12, 4), foreground="gray35").pack(side="right")

        main = ttk.Frame(self.body, padding=(12, 10, 12, 10))
        main.pack(fill="both", expand=True)

        head = ttk.Frame(main)
        head.pack(fill="x", pady=(0, 10))
        ttk.Label(head, image=self.small_logo).pack(side="left", padx=(0, 12))
        titles = ttk.Frame(head)
        titles.pack(side="left")
        ttk.Label(titles, text="PlaToo Bridge", font=self.title_font).pack(anchor="w")
        ttk.Label(titles, text=T("subtitle"), foreground="gray35").pack(anchor="w")
        self.update_btn = ttk.Button(head, command=self.update_app)  # packed when there is a newer version

        run = ttk.Frame(main)  # always visible, below the tabs
        run.pack(side="bottom", fill="x", pady=(10, 0))
        self.start_btn = ttk.Button(run, text=T("start"), command=self.start, style="Start.TButton", default="active")
        self.stop_btn = ttk.Button(run, text=T("stop"), command=self.stop)
        self.watch_btn = ttk.Button(run, text=T("watch"), command=lambda: webbrowser.open(self.live_url or self.url))
        self.start_btn.pack(side="right")
        self.stop_btn.pack(side="right", padx=8)
        self.watch_btn.pack(side="right")
        now = ttk.Frame(run)
        now.pack(side="left", fill="x", expand=True)
        self.state_label = ttk.Label(now, font=self.bold_font, wraplength=round(330 * self.scale))
        self.state_label.pack(anchor="w")
        self.score = ttk.Label(now)
        self.score.pack(anchor="w")

        self.tabs = ttk.Notebook(main)
        self.tabs.pack(fill="both", expand=True)
        for title, fill in (("tab.play", self.build_play), ("tab.engine", self.build_engine), ("tab.log", self.build_log)):
            tab = ttk.Frame(self.tabs, padding=12)
            tab.columnconfigure(0, weight=1)
            self.tabs.add(tab, text=f"  {T(title)}  ")
            fill(tab)
        self.tabs.select(page)
        self.found_release(self.release)
        self.show_token_state()
        self.refresh()
        self.update_idletasks()
        self.minsize(max(self.winfo_reqwidth(), round(640 * self.scale)), self.winfo_reqheight())

    def build_menu(self):
        bar = tk.Menu(self, tearoff=0)
        lang = tk.Menu(bar, tearoff=0)
        for code, name in (("th", "ไทย"), ("en", "English")):
            lang.add_radiobutton(label=name, value=code, variable=self.values["language"], command=self.change_language)
        helps = tk.Menu(bar, tearoff=0)
        helps.add_command(label=T("menu.howto"), command=lambda: webbrowser.open(pb.DEFAULT_SERVER + "/bots"))
        helps.add_command(label=T("menu.token"), command=self.open_token_page)
        helps.add_separator()
        helps.add_command(label=T("menu.update"), command=self.check_update)
        bar.add_cascade(label="ภาษา / Language", menu=lang)
        bar.add_cascade(label=T("menu.help"), menu=helps)
        self.configure(menu=bar)
        self.menu = tk.Menu(self, tearoff=0)
        for text, ev in ((T("cut"), "<<Cut>>"), (T("copy"), "<<Copy>>"), (T("paste"), "<<Paste>>")):
            self.menu.add_command(label=text, command=lambda ev=ev: self.focus_get().event_generate(ev))

    def group(self, parent, title):
        g = ttk.LabelFrame(parent, text=f" {title} ", padding=(12, 6, 12, 10))
        g.pack(fill="x", pady=(0, 10))
        g.columnconfigure(0, minsize=round(150 * self.scale))  # the same for all groups, so their fields line up
        g.columnconfigure(1, weight=1)
        return g

    @staticmethod
    def label(parent, row, text):
        ttk.Label(parent, text=text).grid(row=row, column=0, sticky="w", padx=(0, 12), pady=4)

    @staticmethod
    def hint(parent, row, text):
        ttk.Label(parent, text=text, foreground="gray35").grid(row=row, column=1, columnspan=2, sticky="w")

    def file_row(self, parent, row, text, var, pattern=None):
        self.label(parent, row, text)
        ttk.Entry(parent, textvariable=var).grid(row=row, column=1, sticky="ew")
        ttk.Button(parent, text=T("browse"), command=lambda: self.browse(var, pattern)).grid(row=row, column=2, padx=(8, 0))

    def choice(self, parent, row, text, key, ids, names):
        """A drop-down list that shows `names` and stores the id."""
        self.label(parent, row, text)
        var = self.values[key]
        box = ttk.Combobox(parent, values=names, state="readonly", width=24)
        box.current(ids.index(var.get()))
        box.bind("<<ComboboxSelected>>", lambda e: (var.set(ids[box.current()]), box.selection_clear()))
        box.grid(row=row, column=1, sticky="w")

    def build_play(self, tab):
        v = self.values
        g = self.group(tab, T("group.token"))
        self.label(g, 0, T("token"))
        self.token_entry = ttk.Entry(g, textvariable=self.token, show="" if self.show.get() else "•")
        self.token_entry.grid(row=0, column=1, sticky="ew")
        self.token_entry.bind("<FocusOut>", lambda e: self.check_token(quiet=True))
        self.check_btn = ttk.Button(g, text=T("check"), command=self.check_token)
        self.check_btn.grid(row=0, column=2, padx=(8, 0))
        checks = ttk.Frame(g)
        checks.grid(row=1, column=1, columnspan=2, sticky="ew")
        ttk.Checkbutton(checks, text=T("show"), variable=self.show,
                        command=lambda: self.token_entry.configure(show="" if self.show.get() else "•")).pack(side="left")
        ttk.Checkbutton(checks, text=T("remember"), variable=self.remember, command=self.remember_changed,
                        state="normal" if CAN_REMEMBER else "disabled").pack(side="left", padx=(12, 0))
        link = ttk.Label(checks, text=T("get_token"), foreground="#0066cc", cursor="hand2")
        link.bind("<Button-1>", lambda e: self.open_token_page())
        link.pack(side="right")
        self.token_label = ttk.Label(g)
        self.token_label.grid(row=2, column=1, columnspan=2, sticky="w")

        g = self.group(tab, T("group.engine"))
        self.file_row(g, 0, T("engine"), v["engine"], "*.exe" if sys.platform == "win32" else None)
        self.hint(g, 1, T("engine.hint"))

        g = self.group(tab, T("group.match"))
        self.choice(g, 0, T("level"), "level", LEVELS, [T(f"level.{x}") for x in LEVELS])
        self.choice(g, 1, T("time"), "minutes", [str(m) for m in MINUTES], [T("minutes", n=m) for m in MINUTES])
        self.choice(g, 2, T("color"), "color", COLORS, [T(f"color.{x}") for x in COLORS])
        self.label(g, 3, T("games"))
        self.games = ttk.Spinbox(g, from_=1, to=MAX_GAMES, width=8, textvariable=v["games"])
        self.games.grid(row=3, column=1, sticky="w")
        ttk.Checkbutton(g, text=T("open_live"), variable=v["open_live"]).grid(row=4, column=1, sticky="w", pady=(4, 0))

    def build_engine(self, tab):
        v = self.values
        ttk.Label(tab, text=T("engine.optional"), foreground="gray35").pack(anchor="w", pady=(0, 8))
        g = self.group(tab, T("group.power"))
        self.label(g, 0, T("threads"))
        ttk.Spinbox(g, from_=1, to=os.cpu_count() or 64, width=8, textvariable=v["threads"]).grid(row=0, column=1, sticky="w")
        self.label(g, 1, T("hash"))
        ttk.Spinbox(g, values=(16, 32, 64, 128, 256, 512, 1024, 2048, 4096), width=8,
                    textvariable=v["hash"]).grid(row=1, column=1, sticky="w")
        ttk.Checkbutton(g, text=T("ponder"), variable=v["ponder"]).grid(row=2, column=1, sticky="w", pady=(4, 0))
        ttk.Checkbutton(g, text=T("no_bonus"), variable=v["no_bonus"]).grid(row=3, column=1, sticky="w")
        g = self.group(tab, T("group.files"))
        self.file_row(g, 0, "EvalFile (NNUE)", v["evalfile"], "*.nnue")
        self.hint(g, 1, T("evalfile.hint"))
        self.label(g, 2, T("options"))
        self.options = tk.Text(g, height=4, width=40, font="TkTextFont", relief="flat",
                               highlightthickness=1, highlightbackground="#c8c8c8", highlightcolor="#0067c0")
        self.options.insert("1.0", v["options"].get())
        self.options.bind("<KeyRelease>", self.keep_options)
        self.options.bind("<FocusOut>", self.keep_options)
        self.options.grid(row=2, column=1, columnspan=2, sticky="ew", pady=4)
        self.hint(g, 3, T("options.hint"))

    def keep_options(self, _event=None):
        self.values["options"].set(self.options.get("1.0", "end-1c"))

    def build_log(self, tab):
        ttk.Button(tab, text=T("copy_log"), command=self.copy_log).pack(side="bottom", anchor="e", pady=(8, 0))
        self.log = scrolledtext.ScrolledText(tab, height=10, width=60, state="normal", font="TkFixedFont", wrap="word")
        self.log.pack(fill="both", expand=True)
        self.log.insert("end", "".join(self.log_lines))
        self.log.see("end")
        self.log.configure(state="disabled")

    def copy_log(self):
        self.clipboard_clear()
        self.clipboard_append("".join(self.log_lines))

    def change_language(self):
        self.keep_options()
        self.build()
        self.save()

    @staticmethod
    def open_token_page():
        webbrowser.open(pb.DEFAULT_SERVER + "/bots/request")

    def edit_key(self, e):
        # Tk binds Ctrl+C/V/X/A by letter, so they do nothing under the Thai layout: map the physical key instead.
        ev = EDIT_KEYS.get(e.keycode)
        if ev and e.keysym.lower() not in ("a", "c", "v", "x"):
            e.widget.event_generate(ev)
            return "break"

    def context_menu(self, e):
        e.widget.focus_set()
        self.menu.tk_popup(e.x_root, e.y_root)

    @staticmethod
    def browse(var, pattern=None):
        path = filedialog.askopenfilename(filetypes=[(pattern, pattern), ("*", "*")] if pattern else [])
        if path:
            var.set(path)

    def save(self):
        save_settings({key: var.get() for key, var in self.values.items()})

    # ---- Token and games left ----------------------------------------------------------------------------

    def background(self, work, done, failed=lambda exc: None):
        """Runs work() in a thread, then done(result) or failed(exception) in the window's thread."""
        def run():
            try:
                result = work()
            except Exception as exc:
                self.calls.put(lambda exc=exc: failed(exc))
            else:
                self.calls.put(lambda: done(result))
        threading.Thread(target=run, daemon=True).start()

    def remember_changed(self):
        try:
            if self.remember.get() and self.token.get().strip():
                save_token(self.token.get().strip())
            elif not self.remember.get():
                forget_token()
        except OSError as exc:
            messagebox.showerror("PlaToo Bridge", str(exc))

    def check_token(self, quiet=False):
        """Asks the site whose token this is and how many games it has left. quiet: on leaving the field,
        once per token, and only for text that can be a token."""
        token = self.token.get().strip()
        if self.running or quiet and (token == self.checked or not TOKEN_RE.fullmatch(token)):
            return
        self.checked = token
        if not TOKEN_RE.fullmatch(token):
            self.set_token_state("token.bad" if token else "token.empty")
            return
        self.set_token_state("token.checking")

        def current():
            return self.token.get().strip() == token and not self.running

        def done(out):
            if current():
                self.quota = pb.Quota.read(out.get("quota"))
                if self.bridge:
                    self.bridge.quota = None  # of the last series: this answer is newer
                self.set_token_state("token.ok", str((out.get("bot") or {}).get("name", "")))

        def failed(exc):
            if current():
                self.set_token_state("token.bad" if getattr(exc, "status", 0) == 401 else "token.unknown")
        self.background(lambda: pb.Server(pb.DEFAULT_SERVER, token).call("GET", "/api/v1/bot/quota"), done, failed)

    def set_token_state(self, key, name=""):
        self.token_state = (key, name)
        self.show_token_state()

    def show_token_state(self):
        key, name = self.token_state
        self.token_label.configure(text=T(key, name=name) if key else "", foreground={
            "token.ok": "#107c10", "token.bad": "#c42b1c", "token.empty": "#c42b1c"}.get(key, "gray35"))

    # ---- Update ------------------------------------------------------------------------------------------

    def check_update(self):
        """The menu item: unlike the check at start it always answers."""
        def done(release):
            self.found_release(release)
            if release:
                if messagebox.askyesno("PlaToo Bridge", T("update.ask", version=release["version"])):
                    self.update_app()
            else:
                messagebox.showinfo("PlaToo Bridge", T("update.none", version=pb.VERSION))
        if not self.updating:
            self.background(lambda: updater.check(pb.VERSION), done,
                            lambda exc: messagebox.showerror("PlaToo Bridge", T("update.unknown", error=exc)))

    def found_release(self, release):
        self.release = release
        if release:
            self.update_btn.configure(text=T("update", version=release["version"]),
                                      state="disabled" if self.updating else "normal")
            self.update_btn.pack(side="right")

    def update_app(self):
        if self.updating:
            return
        if not updater.FROZEN:  # from source: git pull, or the new zip
            webbrowser.open(updater.PAGE)
            return
        if self.running:
            messagebox.showinfo("PlaToo Bridge", T("update.running"))
            return
        self.updating = True
        self.save()
        self.update_btn.configure(state="disabled")

        def progress(percent):
            if self.closing:
                raise OSError("cancelled")
            self.calls.put(lambda: self.update_btn.configure(text=T("update.progress", percent=percent)))

        def done(_):
            try:
                if not self.closing:
                    updater.restart(sys.executable)
            except OSError as exc:
                messagebox.showerror("PlaToo Bridge", T("update.restart", error=exc))
            self.destroy()

        def failed(exc):
            if self.closing:
                self.destroy()
                return
            self.updating = False
            self.found_release(self.release)
            if messagebox.askyesno("PlaToo Bridge", T("update.failed", error=exc)):
                webbrowser.open(updater.PAGE)
        self.background(lambda: updater.install(self.release, sys.executable, progress), done, failed)

    # ---- The series --------------------------------------------------------------------------------------

    @property
    def running(self):
        return self.thread is not None and self.thread.is_alive()

    def start(self):
        v = {key: var.get() for key, var in self.values.items()}
        token = self.token.get().strip()
        try:
            if not token:
                raise ValueError(T("token.empty"))
            if not all(v[key].strip().isdigit() for key in ("games", "threads", "hash")):
                raise ValueError(T("err.numbers"))
            args = make_args(v["engine"].strip(), v["options"], v["level"], int(v["minutes"]), v["color"],
                             int(v["games"]), evalfile=v["evalfile"].strip(), threads=int(v["threads"]),
                             hash_mb=int(v["hash"]), ponder=v["ponder"], no_bonus=v["no_bonus"],
                             open_live=v["open_live"])
            bridge = GuiBridge(args, token)
        except (ValueError, pb.BridgeError) as exc:
            messagebox.showerror("PlaToo Bridge", str(exc))
            return
        self.save()
        self.remember_changed()  # saves the token as now typed
        self.bridge, self.series, self.waiting = bridge, 0, None
        self.thread = threading.Thread(target=self.work, args=(bridge,), daemon=True)
        self.thread.start()

    @staticmethod
    def work(bridge):
        try:
            bridge.run()
        except Exception as exc:  # anything the script raises ends the run and goes to the log
            pb.log_line("stopped" if bridge.stopped else f"error: {exc}")
            bridge.error = None if bridge.stopped else exc
        finally:
            bridge.close()

    def stop(self, ask=True):
        if not self.running:
            return True
        if ask and not messagebox.askokcancel("PlaToo Bridge", T("stop.ask")):
            return False
        b = self.bridge
        b.stopped = True
        b.stop.set()
        b.engine.start = _stopped  # the script restarts a dead engine; not after Stop
        call = b.server.call  # ends the script's network retries; its challenge withdrawal (DELETE) still goes out
        b.server.call = lambda method, *a, **kw: call(method, *a, **kw) if method == "DELETE" else _stopped()
        b.events.put({"type": "fatal", "message": "stopped"})
        if b.engine.alive:
            b.engine.proc.kill()  # ends a search in progress so the bridge thread can leave
        return True

    def on_close(self):
        if self.updating:
            self.closing = True  # never in the middle of swapping the exe: update_app closes the window
            self.withdraw()
            return
        if self.stop():
            if self.thread:
                self.thread.join(5)  # lets the bridge withdraw its challenge
            self.save()
            self.destroy()

    def destroy(self):
        self.closed = True
        super().destroy()

    def state_text(self):
        """(what the program is doing, colour)"""
        b = self.bridge
        if not b:
            return T("state.ready"), "gray35"
        played = len(b.colors)
        if self.running:
            if b.stopped:
                return T("state.stopping"), "gray35"
            if played:
                total = max(self.series, played)
                return T("state.playing" if self.series else "state.resumed", n=played, total=total), "#107c10"
            if self.waiting:
                return T("state.waiting", code=self.waiting), "#9d5d00"
            return T("state.connected" if b.live_url else "state.connecting"), "gray35"
        if b.error:
            return error_text(b.error), "#c42b1c"
        if b.stopped:
            return T("state.stopped"), "gray35"
        if not played and b.quota and not b.quota.left:
            return T("state.no_games"), "#9d5d00"
        return T("state.done"), "#107c10"

    def read_line(self, line):
        """Notes what the bridge logs: the pages to watch and how the series starts."""
        if found := GAME_URL_RE.search(line):
            self.url = found.group()
        if found := LIVE_URL_RE.search(line):
            self.live_url = found.group(1)
        if found := SERIES_RE.search(line):
            self.series = int(found.group(1))
        if found := WAITING_RE.search(line):
            self.waiting = found.group(1)

    def poll(self):
        new = []
        while not self.lines.empty():
            line = self.lines.get_nowait()
            self.read_line(line)
            new.append(line + "\n")
        if new:
            self.log_lines.extend(new)
            self.log.configure(state="normal")
            self.log.insert("end", "".join(new))
            extra = int(self.log.index("end-1c").split(".")[0]) - LOG_LINES
            if extra > 0:
                self.log.delete("1.0", f"{extra}.0")
            self.log.see("end")
            self.log.configure(state="disabled")
        while not self.calls.empty():
            self.calls.get_nowait()()
            if self.closed:
                return
        if self.bridge and self.bridge.quota:
            self.quota = self.bridge.quota
        self.refresh()
        self.after(100, self.poll)

    def refresh(self):
        """Status, score, games left and which buttons work."""
        running = self.running
        self.set_text(self.quota_label, quota_text(self.quota) if self.quota else "")
        self.games.configure(to=self.quota.per_day if self.quota else MAX_GAMES)
        text, colour = self.state_text()
        self.set_text(self.state_label, text, foreground=colour)
        s = self.bridge.score if self.bridge else None
        self.set_text(self.score, T("score", **s) if s else T("state.hint"))
        self.start_btn.configure(state="disabled" if running or self.updating else "normal")
        self.stop_btn.configure(state="normal" if running else "disabled")
        self.check_btn.configure(state="disabled" if running else "normal")
        self.watch_btn.configure(state="normal" if self.live_url or self.url else "disabled")

    @staticmethod
    def set_text(label, text, **style):
        if label.cget("text") != text:
            label.configure(text=text, **style)


def sharp_text():
    """Tells Windows the window scales itself; without it Windows stretches it and the text is blurred."""
    try:
        ctypes.windll.shcore.SetProcessDpiAwareness(1)
    except (AttributeError, OSError):
        pass  # not Windows


if __name__ == "__main__":
    sharp_text()
    App().mainloop()
