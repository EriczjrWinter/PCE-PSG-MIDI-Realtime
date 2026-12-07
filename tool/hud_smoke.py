# tool/hud_smoke.py
"""无人值守跑一遍 HUD 的主路径（静音）。

    python tool/hud_smoke.py [midi]
"""
from __future__ import annotations

import os
import sys
import time

import tkinter as tk

HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, HERE)

import ui_psg  # noqa: E402
from pcepsg_session import Config  # noqa: E402

MIDI = sys.argv[1] if len(sys.argv) > 1 else r"D:\music\PkmRS_Battle1.mid"


def pump(app, seconds: float):
    t0 = time.time()
    while time.time() - t0 < seconds:
        app.root.update()
        time.sleep(0.02)


def main() -> int:
    cfg = Config(midi=MIDI, volume=0.0, chips=4)
    root = tk.Tk()
    root.geometry("1440x900")
    root.configure(bg=ui_psg.DOS_BLACK)
    app = ui_psg.Visualizer(root, cfg, {"crt": True})
    pump(app, 0.4)

    app._load(MIDI, autoplay=True)
    pump(app, 2.5)
    s = app.session
    assert s is not None, "session 没建起来"
    print(f"play: pos={app._pos():.2f}s underrun={s.underruns} notes={len(app.notes)}")
    assert app._pos() > 1.0, "进度没有前进"

    app._pause()
    pump(app, 0.4)
    p = app._pos()
    pump(app, 0.5)
    print(f"pause: {p:.2f} -> {app._pos():.2f}")
    assert abs(app._pos() - p) < 0.2, "暂停后仍在走"

    app._play()
    pump(app, 0.8)
    assert app._pos() > p + 0.3, "继续播放失败"
    print("resume ok")

    app._seek_to(min(30.0, app.total * 0.5))
    pump(app, 1.0)
    print(f"seek: pos={app._pos():.2f}")
    assert app._pos() > 2.0, "跳转没生效"

    for tab in (0, 1, 2):
        app.notebook.select(tab)
        pump(app, 0.3)
    print("tabs ok")

    app._toggle_crt()
    pump(app, 0.3)
    app._toggle_crt()
    pump(app, 0.2)

    app._stop()
    pump(app, 0.2)
    print("stop ok")

    app._on_close()
    print("PASS")
    return 0


if __name__ == "__main__":
    try:
        sys.stdout.reconfigure(encoding="utf-8")
    except Exception:
        pass
    sys.exit(main())
