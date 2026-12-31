#!/usr/bin/env python3
"""A tiny form for trying ScreenPilot without risking your real work.

Run it, then give ScreenPilot a task like:

    python screenpilot.py run "type the words screenpilot works into the note box and click Save"

It uses tkinter when it is available (Windows, macOS), then Qt (PySide6, the same
library the bar uses), then GTK on Linux.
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


def run_qt() -> None:
    from PySide6.QtWidgets import QApplication, QLabel, QLineEdit, QPushButton, QWidget

    app = QApplication(sys.argv)
    win = QWidget()
    win.setWindowTitle("ScreenPilot demo")
    win.setGeometry(80, 80, 520, 240)
    QLabel("Note", win).setGeometry(24, 24, 200, 24)
    entry = QLineEdit(win)
    entry.setGeometry(24, 60, 300, 32)
    status = QLabel("Nothing saved yet", win)
    status.setGeometry(24, 150, 440, 24)
    button = QPushButton("Save", win)
    button.setGeometry(24, 100, 120, 36)

    def on_save() -> None:
        value = entry.text()
        save(value)
        status.setText(f"Saved: {value}")

    button.clicked.connect(on_save)
    win.show()
    app.exec()


def run_gtk() -> None:
    import gi

    gi.require_version("Gtk", "3.0")
    from gi.repository import Gtk

    win = Gtk.Window(title="ScreenPilot demo")
    win.set_default_size(520, 240)
    win.move(80, 80)
    # the same absolute layout as the tkinter and Qt versions, so the scripted demo
    # clicks the same pixels whichever toolkit this machine happens to have
    fixed = Gtk.Fixed()
    win.add(fixed)

    label = Gtk.Label(label="Note")
    entry = Gtk.Entry()
    entry.set_size_request(300, 32)
    button = Gtk.Button(label="Save")
    button.set_size_request(120, 36)
    status = Gtk.Label(label="Nothing saved yet")

    def on_save(_widget) -> None:
        value = entry.get_text()
        save(value)
        status.set_text(f"Saved: {value}")

    button.connect("clicked", on_save)
    fixed.put(label, 24, 24)
    fixed.put(entry, 24, 60)
    fixed.put(button, 24, 100)
    fixed.put(status, 24, 150)
    win.connect("destroy", Gtk.main_quit)
    win.show_all()
    Gtk.main()


if __name__ == "__main__":
    last_error: Exception = RuntimeError("no GUI toolkit found")
    for start in (run_tk, run_qt, run_gtk):
        try:
            start()
            break
        except Exception as exc:  # noqa: BLE001 - try the next toolkit
            last_error = exc
    else:
        sys.exit(f"no GUI toolkit available (tkinter, PySide6 or GTK): {last_error}")
