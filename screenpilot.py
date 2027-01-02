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
import html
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

__version__ = "0.1.7"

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
    window: str = ""

    @classmethod
    def from_env(cls, **overrides: Any) -> "Config":
        cfg = cls(
            provider=os.environ.get("SCREENPILOT_PROVIDER", "gemini"),
            model=os.environ.get("SCREENPILOT_MODEL", ""),
            max_steps=int(os.environ.get("SCREENPILOT_MAX_STEPS", DEFAULT_MAX_STEPS)),
            log_dir=Path(os.environ.get("SCREENPILOT_LOG_DIR", ".screenpilot/logs")),
            window=os.environ.get("SCREENPILOT_WINDOW", ""),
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
    """A screenshot plus the mapping between what the model sees and real screen pixels.

    `origin` is where the captured region starts on screen: (0, 0) for a whole-screen
    capture, and the window's top-left corner for a window capture, so the coordinates
    the model gives inside the picture land on the right pixel of the real screen.
    `label` names the window when only one is shown, and is empty for the whole screen.
    """

    image: Any  # PIL.Image, full resolution
    model_image: Any  # PIL.Image, resized for the model
    screen_size: Tuple[int, int]
    model_size: Tuple[int, int]
    origin: Tuple[int, int] = (0, 0)
    label: str = ""

    @property
    def region_size(self) -> Tuple[int, int]:
        return (self.image.size[0], self.image.size[1])

    @property
    def scale(self) -> float:
        return self.region_size[0] / float(self.model_size[0])

    def to_screen(self, x: float, y: float) -> Tuple[int, int]:
        sx = int(round(x * self.scale)) + self.origin[0]
        sy = int(round(y * self.scale)) + self.origin[1]
        if self.screen_size[0] > 0 and self.screen_size[1] > 0:
            sx = max(0, min(self.screen_size[0] - 1, sx))
            sy = max(0, min(self.screen_size[1] - 1, sy))
        return (sx, sy)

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


def shot_from_image(
    image: Any,
    max_image_width: int = DEFAULT_MAX_IMAGE_WIDTH,
    screen_size: Optional[Tuple[int, int]] = None,
    origin: Tuple[int, int] = (0, 0),
    label: str = "",
) -> Shot:
    """Build a Shot: the picture the model sees, where it came from, and what it is called."""
    screen_size = screen_size or (image.size[0], image.size[1])
    if image.size[0] > max_image_width:
        height = max(1, int(round(image.size[1] * (max_image_width / float(image.size[0])))))
        model_image = image.resize((max_image_width, height))
    else:
        model_image = image.copy()
    return Shot(
        image=image,
        model_image=model_image,
        screen_size=screen_size,
        model_size=(model_image.size[0], model_image.size[1]),
        origin=(int(origin[0]), int(origin[1])),
        label=label,
    )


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
    return shot_from_image(image, max_image_width, screen_size=(image.size[0], image.size[1]))


# --------------------------------------------------------------------------------------
# one window instead of the whole screen
# --------------------------------------------------------------------------------------


def window_title_matches(title: str, wanted: str) -> bool:
    """True when a window title contains what the user asked for, ignoring case and spaces."""
    title = (title or "").strip().lower()
    wanted = (wanted or "").strip().lower()
    if not wanted:
        return False
    return wanted in title


def _screen_size() -> Optional[Tuple[int, int]]:
    """The full screen in pixels, used to clamp clicks so they never leave the display."""
    if sys.platform.startswith("win"):
        try:
            import ctypes

            user32 = ctypes.windll.user32
            width, height = int(user32.GetSystemMetrics(0)), int(user32.GetSystemMetrics(1))
            if width > 0 and height > 0:
                return (width, height)
        except Exception:  # noqa: BLE001 - fall through to the generic path
            pass
    if sys.platform.startswith("linux") and shutil.which("xdotool"):
        try:
            out = subprocess.run(
                ["xdotool", "getdisplaygeometry"], check=True, capture_output=True, text=True
            ).stdout.split()
            if len(out) == 2:
                return (int(out[0]), int(out[1]))
        except Exception:  # noqa: BLE001
            pass
    try:
        from PIL import ImageGrab

        return ImageGrab.grab().size
    except Exception:  # noqa: BLE001 - the caller falls back to the window box
        return None


def find_window_windows(wanted: str) -> Optional[Dict[str, Any]]:
    """Find a visible, unminimised top-level window whose title contains `wanted`."""
    import ctypes

    user32 = ctypes.windll.user32
    found: List[Dict[str, Any]] = []

    class RECT(ctypes.Structure):
        _fields_ = [
            ("left", ctypes.c_int32),
            ("top", ctypes.c_int32),
            ("right", ctypes.c_int32),
            ("bottom", ctypes.c_int32),
        ]

    def callback(hwnd, _param):
        if found or not user32.IsWindowVisible(hwnd) or user32.IsIconic(hwnd):
            return True
        length = user32.GetWindowTextLengthW(hwnd)
        if length <= 0:
            return True
        buffer = ctypes.create_unicode_buffer(length + 1)
        user32.GetWindowTextW(hwnd, buffer, length + 1)
        if not window_title_matches(buffer.value, wanted):
            return True
        rect = RECT()
        if not user32.GetWindowRect(hwnd, ctypes.byref(rect)):
            return True
        width, height = rect.right - rect.left, rect.bottom - rect.top
        if width <= 0 or height <= 0:
            return True
        found.append(
            {
                "title": buffer.value,
                "rect": (int(rect.left), int(rect.top), int(width), int(height)),
                "handle": int(hwnd),
            }
        )
        return True

    prototype = getattr(ctypes, "WINFUNCTYPE", None) or ctypes.CFUNCTYPE
    user32.EnumWindows(prototype(ctypes.c_bool, ctypes.c_void_p, ctypes.c_void_p)(callback), 0)
    return found[0] if found else None


def find_window_x11(wanted: str) -> Optional[Dict[str, Any]]:
    """Find an X11 window by title with xdotool, and read its geometry in screen pixels."""
    if not shutil.which("xdotool"):
        return None
    try:
        ids = subprocess.run(
            ["xdotool", "search", "--onlyvisible", "--name", wanted],
            check=True,
            capture_output=True,
            text=True,
        ).stdout.split()
    except Exception:  # noqa: BLE001 - xdotool exits non-zero when nothing matches
        return None
    for wid in ids:
        try:
            name = subprocess.run(
                ["xdotool", "getwindowname", wid], check=True, capture_output=True, text=True
            ).stdout.strip()
            geo = subprocess.run(
                ["xdotool", "getwindowgeometry", "--shell", wid], check=True, capture_output=True, text=True
            ).stdout
        except Exception:  # noqa: BLE001
            continue
        if not window_title_matches(name, wanted):
            continue
        values = dict(line.split("=", 1) for line in geo.splitlines() if "=" in line)
        try:
            x, y = int(values["X"]), int(values["Y"])
            width, height = int(values["WIDTH"]), int(values["HEIGHT"])
        except (KeyError, ValueError):
            continue
        if width <= 0 or height <= 0:
            continue
        return {"title": name, "rect": (x, y, width, height), "handle": wid}
    return None


def find_window(wanted: str) -> Optional[Dict[str, Any]]:
    """Locate a window by part of its title on the platform this is running on."""
    if not (wanted or "").strip():
        return None
    if sys.platform.startswith("win"):
        return find_window_windows(wanted)
    if sys.platform.startswith("linux"):
        return find_window_x11(wanted)
    return None


def _grab_region_mss(rect: Tuple[int, int, int, int]):
    import mss  # type: ignore
    from PIL import Image

    left, top, width, height = rect
    factory = getattr(mss, "MSS", None) or mss.mss
    with factory() as sct:
        raw = sct.grab({"left": left, "top": top, "width": width, "height": height})
        return Image.frombytes("RGB", raw.size, raw.bgra, "raw", "BGRX")


def _grab_region_pil(rect: Tuple[int, int, int, int]):
    from PIL import ImageGrab

    left, top, width, height = rect
    return ImageGrab.grab(bbox=(left, top, left + width, top + height))


def _grab_region_scrot(rect: Tuple[int, int, int, int]):
    from PIL import Image

    left, top, width, height = rect
    tmp = Path(os.environ.get("TMPDIR", "/tmp")) / "screenpilot-window.png"
    subprocess.run(
        ["scrot", "-a", f"{left},{top},{width},{height}", "-o", str(tmp)], check=True, capture_output=True
    )
    return Image.open(tmp).convert("RGB")


def capture_window(wanted: str, max_image_width: int = DEFAULT_MAX_IMAGE_WIDTH) -> Shot:
    """Capture one window, so the model sees that app and nothing else around it.

    The screenshot is the window's box on screen, and the coordinates the model gives are
    inside that box: Shot.origin puts them back on the real screen before anything moves.
    It is the screen pixels of that box, so a window covering another shows what is
    actually on screen there, and a window that is fully hidden shows the window above it.
    """
    enable_dpi_awareness()
    found = find_window(wanted)
    if not found:
        raise RuntimeError(
            f'no visible window matching "{wanted}". Open that app first, bring it out of the '
            "taskbar, or run without --window to use the whole screen."
        )
    rect = found["rect"]
    errors: List[str] = []
    image = None
    for grab in (_grab_region_mss, _grab_region_pil, _grab_region_scrot):
        try:
            image = grab(rect)
            break
        except Exception as exc:  # noqa: BLE001 - try the next backend
            errors.append(f"{grab.__name__}: {exc}")
    if image is None:
        raise RuntimeError(
            f'could not capture the window "{found["title"]}". Install one backend with '
            "`pip install mss pillow`. Tried: " + "; ".join(errors)
        )
    screen = _screen_size() or (
        max(image.size[0], rect[0] + rect[2]),
        max(image.size[1], rect[1] + rect[3]),
    )
    return shot_from_image(
        image,
        max_image_width,
        screen_size=screen,
        origin=(rect[0], rect[1]),
        label=found["title"],
    )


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


# --------------------------------------------------------------------------------------
# typing text the key map does not have
# --------------------------------------------------------------------------------------

INPUT_KEYBOARD = 1
KEYEVENTF_KEYUP = 0x0002
KEYEVENTF_UNICODE = 0x0004
VK_RETURN = 0x0D
VK_TAB = 0x09


def is_ascii_text(text: str) -> bool:
    """True when pyautogui's own key map can type every character of this text.

    pyautogui.typewrite walks a fixed map of keyboard keys. A Devanagari character, an
    accented letter or an emoji is not in that map, and the character is dropped instead
    of raising: the run looks finished and the text is quietly missing.
    """
    return all(ord(char) < 128 for char in text)


def key_events_for_text(text: str) -> List[Dict[str, int]]:
    """Turn text into the events SendInput needs: characters, plus real Enter and Tab keys.

    A newline sent as a unicode character is not the same thing as pressing Enter, and
    many Windows controls ignore it, so those two characters go out as virtual keys.
    """
    events: List[Dict[str, int]] = []
    for char in text:
        if char == "\n":
            events.append({"type": "vk", "vk": VK_RETURN})
        elif char == "\t":
            events.append({"type": "vk", "vk": VK_TAB})
        else:
            code = ord(char)
            if code > 0xFFFF:  # outside the BMP: UTF-16 needs a surrogate pair
                code -= 0x10000
                events.append({"type": "unicode", "unit": 0xD800 + (code >> 10)})
                events.append({"type": "unicode", "unit": 0xDC00 + (code & 0x3FF)})
            else:
                events.append({"type": "unicode", "unit": code})
    return events


def _windows_input_structs():
    """The INPUT / KEYBDINPUT ctypes layout SendInput expects.

    The fields are fixed-width ctypes types rather than ctypes.wintypes ones, because
    wintypes.LONG and wintypes.DWORD are 8 bytes on a 64-bit Linux host and 4 on Windows:
    with the same types everywhere the layout is the Windows one on every machine, and it
    can be checked without a Windows box.
    """
    import ctypes

    class KEYBDINPUT(ctypes.Structure):
        _fields_ = [
            ("wVk", ctypes.c_uint16),
            ("wScan", ctypes.c_uint16),
            ("dwFlags", ctypes.c_uint32),
            ("time", ctypes.c_uint32),
            ("dwExtraInfo", ctypes.c_void_p),
        ]

    class MOUSEINPUT(ctypes.Structure):
        _fields_ = [
            ("dx", ctypes.c_int32),
            ("dy", ctypes.c_int32),
            ("mouseData", ctypes.c_uint32),
            ("dwFlags", ctypes.c_uint32),
            ("time", ctypes.c_uint32),
            ("dwExtraInfo", ctypes.c_void_p),
        ]

    class HARDWAREINPUT(ctypes.Structure):
        _fields_ = [("uMsg", ctypes.c_uint32), ("wParamL", ctypes.c_uint16), ("wParamH", ctypes.c_uint16)]

    class INPUTUNION(ctypes.Union):
        _fields_ = [("mi", MOUSEINPUT), ("ki", KEYBDINPUT), ("hi", HARDWAREINPUT)]

    class INPUT(ctypes.Structure):
        _fields_ = [("type", ctypes.c_uint32), ("union", INPUTUNION)]

    return ctypes, INPUT, KEYBDINPUT, INPUTUNION


def send_unicode_windows(text: str, per_char_pause: float = 0.01) -> None:
    """Type any text on Windows through SendInput, which is how the OS enters characters itself.

    No key map, no clipboard, no extra dependency: the character code goes straight to the
    focused control, so Hindi, Tamil, accented Latin and emoji all arrive as typed text.
    """
    ctypes, INPUT, KEYBDINPUT, INPUTUNION = _windows_input_structs()
    user32 = ctypes.windll.user32
    for event in key_events_for_text(text):
        if event["type"] == "vk":
            pairs = [(event["vk"], 0, 0)]
        else:
            pairs = [(0, event["unit"], KEYEVENTF_UNICODE)]
        for vk, scan, flags in pairs:
            for phase in (flags, flags | KEYEVENTF_KEYUP):
                payload = INPUTUNION()
                payload.ki = KEYBDINPUT(vk, scan, phase, 0, None)
                record = INPUT(type=INPUT_KEYBOARD, union=payload)
                user32.SendInput(1, ctypes.byref(record), ctypes.sizeof(INPUT))
        if per_char_pause:
            time.sleep(per_char_pause)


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
        if is_ascii_text(text):
            self._gui.typewrite(text, interval=0.02)
            return
        self._type_unicode(text)

    def _type_unicode(self, text: str) -> None:
        """Type text the key map does not cover, or refuse out loud instead of dropping it."""
        platform = _platform_key()
        if platform == "win":
            send_unicode_windows(text)
            return
        if platform == "linux" and shutil.which("xdotool"):
            # xdotool type sends keysyms, so UTF-8 text survives the trip
            subprocess.run(["xdotool", "type", "--clearmodifiers", "--delay", "20", text], check=True, capture_output=True)
            return
        raise RuntimeError(
            "this platform has no way to type non-ASCII text: pyautogui's key map would drop it. "
            "On Windows ScreenPilot types it through SendInput; on Linux install xdotool."
        )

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
    prompt = SYSTEM_PROMPT.format(
        platform=_platform_key(),
        width=shot.model_size[0],
        height=shot.model_size[1],
        task=task,
    )
    if shot.label:
        prompt += (
            f'\n\nOnly one window is visible to you: "{shot.label}". '
            "Its coordinates start at the window's own top-left corner, and anything "
            "outside that window is not shown, so do not try to reach it."
        )
    return prompt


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
# reading a finished run back
# --------------------------------------------------------------------------------------


def load_run_log(path: Any) -> List[Dict[str, Any]]:
    """Read a run's JSONL log into records, skipping any line that is not a JSON object."""
    records: List[Dict[str, Any]] = []
    try:
        text = Path(path).read_text(encoding="utf-8", errors="replace")
    except OSError:
        return records
    for line in text.splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            record = json.loads(line)
        except json.JSONDecodeError:
            continue  # a half-written last line is normal if the run was killed
        if isinstance(record, dict):
            records.append(record)
    return records


def latest_run_log(log_dir: Any) -> Optional[Path]:
    """The newest run log in a directory, or None when there is none yet."""
    directory = Path(log_dir)
    if not directory.is_dir():
        return None
    logs = list(directory.glob("run-*.jsonl"))
    if not logs:
        return None
    # by write time, not by name: "run-<stamp>-2.jsonl" sorts before "run-<stamp>.jsonl"
    return max(logs, key=lambda path: (path.stat().st_mtime, path.name))


def format_timeline(records: List[Dict[str, Any]]) -> str:
    """A run's log as the story of what happened, one line per event."""
    start = next((record for record in records if record.get("event") == "start"), {})
    lines: List[str] = []
    if start:
        lines.append(f'task     : {start.get("task", "")}')
        lines.append(
            f'provider : {start.get("provider", "?")} | dry run: {start.get("dry_run", False)}'
            f' | version {start.get("version", "?")} | {start.get("time", "?")}'
        )
    for record in records:
        event = record.get("event")
        step = record.get("step", "?")
        if event == "step":
            prefix = "would " if record.get("dry_run") else ""
            lines.append(f'[{step}] {prefix}{record.get("described", record.get("action", ""))}')
        elif event == "approval":
            lines.append(
                f'[{step}] gate: {record.get("decision", "?")} '
                f'({record.get("reason", "")}) for {record.get("action", "")}'
            )
        elif event == "rejected":
            lines.append(f'[{step}] rejected: {record.get("error", "")}')
        elif event == "action_failed":
            lines.append(f'[{step}] failed: {record.get("action", "")} ({record.get("error", "")})')
        elif event == "loop_guard":
            lines.append(f'[{step}] loop guard: {record.get("action", "")}')
        elif event == "provider_error":
            lines.append(f'[{step}] provider error: {record.get("error", "")}')
        elif event == "done":
            lines.append(f'[{step}] done: {record.get("summary", "")}')
    end = next((record for record in reversed(records) if record.get("event") == "end"), {})
    if end:
        lines.append(f'end      : {end.get("reason", "")} after {end.get("steps", 0)} step(s)')
    return "\n".join(lines)


def render_replay_html(records: List[Dict[str, Any]], title: str = "ScreenPilot run") -> str:
    """A single self-contained HTML page for a run, so it can be read like a video timeline."""
    def escape(value: Any) -> str:
        return html.escape(str(value), quote=True)

    start = next((record for record in records if record.get("event") == "start"), {})
    end = next((record for record in reversed(records) if record.get("event") == "end"), {})
    rows: List[str] = []
    for record in records:
        event = str(record.get("event", ""))
        if event in {"start", "end"}:
            continue
        step = escape(record.get("step", "?"))
        if event == "step":
            what = ("would " if record.get("dry_run") else "") + str(record.get("described", record.get("action", "")))
            detail = ""
        elif event == "approval":
            what = f'{record.get("decision", "?")} the gate: {record.get("action", "")}'
            detail = str(record.get("reason", ""))
        elif event == "done":
            what = f'done: {record.get("summary", "")}'
            detail = ""
        elif event == "rejected":
            what = "the model's reply was rejected"
            detail = str(record.get("error", ""))
        elif event == "action_failed":
            what = f'{record.get("action", "")} failed'
            detail = str(record.get("error", ""))
        elif event == "loop_guard":
            what = f'loop guard stopped: {record.get("action", "")}'
            detail = "the same action kept repeating"
        elif event == "provider_error":
            what = "provider error"
            detail = str(record.get("error", ""))
        else:
            what = event or "event"
            detail = ""
        rows.append(
            f'<tr class="ev-{escape(event)}"><td class="step">{step}</td>'
            f'<td><div class="what">{escape(what)}</div>'
            + (f'<div class="detail">{escape(detail)}</div>' if detail else "")
            + f'<div class="event">{escape(event)}</div></td></tr>'
        )
    summary = ""
    if start:
        summary = (
            f'task: {escape(start.get("task", ""))} &middot; provider {escape(start.get("provider", "?"))}'
            f' &middot; dry run {escape(start.get("dry_run", False))} &middot; started {escape(start.get("time", "?"))}'
        )
    ending = ""
    if end:
        ending = f'ended: {escape(end.get("reason", ""))} after {escape(end.get("steps", 0))} step(s)'
    return f"""<!doctype html>
<html lang="en">
<meta charset="utf-8">
<title>{escape(title)}</title>
<style>
  :root {{ color-scheme: light dark; }}
  body {{ font: 15px/1.5 ui-sans-serif, system-ui, -apple-system, "Segoe UI", sans-serif; margin: 0; padding: 32px; background: #0f1115; color: #e7ecf3; }}
  h1 {{ font-size: 20px; margin: 0 0 4px; }}
  .meta {{ color: #9fb0cf; font-size: 13px; margin-bottom: 4px; }}
  .ended {{ color: #9fb0cf; font-size: 13px; margin-bottom: 20px; }}
  table {{ border-collapse: collapse; width: 100%; max-width: 900px; }}
  td {{ border-top: 1px solid #232936; padding: 10px 12px; vertical-align: top; }}
  .step {{ color: #7f8ea8; font-variant-numeric: tabular-nums; width: 48px; text-align: right; }}
  .what {{ font-weight: 550; }}
  .detail {{ color: #b9c6dc; font-size: 13px; margin-top: 2px; }}
  .event {{ color: #6c7a93; font-size: 11px; text-transform: uppercase; letter-spacing: .04em; margin-top: 4px; }}
  tr.ev-approval .what {{ color: #ffd479; }}
  tr.ev-rejected .what, tr.ev-action_failed .what, tr.ev-provider_error .what {{ color: #ff8f8f; }}
  tr.ev-loop_guard .what {{ color: #ffb86b; }}
</style>
<h1>{escape(title)}</h1>
<div class="meta">{summary}</div>
<div class="ended">{ending}</div>
<table>
{chr(10).join(rows)}
</table>
</html>
"""


def replay_run(args: Any, echo=print) -> int:
    """Print a finished run as a timeline, and optionally write it as an HTML page."""
    log_dir = Path(args.log_dir) if getattr(args, "log_dir", None) else Path(
        os.environ.get("SCREENPILOT_LOG_DIR", ".screenpilot/logs")
    )
    path = Path(args.log) if getattr(args, "log", "") else latest_run_log(log_dir)
    if not path or not Path(path).is_file():
        echo(
            f"screenpilot: no run log at {path or log_dir}. Run a task first, or pass the path to a log file."
        )
        return 2
    records = load_run_log(path)
    if not records:
        echo(f"screenpilot: {path} has no readable records.")
        return 1
    echo(format_timeline(records))
    if getattr(args, "html", ""):
        out = Path(args.html)
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(render_replay_html(records, title=f"ScreenPilot run: {path.name}"), encoding="utf-8")
        echo(f"html: {out}")
    return 0


# --------------------------------------------------------------------------------------
# the one-command demo
# --------------------------------------------------------------------------------------

DEMO_TEXT = "ScreenPilot typed this with real clicks"


def demo_plan_for_window(
    rect: Tuple[int, int, int, int], scale: float = 1.0, text: str = DEMO_TEXT
) -> List[Dict[str, Any]]:
    """The scripted plan for the demo form, placed from the window's real rectangle.

    The plan is built from where the window actually is, not from fixed numbers, so the
    same demo works on a laptop, a 4K monitor or a scaled display. Coordinates in the plan
    are in the screenshot's space, which is why the screen pixels are divided by the scale.
    """
    left, top, _width, _height = rect
    scale = scale or 1.0

    def model(px: float, py: float) -> Tuple[int, int]:
        return (int(round(px / scale)), int(round(py / scale)))

    note_x, note_y = model(left + 174, top + 76)  # the middle of the note box
    save_x, save_y = model(left + 84, top + 118)  # the middle of the Save button
    return [
        {"action": "click", "x": note_x, "y": note_y, "label": "Note", "why": "put the cursor in the note box"},
        {"action": "type", "text": text, "label": "Note", "why": "type the sentence into the note"},
        {"action": "click", "x": save_x, "y": save_y, "label": "Save", "why": "save the note"},
        {"action": "done", "summary": "Typed a note and pressed Save in the demo form."},
    ]


def run_demo(args: Any, echo=print) -> int:
    """Open the demo form, drive it with the scripted plan, and say what happened.

    Nothing here needs a key or a network: the decisions are scripted, but every click and
    every keystroke is real, which is the point of the demo.
    """
    app = Path(__file__).with_name("demo_app.py")
    if not app.is_file():
        echo(f"screenpilot: demo_app.py is not next to {Path(__file__).name}; run it from the repo.")
        return 2
    process = subprocess.Popen([sys.executable, str(app)])
    try:
        found = None
        for _ in range(60):  # up to about fifteen seconds for the window to appear
            found = find_window("ScreenPilot demo")
            if found:
                break
            time.sleep(0.25)
        if not found:
            echo(
                "screenpilot: the demo window did not appear. Run `python demo_app.py` on its own "
                "to see why it cannot open a window here."
            )
            return 1
        screen = _screen_size() or (DEFAULT_MAX_IMAGE_WIDTH, DEFAULT_MAX_IMAGE_WIDTH)
        scale = screen[0] / float(min(DEFAULT_MAX_IMAGE_WIDTH, screen[0]))
        plan = demo_plan_for_window(found["rect"], scale)
        echo(f'demo: driving "{found["title"]}" at {found["rect"][0]},{found["rect"][1]}')
        echo(f"demo: {DEMO_TEXT!r} will be typed and Save pressed" + (" (dry run)" if args.dry_run else ""))
        result = run_task(
            "type a note and press Save",
            DemoProvider(plan=plan),
            Executor(dry_run=args.dry_run),
            max_steps=6,
            echo=echo,
        )
        echo(f"demo finished: {result.stopped_reason}")
        if result.finished and not args.dry_run:
            echo("demo: the note was saved to demo_output.txt next to demo_app.py")
        return 0 if result.finished else 1
    finally:
        if getattr(args, "close_when_done", False):
            process.terminate()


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
    wanted = os.environ.get("SCREENPILOT_WINDOW", "")
    if wanted:
        found = find_window(wanted)
        if found:
            echo(f'  window        : "{found["title"]}" at {found["rect"][0]},{found["rect"][1]} {found["rect"][2]}x{found["rect"][3]}')
        else:
            echo(f'  window        : no visible window matching "{wanted}" right now')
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
        "--window",
        default=None,
        help='only look at the window whose title contains this text, e.g. "Notepad": '
        "the model never sees the rest of your screen",
    )
    run.add_argument(
        "--yes",
        action="store_true",
        help="approve risky actions without asking (send, delete, pay, submit). Use only on a screen you trust",
    )

    replay = sub.add_parser("replay", help="read a finished run's log back as a timeline")
    replay.add_argument("log", nargs="?", default="", help="the JSONL log (default: the newest one in the log directory)")
    replay.add_argument("--log-dir", default=None, help="where to look for the newest log")
    replay.add_argument("--html", default="", help="also write a self-contained HTML page to this path")

    demo = sub.add_parser("demo", help="open a small form and fill it in, with no API key and no network")
    demo.add_argument("--dry-run", action="store_true", help="describe the steps without touching the mouse or keyboard")
    demo.add_argument("--close-when-done", action="store_true", help="close the demo window when the run ends")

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

    if args.command == "demo":
        return run_demo(args)

    if args.command == "replay":
        return replay_run(args)

    if args.command != "run":
        parser.print_help()
        return 2

    cfg = Config.from_env(
        provider=args.provider,
        model=args.model,
        max_steps=args.max_steps,
        dry_run=args.dry_run or None,
        log_dir=Path(args.log_dir) if args.log_dir else None,
        window=args.window,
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
    capture = None
    if cfg.window:
        print(f"window: only the window matching {cfg.window!r} will be captured")
        capture = lambda: capture_window(cfg.window, cfg.max_image_width)  # noqa: E731
    print(f"log : {logger.path}")
    if cfg.dry_run:
        print("dry run: nothing will be clicked or typed. The screen will not change, so the model may repeat itself.")
    result = run_task(
        args.task,
        provider,
        executor,
        max_steps=cfg.max_steps,
        logger=logger,
        capture=capture,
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

        def test_replay_reads_a_real_run_log(self):
            import tempfile

            with tempfile.TemporaryDirectory() as tmp:
                logger = StepLogger(Path(tmp), "type a note", True, "demo")
                plan = [
                    {"action": "click", "x": 10, "y": 20, "label": "Note"},
                    {"action": "done", "summary": "typed the note"},
                ]
                run_task(
                    "type a note",
                    DemoProvider(plan=plan),
                    Executor(dry_run=True),
                    max_steps=3,
                    logger=logger,
                    capture=FakeCapture(),
                    echo=lambda *_: None,
                )
                logger.close()
                records = load_run_log(logger.path)
                timeline = format_timeline(records)
                page = render_replay_html(records, title="run")
            self.assertIn("type a note", timeline)
            self.assertIn("would click(15, 30)", timeline)
            self.assertIn("done: typed the note", timeline)
            self.assertIn("end      : done", timeline)
            self.assertIn("would click(15, 30)", page)
            self.assertTrue(page.startswith("<!doctype html>"))
            self.assertIn("</html>", page)

        def test_replay_html_escapes_what_the_model_said(self):
            records = [
                {"event": "start", "task": "<script>alert(1)</script>", "provider": "demo", "dry_run": True},
                {"event": "step", "step": 1, "described": "type('<b>hi</b>')", "dry_run": True},
                {"event": "end", "reason": "done", "steps": 1},
            ]
            page = render_replay_html(records)
            self.assertNotIn("<script>alert(1)</script>", page)
            self.assertIn("&lt;script&gt;", page)
            self.assertIn("&lt;b&gt;hi&lt;/b&gt;", page)

        def test_replay_finds_the_newest_log(self):
            import tempfile

            with tempfile.TemporaryDirectory() as tmp:
                first = StepLogger(Path(tmp), "one", True, "demo")
                first.close()
                second = StepLogger(Path(tmp), "two", True, "demo")
                second.close()
                newest = latest_run_log(tmp)
            self.assertEqual(newest, second.path)

        def test_replay_tolerates_a_half_written_line(self):
            import tempfile

            with tempfile.TemporaryDirectory() as tmp:
                log = Path(tmp) / "run-x.jsonl"
                log.write_text(
                    '{"event": "start", "task": "hello"}\n{"event": "end", "reason": "done", "steps": 0}\n{"event": "st',
                    encoding="utf-8",
                )
                records = load_run_log(log)
                timeline = format_timeline(records)
            self.assertEqual(len(records), 2)
            self.assertIn("hello", timeline)

        def test_replay_cli_and_a_missing_log(self):
            args = build_parser().parse_args(["replay", "some/log.jsonl", "--html", "out.html"])
            self.assertEqual(args.command, "replay")
            self.assertEqual(args.log, "some/log.jsonl")
            self.assertEqual(args.html, "out.html")
            said = []
            code = replay_run(build_parser().parse_args(["replay", "/definitely/not/here.jsonl"]), echo=said.append)
            self.assertEqual(code, 2)
            self.assertTrue(any("no run log" in line for line in said))

        def test_demo_plan_follows_the_window(self):
            plan = demo_plan_for_window((80, 80, 520, 240), 1.0)
            self.assertEqual([action["action"] for action in plan], ["click", "type", "click", "done"])
            self.assertEqual((plan[0]["x"], plan[0]["y"]), (254, 156))  # middle of the note box
            self.assertEqual((plan[2]["x"], plan[2]["y"]), (164, 198))  # middle of Save
            self.assertEqual(plan[1]["text"], DEMO_TEXT)
            self.assertEqual(plan[0]["label"], "Note")
            self.assertEqual(plan[2]["label"], "Save")

        def test_demo_plan_scales_with_a_scaled_display(self):
            plan = demo_plan_for_window((80, 80, 520, 240), 2.0)
            self.assertEqual((plan[0]["x"], plan[0]["y"]), (127, 78))
            self.assertEqual((plan[2]["x"], plan[2]["y"]), (82, 99))

        def test_demo_plan_passes_the_gate_and_validation(self):
            shot = FakeCapture().shot
            for action in demo_plan_for_window((80, 80, 520, 240), 1.0):
                self.assertFalse(classify_action(action)[0], action)
                if action["action"] != "done":
                    validate_action(action, shot)

        def test_qt_demo_layout_matches_the_plan(self):
            try:
                from PySide6.QtWidgets import QApplication, QLineEdit, QPushButton
            except Exception:  # noqa: BLE001 - the app extra is optional
                self.skipTest("PySide6 is not installed")
            os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
            import demo_app

            hits = {}

            def inspect_instead_of_running(_app=None):
                app = QApplication.instance()
                window = [w for w in app.topLevelWidgets() if w.windowTitle() == "ScreenPilot demo"][0]
                left, top, width, height = window.geometry().getRect()
                for scale in (1.0, 2.0):
                    plan = demo_plan_for_window((left, top, width, height), scale)
                    note = (int(plan[0]["x"] * scale - left), int(plan[0]["y"] * scale - top))
                    save = (int(plan[2]["x"] * scale - left), int(plan[2]["y"] * scale - top))
                    hits[scale] = (type(window.childAt(*note)).__name__, type(window.childAt(*save)).__name__)
                return 0

            with mock.patch.object(QApplication, "exec", inspect_instead_of_running):
                demo_app.run_qt()
            for scale, (note_widget, save_widget) in hits.items():
                self.assertEqual(note_widget, "QLineEdit", f"scale {scale}")
                self.assertEqual(save_widget, "QPushButton", f"scale {scale}")

        def test_demo_command_is_in_the_parser(self):
            args = build_parser().parse_args(["demo"])
            self.assertEqual(args.command, "demo")
            self.assertFalse(args.dry_run)
            self.assertFalse(args.close_when_done)
            args = build_parser().parse_args(["demo", "--dry-run", "--close-when-done"])
            self.assertTrue(args.dry_run)
            self.assertTrue(args.close_when_done)

        def test_demo_says_so_when_the_window_never_appears(self):
            class FakeProcess:
                def terminate(self):
                    self.terminated = True

            said = []
            with mock.patch.object(sys.modules[__name__], "find_window", lambda wanted: None), \
                 mock.patch.object(sys.modules[__name__], "subprocess") as fake_subprocess, \
                 mock.patch.object(sys.modules[__name__], "time") as fake_time:
                fake_subprocess.Popen.return_value = FakeProcess()
                fake_time.sleep = lambda _s: None
                args = build_parser().parse_args(["demo", "--close-when-done"])
                code = run_demo(args, echo=said.append)
            self.assertEqual(code, 1)
            self.assertTrue(any("demo window did not appear" in line for line in said))

        def test_window_title_matches(self):
            self.assertTrue(window_title_matches("Untitled - Notepad", "notepad"))
            self.assertTrue(window_title_matches("  Calculator  ", "CALC"))
            self.assertFalse(window_title_matches("Google Chrome", "notepad"))
            self.assertFalse(window_title_matches("Notepad", ""))
            self.assertFalse(window_title_matches("", "notepad"))

        def test_window_shot_offsets_clicks_into_the_window(self):
            from PIL import Image

            shot = shot_from_image(
                Image.new("RGB", (1280, 720), "white"),
                640,
                screen_size=(1920, 1080),
                origin=(300, 200),
                label="Untitled - Notepad",
            )
            self.assertEqual(shot.scale, 2.0)
            self.assertEqual(shot.to_screen(0, 0), (300, 200))
            self.assertEqual(shot.to_screen(10, 10), (320, 220))
            self.assertEqual(shot.to_screen(320, 180), (940, 560))
            action = validate_action({"action": "click", "x": 10, "y": 10}, shot)
            self.assertEqual((action["x"], action["y"]), (320, 220))

        def test_window_capture_clamps_to_the_screen(self):
            from PIL import Image

            shot = shot_from_image(
                Image.new("RGB", (400, 300), "white"),
                400,
                screen_size=(1000, 800),
                origin=(900, 700),
            )
            self.assertEqual(shot.to_screen(399, 299), (999, 799))  # clamped, never outside

        def test_shot_from_image_resizes_the_way_the_screen_path_does(self):
            from PIL import Image

            shot = shot_from_image(Image.new("RGB", (1920, 1080), "white"), 1280)
            self.assertEqual(shot.model_size, (1280, 720))
            self.assertEqual(shot.origin, (0, 0))
            self.assertEqual(shot.label, "")
            small = shot_from_image(Image.new("RGB", (800, 600), "white"), 1280)
            self.assertEqual(small.model_size, (800, 600))

        def test_capture_window_explains_a_missing_window(self):
            with mock.patch.object(sys.modules[__name__], "find_window", lambda wanted: None):
                with self.assertRaises(RuntimeError) as caught:
                    capture_window("Notepad")
            self.assertIn("no visible window", str(caught.exception))
            self.assertIn("Notepad", str(caught.exception))

        def test_capture_window_uses_the_window_box(self):
            from PIL import Image

            box = {"title": "Untitled - Notepad", "rect": (100, 50, 800, 600), "handle": 1}
            with mock.patch.object(sys.modules[__name__], "find_window", lambda wanted: box), \
                 mock.patch.object(sys.modules[__name__], "_grab_region_mss", lambda rect: Image.new("RGB", (rect[2], rect[3]), "white")), \
                 mock.patch.object(sys.modules[__name__], "_screen_size", lambda: (1920, 1080)):
                shot = capture_window("notepad")
            self.assertEqual(shot.origin, (100, 50))
            self.assertEqual(shot.model_size, (800, 600))
            self.assertEqual(shot.screen_size, (1920, 1080))
            self.assertEqual(shot.label, "Untitled - Notepad")
            self.assertEqual(shot.to_screen(400, 300), (500, 350))

        def test_cli_and_config_carry_the_window(self):
            args = build_parser().parse_args(["run", "type hello", "--window", "Notepad"])
            self.assertEqual(args.window, "Notepad")
            cfg = Config.from_env(window=args.window)
            self.assertEqual(cfg.window, "Notepad")
            self.assertEqual(Config.from_env().window, os.environ.get("SCREENPILOT_WINDOW", ""))

        def test_prompt_names_the_single_window(self):
            from PIL import Image

            plain = shot_from_image(Image.new("RGB", (1280, 720), "white"))
            window = shot_from_image(Image.new("RGB", (1280, 720), "white"), origin=(10, 10), label="Notepad")
            self.assertNotIn("Only one window", build_prompt("do it", plain))
            self.assertIn("Only one window", build_prompt("do it", window))
            self.assertIn("Notepad", build_prompt("do it", window))

        def test_ascii_text_is_recognised(self):
            self.assertTrue(is_ascii_text("hello world\n"))
            self.assertFalse(is_ascii_text("\u0928\u092e\u0938\u094d\u0924\u0947"))  # namaste
            self.assertFalse(is_ascii_text("caf\u00e9"))

        def test_hindi_text_becomes_unicode_events(self):
            events = key_events_for_text("\u0928\u092e")
            self.assertEqual([event["type"] for event in events], ["unicode", "unicode"])
            self.assertEqual([event["unit"] for event in events], [0x928, 0x92E])

        def test_newline_and_tab_go_out_as_virtual_keys(self):
            events = key_events_for_text("\u0928\n\t")
            self.assertEqual(events[1], {"type": "vk", "vk": VK_RETURN})
            self.assertEqual(events[2], {"type": "vk", "vk": VK_TAB})

        def test_astral_characters_become_a_surrogate_pair(self):
            events = key_events_for_text("\U0001F600")
            self.assertEqual([event["unit"] for event in events], [0xD83D, 0xDE00])

        def test_windows_input_layout_matches_windows(self):
            import ctypes

            _ctypes, INPUT, KEYBDINPUT, INPUTUNION = _windows_input_structs()
            expected = 40 if ctypes.sizeof(ctypes.c_void_p) == 8 else 28
            self.assertEqual(ctypes.sizeof(INPUT), expected)
            self.assertEqual(INPUT.union.offset, 8 if ctypes.sizeof(ctypes.c_void_p) == 8 else 4)
            self.assertLessEqual(ctypes.sizeof(KEYBDINPUT), ctypes.sizeof(INPUTUNION))

        def test_hindi_text_goes_through_sendinput_on_windows(self):
            typed = []
            backend = object.__new__(PyAutoGUIBackend)
            backend._gui = mock.Mock()
            with mock.patch.object(sys.modules[__name__], "send_unicode_windows", lambda text: typed.append(text)), \
                 mock.patch.object(sys.modules[__name__], "_platform_key", lambda: "win"):
                backend.type_text("\u0928\u092e\u0938\u094d\u0924\u0947")
            self.assertEqual(typed, ["\u0928\u092e\u0938\u094d\u0924\u0947"])
            backend._gui.typewrite.assert_not_called()

        def test_ascii_text_still_uses_the_key_map(self):
            backend = object.__new__(PyAutoGUIBackend)
            backend._gui = mock.Mock()
            backend.type_text("hello")
            backend._gui.typewrite.assert_called_once()
            self.assertEqual(backend._gui.typewrite.call_args[0][0], "hello")

        def test_a_platform_without_a_unicode_path_refuses(self):
            backend = object.__new__(PyAutoGUIBackend)
            backend._gui = mock.Mock()
            with mock.patch.object(sys.modules[__name__], "_platform_key", lambda: "darwin"):
                with self.assertRaises(RuntimeError):
                    backend.type_text("\u0928\u092e")
            backend._gui.typewrite.assert_not_called()

        def test_a_failed_action_ends_the_run_with_a_reason(self):
            class BrokenExecutor(Executor):
                def __init__(self):
                    super().__init__(dry_run=False)

                def perform(self, action):
                    raise RuntimeError("no way to type non-ASCII text")

            result = run_task(
                "hindi",
                DemoProvider(plan=[{"action": "type", "text": "\u0928\u092e\u0938\u094d\u0924\u0947"}]),
                BrokenExecutor(),
                max_steps=2,
                capture=FakeCapture(),
                echo=lambda *_: None,
            )
            self.assertIn("action failed", result.stopped_reason)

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
