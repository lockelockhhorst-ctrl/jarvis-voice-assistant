"""
Murdock Dunkin V2 - Screen Capture
Erfasst alle 4 Monitore (links-oben, links-unten, rechts-oben, rechts-unten)
und beschreibt sie via Claude Vision.

Layout-Mapping:
  Monitor 1 = links oben
  Monitor 2 = links unten
  Monitor 3 = rechts oben
  Monitor 4 = rechts unten
"""

import base64
import ctypes
import io
from ctypes import wintypes
from typing import Dict, List, Tuple

from PIL import Image, ImageGrab

# --- Bildgroesse fuers Vision-Modell. Kleiner = guenstiger + schneller. ---
MAX_DIM = 1280
JPEG_QUALITY = 80  # JPEG statt PNG: ~5x kleinere Payload bei nahezu identischer Qualitaet


# --- Win32 Monitor-Enumeration -------------------------------------------------

class _MONITORINFO(ctypes.Structure):
    _fields_ = [
        ("cbSize", wintypes.DWORD),
        ("rcMonitor", wintypes.RECT),
        ("rcWork", wintypes.RECT),
        ("dwFlags", wintypes.DWORD),
    ]


def _enumerate_monitors() -> List[Tuple[int, int, int, int]]:
    """Returns list of (left, top, right, bottom) in virtual-screen coords."""
    user32 = ctypes.windll.user32
    monitors: List[Tuple[int, int, int, int]] = []
    proc = ctypes.WINFUNCTYPE(
        ctypes.c_int, wintypes.HMONITOR, wintypes.HDC,
        ctypes.POINTER(wintypes.RECT), wintypes.LPARAM,
    )

    def _cb(hmon, hdc, lprc, data):
        info = _MONITORINFO()
        info.cbSize = ctypes.sizeof(_MONITORINFO)
        if user32.GetMonitorInfoW(hmon, ctypes.byref(info)):
            r = info.rcMonitor
            monitors.append((r.left, r.top, r.right, r.bottom))
        return 1

    user32.EnumDisplayMonitors(0, None, proc(_cb), 0)
    return monitors


def _label_layout(mons: List[Tuple[int, int, int, int]]) -> Dict[str, Tuple[int, int, int, int]]:
    """Map physical monitor rects to positional labels.
    With 4 monitors: split by x-center into left/right column, then by y-center
    into top/bottom row. With <4 monitors: order by (top, left) and label sequentially."""
    if len(mons) < 4:
        ordered = sorted(mons, key=lambda r: (r[1], r[0]))
        labels = ["monitor 1 (links oben)", "monitor 2 (links unten)",
                  "monitor 3 (rechts oben)", "monitor 4 (rechts unten)"]
        return {labels[i]: ordered[i] for i in range(len(ordered))}

    centers = [(((l + r) / 2), ((t + b) / 2), (l, t, r, b)) for (l, t, r, b) in mons]
    centers.sort(key=lambda c: c[0])  # by x
    left_col = sorted(centers[:2], key=lambda c: c[1])  # by y
    right_col = sorted(centers[2:], key=lambda c: c[1])

    return {
        "monitor 1 (links oben)":   left_col[0][2],
        "monitor 2 (links unten)":  left_col[1][2],
        "monitor 3 (rechts oben)":  right_col[0][2],
        "monitor 4 (rechts unten)": right_col[1][2],
    }


# --- Capture -----------------------------------------------------------------

def _virtual_origin() -> Tuple[int, int]:
    """Top-left corner of the virtual desktop (where ImageGrab(all_screens=True)'s 0,0 sits)."""
    user32 = ctypes.windll.user32
    return user32.GetSystemMetrics(76), user32.GetSystemMetrics(77)  # SM_X/Y_VIRTUALSCREEN


def capture_all_monitors() -> Dict[str, bytes]:
    """Returns {label: jpeg_bytes} per monitor, downscaled to MAX_DIM."""
    layout = _label_layout(_enumerate_monitors())
    full = ImageGrab.grab(all_screens=True)
    vx, vy = _virtual_origin()

    out: Dict[str, bytes] = {}
    for label, (l, t, r, b) in layout.items():
        crop = full.crop((l - vx, t - vy, r - vx, b - vy))
        crop.thumbnail((MAX_DIM, MAX_DIM), Image.LANCZOS)
        if crop.mode != "RGB":
            crop = crop.convert("RGB")
        buf = io.BytesIO()
        crop.save(buf, format="JPEG", quality=JPEG_QUALITY, optimize=True)
        out[label] = buf.getvalue()
    return out


def capture_screen() -> bytes:
    """Single-image fallback (primary monitor) for callers that want one PNG."""
    img = ImageGrab.grab()
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()


# --- Vision ------------------------------------------------------------------

async def describe_screen(anthropic_client) -> str:
    """Capture all monitors and ask Claude Vision to describe them per position."""
    captures = capture_all_monitors()

    content = []
    for label, jpeg_bytes in captures.items():
        b64 = base64.b64encode(jpeg_bytes).decode("utf-8")
        content.append({
            "type": "image",
            "source": {"type": "base64", "media_type": "image/jpeg", "data": b64},
        })
        content.append({"type": "text", "text": f"^ Das war {label}."})

    content.append({
        "type": "text",
        "text": (
            "Beschreibe kurz auf Deutsch was auf den Monitoren zu sehen ist. "
            "Gehe pro Monitor durch (Monitor 1 links oben, Monitor 2 links unten, "
            "Monitor 3 rechts oben, Monitor 4 rechts unten) und nenne jeweils "
            "die wichtigsten Programme und Inhalte. Maximal 1-2 Saetze pro Monitor."
        ),
    })

    response = await anthropic_client.messages.create(
        model="claude-haiku-4-5-20251001",
        max_tokens=600,
        messages=[{"role": "user", "content": content}],
    )
    return response.content[0].text
