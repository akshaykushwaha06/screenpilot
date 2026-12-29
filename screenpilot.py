#!/usr/bin/env python3
"""
ScreenPilot - a Windows-first, open-source AI agent that looks at your screen and acts on it.

One file, no framework. Give it a task in English or Hinglish:

    python screenpilot.py run "open notepad and type hello world"

It takes a screenshot, asks a vision model for one action at a time
(click / double_click / right_click / type / press / hotkey / scroll / open / wait),
performs it, and repeats until the model says done or the step limit is hit.

Safety first: --dry-run never touches your mouse or keyboard, every step is logged,
and you can always stop it: move the mouse to the top-left corner, press ctrl+alt+q
or double-tap Esc (both need `pip install keyboard`), or create a file named
.screenpilot_stop in the working directory.

Docs: README.md. Licence: MIT.
"""

from __future__ import annotations

import argparse
import base64
import io
import json
import os
import re
import shutil
import subprocess
import sys
import time
import urllib.error
import urllib.request
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

__version__ = "0.1.2"

DEFAULT_MAX_STEPS = 25
DEFAULT_MAX_IMAGE_WIDTH = 1280
STOP_FILE = ".screenpilot_stop"


# --------------------------------------------------------------------------------------
# configuration
# --------------------------------------------------------------------------------------


def load_dotenv(path: str = ".env") -> None:
    """Read KEY=VALUE lines from a .env file into os.environ (never overwrites)."""
    p = Path(path)
    if not p.is_file():
        return
    for raw in p.read_text(encoding="utf-8", errors="replace").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        key = key.strip()
        value = value.strip().strip('"').strip("'")
        if key and key not in os.environ:
            os.environ[key] = value


@dataclass
class Config:
    provider: str = "gemini"
    model: str = ""
    max_steps: int = DEFAULT_MAX_STEPS
    dry_run: bool = False
    max_image_width: int = DEFAULT_MAX_IMAGE_WIDTH
    log_dir: Path = Path(".screenpilot/logs")

    @classmethod
    def from_env(cls, **overrides: Any) -> "Config":
        cfg = cls(
            provider=os.environ.get("SCREENPILOT_PROVIDER", "gemini"),
            model=os.environ.get("SCREENPILOT_MODEL", ""),
            max_steps=int(os.environ.get("SCREENPILOT_MAX_STEPS", DEFAULT_MAX_STEPS)),
            log_dir=Path(os.environ.get("SCREENPILOT_LOG_DIR", ".screenpilot/logs")),
        )
        for key, value in overrides.items():
            if value is not None:
                setattr(cfg, key, value)
        return cfg


# --------------------------------------------------------------------------------------
# screen capture
# --------------------------------------------------------------------------------------


def enable_dpi_awareness() -> None:
    """On Windows, without this, screenshots and click coordinates disagree on scaled displays."""
    if not sys.platform.startswith("win"):
        return
    try:
        import ctypes

        ctypes.windll.shcore.SetProcessDpiAwareness(2)  # PROCESS_PER_MONITOR_DPI_AWARE
    except Exception:
        try:
            import ctypes

            ctypes.windll.user32.SetProcessDPIAware()
        except Exception:
            pass


@dataclass
class Shot:
    """A screenshot plus the mapping between what the model sees and real screen pixels."""

    image: Any  # PIL.Image, full resolution
    model_image: Any  # PIL.Image, resized for the model
    screen_size: Tuple[int, int]
    model_size: Tuple[int, int]

    @property
    def scale(self) -> float:
        return self.screen_size[0] / float(self.model_size[0])

    def to_screen(self, x: float, y: float) -> Tuple[int, int]:
        return (
            max(0, min(self.screen_size[0] - 1, int(round(x * self.scale)))),
            max(0, min(self.screen_size[1] - 1, int(round(y * self.scale)))),
        )

    def png_bytes(self) -> bytes:
        buf = io.BytesIO()
        self.model_image.save(buf, format="PNG")
        return buf.getvalue()


def _grab_with_mss():
    import mss  # type: ignore
    from PIL import Image

    factory = getattr(mss, "MSS", None) or mss.mss  # mss.mss is deprecated in mss 10+
    with factory() as sct:
        monitor = sct.monitors[1]
        raw = sct.grab(monitor)
        return Image.frombytes("RGB", raw.size, raw.bgra, "raw", "BGRX")


def _grab_with_pil():
    from PIL import ImageGrab

    return ImageGrab.grab()


def _grab_with_scrot():
    from PIL import Image

    tmp = Path(os.environ.get("TMPDIR", "/tmp")) / "screenpilot-grab.png"
    subprocess.run(["scrot", "-o", str(tmp)], check=True, capture_output=True)
    return Image.open(tmp).convert("RGB")


def capture_screen(max_image_width: int = DEFAULT_MAX_IMAGE_WIDTH) -> Shot:
    """Capture the primary screen and prepare the resized copy the model will see."""
    enable_dpi_awareness()
    errors = []
    image = None
    for grab in (_grab_with_mss, _grab_with_pil, _grab_with_scrot):
        try:
            image = grab()
            break
        except Exception as exc:  # noqa: BLE001 - try the next backend
            errors.append(f"{grab.__name__}: {exc}")
    if image is None:
        raise RuntimeError(
            "could not capture the screen. Install one backend with "
            "`pip install mss pillow`. Tried: " + "; ".join(errors)
        )

    screen_size = image.size
    if screen_size[0] > max_image_width:
        height = int(round(screen_size[1] * (max_image_width / float(screen_size[0]))))
        model_image = image.resize((max_image_width, height))
    else:
        model_image = image.copy()
    return Shot(image=image, model_image=model_image, screen_size=screen_size, model_size=model_image.size)


# --------------------------------------------------------------------------------------
# actions
# --------------------------------------------------------------------------------------

ACTIONS = {
    "click",
    "double_click",
    "right_click",
    "type",
    "press",
    "hotkey",
    "scroll",
    "open",
    "wait",
    "done",
}

POINT_ACTIONS = {"click", "double_click", "right_click"}

# keys that only make sense in a hotkey combination; pyautogui names them
MODIFIERS = {"ctrl", "control", "alt", "shift", "win", "windows", "cmd", "command", "super"}

APP_ALIASES = {
    "notepad": {"win": "notepad", "darwin": "TextEdit", "linux": "gedit"},
    "calculator": {"win": "calc", "darwin": "Calculator", "linux": "gnome-calculator"},
    "calc": {"win": "calc", "darwin": "Calculator", "linux": "gnome-calculator"},
    "paint": {"win": "mspaint", "darwin": "Preview", "linux": "gpaint"},
    "explorer": {"win": "explorer", "darwin": "Finder", "linux": "xdg-open"},
    "files": {"win": "explorer", "darwin": "Finder", "linux": "xdg-open"},
    "browser": {"win": "start https://", "darwin": "Safari", "linux": "xdg-open"},
}


class ActionError(ValueError):
    """Raised when a model reply is not a valid, allowed action."""


def _platform_key() -> str:
    if sys.platform.startswith("win"):
        return "win"
    if sys.platform == "darwin":
        return "darwin"
    return "linux"


def extract_json(text: str) -> Dict[str, Any]:
    """Pull the first JSON object out of a model reply (tolerates ```json fences and prose)."""
    if not text or not text.strip():
        raise ActionError("empty model reply")
    cleaned = re.sub(r"```(?:json)?", "", text)
    start = cleaned.find("{")
    if start < 0:
        raise ActionError(f"no JSON object in reply: {text[:120]!r}")
    depth = 0
    in_string = False
    escape = False
    for index in range(start, len(cleaned)):
        char = cleaned[index]
        if in_string:
            if escape:
                escape = False
            elif char == "\\":
                escape = True
            elif char == '"':
                in_string = False
            continue
        if char == '"':
            in_string = True
        elif char == "{":
            depth += 1
        elif char == "}":
            depth -= 1
            if depth == 0:
                blob = cleaned[start : index + 1]
                try:
                    parsed = json.loads(blob)
                except json.JSONDecodeError as exc:
                    raise ActionError(f"reply is not valid JSON: {exc}") from exc
                if not isinstance(parsed, dict):
                    raise ActionError("reply JSON is not an object")
                return parsed
    raise ActionError("unterminated JSON object in reply")


def validate_action(action: Dict[str, Any], shot: Shot) -> Dict[str, Any]:
    """Check one model action and convert any coordinates into real screen pixels."""
    if not isinstance(action, dict):
        raise ActionError("action is not an object")
    kind = str(action.get("action", "")).strip().lower()
    if kind not in ACTIONS:
        raise ActionError(f"unknown action {kind!r}. Use one of: {', '.join(sorted(ACTIONS))}")
    out: Dict[str, Any] = {"action": kind}
    for extra in ("label", "why"):
        value = action.get(extra)
        if isinstance(value, str) and value.strip():
            out[extra] = value.strip()[:200]

    if kind in POINT_ACTIONS:
        try:
            x = float(action["x"])
            y = float(action["y"])
        except (KeyError, TypeError, ValueError) as exc:
            raise ActionError(f"{kind} needs numeric x and y") from exc
        if x < 0 or y < 0 or x >= shot.model_size[0] or y >= shot.model_size[1]:
            raise ActionError(f"{kind} coordinates ({x}, {y}) are outside the {shot.model_size[0]}x{shot.model_size[1]} screenshot")
        out["x"], out["y"] = shot.to_screen(x, y)

    elif kind == "type":
        text = action.get("text")
        if not isinstance(text, str) or not text:
            raise ActionError("type needs a non-empty text string")
        if len(text) > 2000:
            raise ActionError("type text is longer than 2000 characters")
        out["text"] = text

    elif kind == "press":
        key = str(action.get("key", "")).strip().lower()
        if not key:
            raise ActionError("press needs a key")
        out["key"] = key

    elif kind == "hotkey":
        keys = action.get("keys")
        if isinstance(keys, str):
            keys = [k.strip().lower() for k in keys.split("+")]
        if not isinstance(keys, list) or not 1 <= len(keys) <= 4:
            raise ActionError("hotkey needs a list of 1-4 keys")
        out["keys"] = [str(k).strip().lower() for k in keys if str(k).strip()]
        if not any(k in MODIFIERS for k in out["keys"]) and len(out["keys"]) == 1:
            raise ActionError("single-key hotkey is not allowed; use press")

    elif kind == "scroll":
        try:
            out["clicks"] = int(action.get("clicks", action.get("amount", 0)))
        except (TypeError, ValueError) as exc:
            raise ActionError("scroll needs an integer clicks value") from exc
        if out["clicks"] == 0:
            raise ActionError("scroll needs a non-zero clicks value")
        out["clicks"] = max(-15, min(15, out["clicks"]))

    elif kind == "open":
        app = str(action.get("app", "")).strip()
        if not app:
            raise ActionError("open needs an app name")
        out["app"] = app

    elif kind == "wait":
        try:
            seconds = float(action.get("seconds", 1.0))
        except (TypeError, ValueError) as exc:
            raise ActionError("wait needs a number of seconds") from exc
        out["seconds"] = max(0.0, min(10.0, seconds))

    elif kind == "done":
        out["summary"] = str(action.get("summary", "done")).strip()[:400]

    return out


def describe_action(action: Dict[str, Any]) -> str:
    kind = action["action"]
    if kind in POINT_ACTIONS:
        return f"{kind}({action['x']}, {action['y']})"
    if kind == "type":
        text = action["text"]
        shown = text if len(text) <= 60 else text[:57] + "..."
        return f"type({shown!r})"
    if kind == "press":
        return f"press({action['key']})"
    if kind == "hotkey":
        return "hotkey(" + "+".join(action["keys"]) + ")"
    if kind == "scroll":
        return f"scroll({action['clicks']})"
    if kind == "open":
        return f"open({action['app']})"
    if kind == "wait":
        return f"wait({action['seconds']}s)"
    if kind == "done":
        return f"done({action.get('summary', '')})"
    return kind


class PyAutoGUIBackend:
    """The default backend: real OS-level input on Windows, macOS and X11."""

    name = "pyautogui"

    def __init__(self, pause: float = 0.35):
        try:
            import pyautogui  # type: ignore
        except BaseException as exc:  # pyautogui calls sys.exit() on Linux without tkinter
            raise RuntimeError(str(exc) or "pyautogui is not usable here") from None
        pyautogui.FAILSAFE = True  # slam the mouse into the top-left corner to abort
        pyautogui.PAUSE = pause
        self._gui = pyautogui

    def click(self, x: int, y: int) -> None:
        self._gui.click(x, y)

    def double_click(self, x: int, y: int) -> None:
        self._gui.doubleClick(x, y)

    def right_click(self, x: int, y: int) -> None:
        self._gui.click(x, y, button="right")

    def type_text(self, text: str) -> None:
        self._gui.typewrite(text, interval=0.02)

    def press(self, key: str) -> None:
        self._gui.press(key)

    def hotkey(self, keys: List[str]) -> None:
        self._gui.hotkey(*keys)

    def scroll(self, clicks: int) -> None:
        self._gui.scroll(clicks)


XDO_KEYS = {
    "enter": "Return",
    "return": "Return",
    "esc": "Escape",
    "escape": "Escape",
    "tab": "Tab",
    "space": "space",
    "backspace": "BackSpace",
    "delete": "Delete",
    "up": "Up",
    "down": "Down",
    "left": "Left",
    "right": "Right",
    "pageup": "Prior",
    "pagedown": "Next",
    "home": "Home",
    "end": "End",
    "ctrl": "ctrl",
    "control": "ctrl",
    "alt": "alt",
    "shift": "shift",
    "win": "super",
    "cmd": "super",
    "command": "super",
}


def xdo_key(key: str) -> str:
    """Translate a pyautogui-style key name into what xdotool expects."""
    key = key.strip().lower()
    if key in XDO_KEYS:
        return XDO_KEYS[key]
    return key if len(key) > 1 else key


class XdotoolBackend:
    """Linux/X11 fallback through xdotool: no pyautogui, no tkinter, still real input."""

    name = "xdotool"

    def __init__(self, pause: float = 0.35):
        if not shutil.which("xdotool"):
            raise RuntimeError("xdotool is not installed")
        if not os.environ.get("DISPLAY"):
            raise RuntimeError("DISPLAY is not set")
        self.pause = pause

    def _run(self, *args: str) -> None:
        subprocess.run(["xdotool", *args], check=True, capture_output=True)
        time.sleep(self.pause)

    def _move(self, x: int, y: int) -> None:
        subprocess.run(["xdotool", "mousemove", "--sync", str(x), str(y)], check=True, capture_output=True)

    def _window_at(self, x: int, y: int) -> str:
        """Smallest visible window containing (x, y).

        xdotool's own pointer lookup reports window 0 on a bare X server with no window
        manager, so the containing window is found by testing each visible window box.
        """
        try:
            ids = subprocess.run(
                ["xdotool", "search", "--onlyvisible", "--name", ".*"],
                check=True, capture_output=True, text=True,
            ).stdout.split()
        except Exception:  # noqa: BLE001
            return ""
        best = ""
        best_area = None
        for wid in ids:
            try:
                geo = subprocess.run(
                    ["xdotool", "getwindowgeometry", "--shell", wid],
                    check=True, capture_output=True, text=True,
                ).stdout
            except Exception:  # noqa: BLE001
                continue
            values = dict(line.split("=", 1) for line in geo.splitlines() if "=" in line)
            try:
                wx, wy = int(values["X"]), int(values["Y"])
                ww, wh = int(values["WIDTH"]), int(values["HEIGHT"])
            except (KeyError, ValueError):
                continue
            if wx <= x <= wx + ww and wy <= y <= wy + wh:
                area = ww * wh
                if best_area is None or area < best_area:
                    best, best_area = wid, area
        return best

    def _focus_under_pointer(self, x: int, y: int) -> None:
        """Give keyboard focus to the window that was just clicked.

        X11 sends synthetic keystrokes to whichever window holds focus, which is often not
        the window that was clicked (an always-on-top helper window, for example).
        """
        window = self._window_at(x, y)
        if window and window != "0":
            subprocess.run(["xdotool", "windowfocus", "--sync", window], check=False, capture_output=True)
            subprocess.run(["xdotool", "windowactivate", "--sync", window], check=False, capture_output=True)
            time.sleep(0.1)

    def click(self, x: int, y: int) -> None:
        self._move(x, y)
        self._focus_under_pointer(x, y)  # a human click focuses the window, then clicks
        self._run("click", "1")

    def double_click(self, x: int, y: int) -> None:
        self._move(x, y)
        self._focus_under_pointer(x, y)
        self._run("click", "--repeat", "2", "--delay", "120", "1")

    def right_click(self, x: int, y: int) -> None:
        self._move(x, y)
        self._focus_under_pointer(x, y)
        self._run("click", "3")

    def type_text(self, text: str) -> None:
        self._run("type", "--clearmodifiers", "--delay", "20", text)

    def press(self, key: str) -> None:
        self._run("key", "--clearmodifiers", xdo_key(key))

    def hotkey(self, keys: List[str]) -> None:
        self._run("key", "--clearmodifiers", "+".join(xdo_key(k) for k in keys))

    def scroll(self, clicks: int) -> None:
        button = "4" if clicks > 0 else "5"
        for _ in range(abs(clicks)):
            self._run("click", "--repeat", "1", button)


class Executor:
    """Performs actions through the best input backend available.

    In dry-run mode it describes the action and touches nothing at all: no backend
    is even loaded, so a dry run works on a machine with no input library installed.
    """

    def __init__(self, dry_run: bool = False, pause: float = 0.35, backend: Optional[str] = None):
        self.dry_run = dry_run
        self.pause = pause
        self.preferred = backend
        self._impl: Optional[Any] = None
        self._gui = None  # stays None until a real action needs an input backend

    def backend_name(self) -> str:
        return self._resolve().name

    def _resolve(self):
        if self._impl is not None:
            return self._impl
        errors: List[str] = []
        if self.preferred in (None, "auto", "pyautogui"):
            try:
                self._impl = PyAutoGUIBackend(self.pause)
                self._gui = self._impl
                return self._impl
            except BaseException as exc:  # noqa: BLE001 - pyautogui exits instead of raising
                errors.append(f"pyautogui: {exc}")
        if self.preferred in (None, "auto", "xdotool") and sys.platform.startswith("linux") and shutil.which("xdotool"):
            try:
                self._impl = XdotoolBackend(self.pause)
                self._gui = self._impl
                return self._impl
            except BaseException as exc:  # noqa: BLE001
                errors.append(f"xdotool: {exc}")
        raise RuntimeError(
            "no input backend available ("
            + "; ".join(errors or ["pyautogui and xdotool are both missing"])
            + "). Install one with `pip install pyautogui`, or use --dry-run."
        )

    def perform(self, action: Dict[str, Any]) -> str:
        kind = action["action"]
        described = describe_action(action)
        if self.dry_run or kind == "done":
            return described

        if kind == "open":
            self._open_app(action["app"])
            return described
        if kind == "wait":
            time.sleep(action["seconds"])
            return described

        backend = self._resolve()
        if kind == "click":
            backend.click(action["x"], action["y"])
        elif kind == "double_click":
            backend.double_click(action["x"], action["y"])
        elif kind == "right_click":
            backend.right_click(action["x"], action["y"])
        elif kind == "type":
            backend.type_text(action["text"])
        elif kind == "press":
            backend.press(action["key"])
        elif kind == "hotkey":
            backend.hotkey(action["keys"])
        elif kind == "scroll":
            backend.scroll(action["clicks"])
        return described

    def _open_app(self, app: str) -> None:
        """Launch an application or a link with the platform's own opener."""
        platform = _platform_key()
        target = APP_ALIASES.get(app.lower(), {}).get(platform, app)
        if platform == "win":
            if target.startswith("start "):
                os.startfile(target[len("start "):])
            else:
                subprocess.Popen(["cmd", "/c", "start", "", target], shell=False)
        elif platform == "darwin":
            subprocess.Popen(["open", "-a", target])
        else:
            if target.startswith("http"):
                subprocess.Popen(["xdg-open", target])
            else:
                subprocess.Popen([target])

# --------------------------------------------------------------------------------------
# safety
# --------------------------------------------------------------------------------------

RISKY_WORDS = {
    "send", "submit", "delete", "remove", "erase", "discard", "pay", "payment", "buy",
    "purchase", "order", "checkout", "transfer", "post", "publish", "upload", "share",
    "confirm", "subscribe", "unsubscribe", "uninstall", "format", "approve", "allow",
    "grant", "sign in", "log in", "login", "password", "passcode", "pin", "otp",
    "one time code", "card", "cvv", "cvc", "expiry", "bank", "upi", "ifsc",
    "account number", "security code", "wallet", "refund", "cancel booking",
}

# text that looks like a secret should never be typed without a human looking
SECRET_PATTERNS = (
    r"\b\d{12,19}\b",            # card-like digit run
    r"\b\d{3,4}\s*/\s*\d{2,4}\b",  # expiry 12/28
    r"\b\d{4,8}\b(?=.*code)",   # otp-ish
)


def looks_secret(text: str) -> bool:
    lowered = text.lower()
    if any(word in lowered for word in ("password", "passwd", "cvv", "cvc", "pin ")):
        return True
    return any(re.search(pattern, lowered) for pattern in SECRET_PATTERNS)


def classify_action(action: Dict[str, Any]) -> Tuple[bool, str]:
    """Is this action risky enough to need a human yes? Conservative on purpose.

    Returns (risky, reason). Anything we cannot read clearly is treated as risky:
    a missed prompt costs the user a click, a missed delete costs them their work.
    """
    kind = action.get("action", "")
    label = str(action.get("label", "")).strip()
    why = str(action.get("why", "")).strip()
    text = str(action.get("text", ""))
    haystack = f"{label} {why}".lower().strip()

    if kind in {"wait", "done", "scroll"}:
        return False, ""

    if kind == "type":
        if looks_secret(text):
            return True, "types something that looks like a password or card detail"
        for word in RISKY_WORDS:
            if word in haystack:
                return True, f'types into something described as "{word}"'
        return False, ""

    if kind in {"click", "double_click", "right_click", "press", "hotkey"}:
        if not haystack:
            return True, "no description of what it is clicking, so it cannot be checked"
        for word in RISKY_WORDS:
            if word in haystack:
                return True, f'acts on something described as "{word}"'
        return False, ""

    if kind == "open":
        app = str(action.get("app", "")).lower()
        if app.startswith("http") or app.startswith("www"):
            return True, "opens a link"
        return False, ""

    return True, f"unrecognised action {kind!r}"




class StopController:
    """Escape hatch: stop file, ctrl+alt+q, double Esc, and pyautogui's corner failsafe."""

    def __init__(self, stop_file: str = STOP_FILE):
        self.stop_file = Path(stop_file)
        self.reason: Optional[str] = None
        self._hotkey_ready = False
        try:  # optional dependency, Windows-friendly
            import keyboard  # type: ignore

            keyboard.add_hotkey("ctrl+alt+q", self._trip, args=("ctrl+alt+q pressed",))
            self._last_esc = 0.0

            def on_esc(_event) -> None:
                now = time.time()
                if now - self._last_esc < 0.8:
                    self._trip("double Esc pressed")
                self._last_esc = now

            keyboard.on_press_key("esc", on_esc, suppress=False)
            self._hotkey_ready = True
        except BaseException:
            self._hotkey_ready = False

    def _trip(self, reason: str) -> None:
        if self.reason is None:
            self.reason = reason

    @property
    def hotkey_ready(self) -> bool:
        return self._hotkey_ready

    def should_stop(self) -> bool:
        if self.reason:
            return True
        if self.stop_file.exists():
            self.reason = f"{self.stop_file.name} found"
            return True
        return False


# --------------------------------------------------------------------------------------
# providers
# --------------------------------------------------------------------------------------

SYSTEM_PROMPT = """You are ScreenPilot, an agent that controls a {platform} desktop for a user.

You see one screenshot per turn. Reply with exactly one JSON object and nothing else:
  {{"action": "click", "x": 412, "y": 233}}
  {{"action": "double_click", "x": 412, "y": 233}}
  {{"action": "right_click", "x": 412, "y": 233}}
  {{"action": "type", "text": "hello"}}
  {{"action": "press", "key": "enter"}}
  {{"action": "hotkey", "keys": ["ctrl", "s"]}}
  {{"action": "scroll", "clicks": -3}}
  {{"action": "open", "app": "notepad"}}
  {{"action": "wait", "seconds": 1.5}}
  {{"action": "done", "summary": "what you achieved"}}

The screenshot you receive is {width}x{height} pixels. Give click coordinates in that same
{width}x{height} space, origin at the top-left corner.

Rules:
- One small action per turn, then look at the next screenshot before deciding again.
- Click the middle of a control, not its edge.
- Every click, press and hotkey needs a short "label": the text on the control you are
  acting on, exactly as it reads on screen, and a one line "why". A person uses these to
  decide whether to approve the step, so a wrong or missing label will block you.
- Prefer a keyboard shortcut over hunting for a menu.
- Never type passwords, card numbers or other secrets.
- If the screen does not show what you expected, say so in the next action you take
  (for example wait, or press escape) instead of repeating the same click.
- When the task is finished, reply with the done action and a one-line summary.

Task: {task}"""


def build_prompt(task: str, shot: Shot) -> str:
    return SYSTEM_PROMPT.format(
        platform=_platform_key(),
        width=shot.model_size[0],
        height=shot.model_size[1],
        task=task,
    )


def history_text(history: List[str]) -> str:
    if not history:
        return "Nothing done yet. This is step 1."
    return "Steps so far:\n" + "\n".join(history[-12:])


# --------------------------------------------------------------------------------------
# voice
# --------------------------------------------------------------------------------------

VOICE_SAMPLE_RATE = 16000


def wav_bytes(samples: bytes, samplerate: int = VOICE_SAMPLE_RATE, channels: int = 1) -> bytes:
    """Wrap raw 16-bit PCM in a RIFF/WAVE header, so providers get a real audio file."""
    import struct

    byte_rate = samplerate * channels * 2
    header = b"RIFF" + struct.pack("<I", 36 + len(samples)) + b"WAVE"
    header += b"fmt " + struct.pack("<IHHIIHH", 16, 1, channels, samplerate, byte_rate, channels * 2, 16)
    header += b"data" + struct.pack("<I", len(samples))
    return header + samples


class Recorder:
    """Push-to-talk recorder. Needs `sounddevice` and a microphone; Windows has both."""

    def __init__(self, samplerate: int = VOICE_SAMPLE_RATE):
        self.samplerate = samplerate
        self._stream = None
        self._frames: List[bytes] = []

    @staticmethod
    def available() -> bool:
        try:
            import sounddevice  # type: ignore

            return bool(sounddevice.query_devices(kind="input"))
        except BaseException:  # noqa: BLE001 - missing package or no device
            return False

    def start(self) -> None:
        import sounddevice  # type: ignore

        self._frames = []

        def callback(indata, _frames, _time, _status):
            self._frames.append(bytes(indata))

        self._stream = sounddevice.RawInputStream(
            samplerate=self.samplerate, channels=1, dtype="int16", callback=callback
        )
        self._stream.start()

    def stop(self) -> bytes:
        if self._stream is not None:
            self._stream.stop()
            self._stream.close()
            self._stream = None
        return wav_bytes(b"".join(self._frames), self.samplerate)


def transcribe_offline(audio: bytes, model_size: str = "base") -> str:
    """Fully local speech to text with faster-whisper. One-time model download."""
    import tempfile

    try:
        from faster_whisper import WhisperModel  # type: ignore
    except ImportError as exc:
        raise RuntimeError(
            "the offline voice path needs faster-whisper: pip install faster-whisper"
        ) from exc

    with tempfile.NamedTemporaryFile(suffix=".wav", delete=False) as handle:
        handle.write(audio)
        path = handle.name
    try:
        model = WhisperModel(model_size, device="cpu", compute_type="int8")
        segments, _info = model.transcribe(path, language=None)
        return " ".join(segment.text.strip() for segment in segments).strip()
    finally:
        try:
            os.unlink(path)
        except OSError:
            pass


class Provider:
    name = "base"

    def decide(self, task: str, shot: Shot, history: List[str]) -> Dict[str, Any]:
        raise NotImplementedError


# a provider hiccup should not throw away a run that is already halfway through a task
TRANSIENT_STATUS = {408, 425, 429, 500, 502, 503, 504}
MAX_RETRY_WAIT = 20.0
PROVIDER_ATTEMPTS = 3


def _retry_wait(attempt: int, retry_after: Optional[str] = None) -> float:
    """Seconds to wait before the next try: the server's own hint, else exponential backoff."""
    if retry_after:
        try:
            return max(0.0, min(MAX_RETRY_WAIT, float(retry_after)))
        except ValueError:
            pass
    return min(MAX_RETRY_WAIT, 1.5 * (2 ** (attempt - 1)))


def _post_json(
    url: str,
    body: Dict[str, Any],
    headers: Dict[str, str],
    timeout: int = 90,
    attempts: int = PROVIDER_ATTEMPTS,
    sleep: Any = time.sleep,
) -> Dict[str, Any]:
    """POST one JSON body and return the decoded reply, retrying transient failures.

    A 429 or a 5xx from a provider is usually a rate limit or a hiccup, not a bad request,
    and dropping the run there throws away every step already done. A bad request (any
    other 4xx) is not retried: the same body would fail again and the user would wait for it.
    """
    payload = json.dumps(body).encode("utf-8")
    last_error = "no attempt was made"
    for attempt in range(1, max(1, attempts) + 1):
        request = urllib.request.Request(url, data=payload, headers=headers, method="POST")
        try:
            with urllib.request.urlopen(request, timeout=timeout) as response:
                return json.loads(response.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            detail = exc.read().decode("utf-8", errors="replace")[:400]
            last_error = f"{exc.code} from {url}: {detail}"
            retry_after = exc.headers.get("Retry-After") if exc.headers else None
            if exc.code not in TRANSIENT_STATUS or attempt >= attempts:
                raise RuntimeError(last_error) from exc
            sleep(_retry_wait(attempt, retry_after))
        except (urllib.error.URLError, TimeoutError, ConnectionError) as exc:
            reason = getattr(exc, "reason", exc)
            last_error = f"could not reach {url}: {reason}"
            if attempt >= attempts:
                raise RuntimeError(last_error) from exc
            sleep(_retry_wait(attempt))
    raise RuntimeError(last_error)


class GeminiProvider(Provider):
    """Google AI Studio free tier. Vision capable, one REST call per step."""

    name = "gemini"

    def __init__(self, api_key: str, model: str = "", base_url: str = "", audio: bytes = b""):
        if not api_key:
            raise RuntimeError("GEMINI_API_KEY is not set. Get a free key at https://aistudio.google.com/apikey")
        self.api_key = api_key
        self.model = model or os.environ.get("SCREENPILOT_MODEL") or "gemini-2.0-flash"
        # spoken task: sent with the first screenshot, then never again
        self._pending_audio = audio
        self.base_url = (base_url or os.environ.get("SCREENPILOT_GEMINI_BASE") or "https://generativelanguage.googleapis.com/v1beta").rstrip("/")

    def decide(self, task: str, shot: Shot, history: List[str]) -> Dict[str, Any]:
        parts: List[Dict[str, Any]] = [
            {"text": history_text(history) + "\nWhat is the next single action?"},
            {
                "inline_data": {
                    "mime_type": "image/png",
                    "data": base64.b64encode(shot.png_bytes()).decode("ascii"),
                }
            },
        ]
        if self._pending_audio:
            # the spoken task travels with the first screenshot, so one call carries both
            parts.insert(
                0,
                {
                    "inline_data": {
                        "mime_type": "audio/wav",
                        "data": base64.b64encode(self._pending_audio).decode("ascii"),
                    }
                },
            )
            self._pending_audio = b""
        body = {
            "system_instruction": {"parts": [{"text": build_prompt(task, shot)}]},
            "contents": [{"role": "user", "parts": parts}],
            "generationConfig": {"temperature": 0.1, "maxOutputTokens": 400},
        }
        data = _post_json(
            f"{self.base_url}/models/{self.model}:generateContent",
            body,
            {"Content-Type": "application/json", "x-goog-api-key": self.api_key},
        )
        try:
            text = data["candidates"][0]["content"]["parts"][0]["text"]
        except (KeyError, IndexError, TypeError) as exc:
            raise ActionError(f"unexpected Gemini reply: {json.dumps(data)[:300]}") from exc
        return extract_json(text)


class OpenAICompatProvider(Provider):
    """Any OpenAI-compatible endpoint: OpenAI, Groq, OpenRouter, vLLM, LM Studio, Ollama."""

    name = "openai"

    def __init__(self, api_key: str = "", model: str = "", base_url: str = ""):
        self.api_key = api_key or os.environ.get("OPENAI_API_KEY", "")
        self.model = model or os.environ.get("SCREENPILOT_MODEL") or "gpt-4o-mini"
        self.base_url = (base_url or os.environ.get("SCREENPILOT_OPENAI_BASE") or "https://api.openai.com/v1").rstrip("/")
        if not self.api_key and "localhost" not in self.base_url and "127.0.0.1" not in self.base_url:
            raise RuntimeError("OPENAI_API_KEY is not set (or point SCREENPILOT_OPENAI_BASE at a local server)")

    def decide(self, task: str, shot: Shot, history: List[str]) -> Dict[str, Any]:
        body = {
            "model": self.model,
            "temperature": 0.1,
            "max_tokens": 400,
            "messages": [
                {"role": "system", "content": build_prompt(task, shot)},
                {
                    "role": "user",
                    "content": [
                        {"type": "text", "text": history_text(history) + "\nWhat is the next single action?"},
                        {
                            "type": "image_url",
                            "image_url": {
                                "url": "data:image/png;base64," + base64.b64encode(shot.png_bytes()).decode("ascii")
                            },
                        },
                    ],
                },
            ],
        }
        headers = {"Content-Type": "application/json"}
        if self.api_key:
            headers["Authorization"] = f"Bearer {self.api_key}"
        data = _post_json(f"{self.base_url}/chat/completions", body, headers)
        try:
            text = data["choices"][0]["message"]["content"]
        except (KeyError, IndexError, TypeError) as exc:
            raise ActionError(f"unexpected chat completion reply: {json.dumps(data)[:300]}") from exc
        if isinstance(text, list):  # some servers return content parts
            text = "".join(part.get("text", "") for part in text if isinstance(part, dict))
        return extract_json(text)


class DemoProvider(Provider):
    """Scripted provider: replays a plan file so anyone can try ScreenPilot with no API key."""

    name = "demo"

    def __init__(self, plan: Optional[List[Dict[str, Any]]] = None, plan_file: str = ""):
        if plan is None:
            if plan_file:
                plan = json.loads(Path(plan_file).read_text(encoding="utf-8"))
            else:
                plan = DEFAULT_DEMO_PLAN
        if not isinstance(plan, list):
            raise RuntimeError("demo plan must be a JSON list of actions")
        self.plan = plan
        self.index = 0

    def decide(self, task: str, shot: Shot, history: List[str]) -> Dict[str, Any]:
        if self.index >= len(self.plan):
            return {"action": "done", "summary": "demo plan finished"}
        action = self.plan[self.index]
        self.index += 1
        return dict(action)


DEFAULT_DEMO_PLAN: List[Dict[str, Any]] = [
    {"action": "open", "app": "notepad"},
    {"action": "wait", "seconds": 1.5},
    {"action": "type", "text": "Hello from ScreenPilot"},
    {"action": "done", "summary": "Opened Notepad and typed a line."},
]


def make_provider(cfg: Config, plan_file: str = "", audio: bytes = b"") -> Provider:
    provider = (cfg.provider or "gemini").lower()
    if provider == "demo":
        return DemoProvider(plan_file=plan_file)
    if provider == "gemini":
        return GeminiProvider(api_key=os.environ.get("GEMINI_API_KEY", ""), model=cfg.model, audio=audio)
    if provider in {"openai", "openai-compatible", "groq", "openrouter"}:
        return OpenAICompatProvider(api_key=os.environ.get("OPENAI_API_KEY", ""), model=cfg.model)
    if provider == "ollama":
        return OpenAICompatProvider(
            api_key=os.environ.get("OPENAI_API_KEY", "ollama"),
            model=cfg.model or os.environ.get("SCREENPILOT_MODEL", "llava"),
            base_url=os.environ.get("SCREENPILOT_OPENAI_BASE", "http://localhost:11434/v1"),
        )
    raise RuntimeError(f"unknown provider {cfg.provider!r}. Use gemini, openai, ollama or demo.")


# --------------------------------------------------------------------------------------
# run log
# --------------------------------------------------------------------------------------


def now_iso() -> str:
    return datetime.now().astimezone().isoformat(timespec="seconds")


class StepLogger:
    """One JSON line per event, written as it happens, so a run can always be reviewed."""

    def __init__(self, log_dir: Path, task: str, dry_run: bool, provider: str):
        log_dir = Path(log_dir)
        log_dir.mkdir(parents=True, exist_ok=True)
        stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
        self.path = log_dir / f"run-{stamp}.jsonl"
        suffix = 1
        while self.path.exists():  # two runs inside one second still get their own file
            suffix += 1
            self.path = log_dir / f"run-{stamp}-{suffix}.jsonl"
        self._fh = self.path.open("a", encoding="utf-8")
        self.write(
            {
                "event": "start",
                "task": task,
                "dry_run": dry_run,
                "provider": provider,
                "version": __version__,
                "platform": sys.platform,
                "python": sys.version.split()[0],
                "time": now_iso(),
            }
        )

    def write(self, record: Dict[str, Any]) -> None:
        self._fh.write(json.dumps(record, ensure_ascii=False) + "\n")
        self._fh.flush()

    def close(self) -> None:
        try:
            self._fh.close()
        except Exception:
            pass


# --------------------------------------------------------------------------------------
# the agent loop
# --------------------------------------------------------------------------------------


@dataclass
class RunResult:
    steps: int
    summary: str
    stopped_reason: str
    log_path: Optional[str] = None
    actions: List[Dict[str, Any]] = None  # type: ignore[assignment]

    def __post_init__(self) -> None:
        if self.actions is None:
            self.actions = []

    @property
    def finished(self) -> bool:
        return self.stopped_reason == "done"


def run_task(
    task: str,
    provider: Provider,
    executor: Executor,
    max_steps: int = DEFAULT_MAX_STEPS,
    logger: Optional[StepLogger] = None,
    stop: Optional[StopController] = None,
    capture=None,
    echo=print,
    repeat_limit: int = 3,
    bad_reply_limit: int = 3,
    approve: Optional[Any] = None,
) -> RunResult:
    """Capture, decide, act, repeat. Every step is validated before anything happens."""
    capture = capture or capture_screen
    stop = stop or StopController()
    history: List[str] = []
    actions: List[Dict[str, Any]] = []
    summary = ""
    reason = "step limit reached"
    recent: List[str] = []
    bad_replies = 0

    for step in range(1, max_steps + 1):
        if stop.should_stop():
            reason = f"stopped by user ({stop.reason})"
            break

        try:
            shot = capture()
        except Exception as exc:  # noqa: BLE001 - a broken capture ends the run cleanly
            reason = f"screen capture failed: {exc}"
            echo(f"[screenpilot] {reason}")
            break

        try:
            raw = provider.decide(task, shot, history)
            action = validate_action(raw, shot)
            bad_replies = 0
        except ActionError as exc:
            bad_replies += 1
            history.append(f"step {step}: your reply was rejected ({exc})")
            if logger:
                logger.write({"event": "rejected", "step": step, "error": str(exc), "time": now_iso()})
            echo(f"[{step}] rejected: {exc}")
            if bad_replies >= bad_reply_limit:
                reason = f"model kept replying with invalid actions: {exc}"
                break
            continue
        except Exception as exc:  # noqa: BLE001 - network or provider failure
            reason = f"provider error: {exc}"
            echo(f"[screenpilot] {reason}")
            if logger:
                logger.write({"event": "provider_error", "step": step, "error": str(exc), "time": now_iso()})
            break

        described = describe_action(action)
        if action["action"] == "done":
            summary = action.get("summary", "")
            actions.append(action)
            echo(f"[{step}] done: {summary}")
            if logger:
                logger.write({"event": "done", "step": step, "summary": summary, "time": now_iso()})
            reason = "done"
            break

        key = described
        recent.append(key)
        if len(recent) >= repeat_limit and len(set(recent[-repeat_limit:])) == 1:
            reason = f"stopped: same action repeated {repeat_limit} times ({key})"
            echo(f"[screenpilot] {reason}")
            if logger:
                logger.write({"event": "loop_guard", "step": step, "action": described, "time": now_iso()})
            break

        if not executor.dry_run:
            risky, gate_reason = classify_action(action)
            if risky:
                decision = "stop"
                if approve is not None:
                    try:
                        decision = approve(described, gate_reason)
                    except Exception as exc:  # noqa: BLE001 - a broken prompt must not auto-approve
                        echo(f"[screenpilot] approval failed, stopping: {exc}")
                        decision = "stop"
                if logger:
                    logger.write(
                        {
                            "event": "approval",
                            "step": step,
                            "action": described,
                            "reason": gate_reason,
                            "decision": decision,
                            "time": now_iso(),
                        }
                    )
                if decision == "stop":
                    reason_text = f"risky action not approved: {described} ({gate_reason})"
                    echo(f"[screenpilot] {reason_text}")
                    reason = reason_text
                    break
                if decision == "skip":
                    echo(f"[{step}] skipped: {described} ({reason})")
                    history.append(f"step {step}: skipped {described} because {gate_reason}")
                    continue
                echo(f"[{step}] approved: {described} ({gate_reason})")

        try:
            outcome = executor.perform(action)
        except Exception as exc:  # noqa: BLE001 - pyautogui failsafe and friends land here
            reason = f"action failed: {exc}"
            echo(f"[{step}] {described} -> failed: {exc}")
            if logger:
                logger.write({"event": "action_failed", "step": step, "action": described, "error": str(exc), "time": now_iso()})
            break

        actions.append(action)
        prefix = "would " if executor.dry_run else ""
        echo(f"[{step}] {prefix}{outcome}")
        history.append(f"step {step}: {outcome}")
        if logger:
            logger.write(
                {
                    "event": "step",
                    "step": step,
                    "action": action,
                    "described": described,
                    "dry_run": executor.dry_run,
                    "time": now_iso(),
                }
            )
        time.sleep(0.2)

    if logger:
        logger.write({"event": "end", "reason": reason, "summary": summary, "steps": len(actions), "time": now_iso()})
    return RunResult(steps=len(actions), summary=summary, stopped_reason=reason, actions=actions)


# --------------------------------------------------------------------------------------
# doctor
# --------------------------------------------------------------------------------------


def doctor(echo=print) -> int:
    echo(f"ScreenPilot {__version__}")
    echo(f"  platform      : {sys.platform} ({_platform_key()})")
    echo(f"  python        : {sys.version.split()[0]}")
    import importlib.util

    optional = []
    for module in ("PIL", "mss", "pyautogui", "keyboard"):
        found = importlib.util.find_spec(module) is not None if module != "PIL" else importlib.util.find_spec("PIL") is not None
        optional.append(f"{module}={'ok' if found else 'missing'}")
    echo("  modules       : " + ", ".join(optional))
    echo(f"  display       : {os.environ.get('DISPLAY', '(none)')}")
    provider = os.environ.get("SCREENPILOT_PROVIDER", "gemini")
    echo(f"  provider      : {provider}")
    if provider == "gemini":
        echo(f"  GEMINI_API_KEY: {'set' if os.environ.get('GEMINI_API_KEY') else 'missing'}")
    elif provider in {"openai", "openai-compatible", "ollama"}:
        echo(f"  OPENAI_API_KEY: {'set' if os.environ.get('OPENAI_API_KEY') else 'missing'}")
        echo(f"  base url      : {os.environ.get('SCREENPILOT_OPENAI_BASE', 'https://api.openai.com/v1')}")
    elif provider == "demo":
        echo("  demo provider : no key needed")
    try:
        echo(f"  input backend : {Executor().backend_name()}")
    except Exception as exc:  # noqa: BLE001
        echo(f"  input backend : none ({exc})")
    try:
        shot = capture_screen()
        echo(f"  screen        : {shot.screen_size[0]}x{shot.screen_size[1]}, model sees {shot.model_size[0]}x{shot.model_size[1]} (scale {shot.scale:.2f})")
    except Exception as exc:  # noqa: BLE001
        echo(f"  screen        : capture failed ({exc})")
    echo(f"  stop hotkey   : {'ready (ctrl+alt+q, double Esc)' if StopController().hotkey_ready else 'keyboard module missing, use the top-left corner or Ctrl+C'}")
    return 0


# --------------------------------------------------------------------------------------
# command line
# --------------------------------------------------------------------------------------


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="screenpilot",
        description="A Windows-first AI agent that looks at your screen and acts on it.",
    )
    parser.add_argument("--version", action="version", version=f"screenpilot {__version__}")
    sub = parser.add_subparsers(dest="command")

    run = sub.add_parser("run", help="run one task")
    run.add_argument("task", help='what to do, e.g. "open notepad and type hello"')
    run.add_argument("--dry-run", action="store_true", help="show every step without touching mouse or keyboard")
    run.add_argument("--max-steps", type=int, default=None, help=f"hard step limit (default {DEFAULT_MAX_STEPS})")
    run.add_argument("--provider", default=None, help="gemini | openai | ollama | demo")
    run.add_argument("--model", default=None, help="model id for the chosen provider")
    run.add_argument("--plan", default="", help="JSON plan file for the demo provider")
    run.add_argument("--log-dir", default=None, help="where to write the per-run JSONL log")
    run.add_argument(
        "--yes",
        action="store_true",
        help="approve risky actions without asking (send, delete, pay, submit). Use only on a screen you trust",
    )

    sub.add_parser("doctor", help="check dependencies, screen capture and provider settings")
    sub.add_parser("selftest", help="run the built-in test suite (no GUI, no key needed)")
    return parser


def ask_approval(described: str, reason: str) -> str:
    """Ask a human before a risky step. No terminal means no approval, which means stop."""
    if not sys.stdin or not sys.stdin.isatty():
        print(f"screenpilot: needs approval and there is no terminal to ask in: {described} ({reason})")
        return "stop"
    print(f"\n  about to: {described}")
    print(f"  why this needs you: {reason}")
    answer = input("  [a]pprove once, [s]kip this step, [x] stop: ").strip().lower()
    if answer.startswith("a"):
        return "approve"
    if answer.startswith("s"):
        return "skip"
    return "stop"


def main(argv: Optional[List[str]] = None) -> int:
    load_dotenv()
    parser = build_parser()
    args = parser.parse_args(argv)

    if args.command == "selftest":
        import unittest

        suite = unittest.defaultTestLoader.loadTestsFromTestCase(SelfTest)
        result = unittest.TextTestRunner(verbosity=2).run(suite)
        return 0 if result.wasSuccessful() else 1

    if args.command == "doctor":
        return doctor()

    if args.command != "run":
        parser.print_help()
        return 2

    cfg = Config.from_env(
        provider=args.provider,
        model=args.model,
        max_steps=args.max_steps,
        dry_run=args.dry_run or None,
        log_dir=Path(args.log_dir) if args.log_dir else None,
    )
    if args.dry_run:
        cfg.dry_run = True

    try:
        provider = make_provider(cfg, plan_file=args.plan)
    except RuntimeError as exc:
        print(f"screenpilot: {exc}", file=sys.stderr)
        return 2

    executor = Executor(dry_run=cfg.dry_run)
    logger = StepLogger(cfg.log_dir, args.task, cfg.dry_run, provider.name)
    print(f"ScreenPilot {__version__} | provider={provider.name} | dry_run={cfg.dry_run} | max_steps={cfg.max_steps}")
    print(f"task: {args.task}")
    print(f"log : {logger.path}")
    if cfg.dry_run:
        print("dry run: nothing will be clicked or typed. The screen will not change, so the model may repeat itself.")
    result = run_task(
        args.task,
        provider,
        executor,
        max_steps=cfg.max_steps,
        logger=logger,
        approve=None if args.yes else ask_approval,
    )
    logger.close()
    print(f"finished: {result.stopped_reason} | steps={result.steps} | log={logger.path}")
    if result.finished:
        return 0
    return 1


# --------------------------------------------------------------------------------------
# built-in tests: python screenpilot.py selftest
# --------------------------------------------------------------------------------------


try:  # tests are part of the file on purpose: one file, and it can prove itself
    import unittest
    from unittest import mock

    class FakeCapture:
        """A screenshot that needs no display."""

        def __init__(self, screen=(1920, 1080), model=(1280, 720)):
            from PIL import Image

            self.shot = Shot(
                image=Image.new("RGB", screen, "white"),
                model_image=Image.new("RGB", model, "white"),
                screen_size=screen,
                model_size=model,
            )

        def __call__(self) -> "Shot":
            return self.shot

    class SelfTest(unittest.TestCase):
        def test_extract_json_plain(self):
            self.assertEqual(extract_json('{"action": "click", "x": 1, "y": 2}'), {"action": "click", "x": 1, "y": 2})

        def test_extract_json_fenced_with_prose(self):
            reply = 'Sure.\n```json\n{"action": "type", "text": "hi"}\n```\nDone.'
            self.assertEqual(extract_json(reply), {"action": "type", "text": "hi"})

        def test_extract_json_keeps_braces_inside_strings(self):
            self.assertEqual(extract_json('{"action": "type", "text": "a {b} c"}')["text"], "a {b} c")

        def test_extract_json_rejects_garbage(self):
            with self.assertRaises(ActionError):
                extract_json("I will click the button now.")
            with self.assertRaises(ActionError):
                extract_json("")

        def test_coordinates_are_scaled_to_the_screen(self):
            shot = FakeCapture().shot
            action = validate_action({"action": "click", "x": 640, "y": 360}, shot)
            self.assertEqual((action["x"], action["y"]), (960, 540))

        def test_coordinates_outside_the_screenshot_are_rejected(self):
            shot = FakeCapture().shot
            with self.assertRaises(ActionError):
                validate_action({"action": "click", "x": 2000, "y": 10}, shot)
            with self.assertRaises(ActionError):
                validate_action({"action": "click", "x": -5, "y": 10}, shot)

        def test_unknown_action_is_rejected(self):
            shot = FakeCapture().shot
            with self.assertRaises(ActionError):
                validate_action({"action": "delete_everything"}, shot)

        def test_type_action_limits(self):
            shot = FakeCapture().shot
            with self.assertRaises(ActionError):
                validate_action({"action": "type", "text": ""}, shot)
            with self.assertRaises(ActionError):
                validate_action({"action": "type", "text": "x" * 2001}, shot)

        def test_hotkey_rules(self):
            shot = FakeCapture().shot
            self.assertEqual(validate_action({"action": "hotkey", "keys": ["ctrl", "s"]}, shot)["keys"], ["ctrl", "s"])
            self.assertEqual(validate_action({"action": "hotkey", "keys": "ctrl+shift+t"}, shot)["keys"], ["ctrl", "shift", "t"])
            with self.assertRaises(ActionError):
                validate_action({"action": "hotkey", "keys": ["s"]}, shot)

        def test_scroll_is_clamped(self):
            shot = FakeCapture().shot
            self.assertEqual(validate_action({"action": "scroll", "clicks": -500}, shot)["clicks"], -15)
            with self.assertRaises(ActionError):
                validate_action({"action": "scroll", "clicks": 0}, shot)

        def test_describe_action_truncates_long_text(self):
            described = describe_action({"action": "type", "text": "x" * 200})
            self.assertLess(len(described), 80)

        def test_dry_run_executor_touches_nothing(self):
            executor = Executor(dry_run=True)
            self.assertEqual(executor.perform({"action": "click", "x": 5, "y": 6}), "click(5, 6)")
            self.assertEqual(executor.perform({"action": "type", "text": "hi"}), "type('hi')")
            self.assertIsNone(executor._gui)

        def test_demo_run_completes_and_writes_a_log(self):
            import tempfile

            with tempfile.TemporaryDirectory() as tmp:
                logger = StepLogger(Path(tmp), "demo task", True, "demo")
                provider = DemoProvider(
                    plan=[{"action": "type", "text": "hello"}, {"action": "done", "summary": "typed hello"}]
                )
                result = run_task(
                    "demo task",
                    provider,
                    Executor(dry_run=True),
                    max_steps=5,
                    logger=logger,
                    capture=FakeCapture(),
                    echo=lambda *_: None,
                )
                logger.close()
                self.assertTrue(result.finished)
                self.assertEqual(result.summary, "typed hello")
                self.assertEqual(result.steps, 2)
                lines = logger.path.read_text(encoding="utf-8").strip().splitlines()
                self.assertGreaterEqual(len(lines), 4)
                self.assertEqual(json.loads(lines[0])["event"], "start")

        def test_step_limit_stops_a_runaway_plan(self):
            plan = [
                {"action": "click", "x": 10, "y": 10},
                {"action": "click", "x": 20, "y": 20},
            ] * 25  # alternating, so the loop guard is not what stops it
            result = run_task(
                "runaway",
                DemoProvider(plan=plan),
                Executor(dry_run=True),
                max_steps=4,
                capture=FakeCapture(),
                echo=lambda *_: None,
            )
            self.assertEqual(result.stopped_reason, "step limit reached")
            self.assertEqual(result.steps, 4)

        def test_loop_guard_stops_repeated_actions(self):
            provider = DemoProvider(plan=[{"action": "click", "x": 100, "y": 100}] * 10)
            result = run_task(
                "loop",
                provider,
                Executor(dry_run=True),
                max_steps=10,
                capture=FakeCapture(),
                echo=lambda *_: None,
            )
            self.assertIn("same action repeated", result.stopped_reason)
            self.assertEqual(result.steps, 2)

        def test_bad_replies_stop_after_the_limit(self):
            class BadProvider(Provider):
                name = "bad"

                def decide(self, task, shot, history):
                    return {"action": "nonsense"}

            result = run_task(
                "bad",
                BadProvider(),
                Executor(dry_run=True),
                max_steps=10,
                capture=FakeCapture(),
                echo=lambda *_: None,
            )
            self.assertIn("invalid actions", result.stopped_reason)

        def test_stop_file_stops_before_the_first_step(self):
            import tempfile

            with tempfile.TemporaryDirectory() as tmp:
                stop_file = Path(tmp) / STOP_FILE
                stop_file.write_text("stop", encoding="utf-8")
                stop = StopController(stop_file=str(stop_file))
                result = run_task(
                    "stop me",
                    DemoProvider(plan=[{"action": "done", "summary": "x"}]),
                    Executor(dry_run=True),
                    max_steps=3,
                    stop=stop,
                    capture=FakeCapture(),
                    echo=lambda *_: None,
                )
                self.assertIn("stopped by user", result.stopped_reason)
                self.assertEqual(result.steps, 0)

        def test_xdotool_key_names(self):
            self.assertEqual(xdo_key("enter"), "Return")
            self.assertEqual(xdo_key("ESC"), "Escape")
            self.assertEqual(xdo_key("ctrl"), "ctrl")
            self.assertEqual(xdo_key("a"), "a")

        def test_executor_reports_when_no_backend_exists(self):
            with self.assertRaises(RuntimeError):
                Executor(backend="definitely-not-a-backend").perform({"action": "click", "x": 1, "y": 1})

        def test_gemini_request_shape(self):
            shot = FakeCapture().shot
            seen = {}

            def fake_post(url, body, headers, timeout=90):
                seen["url"] = url
                seen["body"] = body
                seen["headers"] = headers
                return {"candidates": [{"content": {"parts": [{"text": '{"action":"click","x":10,"y":20}'}]}}]}

            with mock.patch.object(sys.modules[__name__], "_post_json", fake_post):
                provider = GeminiProvider(api_key="test-key", model="gemini-2.0-flash")
                action = provider.decide("open notepad", shot, ["step 1: click(1, 1)"])
            self.assertEqual(action, {"action": "click", "x": 10, "y": 20})
            self.assertTrue(seen["url"].endswith("/models/gemini-2.0-flash:generateContent"))
            self.assertEqual(seen["headers"]["x-goog-api-key"], "test-key")
            self.assertIn("1280x720", seen["body"]["system_instruction"]["parts"][0]["text"])
            parts = seen["body"]["contents"][0]["parts"]
            self.assertEqual(parts[1]["inline_data"]["mime_type"], "image/png")
            self.assertTrue(parts[1]["inline_data"]["data"])

        def test_openai_compatible_request_shape(self):
            shot = FakeCapture().shot
            seen = {}

            def fake_post(url, body, headers, timeout=90):
                seen["url"] = url
                seen["body"] = body
                return {"choices": [{"message": {"content": '```json\n{"action":"press","key":"enter"}\n```'}}]}

            with mock.patch.object(sys.modules[__name__], "_post_json", fake_post):
                provider = OpenAICompatProvider(api_key="", model="llava", base_url="http://localhost:11434/v1")
                action = provider.decide("press enter", shot, [])
            self.assertEqual(action, {"action": "press", "key": "enter"})
            self.assertEqual(seen["url"], "http://localhost:11434/v1/chat/completions")
            self.assertTrue(seen["body"]["messages"][1]["content"][1]["image_url"]["url"].startswith("data:image/png;base64,"))

        def test_wav_bytes_has_a_real_header(self):
            data = wav_bytes(b"\x00\x01" * 8, 16000)
            self.assertTrue(data.startswith(b"RIFF"))
            self.assertEqual(data[8:12], b"WAVE")
            self.assertIn(b"data", data)
            self.assertEqual(len(data), 44 + 16)

        def test_spoken_task_travels_with_the_first_request_only(self):
            shot = FakeCapture().shot
            seen = []

            def fake_post(url, body, headers, timeout=90):
                parts = body["contents"][0]["parts"]
                seen.append([part.get("inline_data", {}).get("mime_type") for part in parts])
                return {"candidates": [{"content": {"parts": [{"text": '{"action":"click","x":1,"y":2}'}]}}]}

            with mock.patch.object(sys.modules[__name__], "_post_json", fake_post):
                provider = GeminiProvider(api_key="k", audio=wav_bytes(b"\x00\x00" * 4))
                provider.decide("task", shot, [])
                provider.decide("task", shot, ["step 1: click(1, 2)"])
            self.assertIn("audio/wav", seen[0])
            self.assertIn("image/png", seen[0])
            self.assertNotIn("audio/wav", seen[1])

        def test_offline_transcription_explains_a_missing_package(self):
            try:
                import faster_whisper  # noqa: F401
            except ImportError:
                with self.assertRaises(RuntimeError):
                    transcribe_offline(b"RIFF0000WAVE")

        def test_gate_flags_send(self):
            risky, reason = classify_action(
                {"action": "click", "x": 1, "y": 2, "label": "Send", "why": "send the message"}
            )
            self.assertTrue(risky)
            self.assertIn("send", reason)

        def test_gate_flags_delete(self):
            risky, _ = classify_action({"action": "click", "x": 1, "y": 2, "label": "Delete file"})
            self.assertTrue(risky)

        def test_gate_flags_pay(self):
            risky, _ = classify_action({"action": "click", "x": 1, "y": 2, "label": "Pay now"})
            self.assertTrue(risky)

        def test_gate_flags_submit_and_secret_typing(self):
            risky, _ = classify_action({"action": "click", "x": 1, "y": 2, "label": "Submit application"})
            self.assertTrue(risky)
            risky, reason = classify_action(
                {"action": "type", "text": "4111 1111 1111 1111", "label": "Card number"}
            )
            self.assertTrue(risky)
            self.assertIn("card", reason)

        def test_gate_flags_a_click_with_no_description(self):
            risky, reason = classify_action({"action": "click", "x": 1, "y": 2})
            self.assertTrue(risky)
            self.assertIn("cannot be checked", reason)

        def test_gate_allows_a_plain_click_and_a_wait(self):
            self.assertFalse(classify_action({"action": "click", "x": 1, "y": 2, "label": "Note"})[0])
            self.assertFalse(classify_action({"action": "wait", "seconds": 1})[0])
            self.assertFalse(classify_action({"action": "done", "summary": "finished"})[0])

        def test_dry_run_never_asks_for_approval(self):
            def must_not_be_called(*_args):
                raise AssertionError("dry run asked for approval")

            plan = [{"action": "click", "x": 5, "y": 5, "label": "Delete file"}]
            result = run_task(
                "dry",
                DemoProvider(plan=plan),
                Executor(dry_run=True),
                max_steps=2,
                capture=FakeCapture(),
                echo=lambda *_: None,
                approve=must_not_be_called,
            )
            self.assertEqual(result.steps, 2)  # the click plus the done reply

        def test_approval_decisions_are_honoured_and_logged(self):
            import tempfile

            class RecordingExecutor(Executor):
                def __init__(self):
                    super().__init__(dry_run=False)
                    self.performed = []

                def perform(self, action):
                    self.performed.append(action["action"])
                    return describe_action(action)

            plan = [
                {"action": "click", "x": 5, "y": 5, "label": "Send"},
                {"action": "click", "x": 6, "y": 6, "label": "Delete"},
                {"action": "done", "summary": "ok"},
            ]
            decisions = iter(["approve", "skip"])
            with tempfile.TemporaryDirectory() as tmp:
                logger = StepLogger(Path(tmp), "gate", False, "demo")
                executor = RecordingExecutor()
                result = run_task(
                    "gate",
                    DemoProvider(plan=plan),
                    executor,
                    max_steps=5,
                    logger=logger,
                    capture=FakeCapture(),
                    echo=lambda *_: None,
                    approve=lambda described, reason: next(decisions),
                )
                logger.close()
                events = [json.loads(line) for line in logger.path.read_text().strip().splitlines()]
            self.assertTrue(result.finished)
            self.assertEqual(executor.performed, ["click"])  # the skip was not performed
            approvals = [event for event in events if event["event"] == "approval"]
            self.assertEqual([event["decision"] for event in approvals], ["approve", "skip"])

        def test_denied_approval_stops_the_run(self):
            plan = [{"action": "click", "x": 5, "y": 5, "label": "Pay now"}]
            result = run_task(
                "denied",
                DemoProvider(plan=plan),
                Executor(dry_run=False),
                max_steps=3,
                capture=FakeCapture(),
                echo=lambda *_: None,
                approve=lambda described, reason: "stop",
            )
            self.assertIn("not approved", result.stopped_reason)
            self.assertEqual(result.steps, 0)

        def test_step_limit_reason_survives_a_real_run(self):
            class RecordingExecutor(Executor):
                def __init__(self):
                    super().__init__(dry_run=False)
                    self.performed = []

                def perform(self, action):
                    self.performed.append(action["action"])
                    return describe_action(action)

            plan = [
                {"action": "click", "x": 10, "y": 10, "label": "Note"},
                {"action": "click", "x": 20, "y": 20, "label": "Note"},
            ] * 10
            result = run_task(
                "cap",
                DemoProvider(plan=plan),
                RecordingExecutor(),
                max_steps=4,
                capture=FakeCapture(),
                echo=lambda *_: None,
            )
            self.assertEqual(result.stopped_reason, "step limit reached")
            self.assertEqual(result.steps, 4)

        def test_step_logger_never_shares_a_file(self):
            import tempfile

            with tempfile.TemporaryDirectory() as tmp:
                first = StepLogger(Path(tmp), "one", True, "demo")
                second = StepLogger(Path(tmp), "two", True, "demo")
                first.close()
                second.close()
                self.assertNotEqual(first.path, second.path)
                self.assertTrue(first.path.exists())
                self.assertTrue(second.path.exists())

        def test_click_on_the_far_edge_is_rejected(self):
            shot = FakeCapture().shot
            with self.assertRaises(ActionError):
                validate_action({"action": "click", "x": shot.model_size[0], "y": 10}, shot)
            with self.assertRaises(ActionError):
                validate_action({"action": "click", "x": 10, "y": shot.model_size[1]}, shot)

        def test_transient_provider_errors_are_retried(self):
            calls = []
            waits = []

            def flaky(url, **kwargs):
                calls.append(url)
                if len(calls) < 3:
                    raise urllib.error.HTTPError(url, 503, "Service Unavailable", {}, io.BytesIO(b"busy"))
                return io.BytesIO(b'{"ok": true}')

            with mock.patch("urllib.request.urlopen", flaky):
                data = _post_json("https://example.test/v1", {"a": 1}, {}, sleep=waits.append)
            self.assertEqual(data, {"ok": True})
            self.assertEqual(len(calls), 3)
            self.assertEqual(len(waits), 2)

        def test_a_bad_request_is_not_retried(self):
            calls = []

            def reject(url, **kwargs):
                calls.append(url)
                raise urllib.error.HTTPError(url, 400, "Bad Request", {}, io.BytesIO(b"nope"))

            with mock.patch("urllib.request.urlopen", reject):
                with self.assertRaises(RuntimeError):
                    _post_json("https://example.test/v1", {}, {}, sleep=lambda _s: None)
            self.assertEqual(len(calls), 1)

        def test_a_rate_limit_gives_up_after_the_last_attempt(self):
            calls = []

            def limited(url, **kwargs):
                calls.append(url)
                raise urllib.error.HTTPError(url, 429, "Too Many Requests", {}, io.BytesIO(b"slow down"))

            with mock.patch("urllib.request.urlopen", limited):
                with self.assertRaises(RuntimeError):
                    _post_json("https://example.test/v1", {}, {}, attempts=3, sleep=lambda _s: None)
            self.assertEqual(len(calls), 3)

        def test_retry_after_header_is_honoured(self):
            import email.message

            headers = email.message.Message()
            headers["Retry-After"] = "7"
            waits = []
            state = {"calls": 0}

            def limited_once(url, **kwargs):
                state["calls"] += 1
                if state["calls"] == 1:
                    raise urllib.error.HTTPError(url, 429, "Too Many Requests", headers, io.BytesIO(b"slow"))
                return io.BytesIO(b'{"ok": true}')

            with mock.patch("urllib.request.urlopen", limited_once):
                _post_json("https://example.test/v1", {}, {}, sleep=waits.append)
            self.assertEqual(waits, [7.0])

        def test_network_errors_are_retried_then_reported(self):
            calls = []

            def offline(url, **kwargs):
                calls.append(url)
                raise urllib.error.URLError("connection refused")

            with mock.patch("urllib.request.urlopen", offline):
                with self.assertRaises(RuntimeError) as caught:
                    _post_json("https://example.test/v1", {}, {}, sleep=lambda _s: None)
            self.assertEqual(len(calls), 3)
            self.assertIn("could not reach", str(caught.exception))

        def test_open_action_reaches_the_opener(self):
            calls = []
            executor = Executor(dry_run=False)
            executor._open_app = lambda app: calls.append(app)  # type: ignore[method-assign]
            described = executor.perform({"action": "open", "app": "notepad"})
            self.assertEqual(calls, ["notepad"])
            self.assertIn("open(notepad)", described)

        def test_provider_factory(self):
            cfg = Config.from_env(provider="demo")
            self.assertIsInstance(make_provider(cfg), DemoProvider)
            with self.assertRaises(RuntimeError):
                make_provider(Config.from_env(provider="nope"))

except ImportError:  # pragma: no cover - unittest is in the standard library, this is belt and braces
    SelfTest = None  # type: ignore[assignment]


if __name__ == "__main__":
    sys.exit(main())
