# -*- coding: utf-8 -*-
"""PCE PSG HUD —— 深色 DOS 风的实时可视化播放器。

和 app_pce.py 是同一个 Session 的两种外壳：那边是系统原生控件，这边是
全手绘 Canvas（钢琴卷帘 + 芯片机架 LED + 示波器 + 频谱 + 波表/声部/寄存器）。

    python ui_psg.py
    python ui_psg.py song.mid
    python ui_psg.py song.mid --auto-play
"""
from __future__ import annotations

import argparse
import ctypes
import json
import math
import os
import sys
import threading
import time
import tkinter as tk
import tkinter.font as tkfont
from tkinter import filedialog, messagebox, ttk

import numpy as np

from pcepsg_core import CLOCK_PCE, divider_for_note
from pcepsg_session import (BASE, CHIP_CHOICES, DIV_CHOICES, DRUM_MODES, STYLES,
                            Config, Session, render_wav)
from pcew import WAVES
from psg_driver import ATTACK, DECAY, RELEASE, SUSTAIN, SILENT
from smf import parse_smf

# ---------------------------------------------------------------- 调色板
# PC Engine「系统层」配色：取自 CD-ROM² 开机画面（深蓝黑底 / 白字 /
# 黄色 "CD-ROM SYSTEM" / 浅蓝 "PUSH RUN BUTTON!"）加机身色（米白、NEC 红）。
PCE_BG = "#0a0a18"          # 深蓝黑底
PCE_PANEL = "#232338"       # 工具栏 / 状态条
PCE_LINE = "#3c3c52"        # 分割线
PCE_WHITE = "#f0f0f0"
PCE_GRAY = "#9a9aae"
PCE_DIM = "#5a5a70"
PCE_BLUE = "#2a5fb8"
PCE_CYAN = "#6cc8ff"        # 系统浅蓝
PCE_YELLOW = "#ffd800"      # 系统黄
PCE_RED = "#e4392b"         # NEC / TG16 红
PCE_DARKRED = "#8c1f18"
PCE_ORANGE = "#ff8a3c"
PCE_IVORY = "#eee8d8"       # 初代 PC Engine 机身米白
PCE_RASTER = "#14142c"      # CRT 扫描线底纹

# 旧名字保留成别名，省得改几百处引用（值已经全部换成 PCE 色）
DOS_BLACK = PCE_BG
DOS_BLUE = "#1b3f86"
DOS_GREEN = PCE_BLUE
DOS_CYAN = "#2f7ab0"
DOS_RED = PCE_DARKRED
DOS_MAGENTA = "#6a2a6a"
DOS_BROWN = "#8a6a20"
DOS_LIGHTGRAY = PCE_GRAY
DOS_DARKGRAY = PCE_PANEL
DOS_BRIGHTBLUE = "#7fb8ff"
DOS_BRIGHTGREEN = PCE_CYAN
DOS_BRIGHTCYAN = PCE_CYAN
DOS_BRIGHTRED = PCE_RED
DOS_BRIGHTMAGENTA = "#c08ad0"
DOS_YELLOW = PCE_YELLOW
DOS_WHITE = PCE_WHITE

# 每颗芯片一种颜色：蓝 → 青 → 白 → 黄 → 橙 → 红
CHIP_COLORS = [PCE_CYAN, PCE_YELLOW, PCE_IVORY, PCE_ORANGE, PCE_RED, "#7fb8ff"]
CHIP_DIM = ["#2f7ab0", "#8a7a20", "#8a8a80", "#9a5a20", "#8c1f18", "#3f6a9a"]
# 钢琴卷帘按 MIDI 通道上色，同样收在蓝—青—白—黄—橙—红这条轴上
CH_COLORS = [PCE_CYAN, PCE_YELLOW, PCE_IVORY, PCE_ORANGE, PCE_RED, "#7fb8ff",
             "#2a8fd4", "#c08ad0", PCE_DIM, "#6cc88a", PCE_GRAY, "#8a6a20",
             "#1b3f86", PCE_DARKRED, "#4a4a60", PCE_GRAY]

UI_FONT = "俐方体11号"
UI_FONT_FALLBACK = "Microsoft YaHei UI"

HERE = os.path.dirname(os.path.abspath(__file__))
CONFIG_PATH = os.path.join(BASE, "ui_psg.json")
UI_DELAY = int(os.environ.get("PCE_UI_DELAY", "33"))


def _register_font() -> bool:
    path = os.path.join(HERE, "fonts", "Cubic_11.ttf")
    if not os.path.exists(path):
        return False
    try:
        FR_PRIVATE = 0x10
        ctypes.windll.gdi32.AddFontResourceExW(ctypes.c_wchar_p(path), FR_PRIVATE, 0)
        return True
    except Exception:
        return False


_FONT_FAMILY: str | None = None


def _font(size: int = 9, bold: bool = False) -> tuple:
    global _FONT_FAMILY
    if _FONT_FAMILY is None:
        _FONT_FAMILY = UI_FONT if _register_font() else UI_FONT_FALLBACK
    return (_FONT_FAMILY, size, "bold") if bold else (_FONT_FAMILY, size)


# ---------------------------------------------------------------- 音频抽头
class AudioTap:
    """抓最近一块芯片输出，给示波器/频谱用。"""

    def __init__(self, frames: int = 4096):
        self._n = frames
        self._buf = np.zeros((frames, 2), np.int16)
        self._lock = threading.Lock()

    def push(self, block: np.ndarray) -> None:
        n = self._n
        if block.shape[0] >= n:
            chunk = block[-n:]
        else:
            chunk = np.concatenate((self._buf[-(n - block.shape[0]):], block))
        with self._lock:
            self._buf = chunk.copy()

    def snapshot(self) -> np.ndarray:
        with self._lock:
            return self._buf.copy()

    def clear(self) -> None:
        with self._lock:
            self._buf[:] = 0


def build_notes(events) -> list[tuple[float, float, int, int]]:
    active: dict[tuple[int, int], float] = {}
    out = []
    for e in events:
        key = (e.ch, e.d1)
        if e.kind == "on" and e.d2 > 0:
            active[key] = e.t
        elif e.kind == "off" or (e.kind == "on" and e.d2 == 0):
            t0 = active.pop(key, None)
            if t0 is not None and e.t >= t0:
                out.append((t0, e.t, e.ch, e.d1))
    for (ch, note), t0 in active.items():
        out.append((t0, t0 + 0.1, ch, note))
    out.sort(key=lambda x: x[0])
    return out


def note_name(n: int) -> str:
    names = ("C", "C#", "D", "D#", "E", "F", "F#", "G", "G#", "A", "A#", "B")
    return f"{names[n % 12]}{n // 12 - 1}"


def _nice_step(dur: float) -> float:
    for s in (0.1, 0.25, 0.5, 1.0, 2.0, 5.0, 10.0, 20.0, 30.0, 60.0):
        if dur / s <= 12:
            return s
    return dur / 12


# ---------------------------------------------------------------- 主窗口
class Visualizer:
    LEFT_MIN = 520
    RIGHT_MIN = 430

    def __init__(self, root: tk.Tk, cfg: Config, settings: dict | None = None):
        self.root = root
        self.cfg = cfg
        self.settings = settings or {}
        self.session: Session | None = None
        self.tap = AudioTap(4096)
        self.paused = False
        self.notes: list[tuple[float, float, int, int]] = []
        self.total = 0.0

        self.view_t0 = 0.0
        self.view_dur = 16.0
        self.note_lo = 24
        self.note_span = 60

        self.crt_on = bool(self.settings.get("crt", True))
        self.follow = tk.BooleanVar(value=bool(self.settings.get("follow", True)))
        self.loop = tk.BooleanVar(value=bool(self.settings.get("loop", False)))
        self.volume = tk.DoubleVar(value=float(self.settings.get("volume", 0.8)))
        self.seek_var = tk.DoubleVar(value=0.0)

        self._frame = 0
        self._last_pos = 0.0
        self._static_job = None
        self._export_thread = None
        self._export_cancel = None
        self._export_msg = None
        self._suppress_seek = False
        self._pending_seek = None

        self._setup_style()
        self._build_transport()
        self._build_toolbar()
        self._build_settings()
        self._build_panes()

        root.protocol("WM_DELETE_WINDOW", self._on_close)
        root.bind("<space>", lambda e: self._toggle_play())
        root.bind("<Escape>", lambda e: self._stop())
        root.bind("<Left>", lambda e: self._seek_rel(-5))
        root.bind("<Right>", lambda e: self._seek_rel(5))
        root.bind("l", lambda e: self._toggle_loop())
        root.bind("c", lambda e: self._toggle_crt())

        self._refresh()

    # ------------------------------------------------------------ 样式
    def _setup_style(self):
        st = ttk.Style(self.root)
        try:
            st.theme_use("clam")
        except Exception:
            pass
        self.root.option_add("*Font", _font(9))
        self.root.option_add("*TCombobox*Listbox.background", DOS_BLACK)
        self.root.option_add("*TCombobox*Listbox.foreground", DOS_WHITE)
        self.root.option_add("*TCombobox*Listbox.selectBackground", DOS_BLUE)
        st.configure("TCombobox", fieldbackground=DOS_BLACK, background=DOS_LIGHTGRAY,
                     foreground=DOS_WHITE, arrowcolor=DOS_WHITE,
                     bordercolor=DOS_LIGHTGRAY, lightcolor=DOS_LIGHTGRAY,
                     darkcolor=DOS_DARKGRAY, selectbackground=DOS_BLUE,
                     selectforeground=DOS_WHITE, padding=(4, 2))
        st.map("TCombobox", fieldbackground=[("readonly", DOS_BLACK)],
               foreground=[("readonly", DOS_WHITE)],
               background=[("active", DOS_CYAN)])
        st.configure("TNotebook", background=DOS_BLACK, bordercolor=DOS_LIGHTGRAY,
                     tabmargins=(2, 2, 2, 0))
        st.configure("TNotebook.Tab", background=DOS_DARKGRAY,
                     foreground=DOS_LIGHTGRAY, padding=(8, 2),
                     lightcolor=DOS_LIGHTGRAY, darkcolor=DOS_DARKGRAY)
        st.map("TNotebook.Tab", background=[("selected", DOS_LIGHTGRAY)],
               foreground=[("selected", DOS_BLACK)])
        st.configure("TScale", background=DOS_DARKGRAY, troughcolor=DOS_BLACK,
                     bordercolor=DOS_LIGHTGRAY, lightcolor=DOS_LIGHTGRAY,
                     darkcolor=DOS_DARKGRAY)
        st.configure("TScrollbar", background=DOS_DARKGRAY, troughcolor=DOS_BLACK,
                     bordercolor=DOS_LIGHTGRAY, arrowcolor=DOS_LIGHTGRAY,
                     lightcolor=DOS_LIGHTGRAY, darkcolor=DOS_DARKGRAY)

    def _btn(self, parent, text, cmd, bg=DOS_LIGHTGRAY, fg=DOS_BLACK, **kw):
        return tk.Button(parent, text=text, command=cmd, bg=bg, fg=fg,
                         relief="solid", bd=1, font=_font(9), **kw)

    # ------------------------------------------------------------ 工具栏
    def _build_toolbar(self):
        bar = tk.Frame(self.root, bg=DOS_DARKGRAY, height=40)
        bar.pack(side="top", fill="x")
        bar.pack_propagate(False)

        self._btn(bar, "OPEN MIDI", self._open).pack(side="left", padx=(8, 4))
        self.crt_btn = tk.Button(bar, text="[X] CRT" if self.crt_on else "[ ] CRT",
                                 command=self._toggle_crt, bg=DOS_DARKGRAY,
                                 fg=DOS_WHITE if self.crt_on else DOS_LIGHTGRAY,
                                 relief="flat", bd=0, font=_font(9))
        self.crt_btn.pack(side="left", padx=6)

        self.midi_label = tk.Label(bar, text="MIDI: --", bg=DOS_DARKGRAY,
                                   fg=DOS_YELLOW, anchor="w", font=_font(9))
        self.midi_label.pack(side="left", padx=10)

        for txt, fn in (("Zoom -", lambda: self._zoom(1 / 1.4)), ("Zoom +", lambda: self._zoom(1.4))):
            self._btn(bar, txt, fn).pack(side="left", padx=2)
        self.zoom_label = tk.Label(bar, text="1.0x", bg=DOS_DARKGRAY, fg=DOS_LIGHTGRAY,
                                   width=6, anchor="w", font=_font(8))
        self.zoom_label.pack(side="left", padx=2)

        self._btn(bar, "Y-", lambda: self._zoom_y(1 / 1.3)).pack(side="left", padx=(8, 2))
        self._btn(bar, "Y+", lambda: self._zoom_y(1.3)).pack(side="left", padx=2)

        self.follow_btn = tk.Button(
            bar, text="[X] FOLLOW" if self.follow.get() else "[ ] FOLLOW",
            command=self._toggle_follow, bg=DOS_DARKGRAY,
            fg=DOS_WHITE if self.follow.get() else DOS_LIGHTGRAY,
            relief="flat", bd=0, font=_font(9))
        self.follow_btn.pack(side="left", padx=10)

        tk.Label(bar, text="CHIPS", bg=DOS_DARKGRAY, fg=DOS_LIGHTGRAY,
                 font=_font(8)).pack(side="left", padx=(10, 2))
        self.chips_var = tk.StringVar(value=str(self.cfg.chips))
        for n in CHIP_CHOICES:
            tk.Radiobutton(bar, text=str(n), value=str(n), variable=self.chips_var,
                           command=self._on_chip_count, bg=DOS_DARKGRAY,
                           fg=DOS_WHITE, selectcolor=DOS_BLACK,
                           activebackground=DOS_DARKGRAY,
                           activeforeground=DOS_WHITE,
                           font=_font(9)).pack(side="left")

        self.status = tk.Label(bar, text="", bg=DOS_DARKGRAY, fg=DOS_LIGHTGRAY,
                               anchor="w", font=_font(8))
        self.status.pack(side="left", fill="x", expand=True, padx=10)

    # ------------------------------------------------------------ 设置条
    def _build_settings(self):
        bar = tk.Frame(self.root, bg=DOS_DARKGRAY, height=32)
        bar.pack(side="top", fill="x")
        bar.pack_propagate(False)

        tk.Label(bar, text="PATH", bg=DOS_DARKGRAY, fg=DOS_LIGHTGRAY,
                 font=_font(8)).pack(side="left", padx=(8, 2))
        self.path_var = tk.StringVar(value=self.cfg.midi)
        e = tk.Entry(bar, textvariable=self.path_var, bg=DOS_BLACK, fg=DOS_WHITE,
                     insertbackground=DOS_WHITE, relief="solid", bd=1, font=_font(8))
        e.pack(side="left", fill="x", expand=True, padx=2)
        e.bind("<Return>", lambda _e: self._load_from_entry())

        tk.Label(bar, text="STYLE", bg=DOS_DARKGRAY, fg=DOS_LIGHTGRAY,
                 font=_font(8)).pack(side="left", padx=(8, 2))
        self.style_var = tk.StringVar(value=self.cfg.style)
        stcb = ttk.Combobox(bar, textvariable=self.style_var, values=list(STYLES),
                            width=9, state="readonly")
        stcb.pack(side="left", padx=2)
        stcb.bind("<<ComboboxSelected>>", lambda _e: self._on_style())

        tk.Label(bar, text="DEV", bg=DOS_DARKGRAY, fg=DOS_LIGHTGRAY,
                 font=_font(8)).pack(side="left", padx=(8, 2))
        self.device_var = tk.StringVar(value="default")
        self.device_combo = ttk.Combobox(bar, textvariable=self.device_var, width=16,
                                         state="readonly")
        self.device_combo.pack(side="left", padx=2)
        self._refresh_devices()
        self._btn(bar, "Refresh", self._refresh_devices).pack(side="left", padx=2)

        self._btn(bar, "Export WAV", self._export_wav, bg=PCE_YELLOW).pack(side="left", padx=(10, 6))

        tk.Label(bar, text="VOL", bg=DOS_DARKGRAY, fg=DOS_LIGHTGRAY,
                 font=_font(8)).pack(side="left", padx=(6, 2))
        ttk.Scale(bar, from_=0.0, to=1.5, variable=self.volume, length=90,
                  command=self._on_volume).pack(side="left", padx=(0, 8))

    def _refresh_devices(self):
        import sounddevice as sd
        names = ["default"]
        try:
            for i, d in enumerate(sd.query_devices()):
                if d["max_output_channels"] > 0:
                    names.append(f"{i}: {d['name'][:28]}")
        except Exception:
            pass
        self.device_combo["values"] = names
        if self.device_var.get() not in names:
            self.device_var.set("default")

    # ------------------------------------------------------------ 主面板
    def _build_panes(self):
        body = tk.Frame(self.root, bg=DOS_BLACK)
        body.pack(fill="both", expand=True)
        body.grid_columnconfigure(0, weight=3, minsize=self.LEFT_MIN)
        body.grid_columnconfigure(1, weight=2, minsize=self.RIGHT_MIN)
        body.grid_rowconfigure(0, weight=1)

        left = tk.Frame(body, bg=DOS_BLACK)
        left.grid(row=0, column=0, sticky="nsew", padx=(6, 3), pady=6)
        left.grid_rowconfigure(0, weight=1)
        left.grid_columnconfigure(0, weight=1)
        self.piano = tk.Canvas(left, bg=DOS_BLACK, highlightthickness=1,
                               highlightbackground=DOS_LIGHTGRAY)
        self.piano.grid(row=0, column=0, sticky="nsew")
        self.piano.bind("<Button-1>", self._seek_click)
        self.piano.bind("<MouseWheel>", self._on_wheel)
        self.yscroll = ttk.Scrollbar(left, orient="vertical", command=self._yview)
        self.yscroll.grid(row=0, column=1, sticky="ns")
        self.xscroll = ttk.Scrollbar(left, orient="horizontal", command=self._xview)
        self.xscroll.grid(row=1, column=0, sticky="ew")

        right = tk.Frame(body, bg=DOS_BLACK)
        right.grid(row=0, column=1, sticky="nsew", padx=(3, 6), pady=6)
        right.grid_columnconfigure(0, weight=1)
        right.grid_rowconfigure(0, weight=0)
        right.grid_rowconfigure(1, weight=2)
        right.grid_rowconfigure(2, weight=2)
        right.grid_rowconfigure(3, weight=3)

        self.rack = tk.Canvas(right, bg=DOS_BLACK, height=104,
                              highlightthickness=1, highlightbackground=DOS_LIGHTGRAY)
        self.rack.grid(row=0, column=0, sticky="ew", pady=(0, 4))

        self.scope = tk.Canvas(right, bg=DOS_BLACK, highlightthickness=1,
                               highlightbackground=DOS_LIGHTGRAY)
        self.scope.grid(row=1, column=0, sticky="nsew", pady=(0, 4))

        self.spectrum = tk.Canvas(right, bg=DOS_BLACK, height=132,
                                  highlightthickness=1, highlightbackground=DOS_LIGHTGRAY)
        self.spectrum.grid(row=2, column=0, sticky="ew", pady=(0, 4))

        self.notebook = ttk.Notebook(right)
        self.notebook.grid(row=3, column=0, sticky="nsew")
        self.tabs = {}
        for key, label in (("wave", "WAVE"), ("voices", "VOICES"), ("regs", "REGS")):
            f = tk.Frame(self.notebook, bg=DOS_BLACK)
            c = tk.Canvas(f, bg=DOS_BLACK, highlightthickness=0)
            c.pack(fill="both", expand=True)
            self.notebook.add(f, text=label)
            self.tabs[key] = c
        self.notebook.bind("<<NotebookTabChanged>>", lambda _e: self._schedule_static())

    # ------------------------------------------------------------ 播放条
    def _build_transport(self):
        bar = tk.Frame(self.root, bg=DOS_DARKGRAY, height=44)
        bar.pack(side="bottom", fill="x")
        bar.pack_propagate(False)

        self.play_btn = tk.Button(bar, text="PLAY", command=self._toggle_play,
                                  bg=PCE_YELLOW, fg=PCE_BG, relief="solid",
                                  width=8, font=_font(9, True))
        self.play_btn.pack(side="left", padx=(8, 4), pady=6)
        self._btn(bar, "STOP", self._stop, width=6).pack(side="left", padx=4, pady=6)

        self.seek = ttk.Scale(bar, from_=0.0, to=1000.0, variable=self.seek_var,
                              command=self._on_seek)
        self.seek.pack(side="left", fill="x", expand=True, padx=8)
        self.seek.bind("<ButtonRelease-1>", self._commit_seek)

        self.time_label = tk.Label(bar, text="0.00 / 0.00s", bg=DOS_DARKGRAY,
                                   fg=DOS_WHITE, width=16, font=_font(9))
        self.time_label.pack(side="left", padx=6)

        tk.Checkbutton(bar, text="LOOP", variable=self.loop, command=self._toggle_loop,
                       bg=DOS_DARKGRAY, fg=DOS_LIGHTGRAY, selectcolor=DOS_BLACK,
                       activebackground=DOS_DARKGRAY, font=_font(9)).pack(side="left", padx=6)

    # ------------------------------------------------------------ 文件/会话
    def _open(self):
        p = filedialog.askopenfilename(
            filetypes=[("MIDI", "*.mid *.midi"), ("All", "*.*")],
            initialdir=os.path.dirname(self.cfg.midi) or BASE)
        if p:
            self.path_var.set(p)
            self._load(p, autoplay=False)

    def _load_from_entry(self):
        p = self.path_var.get().strip()
        if p and os.path.exists(p):
            self._load(p, autoplay=False)

    def _make_config(self, midi: str) -> Config:
        c = Config(**{k: getattr(self.cfg, k) for k in self.cfg.__dataclass_fields__})
        c.midi = midi
        c.chips = int(self.chips_var.get())
        c.style = self.style_var.get()
        c.volume = float(self.volume.get())
        c.loop = bool(self.loop.get())
        dev = self.device_var.get()
        c.device = None if dev == "default" else int(dev.split(":")[0])
        return c

    def _load(self, midi: str, autoplay: bool = False):
        self._stop()
        try:
            cfg = self._make_config(midi)
            s = Session(cfg)
            s.build()
        except Exception as e:
            messagebox.showerror("PCE PSG", f"{type(e).__name__}: {e}")
            return
        self.session = s
        self.cfg = cfg
        self.tap.clear()
        s.renderer.tap = self.tap
        self.notes = build_notes(s._events)
        self.total = s.total_sec
        self.view_t0 = 0.0
        self.view_dur = max(4.0, min(20.0, self.total))
        lo = min((n[3] for n in self.notes), default=36) - 6
        hi = max((n[3] for n in self.notes), default=84) + 6
        self.note_lo, self.note_span = lo, max(24, hi - lo)
        self.midi_label.config(text=f"MIDI: {len(s._events)} ev")
        self._update_scrollbars()
        self._schedule_static()
        if autoplay:
            self._play()
        self._save_settings()

    def _play(self):
        if self.session is None:
            return
        try:
            if self.paused and self.session.stream is not None:
                self.session.stream.start()
                self.paused = False
            else:
                self.session.start()
                self.paused = False
        except Exception as e:
            messagebox.showerror("PCE PSG", f"播放失败：{e}")
            return
        self.play_btn.config(text="PAUSE")

    def _pause(self):
        if self.session and self.session.stream is not None:
            try:
                self.session.stream.stop()
            except Exception:
                pass
            self.paused = True
            self.play_btn.config(text="PLAY")

    def _toggle_play(self):
        if self.session is None:
            p = self.path_var.get().strip()
            if p and os.path.exists(p):
                self._load(p, autoplay=True)
            return
        if self.paused:
            self._play()
        elif self.session.stream is not None:
            self._pause()
        else:
            self._play()

    def _stop(self):
        if self.session is not None:
            self.session.close()
            self.session = None
        self.paused = False
        self.play_btn.config(text="PLAY")
        self.tap.clear()
        self.seek_var.set(0.0)

    def _seek_rel(self, dt: float):
        if self.session is None:
            return
        t = max(0.0, min(self.total, self._pos() + dt))
        self._seek_to(t)

    def _seek_to(self, t: float):
        if self.session is None:
            return
        was_playing = not self.paused and self.session.stream is not None
        self.session.seek(t)
        self.session.renderer.tap = self.tap
        self.tap.clear()
        if not was_playing and self.session.stream is not None:
            self.session.stream.stop()
            self.paused = True

    def _on_seek(self, value):
        """拖动时只记录，松手才真正跳转（跳转要重建芯片，很贵）。"""
        if self.session is None or self.total <= 0 or self._suppress_seek:
            return
        self._pending_seek = float(value) / 1000.0 * self.total
        self.time_label.config(text=f"{self._pending_seek:6.2f} / {self.total:6.2f}s")

    def _commit_seek(self, _ev=None):
        t = getattr(self, "_pending_seek", None)
        if t is None or self.session is None:
            return
        self._pending_seek = None
        if abs(t - self._pos()) > 0.2:
            self._seek_to(t)

    def _seek_click(self, ev):
        if self.session is None:
            return
        w = max(1, self.piano.winfo_width())
        left, right = 46, w - 8
        frac = (ev.x - left) / max(1, right - left)
        if 0 <= frac <= 1:
            self._seek_to((self.view_t0 + frac * self.view_dur))

    def _on_volume(self, _v=None):
        if self.session is not None:
            self.session.set_volume(float(self.volume.get()))

    def _on_chip_count(self):
        self.cfg.chips = int(self.chips_var.get())
        if self.session is not None:
            midi = self.cfg.midi
            if midi and os.path.exists(midi):
                was_playing = self.session.stream is not None and not self.paused
                self._load(midi, autoplay=was_playing)

    def _on_style(self):
        self.cfg.style = self.style_var.get()

    def _toggle_loop(self):
        if self.session is not None:
            self.session.cfg.loop = bool(self.loop.get())
        self._save_settings()

    def _toggle_follow(self):
        self.follow.set(not self.follow.get())
        self.follow_btn.config(text="[X] FOLLOW" if self.follow.get() else "[ ] FOLLOW",
                               fg=DOS_WHITE if self.follow.get() else DOS_LIGHTGRAY)
        self._save_settings()

    def _toggle_crt(self):
        self.crt_on = not self.crt_on
        self._scope_size = None
        self._spec_size = None
        self.crt_btn.config(text="[X] CRT" if self.crt_on else "[ ] CRT",
                            fg=DOS_WHITE if self.crt_on else DOS_LIGHTGRAY)
        self._schedule_static()
        self._save_settings()

    def _save_settings(self):
        try:
            json.dump({"crt": self.crt_on, "follow": self.follow.get(),
                       "loop": self.loop.get(), "volume": float(self.volume.get()),
                       "chips": int(self.chips_var.get()), "style": self.style_var.get(),
                       "device": self.device_var.get(), "midi": self.path_var.get()},
                      open(CONFIG_PATH, "w", encoding="utf-8"), ensure_ascii=False, indent=2)
        except OSError:
            pass

    # ------------------------------------------------------------ 视图
    def _pos(self) -> float:
        if self.session is None:
            return self._last_pos
        try:
            self._last_pos = float(min(self.session.position, self.total))
        except Exception:
            pass
        return self._last_pos

    def _clamp_view(self):
        self.view_dur = max(1.0, min(120.0, self.view_dur))
        self.view_t0 = max(0.0, min(self.view_t0, max(0.0, self.total - self.view_dur)))

    def _view(self):
        return self.view_t0, self.view_dur

    def _zoom(self, factor: float):
        pos = self._pos()
        center = self.view_t0 + self.view_dur / 2
        self.view_dur /= factor
        self._clamp_view()
        self.view_t0 = max(0.0, center - self.view_dur / 2)
        self._clamp_view()
        self.zoom_label.config(text=f"{16.0 / max(1e-6, self.view_dur):.1f}x")
        self._schedule_static()

    def _zoom_y(self, factor: float):
        self.note_span = int(max(12, min(96, self.note_span / factor)))
        self._schedule_static()

    def _xview(self, *args):
        if args and args[0] == "moveto":
            self.view_t0 = float(args[1]) * max(1.0, self.total - self.view_dur)
        elif args and args[0] == "scroll":
            n = int(args[1])
            self.view_t0 += n * self.view_dur * 0.2
        self._clamp_view()
        self._schedule_static()

    def _yview(self, *args):
        if args and args[0] == "moveto":
            span = self.note_span
            self.note_lo = int(24 + float(args[1]) * (110 - span))
        elif args and args[0] == "scroll":
            self.note_lo += int(args[1]) * 4
        self.note_lo = max(0, min(120 - self.note_span, self.note_lo))
        self._schedule_static()

    def _on_wheel(self, ev):
        self._zoom(1.25 if ev.delta > 0 else 1 / 1.25)

    def _update_scrollbars(self):
        total = max(1.0, self.total)
        if self.total > 0:
            self.xscroll.set(self.view_t0 / total,
                             min(1.0, (self.view_t0 + self.view_dur) / total))
        self.yscroll.set((120 - self.note_lo - self.note_span) / 120,
                         (120 - self.note_lo) / 120)

    # ------------------------------------------------------------ 静态重绘
    def _schedule_static(self, *_):
        if self._static_job is not None:
            try:
                self.root.after_cancel(self._static_job)
            except Exception:
                pass
        self._static_job = self.root.after(40, self._redraw_static)

    def _redraw_static(self):
        self._static_job = None
        self._draw_piano()
        self._draw_rack_layout()
        self._update_scrollbars()

    def _draw_piano(self):
        c = self.piano
        w = max(1, c.winfo_width())
        h = max(1, c.winfo_height())
        c.delete("all")
        left, right, top, bottom = 46, w - 8, 10, h - 22
        t0, dur = self._view()
        lo, span = self.note_lo, self.note_span
        hi = lo + span

        for note in range(((lo + 11) // 12) * 12, hi + 1, 12):
            y = top + (hi - note) / span * (bottom - top)
            c.create_line(left, y, right, y, fill=DOS_DARKGRAY)
            c.create_text(4, y, text=f"{note_name(note)} {note}", anchor="w",
                          fill=DOS_LIGHTGRAY, font=_font(7))

        step = _nice_step(dur)
        t = math.floor(t0 / step) * step
        while t <= t0 + dur + 1e-9:
            if t >= t0:
                x = left + (t - t0) / dur * (right - left)
                c.create_line(x, top, x, bottom, fill=DOS_DARKGRAY)
                c.create_text(x + 2, bottom + 5, text=f"{t:.0f}", anchor="nw",
                              fill=DOS_LIGHTGRAY, font=_font(7))
            t += step

        note_h = max(3.0, min(9.0, (bottom - top) / span * 0.55))
        for nt0, nt1, ch, note in self.notes:
            if not (lo <= note <= hi) or nt1 < t0 or nt0 > t0 + dur:
                continue
            x0 = left + max(0.0, nt0 - t0) / dur * (right - left)
            x1 = left + min(dur, nt1 - t0) / dur * (right - left)
            y = top + (hi - note) / span * (bottom - top)
            c.create_rectangle(x0, y - note_h / 2, max(x0 + 2, x1), y + note_h / 2,
                               outline="", fill=CH_COLORS[ch % 16])

        self._playhead = c.create_line(left, top, left, bottom, fill=DOS_WHITE, width=1)
        self._crt_lines(c)

    # ------------------------------------------------------------ 机架
    def _chips(self) -> int:
        return int(self.chips_var.get())

    def _draw_rack_layout(self):
        c = self.rack
        chips = self._chips()
        # 6 芯片时 104px 装不下 6 行，按行高反推面板高度
        row_h = max(18.0, min(24.0, (104 - 20) / max(1, chips)))
        want = int(20 + row_h * chips)
        if int(float(c.cget("height"))) != want:
            c.configure(height=want)
        w = max(1, c.winfo_width())
        h = want
        c.delete("all")
        row_h = (h - 20) / chips
        self._rack_geom = (w, h, chips, row_h)
        self._rack_cells = {}
        label_w = 44
        cell_w = (w - label_w - 8) / 6
        for i in range(chips):
            y0 = 14 + i * row_h
            c.create_text(4, y0 + row_h / 2, text=f"CH{i}", anchor="w",
                          fill=CHIP_COLORS[i % 6], font=_font(8))
            for ch in range(6):
                x0 = label_w + ch * cell_w
                bg = c.create_rectangle(x0 + 1, y0 + 1, x0 + cell_w - 2, y0 + row_h - 3,
                                        outline=DOS_DARKGRAY, fill=DOS_BLACK)
                bar = c.create_rectangle(x0 + 2, y0 + 2, x0 + 2, y0 + row_h - 4,
                                         outline="", fill=CHIP_DIM[i % 6])
                txt = c.create_text(x0 + cell_w / 2, y0 + row_h / 2 - 2, text="",
                                    fill=DOS_WHITE, font=_font(7))
                self._rack_cells[(i, ch)] = (bg, bar, txt, x0, y0, cell_w, row_h)
        self._crt_lines(c)

    def _update_rack(self):
        c = self.rack
        if not getattr(self, "_rack_cells", None) or self.session is None:
            return
        for v in self.session.driver.all_voices:
            cell = self._rack_cells.get((v.chip, v.ch))
            if cell is None:
                continue
            bg, bar, txt, x0, y0, cell_w, row_h = cell
            if not v.active or v.level >= SILENT:
                c.coords(bar, x0 + 2, y0 + 2, x0 + 2, y0 + row_h - 4)
                c.itemconfigure(txt, text="")
                continue
            amp = (SILENT - v.level) / SILENT
            c.coords(bar, x0 + 2, y0 + 2,
                     x0 + 2 + (cell_w - 4) * max(0.06, amp), y0 + row_h - 4)
            if v.noise:
                label = "noise"
            elif v.drum:
                label = "kick"
            else:
                label = note_name(v.note) if v.note >= 0 else ""
            c.itemconfigure(txt, text=label)

    # ------------------------------------------------------------ 示波器
    def _draw_scope(self):
        c = self.scope
        w = max(1, c.winfo_width())
        h = max(1, c.winfo_height())
        if getattr(self, "_scope_size", None) != (w, h):
            c.delete("all")
            self._scope_size = (w, h)
            self._scope_items = {
                "title": c.create_text(6, 5, text="SCOPE", anchor="nw",
                                       fill=DOS_LIGHTGRAY, font=_font(8)),
                "peak": c.create_text(w - 6, 5, text="", anchor="ne",
                                      fill=DOS_LIGHTGRAY, font=_font(7)),
                "idle": c.create_text(w / 2, h / 2, text="audio idle — press PLAY",
                                      fill=DOS_LIGHTGRAY, font=_font(9)),
                "halo": c.create_line(0, 0, 0, 0, fill=DOS_BLUE, width=3,
                                      stipple="gray25", state="hidden"),
                "trace": c.create_line(0, 0, 0, 0, fill=DOS_BRIGHTCYAN),
            }
        it = self._scope_items
        a = self.tap.snapshot()
        if a.shape[0] < 64 or not np.any(a):
            c.itemconfigure(it["idle"], state="normal")
            c.itemconfigure(it["trace"], state="hidden")
            c.itemconfigure(it["halo"], state="hidden")
            c.itemconfigure(it["peak"], text="")
            self._crt_lines(c)
            return
        mono = a[:, 0].astype(np.int32)
        n = mono.shape[0]
        peak = int(np.abs(mono).max())
        scale = (h / 2 - 12) / max(1, peak)
        step = max(1, n // max(1, w - 8))
        pts = []
        for i in range(0, n, step):
            x = 4 + i / max(1, n - 1) * (w - 8)
            y = h / 2 - mono[i] * scale
            pts.extend((x, y))
        c.itemconfigure(it["idle"], state="hidden")
        c.itemconfigure(it["trace"], state="normal")
        c.coords(it["trace"], *pts)
        c.itemconfigure(it["peak"], text=f"peak {peak}")
        if self.crt_on:
            c.coords(it["halo"], *pts)
            c.itemconfigure(it["halo"], state="normal")
        else:
            c.itemconfigure(it["halo"], state="hidden")
        self._crt_lines(c)

    # ------------------------------------------------------------ 频谱
    def _draw_spectrum(self):
        c = self.spectrum
        w = max(1, c.winfo_width())
        h = max(1, c.winfo_height())
        bars = 72
        if getattr(self, "_spec_size", None) != (w, h):
            c.delete("all")
            self._spec_size = (w, h)
            self._spec_items = {
                "title": c.create_text(6, 5, text="SPECTRUM", anchor="nw",
                                       fill=DOS_LIGHTGRAY, font=_font(8)),
                "peak": c.create_text(w - 6, 5, text="", anchor="ne",
                                      fill=DOS_DARKGRAY, font=_font(7)),
                "idle": c.create_text(w / 2, h / 2, text="audio idle — press PLAY",
                                      fill=DOS_LIGHTGRAY, font=_font(9)),
                "bars": [c.create_rectangle(0, 0, 0, 0, outline="", fill=DOS_GREEN,
                                            state="hidden") for _ in range(bars)],
            }
        it = self._spec_items
        a = self.tap.snapshot()
        if a.shape[0] < 256 or not np.any(a):
            c.itemconfigure(it["idle"], state="normal")
            for b in it["bars"]:
                c.itemconfigure(b, state="hidden")
            c.itemconfigure(it["peak"], text="")
            return
        c.itemconfigure(it["idle"], state="hidden")
        n = a.shape[0]
        mono = ((a[:, 0].astype(np.float32) + a[:, 1].astype(np.float32)) / 2) * np.hanning(n)
        spec = np.abs(np.fft.rfft(mono)) / max(1, n)
        sr = self.session.core.sample_rate() if self.session else 223721.0
        freqs = np.fft.rfftfreq(n, 1.0 / sr)
        fmin, fmax = 40.0, 18000.0
        mx = max(1e-9, float(spec.max()))
        for i in range(bars):
            f0 = fmin * (fmax / fmin) ** (i / bars)
            f1 = fmin * (fmax / fmin) ** ((i + 1) / bars)
            lo = int(np.searchsorted(freqs, f0))
            hi = max(lo + 1, int(np.searchsorted(freqs, f1)))
            v = float(spec[lo:hi].max()) if hi > lo else 0.0
            x0 = 4 + i * (w - 8) / bars
            x1 = 4 + (i + 1) * (w - 8) / bars - 1
            hh = (v / mx) ** 0.5 * (h - 26)
            ratio = i / max(1, bars - 1)
            col = (DOS_GREEN if ratio < 0.30 else DOS_BRIGHTGREEN if ratio < 0.55
                   else DOS_YELLOW if ratio < 0.78 else DOS_BRIGHTRED)
            b = it["bars"][i]
            c.coords(b, x0, h - 4 - hh, x1, h - 4)
            c.itemconfigure(b, fill=col, state="normal")
        c.itemconfigure(it["peak"], text="40Hz-18kHz")
        self._crt_lines(c)

    # ------------------------------------------------------------ Tabs
    def _active_tab(self) -> str:
        try:
            return ("wave", "voices", "regs")[self.notebook.index("current")]
        except Exception:
            return "wave"

    def _draw_tab(self):
        key = self._active_tab()
        c = self.tabs[key]
        if key == "wave":
            self._tab_wave(c)
        elif key == "voices":
            self._tab_voices(c)
        else:
            self._tab_regs(c)

    def _tab_wave(self, c):
        w = max(1, c.winfo_width())
        h = max(1, c.winfo_height())
        c.delete("all")
        if self.session is None:
            c.create_text(w / 2, h / 2, text="no song", fill=DOS_DARKGRAY, font=_font(9))
            return
        voices = [v for v in self.session.driver.all_voices if v.active and v.inst]
        c.create_text(6, 4, text="32-STEP WAVETABLE", anchor="nw",
                      fill=DOS_LIGHTGRAY, font=_font(8))
        if not voices:
            c.create_text(w / 2, h / 2, text="no active voice", fill=DOS_DARKGRAY, font=_font(9))
            self._crt_lines(c)
            return
        cols = 3
        # 只展示放得下的行数：这个页签高度有限，行数多了会被 notebook 边框切掉。
        rows = max(1, min(3, int((h - 26) // 74), -(-len(voices) // cols)))
        tile_w = (w - 12) / cols
        tile_h = min((h - 22) / rows, 132)
        for i, v in enumerate(voices[:cols * rows]):
            gx = 6 + (i % cols) * tile_w
            gy = 18 + (i // cols) * tile_h
            wave = WAVES.get(v.inst.wave if v.inst else "square", WAVES["square"])
            tw = tile_w - 8
            th = tile_h - 8
            col = CHIP_COLORS[v.chip % 6]
            c.create_rectangle(gx, gy, gx + tw, gy + th, outline=DOS_DARKGRAY, fill="#080808")
            c.create_text(gx + 3, gy + 2, anchor="nw",
                          text=f"{v.chip}.{v.ch} {note_name(v.note) if v.note >= 0 else '-'}"
                               f" {v.inst.wave}",
                          fill=col, font=_font(7))
            bw = tw - 8
            bh = th - 30
            y0 = gy + th - 5
            pts = []
            for k, val in enumerate(wave):
                x = gx + 4 + k / 31.0 * bw
                y = y0 - (val / 31.0) * bh
                pts.extend((x, y))
            c.create_line(*pts, fill=col, width=1)
            c.create_line(gx + 4, y0 - bh / 2, gx + 4 + bw, y0 - bh / 2,
                          fill=DOS_DARKGRAY, dash=(2, 4))
        self._crt_lines(c)

    def _tab_voices(self, c):
        w = max(1, c.winfo_width())
        h = max(1, c.winfo_height())
        c.delete("all")
        heads = ("CH", "MIDI", "NOTE", "INST", "PHASE", "LVL")
        xs = (6, 44, 92, 150, 236, 300)
        for x, hd in zip(xs, heads):
            c.create_text(x, 6, text=hd, anchor="nw", fill=DOS_LIGHTGRAY, font=_font(7))
        if self.session is None:
            return
        phase_name = {ATTACK: "ATK", DECAY: "DEC", SUSTAIN: "SUS", RELEASE: "REL"}
        voices = [v for v in self.session.driver.all_voices if v.active]
        y = 22
        for v in voices:
            if y > h - 12:
                break
            col = CHIP_COLORS[v.chip % 6]
            c.create_text(xs[0], y, text=f"{v.chip}.{v.ch}", anchor="nw", fill=col, font=_font(8))
            c.create_text(xs[1], y, text=f"{v.mch if v.mch >= 0 else '-'}", anchor="nw",
                          fill=DOS_LIGHTGRAY, font=_font(8))
            c.create_text(xs[2], y, text=(note_name(v.note) if v.note >= 0 else
                                          ("NOISE" if v.noise else "KICK")),
                          anchor="nw", fill=DOS_WHITE, font=_font(8))
            c.create_text(xs[3], y, text=(v.inst.wave if v.inst else "-"), anchor="nw",
                          fill=DOS_LIGHTGRAY, font=_font(8))
            c.create_text(xs[4], y, text=phase_name.get(v.phase, "-"), anchor="nw",
                          fill=DOS_YELLOW, font=_font(8))
            amp = (SILENT - v.level) / SILENT
            c.create_rectangle(xs[5], y + 2, xs[5] + 60, y + 9,
                               outline=DOS_DARKGRAY, fill=DOS_BLACK)
            c.create_rectangle(xs[5], y + 2, xs[5] + 60 * amp, y + 9,
                               outline="", fill=col)
            y += 15
        self._crt_lines(c)

    def _tab_regs(self, c):
        w = max(1, c.winfo_width())
        h = max(1, c.winfo_height())
        c.delete("all")
        heads = ("CH", "F", "AL", "LAL", "RAL", "EN", "NOISE")
        xs = (6, 44, 96, 140, 184, 228, 268)
        for x, hd in zip(xs, heads):
            c.create_text(x, 6, text=hd, anchor="nw", fill=DOS_LIGHTGRAY, font=_font(7))
        if self.session is None:
            return
        voices = [v for v in self.session.driver.all_voices if v.active]
        y = 22
        for v in voices:
            if y > h - 12:
                break
            col = CHIP_COLORS[v.chip % 6]
            f = "-"
            if v.note >= 0 and not v.noise and not v.drum:
                f = str(divider_for_note(v.note, v.bend,
                                         v.inst.detune if v.inst else 0.0,
                                         clock=CLOCK_PCE))
            al = max(0, SILENT - v.level)
            pan = v.pan
            lal = 15 - int(round(max(0, 64 - pan) / 64.0 * 15))
            ral = 15 - int(round(max(0, pan - 64) / 64.0 * 15))
            c.create_text(xs[0], y, text=f"{v.chip}.{v.ch}", anchor="nw", fill=col, font=_font(8))
            for x, txt in ((xs[1], f), (xs[2], f"{al:02X}"),
                           (xs[3], f"{lal:X}"), (xs[4], f"{ral:X}")):
                c.create_text(x, y, text=txt, anchor="nw", fill=DOS_WHITE, font=_font(8))
            c.create_text(xs[5], y, text="1", anchor="nw", fill=DOS_BRIGHTGREEN,
                          font=_font(8))
            c.create_text(xs[6], y, text=(f"{v.nf:02X}" if v.noise else "-"), anchor="nw",
                          fill=DOS_YELLOW if v.noise else DOS_DARKGRAY, font=_font(8))
            y += 15
        self._crt_lines(c)

    # ------------------------------------------------------------ CRT
    def _crt_lines(self, c):
        """扫描线画在**底层**当底纹：比背景略亮一点点，空的地方能看出来，
        又不会把音符/波形切成虚线。"""
        try:
            if not self.crt_on:
                if c.find_withtag("crt"):
                    c.delete("crt")
                c._crt_cache = None
                return
            w = max(1, c.winfo_width())
            h = max(1, c.winfo_height())
            if getattr(c, "_crt_cache", None) == (w, h) and c.find_withtag("crt"):
                c.tag_lower("crt")
                return
            c.delete("crt")
            for y in range(0, h, 4):
                c.create_line(0, y, w, y, fill=PCE_RASTER, tags="crt")
            c.tag_lower("crt")
            c._crt_cache = (w, h)
        except Exception:
            pass

    # ------------------------------------------------------------ 导出
    def _export_wav(self):
        if self.session is None:
            return
        p = filedialog.asksaveasfilename(defaultextension=".wav",
                                         initialfile=os.path.splitext(
                                             os.path.basename(self.cfg.midi))[0] + ".pce.wav",
                                         filetypes=[("WAV", "*.wav")])
        if not p:
            return
        cfg = self._make_config(self.cfg.midi)
        self._export_cancel = threading.Event()
        self._export_msg = None

        def work():
            try:
                info = render_wav(cfg, p, cancelled=self._export_cancel.is_set)
                self._export_msg = ("ok", info)
            except Exception as e:
                self._export_msg = ("err", str(e))

        self._export_thread = threading.Thread(target=work, daemon=True)
        self._export_thread.start()

    # ------------------------------------------------------------ 主循环
    def _follow_scroll(self, pos: float) -> bool:
        if not self.follow.get():
            return False
        t0, dur = self._view()
        if pos > t0 + dur * 0.92:
            self.view_t0 = pos - dur * 0.10
        elif pos < t0:
            self.view_t0 = pos - dur * 0.10
        else:
            return False
        self._clamp_view()
        self._update_scrollbars()
        return True

    def _refresh(self):
        try:
            self._frame += 1
            frame = self._frame
            playing = self.session is not None and self.session.stream is not None and not self.paused
            if self.session is not None:
                pos = self._pos()
                if self._follow_scroll(pos):
                    self._draw_piano()
                t0, dur = self._view()
                w = max(1, self.piano.winfo_width())
                x = 46 + (pos - t0) / dur * (w - 54)
                if getattr(self, "_playhead", None) is not None and frame % 2 == 0:
                    # 播放头每两帧动一次：它是整列高，一动就让整条扫描线底纹重画
                    self.piano.coords(self._playhead, x, 10, x,
                                      max(11, self.piano.winfo_height() - 22))
                if playing:
                    if frame % 2 == 0:
                        self._update_rack()
                    if frame % 3 == 0:
                        self._draw_scope()
                    if frame % 4 == 0:
                        self._draw_spectrum()
                    if frame % 6 == 0:
                        self._draw_tab()
                elif frame % 6 == 0:
                    self._update_rack()
                    self._draw_scope()
                    self._draw_spectrum()
                    self._draw_tab()
                if frame % 3 == 0:
                    self._suppress_seek = True
                    self.seek_var.set(0.0 if self.total <= 0 else pos / self.total * 1000.0)
                    self._suppress_seek = False
                    self.time_label.config(text=f"{pos:6.2f} / {self.total:6.2f}s")
                if self.session.finished and not self.paused:
                    if self.loop.get():
                        self._seek_to(0.0)
                    else:
                        self._stop()
                if frame % 6 == 0:
                    self.status.config(
                        text=f"{os.path.basename(self.cfg.midi)}  "
                             f"{self._chips()}×PSG={self._chips() * 6}ch  "
                             f"{self.cfg.style}  {len(self.notes)} notes  "
                             f"underrun={self.session.underruns} xrun={self.session.xruns}")
            if self._export_msg:
                kind, info = self._export_msg
                self._export_msg = None
                if kind == "ok":
                    messagebox.showinfo("Export WAV",
                                        f"{info['path']}\n{info['seconds']:.1f}s "
                                        f"peak {info['peak']}")
                else:
                    messagebox.showerror("Export WAV", info)
        except Exception as e:
            try:
                self.status.config(text=f"UI error: {e}")
            except Exception:
                pass
        delay = UI_DELAY if (self.session and self.session.stream is not None) else 300
        self.root.after(delay, self._refresh)

    def _on_close(self):
        self._save_settings()
        if self._export_cancel is not None:
            self._export_cancel.set()
        self._stop()
        try:
            self.root.destroy()
        except Exception:
            pass



def selfcheck() -> int:
    """冻结包诊断：不开窗，把环境信息写进 EXE 同目录的 selfcheck.log。"""
    lines = []
    ok = True

    def log(x):
        lines.append(str(x))

    log(f"frozen={getattr(sys, 'frozen', False)}")
    log(f"BASE={BASE}")
    log(f"APP_DIR={HERE}")
    log(f"python={sys.version.split()[0]}")

    dll = os.path.join(HERE, "pcepsg.dll")
    log(f"pcepsg.dll: {'OK' if os.path.exists(dll) else 'MISSING'} ({dll})")
    ok &= os.path.exists(dll)

    font = os.path.join(HERE, "fonts", "Cubic_11.ttf")
    log(f"fonts/Cubic_11.ttf: {'OK' if os.path.exists(font) else 'MISSING'}")
    log(f"font registered: {_register_font()}")

    try:
        from pcepsg_core import PcePsgBank
        b = PcePsgBank(chips=2)
        y = b.generate(1024)
        log(f"PSG bank: OK sr={b.sample_rate():.1f} chips={b.chips()} peak={int(abs(y).max())}")
        b.close()
    except Exception as e:
        log(f"PSG bank: FAIL {e}")
        ok = False

    try:
        import sounddevice as sd
        outs = [d for d in sd.query_devices() if d["max_output_channels"] > 0]
        log(f"sounddevice: OK, {len(outs)} output devices, default={sd.default.device}")
    except Exception as e:
        log(f"sounddevice: FAIL {e}")
        ok = False

    text = "\n".join(lines)
    try:
        open(os.path.join(BASE, "selfcheck.log"), "w", encoding="utf-8").write(text + "\n")
    except OSError:
        pass
    try:
        print(text)
    except Exception:
        pass
    return 0 if ok else 1


def main(argv=None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("midi", nargs="?")
    ap.add_argument("--auto-play", action="store_true")
    ap.add_argument("--volume", type=float, default=None)
    ap.add_argument("--tab", type=int, default=0)
    ap.add_argument("--chips", type=int, default=None)
    ap.add_argument("--selfcheck", action="store_true")
    args = ap.parse_args(argv)

    if args.selfcheck:
        return selfcheck()

    settings = {}
    try:
        settings = json.load(open(CONFIG_PATH, encoding="utf-8"))
    except Exception:
        pass

    cfg = Config.load()
    if settings.get("midi") and os.path.exists(settings["midi"]):
        cfg.midi = settings["midi"]
    if args.midi:
        cfg.midi = args.midi
    if settings.get("chips") in CHIP_CHOICES:
        cfg.chips = settings["chips"]
    if settings.get("style") in STYLES:
        cfg.style = settings["style"]
    if args.chips in CHIP_CHOICES:
        cfg.chips = args.chips

    root = tk.Tk()
    root.title("PCE PSG HUD")
    root.geometry("1440x900")
    root.minsize(1120, 720)
    root.configure(bg=DOS_BLACK)
    app = Visualizer(root, cfg, settings)
    if args.volume is not None:
        app.volume.set(args.volume)
    if args.midi and os.path.exists(args.midi):
        root.after(150, lambda: app._load(args.midi, autoplay=args.auto_play))
    if args.tab:
        root.after(400, lambda: app.notebook.select(args.tab))
    root.mainloop()
    return 0


if __name__ == "__main__":
    try:
        sys.stdout.reconfigure(encoding="utf-8")
    except Exception:
        pass
    raise SystemExit(main())
