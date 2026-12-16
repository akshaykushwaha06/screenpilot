#!/usr/bin/env python3
"""ScreenPilot bar - the floating window that drives the engine in screenpilot.py.

Type a task, press Start, watch the current step, press Stop whenever you want.
The dry run toggle makes the engine describe every action without touching your
mouse or keyboard.

Run it with:

    python app.py
"""

from __future__ import annotations

import sys
import threading
from typing import Any, List

from PySide6.QtCore import QPoint, Qt, QThread, Signal
from PySide6.QtGui import QColor, QFont, QPainter, QPainterPath
from PySide6.QtWidgets import (
    QApplication,
    QCheckBox,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QPushButton,
    QVBoxLayout,
    QWidget,
)

import screenpilot


class EngineStop:
    """The stop handle the engine polls between steps."""

    def __init__(self, event: threading.Event):
        self._event = event
        self.reason = None

    def should_stop(self) -> bool:
        if self._event.is_set():
            self.reason = "stop button"
            return True
        if screenpilot.STOP_FILE and __import__("pathlib").Path(screenpilot.STOP_FILE).exists():
            self.reason = f"{screenpilot.STOP_FILE} found"
            return True
        return False


class PilotWorker(QThread):
    """Runs the engine off the UI thread and reports every step back to the bar."""

    step = Signal(str)
    done = Signal(str)

    def __init__(self, task: str, dry_run: bool, max_steps: int, provider: Any, parent=None):
        super().__init__(parent)
        self.task = task
        self.dry_run = dry_run
        self.max_steps = max_steps
        self.provider = provider
        self.stop_event = threading.Event()

    def stop(self) -> None:
        self.stop_event.set()

    def run(self) -> None:
        try:
            executor = screenpilot.Executor(dry_run=self.dry_run)
            result = screenpilot.run_task(
                self.task,
                self.provider,
                executor,
                max_steps=self.max_steps,
                stop=EngineStop(self.stop_event),
                echo=lambda line: self.step.emit(str(line)),
            )
            self.done.emit(result.stopped_reason)
        except Exception as exc:  # noqa: BLE001 - show the failure in the bar
            self.done.emit(f"error: {exc}")


class Bar(QWidget):
    """A small always-on-top bar: task box, Start, Stop, status line, dry run toggle."""

    def __init__(self) -> None:
        super().__init__()
        self.setWindowFlags(
            Qt.FramelessWindowHint | Qt.WindowStaysOnTopHint | Qt.Tool
        )
        self.setAttribute(Qt.WA_TranslucentBackground)
        self.resize(620, 118)
        self._drag_from: QPoint | None = None
        self.worker: PilotWorker | None = None
        self._build()

    # -- painting -----------------------------------------------------------------
    def paintEvent(self, _event) -> None:
        painter = QPainter(self)
        painter.setRenderHint(QPainter.Antialiasing)
        path = QPainterPath()
        path.addRoundedRect(0, 0, self.width(), self.height(), 14, 14)
        painter.fillPath(path, QColor("#101a33"))
        painter.setPen(QColor("#22304f"))
        painter.drawPath(path)

    # -- layout -------------------------------------------------------------------
    def _build(self) -> None:
        outer = QVBoxLayout(self)
        outer.setContentsMargins(16, 14, 16, 12)
        outer.setSpacing(10)

        title = QLabel("ScreenPilot")
        title.setStyleSheet("color:#e8eefc;font-weight:700;font-size:14px;")
        dot = QLabel("\u25cf")
        dot.setStyleSheet("color:#3b82f6;font-size:14px;")
        header = QHBoxLayout()
        header.addWidget(title)
        header.addWidget(dot)
        header.addStretch(1)
        self.dry = QCheckBox("dry run")
        self.dry.setStyleSheet("color:#9fb0cf;font-size:12px;")
        header.addWidget(self.dry)
        outer.addLayout(header)

        row = QHBoxLayout()
        row.setSpacing(8)
        self.task = QLineEdit()
        self.task.setPlaceholderText("Type a task, for example: type a note and click Save")
        self.task.setStyleSheet(
            "QLineEdit{background:#0b1220;color:#e8eefc;border:1px solid #22304f;"
            "border-radius:8px;padding:8px 10px;font-size:13px;}"
        )
        self.start = QPushButton("Start")
        self.start.setStyleSheet(
            "QPushButton{background:#3b82f6;color:white;border:none;border-radius:8px;"
            "padding:8px 16px;font-weight:600;}"
            "QPushButton:disabled{background:#22304f;color:#7b8aa6;}"
        )
        self.stop = QPushButton("Stop")
        self.stop.setEnabled(False)
        self.stop.setStyleSheet(
            "QPushButton{background:#1f2a44;color:#e8eefc;border:1px solid #3b82f6;"
            "border-radius:8px;padding:8px 16px;font-weight:600;}"
            "QPushButton:disabled{color:#5b6b88;border-color:#22304f;}"
        )
        row.addWidget(self.task, 1)
        row.addWidget(self.start)
        row.addWidget(self.stop)
        outer.addLayout(row)

        self.status = QLabel("Idle. Press Start to let it look at the screen.")
        self.status.setStyleSheet("color:#9fb0cf;font-size:12px;")
        self.status.setWordWrap(False)
        outer.addWidget(self.status)

        self.start.clicked.connect(self.on_start)
        self.stop.clicked.connect(self.on_stop)
        self.task.returnPressed.connect(self.on_start)

    # -- behaviour ----------------------------------------------------------------
    def on_start(self) -> None:
        task = self.task.text().strip()
        if not task or (self.worker and self.worker.isRunning()):
            return
        dry_run = self.dry.isChecked()
        try:
            cfg = screenpilot.Config.from_env()
            provider = screenpilot.make_provider(cfg)
        except Exception as exc:  # noqa: BLE001
            self.status.setText(f"provider error: {exc}")
            return
        self.start.setEnabled(False)
        self.stop.setEnabled(True)
        self.status.setText(("dry run: " if dry_run else "") + "starting")
        self.worker = PilotWorker(task, dry_run, cfg.max_steps, provider, self)
        self.worker.step.connect(self.on_step)
        self.worker.done.connect(self.on_done)
        self.worker.start()

    def on_stop(self) -> None:
        if self.worker and self.worker.isRunning():
            self.worker.stop()
            self.status.setText("stopping after this step")

    def on_step(self, line: str) -> None:
        self.status.setText(line)

    def on_done(self, reason: str) -> None:
        self.start.setEnabled(True)
        self.stop.setEnabled(False)
        self.status.setText(f"finished: {reason}")

    # -- drag to move -------------------------------------------------------------
    def mousePressEvent(self, event) -> None:
        if event.button() == Qt.LeftButton:
            self._drag_from = event.globalPosition().toPoint() - self.frameGeometry().topLeft()

    def mouseMoveEvent(self, event) -> None:
        if self._drag_from is not None and event.buttons() & Qt.LeftButton:
            self.move(event.globalPosition().toPoint() - self._drag_from)

    def mouseReleaseEvent(self, _event) -> None:
        self._drag_from = None


def main(argv: List[str] | None = None) -> int:
    screenpilot.load_dotenv()
    app = QApplication(argv if argv is not None else sys.argv)
    app.setApplicationName("ScreenPilot")
    bar = Bar()
    bar.move(60, 470)
    bar.show()
    return app.exec()


if __name__ == "__main__":
    sys.exit(main())
