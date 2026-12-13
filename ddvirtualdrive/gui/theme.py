"""Visual theme constants and programmatic icon generator for DDVirtualDrive."""

from __future__ import annotations

from pathlib import Path
from PIL import Image, ImageDraw

BG_PRIMARY = "#0b0d14"
BG_SIDEBAR = "#111420"
BG_CARD = "#161a29"
BG_INPUT = "#1d2236"
BG_HOVER = "#262c45"

ACCENT_PURPLE = "#7c5cfc"
ACCENT_CYAN = "#00e5ff"
ACCENT_GREEN = "#10b981"
ACCENT_YELLOW = "#f59e0b"
ACCENT_RED = "#ef4444"

TEXT_TITLE = "#ffffff"
TEXT_BODY = "#e2e8f0"
TEXT_MUTED = "#94a3b8"
BORDER_COLOR = "#2a314b"

FONT_MAIN = "Segoe UI"


def create_tray_image(active: bool = False, size: int = 64) -> Image.Image:
    """Render a crisp rounded cloud-drive icon for the tray and window."""
    img = Image.new("RGBA", (size, size), (0, 0, 0, 0))
    draw = ImageDraw.Draw(img)

    # Outer rounded badge
    pad = 2
    draw.rounded_rectangle(
        [pad, pad, size - pad, size - pad],
        radius=size // 4,
        fill=(22, 26, 41, 255),
        outline=(124, 92, 252, 255),
        width=max(2, size // 16),
    )

    # Drive / cloud glyph bars
    cx, cy = size // 2, size // 2
    w = int(size * 0.54)
    h = int(size * 0.24)
    x0, y0 = cx - w // 2, cy - h // 2 + 2
    draw.rounded_rectangle(
        [x0, y0, x0 + w, y0 + h],
        radius=max(3, size // 12),
        fill=(0, 229, 255, 255),
    )
    # Top cloud dome
    dome_r = int(size * 0.16)
    draw.ellipse(
        [cx - dome_r - 4, y0 - dome_r + 2, cx + dome_r - 4, y0 + dome_r + 2],
        fill=(124, 92, 252, 255),
    )
    draw.ellipse(
        [cx - dome_r + 6, y0 - dome_r + 5, cx + dome_r + 6, y0 + dome_r + 5],
        fill=(0, 229, 255, 255),
    )

    # Status LED dot
    dot_color = (16, 185, 129, 255) if active else (148, 163, 184, 255)
    dr = max(4, size // 10)
    draw.ellipse([size - dr * 2 - 4, 4, size - 4, 4 + dr * 2], fill=dot_color)
    return img


def ensure_ico_file(dest: Path) -> Path:
    """Create a multi-resolution .ico file for Windows taskbar & PyInstaller."""
    dest.parent.mkdir(parents=True, exist_ok=True)
    img = create_tray_image(active=True, size=256)
    img.save(dest, format="ICO", sizes=[(16, 16), (32, 32), (48, 48), (64, 64), (128, 128), (256, 256)])
    return dest
