"""Tool functions for the desktop assistant agent.

All tools are defensive: they return small JSON-friendly dicts with a clear
``status`` field instead of raising, so the LLM can recover from errors.

Screen capture uses Pillow's ``ImageGrab`` (works on Windows and macOS out of
the box; on Linux it requires an X11 display, e.g. via ``DISPLAY=:0``).
Drawing/acting use pyautogui where possible, with pure-Pillow fallbacks so the
annotation tools also work headless (useful for testing).
"""

from __future__ import annotations

import base64
import datetime
import os
import platform
import shutil
import subprocess
import sys
import time
from typing import Optional

import google.genai.types as genai_types
from PIL import Image, ImageDraw, ImageFont

# Where screenshots / annotations get saved. Override with DESKTOP_ASSISTANT_DIR.
OUTPUT_DIR = os.environ.get(
    "DESKTOP_ASSISTANT_DIR", os.path.join(os.path.expanduser("~"), "DesktopAssistant")
)

# pyautogui needs a display at import time on Linux; fail gracefully headless.
try:  # pragma: no cover - environment dependent
    if os.environ.get("DISPLAY") or os.environ.get("WAYLAND_DISPLAY") or sys.platform in (
        "win32",
        "darwin",
    ):
        import pyautogui  # noqa: F401
except Exception:  # noqa: BLE001
    pyautogui = None  # type: ignore

# Safety rails for pyautogui actions.
CLICK_CONFIRM_MARGIN = 25  # px around the cursor we expect to see our marker in


def _ensure_output_dir() -> str:
    os.makedirs(OUTPUT_DIR, exist_ok=True)
    return OUTPUT_DIR


def _timestamp() -> str:
    return datetime.datetime.now().strftime("%Y%m%d_%H%M%S")


def _load_font(size: int):
    """Best-effort truetype font across platforms; falls back to the bitmap font."""
    candidates = [
        "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
        "/System/Library/Fonts/Helvetica.ttc",
        "C:\\Windows\\Fonts\\arialbd.ttf",
    ]
    for path in candidates:
        if os.path.exists(path):
            try:
                return ImageFont.truetype(path, size)
            except OSError:
                continue
    return ImageFont.load_default()


# --------------------------------------------------------------------------
# Sensing
# --------------------------------------------------------------------------


def _image_part(data: bytes, mime_type: str, display_name: str) -> genai_types.Part:
    """Wraps raw image bytes as an inline Part.

    ADK's tool-caller extracts ``types.Part`` values from a returned dict and
    attaches them to the FunctionResponse as real multimodal content, so both
    Gemini and the adk web UI see the actual picture (not base64 text).
    """
    return genai_types.Part(inline_data=genai_types.Blob(data=data, mime_type=mime_type))


def take_screenshot(tool_context=None):
    """Captures the current screen and returns the image so you can see it.

    Call this whenever the user asks about what is on their screen, or before
    any click/type action that depends on visual state. Saves a copy to disk.

    Returns:
        dict: status, screen dimensions, the saved file path, and the
        screenshot itself under 'image' as a viewable picture.
    """
    try:
        image = ImageGrab.grab(all_screens=True)
    except Exception as exc:  # noqa: BLE001 - surface env problems to the model
        return {
            "status": "error",
            "error": f"Could not capture the screen: {exc}",
            "hint": (
                "On Linux this needs an X11/Wayland display (set DISPLAY). "
                "If running remotely, install xdotool/scrot or run the agent "
                "on the desktop machine itself."
            ),
        }

    out_path = os.path.join(_ensure_output_dir(), f"screen_{_timestamp()}.png")
    image.save(out_path)

    width, height = image.size
    mime_type = "image/png"
    # Downscale + JPEG-encode large captures to keep the request small.
    send_image = image
    if max(width, height) > 1920:
        ratio = 1920 / max(width, height)
        send_image = image.resize((int(width * ratio), int(height * ratio)))
    import io

    buf = io.BytesIO()
    send_image.convert("RGB").save(buf, format="JPEG", quality=70)
    data = buf.getvalue()
    mime_type = "image/jpeg"

    if tool_context is not None:
        try:
            tool_context.state["last_screenshot_size"] = [width, height]
        except Exception:  # noqa: BLE001
            pass

    return {
        "status": "success",
        "screen_width": width,
        "screen_height": height,
        "saved_to": out_path,
        # Extracted by ADK into a real image part on the FunctionResponse.
        "image": _image_part(data, mime_type, "current_screen"),
    }


def get_system_info() -> dict:
    """Returns basic info about the machine: OS, hostname, screen size, mouse position.

    Use this to calibrate coordinates before acting on the desktop.

    Returns:
        dict: operating system, hostname, python version, screen resolution,
        and current mouse (x, y) if available.
    """
    info = {
        "status": "success",
        "os": f"{platform.system()} {platform.release()}",
        "hostname": platform.node(),
        "python": sys.version.split()[0],
        "display": os.environ.get("DISPLAY", "none"),
    }
    try:
        import pyautogui

        info["screen_width"], info["screen_height"] = pyautogui.size()
        pos = pyautogui.position()
        info["mouse_x"], info["mouse_y"] = pos.x, pos.y
    except Exception:  # noqa: BLE001 - headless / no display
        try:
            im = ImageGrab.grab()
            info["screen_width"], info["screen_height"] = im.size
        except Exception:  # noqa: BLE001
            pass
    return info


def read_clipboard() -> dict:
    """Reads the current text contents of the system clipboard.

    Returns:
        dict: status and the clipboard 'text' (truncated to 4000 chars).
    """
    try:
        import pyperclip

        text = pyperclip.paste() or ""
        return {"status": "success", "text": text[:4000]}
    except Exception as exc:  # noqa: BLE001
        return {"status": "error", "error": f"Clipboard read failed: {exc}"}


def write_to_clipboard(text: str) -> dict:
    """Puts the given text onto the system clipboard.

    Args:
        text: The exact string to place on the clipboard.

    Returns:
        dict: status and how many characters were copied.
    """
    try:
        import pyperclip

        pyperclip.copy(text)
        return {"status": "success", "characters_copied": len(text)}
    except Exception as exc:  # noqa: BLE001
        return {"status": "error", "error": f"Clipboard write failed: {exc}"}


# --------------------------------------------------------------------------
# Acting
# --------------------------------------------------------------------------


def click_at(x: int, y: int, button: str = "left", clicks: int = 1) -> dict:
    """Moves the mouse to absolute screen coordinates and clicks there.

    Args:
        x: Horizontal pixel coordinate (0 = left edge of primary screen).
        y: Vertical pixel coordinate (0 = top edge).
        button: One of 'left', 'right', 'middle'.
        clicks: Number of clicks (2 for double-click).

    Returns:
        dict: status, where it clicked, and whether the cursor actually ended
        up at the requested position (verified within +/-25 px).
    """
    try:
        import pyautogui
    except Exception as exc:  # noqa: BLE001
        return {"status": "error", "error": f"Cannot control the mouse here: {exc}"}

    w, h = pyautogui.size()
    if not (0 <= x < w and 0 <= y < h):
        return {
            "status": "error",
            "error": f"Coordinate ({x},{y}) is outside the screen ({w}x{h}).",
            "hint": "Take a screenshot first and recompute coordinates.",
        }
    try:
        pyautogui.click(x=x, y=y, button=button, clicks=clicks)
        pos = pyautogui.position()
        verified = abs(pos.x - x) <= CLICK_CONFIRM_MARGIN and abs(pos.y - y) <= CLICK_CONFIRM_MARGIN
        return {
            "status": "success",
            "clicked": [x, y],
            "button": button,
            "clicks": clicks,
            "cursor_verified": verified,
        }
    except Exception as exc:  # noqa: BLE001
        return {"status": "error", "error": f"Click failed: {exc}"}


def move_mouse(x: int, y: int) -> dict:
    """Moves the mouse cursor to absolute screen coordinates without clicking.

    Args:
        x: Horizontal pixel coordinate.
        y: Vertical pixel coordinate.

    Returns:
        dict: status and final cursor position.
    """
    try:
        import pyautogui

        pyautogui.moveTo(x, y, duration=0.2)
        pos = pyautogui.position()
        return {"status": "success", "cursor_at": [pos.x, pos.y]}
    except Exception as exc:  # noqa: BLE001
        return {"status": "error", "error": f"Mouse move failed: {exc}"}


def drag(from_x: int, from_y: int, to_x: int, to_y: int, duration_ms: int = 500) -> dict:
    """Presses, drags from one point to another, then releases.

    Useful for selecting regions, moving windows, sliders, etc.

    Args:
        from_x: Start horizontal coordinate.
        from_y: Start vertical coordinate.
        to_x: End horizontal coordinate.
        to_y: End vertical coordinate.
        duration_ms: How long the drag should take in milliseconds.

    Returns:
        dict: status of the drag operation.
    """
    try:
        import pyautogui

        pyautogui.moveTo(from_x, from_y, duration=0.1)
        pyautogui.dragTo(
            to_x, to_y, duration=max(0.05, duration_ms / 1000.0), button="left"
        )
        return {"status": "success", "from": [from_x, from_y], "to": [to_x, to_y]}
    except Exception as exc:  # noqa: BLE001
        return {"status": "error", "error": f"Drag failed: {exc}"}


def type_text(text: str, press_enter: bool = False) -> dict:
    """Types text at the currently focused input using the keyboard.

    Prefer write_to_clipboard + hotkey('ctrl','v') for long or unicode text.

    Args:
        text: The string to type.
        press_enter: Whether to press Enter after typing.

    Returns:
        dict: status and character count typed.
    """
    try:
        import pyautogui

        pyautogui.typewrite(text, interval=0.01)
        if press_enter:
            pyautogui.press("enter")
        return {"status": "success", "characters_typed": len(text)}
    except Exception as exc:  # noqa: BLE001
        return {"status": "error", "error": f"Typing failed: {exc}"}


def press_keys(keys: list[str], hotkey_mode: bool = True) -> dict:
    """Presses individual keys or a key combination.

    Args:
        keys: List of key names, e.g. ['enter'], ['esc'], or ['ctrl', 'alt', 't'].
        hotkey_mode: If True and more than one key is given, hold them together
            (e.g. Ctrl+Alt+T). If False, press them in sequence.

    Returns:
        dict: status and the keys sent.
    """
    try:
        import pyautogui

        if hotkey_mode and len(keys) > 1:
            pyautogui.hotkey(*keys)
        else:
            for k in keys:
                pyautogui.press(k)
        return {"status": "success", "keys": keys}
    except Exception as exc:  # noqa: BLE001
        return {"status": "error", "error": f"Key press failed: {exc}"}


def scroll(amount: int, x: Optional[int] = None, y: Optional[int] = None) -> dict:
    """Scrolls the mouse wheel.

    Args:
        amount: Positive scrolls down/right, negative scrolls up/left. ~3 per notch.
        x: Optional coordinate to move to before scrolling.
        y: Optional coordinate to move to before scrolling.

    Returns:
        dict: status of the scroll.
    """
    try:
        import pyautogui

        if x is not None and y is not None:
            pyautogui.moveTo(x, y)
        pyautogui.scroll(amount)
        return {"status": "success", "amount": amount}
    except Exception as exc:  # noqa: BLE001
        return {"status": "error", "error": f"Scroll failed: {exc}"}


def open_application(name: str) -> dict:
    """Launches a desktop application by name/command.

    Args:
        name: Application command or name, e.g. 'notepad', 'calculator',
            'safari', 'gnome-calculator'.

    Returns:
        dict: status and the command that was launched.
    """
    system = platform.system()
    try:
        if system == "Windows":
            subprocess.Popen(["cmd", "/c", "start", "", name])
        elif system == "Darwin":
            subprocess.Popen(["open", "-a", name])
        else:
            launcher = "gtk-launch" if shutil.which("gtk-launch") else name
            args = [launcher, name] if launcher == "gtk-launch" else [name]
            subprocess.Popen(args, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        time.sleep(1.0)  # give the window manager a moment
        return {"status": "success", "launched": name, "note": "Wait ~1s then take a screenshot to confirm the window opened."}
    except Exception as exc:  # noqa: BLE001
        return {"status": "error", "error": f"Could not launch '{name}': {exc}"}


def run_shell_command(command: str, timeout_seconds: int = 20) -> dict:
    """Runs a shell command on the local machine and returns its output.

    Use for tasks without a dedicated tool (listing files, querying processes).
    Avoid destructive commands unless the user explicitly asked for them.

    Args:
        command: The shell command line to execute.
        timeout_seconds: Kill the command after this many seconds.

    Returns:
        dict: status, exit code, stdout and stderr (each truncated to 4000 chars).
    """
    try:
        proc = subprocess.run(
            command,
            shell=True,
            capture_output=True,
            text=True,
            timeout=min(int(timeout_seconds), 120),
        )
        return {
            "status": "success" if proc.returncode == 0 else "nonzero_exit",
            "exit_code": proc.returncode,
            "stdout": proc.stdout[:4000],
            "stderr": proc.stderr[:4000],
        }
    except subprocess.TimeoutExpired:
        return {"status": "error", "error": f"Command timed out after {timeout_seconds}s."}
    except Exception as exc:  # noqa: BLE001
        return {"status": "error", "error": f"Command failed: {exc}"}


# --------------------------------------------------------------------------
# Drawing / annotation
# --------------------------------------------------------------------------


def annotate_screen(
    shapes_json: str,
    base_image_path: Optional[str] = None,
    label: str = "",
) -> dict:
    """Draws arrows, boxes, circles and labels on a fresh screenshot.

    Use this to point things out to the user ("the button you want is here").
    Takes a NEW screenshot (or an existing file) and returns the annotated
    image inline so the user sees it in chat.

    Args:
        shapes_json: JSON string: a list of shape objects. Each object has
            "type" in {rect, ellipse, arrow, line, text}, coordinates
            "x1","y1" and (where relevant) "x2","y2" in screen pixels,
            optional "color" name/hex (default red) and optional "text".
            Example: [{"type":"arrow","x1":100,"y1":100,"x2":400,"y2":300},
                      {"type":"rect","x1":380,"y1":280,"x2":520,"y2":340,
                       "color":"yellow","text":"click here"}]
        base_image_path: Optional path to an existing PNG/JPEG to draw on
            instead of capturing a new screenshot.
        label: Optional caption drawn in a banner at the top-left.

    Returns:
        dict: status, saved file path, number of shapes drawn, and the
        annotated image inline (mime type + base64 data).
    """
    import json

    try:
        shapes = json.loads(shapes_json)
        assert isinstance(shapes, list)
    except Exception as exc:  # noqa: BLE001
        return {"status": "error", "error": f"shapes_json is not a valid JSON list: {exc}"}

    if base_image_path and os.path.exists(base_image_path):
        image = Image.open(base_image_path).convert("RGB")
    else:
        try:
            image = ImageGrab.grab(all_screens=True).convert("RGB")
        except Exception as exc:  # noqa: BLE001
            return {"status": "error", "error": f"Could not capture screen to annotate: {exc}"}

    draw = ImageDraw.Draw(image)
    font = _load_font(22)
    drawn = 0
    for s in shapes:
        color = s.get("color", "red")
        try:
            stype = s.get("type")
            if stype == "rect":
                box = [s["x1"], s["y1"], s["x2"], s["y2"]]
                draw.rectangle(box, outline=color, width=4)
            elif stype == "ellipse":
                draw.ellipse([s["x1"], s["y1"], s["x2"], s["y2"]], outline=color, width=4)
            elif stype in ("line", "arrow"):
                p1, p2 = (s["x1"], s["y1"]), (s["x2"], s["y2"])
                draw.line([p1, p2], fill=color, width=4)
                if stype == "arrow":
                    import math

                    ang = math.atan2(p2[1] - p1[1], p2[0] - p1[0])
                    size = 18
                    for da in (math.radians(150), math.radians(-150)):
                        draw.line(
                            [
                                p2,
                                (
                                    p2[0] + size * math.cos(ang + da),
                                    p2[1] + size * math.sin(ang + da),
                                ),
                            ],
                            fill=color,
                            width=4,
                        )
            elif stype == "text":
                draw.text((s["x1"], s["y1"]), s.get("text", ""), fill=color, font=font)
            else:
                continue
            if s.get("text") and stype in ("rect", "ellipse", "arrow", "line"):
                draw.text((s["x1"], max(0, s["y1"] - 28)), s["text"], fill=color, font=font)
            drawn += 1
        except (KeyError, ValueError) as exc:
            return {"status": "error", "error": f"Bad shape {s}: {exc}"}

    if label:
        draw.rectangle([0, 0, 12 * len(label) + 20, 36], fill="black")
        draw.text((10, 6), label, fill="white", font=font)

    out_path = os.path.join(_ensure_output_dir(), f"annotated_{_timestamp()}.png")
    image.save(out_path)

    import io

    buf = io.BytesIO()
    image.save(buf, format="JPEG", quality=75)
    return {
        "status": "success",
        "shapes_drawn": drawn,
        "saved_to": out_path,
        "image": _image_part(buf.getvalue(), "image/jpeg", "annotated_screen"),
    }


def draw_on_canvas(
    width: int = 800,
    height: int = 600,
    background: str = "white",
    shapes_json: str = "[]",
    filename: str = "",
) -> dict:
    """Creates a blank canvas and draws shapes on it (freeform drawing/mocking-up).

    Supports the same shape objects as annotate_screen, plus "polyline" for
    freehand strokes: {"type":"polyline","points":[[x,y],[x,y],...],"color":"blue","width":3}.

    Args:
        width: Canvas width in pixels (max 1920).
        height: Canvas height in pixels (max 1080).
        background: Background color name or hex.
        shapes_json: JSON list of shape objects (see above).
        filename: Optional output file name (saved into the DesktopAssistant folder).

    Returns:
        dict: status, saved path, and the finished image inline.
    """
    import json

    width = max(16, min(int(width), 1920))
    height = max(16, min(int(height), 1080))
    try:
        shapes = json.loads(shapes_json)
    except Exception as exc:  # noqa: BLE001
        return {"status": "error", "error": f"shapes_json invalid: {exc}"}

    image = Image.new("RGB", (width, height), background)
    draw = ImageDraw.Draw(image)
    font = _load_font(20)
    drawn = 0
    for s in shapes:
        color = s.get("color", "black")
        lw = int(s.get("width", 4))
        try:
            stype = s.get("type")
            if stype == "rect":
                draw.rectangle([s["x1"], s["y1"], s["x2"], s["y2"]], outline=color, width=lw)
            elif stype == "fill_rect":
                draw.rectangle([s["x1"], s["y1"], s["x2"], s["y2"]], fill=color)
            elif stype == "ellipse":
                draw.ellipse([s["x1"], s["y1"], s["x2"], s["y2"]], outline=color, width=lw)
            elif stype == "line":
                draw.line([s["x1"], s["y1"], s["x2"], s["y2"]], fill=color, width=lw)
            elif stype == "polyline":
                pts = [tuple(p) for p in s.get("points", [])]
                if len(pts) >= 2:
                    draw.line(pts, fill=color, width=lw, joint="curve")
            elif stype == "text":
                draw.text((s["x1"], s["y1"]), s.get("text", ""), fill=color, font=font)
            else:
                continue
            drawn += 1
        except (KeyError, ValueError, TypeError) as exc:
            return {"status": "error", "error": f"Bad shape {s}: {exc}"}

    name = filename or f"canvas_{_timestamp()}.png"
    out_path = os.path.join(_ensure_output_dir(), name)
    image.save(out_path)

    import io

    buf = io.BytesIO()
    image.save(buf, format="PNG")
    return {
        "status": "success",
        "shapes_drawn": drawn,
        "saved_to": out_path,
        "image": _image_part(buf.getvalue(), "image/png", name),
    }


def save_image_from_url_or_path(source: str, filename: str = "") -> dict:
    """Downloads a remote image or copies a local one into the output folder.

    Args:
        source: http(s) URL or local file path.
        filename: Optional destination file name.

    Returns:
        dict: status and saved path.
    """
    out_path = os.path.join(_ensure_output_dir(), filename or f"img_{_timestamp()}")
    try:
        if source.startswith(("http://", "https://")):
            import urllib.request

            req = urllib.request.Request(source, headers={"User-Agent": "Mozilla/5.0"})
            with urllib.request.urlopen(req, timeout=15) as r, open(out_path, "wb") as f:
                f.write(r.read())
        elif os.path.exists(source):
            shutil.copy(source, out_path)
        else:
            return {"status": "error", "error": f"File not found: {source}"}
        return {"status": "success", "saved_to": out_path}
    except Exception as exc:  # noqa: BLE001
        return {"status": "error", "error": f"Save failed: {exc}"}


# --------------------------------------------------------------------------
# Platform-specific imports done last so module import never fails
# --------------------------------------------------------------------------

try:
    from PIL import ImageGrab  # type: ignore  # available on all Pillow builds
except ImportError:  # pragma: no cover
    ImageGrab = None  # type: ignore
