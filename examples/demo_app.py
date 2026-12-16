#!/usr/bin/env python3
"""A tiny form for trying ScreenPilot without risking your real work.

Run it, then give ScreenPilot a task like:

    python screenpilot.py run "type the words screenpilot works into the note box and click Save"

It uses tkinter when it is available (Windows, macOS) and falls back to GTK on Linux.
What you type is written to demo_output.txt next to this file.
"""

from __future__ import annotations

import sys
from pathlib import Path

OUT = Path(__file__).with_name("demo_output.txt")


def save(value: str) -> None:
    OUT.write_text(value + "\n", encoding="utf-8")
    print(f"saved: {value!r} -> {OUT}")


def run_tk() -> None:
    import tkinter as tk

    root = tk.Tk()
    root.title("ScreenPilot demo")
    root.geometry("520x240+80+80")
    tk.Label(root, text="Note", font=("Segoe UI", 13)).place(x=24, y=24)
    entry = tk.Entry(root, font=("Segoe UI", 13), width=34)
    entry.place(x=24, y=60)
    status = tk.Label(root, text="Nothing saved yet", font=("Segoe UI", 11), fg="#555555")
    status.place(x=24, y=150)

    def on_save() -> None:
        value = entry.get()
        save(value)
        status.config(text=f"Saved: {value}")

    tk.Button(root, text="Save", font=("Segoe UI", 12), command=on_save).place(x=24, y=100, width=120, height=36)
    root.mainloop()


def run_gtk() -> None:
    import gi

    gi.require_version("Gtk", "3.0")
    from gi.repository import Gtk

    win = Gtk.Window(title="ScreenPilot demo")
    win.set_default_size(520, 240)
    win.move(80, 80)
    grid = Gtk.Grid(column_spacing=12, row_spacing=12, margin=24)
    win.add(grid)

    label = Gtk.Label(label="Note")
    entry = Gtk.Entry()
    button = Gtk.Button(label="Save")
    status = Gtk.Label(label="Nothing saved yet")

    def on_save(_widget) -> None:
        value = entry.get_text()
        save(value)
        status.set_text(f"Saved: {value}")

    button.connect("clicked", on_save)
    grid.attach(label, 0, 0, 2, 1)
    grid.attach(entry, 0, 1, 2, 1)
    grid.attach(button, 0, 2, 1, 1)
    grid.attach(status, 0, 3, 2, 1)
    win.connect("destroy", Gtk.main_quit)
    win.show_all()
    Gtk.main()


if __name__ == "__main__":
    try:
        run_tk()
    except Exception:
        try:
            run_gtk()
        except Exception as exc:  # noqa: BLE001
            sys.exit(f"no GUI toolkit available (tkinter or GTK): {exc}")
