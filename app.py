#!/usr/bin/env python3
"""ScreenPilot bar - the floating window that drives the engine in screenpilot.py.

Type a task, press Start, watch the current step, press Stop whenever you want.
The dry run toggle makes the engine describe every action without touching your
mouse or keyboard. Settings (provider, key, model, dry run default, hotkey) are
kept in ~/.screenpilot/config.json. When a system tray is available the bar can
live there instead of on top of your work.

Run it with:

    python app.py
"""

from __future__ import annotations

import json
import os
import sys
import threading
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any, List, Optional

from PySide6.QtCore import QPoint, Qt, QThread, Signal
from PySide6.QtGui import QAction, QColor, QIcon, QPainter, QPainterPath, QPixmap
from PySide6.QtWidgets import (
    QApplication,
    QCheckBox,
    QComboBox,
    QDialog,
    QDialogButtonBox,
    QFormLayout,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QMenu,
    QPushButton,
    QSystemTrayIcon,
    QVBoxLayout,
    QWidget,
)

import screenpilot

CONFIG_PATH = Path.home() / ".screenpilot" / "config.json"
ICON_PATH = Path(__file__).with_name("icon.png")


# --------------------------------------------------------------------------------------
# settings
# --------------------------------------------------------------------------------------


@dataclass
class Settings:
    provider: str = "gemini"
    model: str = ""
    api_key: str = ""
    base_url: str = ""
    dry_run_default: bool = False
    hotkey: str = "ctrl+alt+space"
    voice_mode: str = "gemini"  # "gemini" sends the audio with the screenshot, "offline" transcribes first
    whisper_model: str = "base"

    @classmethod
    def load(cls) -> "Settings":
        settings = cls()
        if CONFIG_PATH.is_file():
            try:
                data = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
            except Exception:  # noqa: BLE001 - a broken config must never block the app
                return settings
            for key, value in data.items():
                if hasattr(settings, key) and isinstance(value, type(getattr(settings, key))):
                    setattr(settings, key, value)
        return settings

    def save(self) -> None:
        CONFIG_PATH.parent.mkdir(parents=True, exist_ok=True)
        CONFIG_PATH.write_text(json.dumps(asdict(self), indent=2), encoding="utf-8")
        try:
            os.chmod(CONFIG_PATH, 0o600)  # the file can hold an API key
        except Exception:  # noqa: BLE001 - Windows ignores this, and that is fine
            pass

    def apply_to_env(self) -> None:
        """Settings win over .env, and .env wins over nothing."""
        os.environ["SCREENPILOT_PROVIDER"] = self.provider
        if self.model:
            os.environ["SCREENPILOT_MODEL"] = self.model
        if self.provider == "gemini":
            if self.api_key:
                os.environ["GEMINI_API_KEY"] = self.api_key
        else:
            if self.api_key:
                os.environ["OPENAI_API_KEY"] = self.api_key
            if self.base_url:
                os.environ["SCREENPILOT_OPENAI_BASE"] = self.base_url


class SettingsDialog(QDialog):
    def __init__(self, settings: Settings, parent: Optional[QWidget] = None):
        super().__init__(parent)
        self.setWindowTitle("ScreenPilot settings")
        self.setMinimumWidth(460)
        self.settings = settings

        form = QFormLayout()
        self.provider = QComboBox()
        self.provider.addItems(["gemini", "openai", "ollama", "demo"])
        self.provider.setCurrentText(settings.provider)
        self.model = QLineEdit(settings.model)
        self.model.setPlaceholderText("leave empty for the provider default")
        self.api_key = QLineEdit(settings.api_key)
        self.api_key.setEchoMode(QLineEdit.Password)
        self.api_key.setPlaceholderText("stored in ~/.screenpilot/config.json, chmod 600")
        self.base_url = QLineEdit(settings.base_url)
        self.base_url.setPlaceholderText("https://api.openai.com/v1, or http://localhost:11434/v1 for Ollama")
        self.dry_default = QCheckBox("start every run as a dry run")
        self.dry_default.setChecked(settings.dry_run_default)
        self.hotkey = QLineEdit(settings.hotkey)
        self.hotkey.setPlaceholderText("ctrl+alt+space (needs the keyboard package)")
        self.voice_mode = QComboBox()
        self.voice_mode.addItems(["gemini", "offline"])
        self.voice_mode.setCurrentText(settings.voice_mode)
        self.whisper_model = QLineEdit(settings.whisper_model)
        self.whisper_model.setPlaceholderText("base, small, medium (offline mode)")

        form.addRow("Provider", self.provider)
        form.addRow("Model", self.model)
        form.addRow("API key", self.api_key)
        form.addRow("Base URL", self.base_url)
        form.addRow("", self.dry_default)
        form.addRow("Show/hide hotkey", self.hotkey)
        form.addRow("Voice", self.voice_mode)
        form.addRow("Whisper model", self.whisper_model)

        buttons = QDialogButtonBox(QDialogButtonBox.Save | QDialogButtonBox.Cancel)
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)

        layout = QVBoxLayout(self)
        layout.addLayout(form)
        note = QLabel("The key is kept in a local file with owner-only permissions. It is never sent anywhere except your provider.")
        note.setWordWrap(True)
        note.setStyleSheet("color:#666;font-size:11px;")
        layout.addWidget(note)
        layout.addWidget(buttons)

    def result_settings(self) -> Settings:
        self.settings.provider = self.provider.currentText()
        self.settings.model = self.model.text().strip()
        self.settings.api_key = self.api_key.text().strip()
        self.settings.base_url = self.base_url.text().strip()
        self.settings.dry_run_default = self.dry_default.isChecked()
        self.settings.hotkey = self.hotkey.text().strip()
        self.settings.voice_mode = self.voice_mode.currentText()
        self.settings.whisper_model = self.whisper_model.text().strip() or "base"
        return self.settings


# --------------------------------------------------------------------------------------
# engine thread
# --------------------------------------------------------------------------------------


class EngineStop:
    """The stop handle the engine polls between steps."""

    def __init__(self, event: threading.Event):
        self._event = event
        self.reason = None

    def should_stop(self) -> bool:
        if self._event.is_set():
            self.reason = "stop button"
            return True
        if screenpilot.STOP_FILE and Path(screenpilot.STOP_FILE).exists():
            self.reason = f"{screenpilot.STOP_FILE} found"
            return True
        return False


class PilotWorker(QThread):
    """Runs the engine off the UI thread and reports every step back to the bar."""

    step = Signal(str)
    done = Signal(str)
    approval_needed = Signal(str, str)

    def __init__(self, task: str, dry_run: bool, max_steps: int, provider: Any, parent=None):
        super().__init__(parent)
        self.task = task
        self.dry_run = dry_run
        self.max_steps = max_steps
        self.provider = provider
        self.stop_event = threading.Event()
        self.session_approve = False
        self._decision = None
        self._decision_ready = threading.Event()

    def stop(self) -> None:
        self.stop_event.set()
        self._decision = "stop"
        self._decision_ready.set()

    def request_approval(self, described: str, reason: str) -> str:
        """Called by the engine for a risky step. Blocks this thread until the bar answers."""
        if self.session_approve:
            return "approve"
        self._decision = None
        self._decision_ready.clear()
        self.approval_needed.emit(described, reason)
        if not self._decision_ready.wait(timeout=600):
            return "stop"
        return self._decision or "stop"

    def resolve(self, decision: str) -> None:
        self._decision = decision
        self._decision_ready.set()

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
                approve=self.request_approval,
            )
            self.done.emit(result.stopped_reason)
        except Exception as exc:  # noqa: BLE001 - show the failure in the bar
            self.done.emit(f"error: {exc}")


# --------------------------------------------------------------------------------------
# the bar
# --------------------------------------------------------------------------------------


def app_icon() -> QIcon:
    if ICON_PATH.is_file():
        return QIcon(str(ICON_PATH))
    pixmap = QPixmap(64, 64)
    pixmap.fill(Qt.transparent)
    painter = QPainter(pixmap)
    painter.setRenderHint(QPainter.Antialiasing)
    painter.setBrush(QColor("#101a33"))
    painter.setPen(Qt.NoPen)
    painter.drawRoundedRect(0, 0, 64, 64, 14, 14)
    painter.setBrush(QColor("#3b82f6"))
    painter.drawEllipse(18, 18, 28, 28)
    painter.end()
    return QIcon(pixmap)


class Bar(QWidget):
    """A small always-on-top bar: task box, Start, Stop, status line, dry run, settings."""

    def __init__(self, settings: Settings):
        super().__init__()
        self.settings = settings
        self.setWindowFlags(Qt.FramelessWindowHint | Qt.WindowStaysOnTopHint | Qt.Tool)
        self.setAttribute(Qt.WA_TranslucentBackground)
        self.resize(680, 122)
        self.setWindowIcon(app_icon())
        self._drag_from: QPoint | None = None
        self.worker: Optional[PilotWorker] = None
        self.tray: Optional[QSystemTrayIcon] = None
        self._hotkey_handle = None
        self._build()
        self._setup_tray()
        self._setup_hotkey()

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
        self.gear = QPushButton("\u2699")
        self.gear.setFixedWidth(26)
        self.gear.setStyleSheet("QPushButton{background:transparent;color:#9fb0cf;border:none;font-size:15px;}")
        self.gear.setToolTip("Settings")
        header = QHBoxLayout()
        header.addWidget(title)
        header.addWidget(dot)
        header.addStretch(1)
        self.dry = QCheckBox("dry run")
        self.dry.setChecked(self.settings.dry_run_default)
        self.dry.setStyleSheet("color:#9fb0cf;font-size:12px;")
        header.addWidget(self.dry)
        header.addWidget(self.gear)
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
        self.mic = QPushButton("Talk")
        self.mic.setToolTip("Hold to talk, release to run")
        self.mic.setEnabled(screenpilot.Recorder.available())
        self.mic.setStyleSheet(
            "QPushButton{background:#1f2a44;color:#e8eefc;border:1px solid #22304f;"
            "border-radius:8px;padding:8px 12px;font-size:13px;font-weight:600;}"
            "QPushButton:disabled{color:#4a5a78;}"
        )
        row.addWidget(self.task, 1)
        row.addWidget(self.mic)
        row.addWidget(self.start)
        row.addWidget(self.stop)
        outer.addLayout(row)

        self.status = QLabel("Idle. Press Start to let it look at the screen.")
        self.status.setStyleSheet("color:#9fb0cf;font-size:12px;")
        outer.addWidget(self.status)

        # approval panel, hidden until a risky step needs a human yes
        self.approval_box = QWidget()
        approval_layout = QVBoxLayout(self.approval_box)
        approval_layout.setContentsMargins(0, 4, 0, 0)
        approval_layout.setSpacing(6)
        self.approval_text = QLabel("")
        self.approval_text.setWordWrap(True)
        self.approval_text.setStyleSheet("color:#ffd9a0;font-size:12px;")
        buttons = QHBoxLayout()
        buttons.setSpacing(8)
        self.approve = QPushButton("Approve")
        self.skip = QPushButton("Skip")
        self.deny = QPushButton("Stop")
        for button in (self.approve, self.skip, self.deny):
            button.setStyleSheet(
                "QPushButton{background:#1f2a44;color:#e8eefc;border:1px solid #3b82f6;"
                "border-radius:8px;padding:6px 14px;font-size:12px;font-weight:600;}"
            )
            buttons.addWidget(button)
        self.always = QCheckBox("always approve this app for this session")
        self.always.setStyleSheet("color:#9fb0cf;font-size:11px;")
        buttons.addWidget(self.always)
        buttons.addStretch(1)
        approval_layout.addWidget(self.approval_text)
        approval_layout.addLayout(buttons)
        self.approval_box.setVisible(False)
        outer.addWidget(self.approval_box)

        self.start.clicked.connect(self.on_start)
        self.stop.clicked.connect(self.on_stop)
        self.mic.pressed.connect(self.on_mic_down)
        self.mic.released.connect(self.on_mic_up)
        self.approve.clicked.connect(lambda: self._resolve("approve"))
        self.skip.clicked.connect(lambda: self._resolve("skip"))
        self.deny.clicked.connect(lambda: self._resolve("stop"))
        self.gear.clicked.connect(self.open_settings)
        self.task.returnPressed.connect(self.on_start)

    # -- tray ---------------------------------------------------------------------
    def _setup_tray(self) -> None:
        if not QSystemTrayIcon.isSystemTrayAvailable():
            self.status.setText("No system tray here, so the bar stays on screen. Settings is the gear.")
            return
        self.tray = QSystemTrayIcon(app_icon(), self)
        self.tray.setToolTip("ScreenPilot")
        menu = QMenu()
        show = QAction("Show bar", self)
        show.triggered.connect(self.show_bar)
        hide = QAction("Hide bar", self)
        hide.triggered.connect(self.hide)
        settings_action = QAction("Settings...", self)
        settings_action.triggered.connect(self.open_settings)
        quit_action = QAction("Quit", self)
        quit_action.triggered.connect(QApplication.quit)
        menu.addAction(show)
        menu.addAction(hide)
        menu.addSeparator()
        menu.addAction(settings_action)
        menu.addSeparator()
        menu.addAction(quit_action)
        self.tray.setContextMenu(menu)
        self.tray.activated.connect(lambda reason: self.show_bar() if reason == QSystemTrayIcon.Trigger else None)
        self.tray.show()

    def show_bar(self) -> None:
        self.show()
        self.raise_()
        self.activateWindow()

    # -- hotkey -------------------------------------------------------------------
    def _setup_hotkey(self) -> None:
        try:
            import keyboard  # type: ignore

            if self.settings.hotkey:
                self._hotkey_handle = keyboard.add_hotkey(self.settings.hotkey, self.toggle_bar)
        except BaseException:  # noqa: BLE001 - the hotkey is optional
            self._hotkey_handle = None

    def toggle_bar(self) -> None:
        if self.isVisible():
            self.hide()
        else:
            self.show_bar()

    # -- settings -----------------------------------------------------------------
    def open_settings(self) -> None:
        dialog = SettingsDialog(self.settings, self)
        if dialog.exec() == QDialog.Accepted:
            self.settings = dialog.result_settings()
            self.settings.save()
            self.settings.apply_to_env()
            self.dry.setChecked(self.settings.dry_run_default)
            self.status.setText(f"settings saved: provider={self.settings.provider}")
            self._setup_hotkey()

    # -- voice --------------------------------------------------------------------
    def on_mic_down(self) -> None:
        if not screenpilot.Recorder.available():
            self.status.setText("no microphone found: type the task instead")
            return
        try:
            self.recorder = screenpilot.Recorder()
            self.recorder.start()
            self.status.setText("listening... release to run")
        except Exception as exc:  # noqa: BLE001
            self.recorder = None
            self.status.setText(f"could not record: {exc}")

    def on_mic_up(self) -> None:
        recorder = getattr(self, "recorder", None)
        if recorder is None:
            return
        self.recorder = None
        try:
            audio = recorder.stop()
        except Exception as exc:  # noqa: BLE001
            self.status.setText(f"could not record: {exc}")
            return
        if len(audio) <= 44:
            self.status.setText("nothing recorded")
            return
        if self.settings.voice_mode == "offline":
            self.status.setText("transcribing locally...")
            QApplication.processEvents()
            try:
                text = screenpilot.transcribe_offline(audio, self.settings.whisper_model)
            except Exception as exc:  # noqa: BLE001
                self.status.setText(f"offline transcription failed: {exc}")
                return
            if not text:
                self.status.setText("could not hear a task in that recording")
                return
            self.task.setText(text)
            self.pending_audio = b""
        else:
            self.pending_audio = audio
            if not self.task.text().strip():
                self.task.setText("(the task is in the attached audio)")
        self.on_start()

    # -- behaviour ----------------------------------------------------------------
    def on_start(self) -> None:
        task = self.task.text().strip()
        if not task or (self.worker and self.worker.isRunning()):
            return
        dry_run = self.dry.isChecked()
        self.settings.apply_to_env()
        audio = getattr(self, "pending_audio", b"")
        self.pending_audio = b""
        try:
            cfg = screenpilot.Config.from_env()
            provider = screenpilot.make_provider(cfg, audio=audio)
        except Exception as exc:  # noqa: BLE001
            self.status.setText(f"provider error: {exc}")
            return
        self.start.setEnabled(False)
        self.stop.setEnabled(True)
        self.status.setText(("dry run: " if dry_run else "") + "starting")
        self.worker = PilotWorker(task, dry_run, cfg.max_steps, provider, self)
        self.worker.step.connect(self.on_step)
        self.worker.done.connect(self.on_done)
        self.worker.approval_needed.connect(self.on_approval_needed)
        self.worker.start()

    def on_approval_needed(self, described: str, reason: str) -> None:
        self.resize(self.width(), 170)
        self.approval_text.setText(f"Needs your yes: {described}\nbecause {reason}")
        self.approval_box.setVisible(True)
        self.status.setText("waiting for your decision")

    def _resolve(self, decision: str) -> None:
        if self.worker is None:
            return
        if decision == "approve" and self.always.isChecked():
            self.worker.session_approve = True
        self.approval_box.setVisible(False)
        self.resize(self.width(), 122)
        self.worker.resolve(decision)
        self.status.setText(f"you chose: {decision}")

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
    settings = Settings.load()
    settings.apply_to_env()
    app = QApplication(argv if argv is not None else sys.argv)
    app.setApplicationName("ScreenPilot")
    app.setWindowIcon(app_icon())
    bar = Bar(settings)
    bar.move(60, 470)
    bar.show()
    return app.exec()


if __name__ == "__main__":
    sys.exit(main())
