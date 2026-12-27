"""Draw the Discord board in memory, away from the mission and report workers."""

from __future__ import annotations

from functools import lru_cache
from io import BytesIO
from typing import TYPE_CHECKING

from PIL import Image, ImageDraw, ImageFont

if TYPE_CHECKING:
    from discord_session import View
    from scout_runtime.hermes import Task


_WIDTH = 1280
_ROWS = 5
_BACKGROUND = "#0D1422"
_PANEL = "#192335"
_WHITE = "#F8FAFF"
_GRAY = "#B7C5DC"
_GREEN = "#62F3A7"
_GOLD = "#FFCE58"
_RED = "#FF95A0"
_TASKS = {
    "completed": ("Done", _GREEN, "#163934"),
    "in_progress": ("In progress", _GOLD, "#4A391D"),
    "pending": ("Queued", _GRAY, "#27344A"),
    "cancelled": ("Cancelled", _RED, "#432837"),
}
_PHASE_COLORS = {
    "running": _GREEN, "completed": _GREEN,
    "starting": _GOLD, "reviewing": _GOLD, "stopping": _GOLD, "incomplete": _GOLD,
    "failed": _RED, "disconnected": _RED, "cancelled": _RED,
}


@lru_cache
def _font(size: int) -> ImageFont.FreeTypeFont | ImageFont.ImageFont:
    for name in ("NotoSansCJK-Bold.ttc", "DejaVuSans-Bold.ttf"):
        try:
            return ImageFont.truetype(name, size)
        except OSError:
            continue
    return ImageFont.load_default(size)


def _fit(text: str, width: int, large: int, small: int) -> tuple[int, list[str]]:
    text = " ".join(text.split())
    if _font(large).getlength(text) <= width:
        return large, [text]
    font = _font(small)
    lines = []
    for ending in ("", "…"):
        if font.getlength(text) <= width:
            lines.append(text)
            break
        low, high = 0, len(text)
        while high - low > 1:
            mid = (high + low) // 2
            if font.getlength(text[:mid] + ending) <= width:
                low = mid
            else:
                high = mid
        space = text.rfind(" ", 0, low + 1)
        cut = space if space > low // 2 else low
        lines.append(text[:cut].rstrip() + ending)
        text = text[cut:].lstrip()
    return small, lines


def change_notice(view: View) -> str:
    if view.pending:
        return "Goal change pending" if view.active else "Goal change unconfirmed"
    return "Goal change declined" if view.rejected else ""


def progress(view: View) -> str:
    if not view.tasks:
        return "No tasks yet" if view.active else "No tasks"
    done = sum(task["status"] == "completed" for task in view.tasks)
    return f"{done} of {len(view.tasks)} done"


def _header(draw: ImageDraw.ImageDraw, view: View, size: int, lines: list[str]) -> None:
    draw.ellipse((40, 72, 56, 88), fill=_GREEN)
    for radius in (32, 55):
        draw.arc((48 - radius, 80 - radius, 48 + radius, 80 + radius), -90, 0, _GREEN, 11)
    draw.text((128, 56), "SCOUT", _WHITE, _font(48), anchor="lm")
    phase = view.phase.capitalize()
    draw.text((1240, 56), phase, _WHITE, _font(48), anchor="rm")
    dot = 1206 - round(_font(48).getlength(phase))
    draw.ellipse((dot - 15, 43, dot + 15, 73), _PHASE_COLORS.get(view.phase, _GRAY))
    y = 106
    for line in lines:
        draw.text((36, y + size // 2), line, _WHITE, _font(size), anchor="lm")
        y += size + 12
    if notice := change_notice(view):
        draw.text((40, y + 17), notice, _GOLD, _font(37), anchor="lm")


def _row(draw: ImageDraw.ImageDraw, task: Task, y: int) -> None:
    status = task["status"]
    label, color, badge = _TASKS[status]
    active = status == "in_progress"
    draw.rounded_rectangle((24, y - 60, 1256, y + 60), 24, "#30291F" if active else _PANEL)
    if active:
        draw.rounded_rectangle((24, y - 41, 34, y + 41), 5, _GOLD)
    circle = (61, y - 34, 129, y + 34)
    if status == "completed":
        draw.ellipse(circle, color)
        draw.line([(77, y), (90, y + 12), (114, y - 13)], _BACKGROUND, 9, joint="curve")
    elif status == "cancelled":
        draw.ellipse(circle, outline=color, width=6)
        for sign in (-1, 1):
            draw.line((83, y - sign * 12, 107, y + sign * 12), color, 6)
    else:
        draw.ellipse(circle, outline="#778BA9", width=8)
        if active:
            draw.arc(circle, -90, 80, color, 9)
    draw.rounded_rectangle((965, y - 34, 1226, y + 34), 34, badge)
    draw.text((1095, y - 2), label, color, _font(34), anchor="mm")
    size, lines = _fit(task["content"], 778, 46, 38)
    for i, line in enumerate(lines):
        center = y - 2 + (2 * i + 1 - len(lines)) * 23
        draw.text((164, center), line, _WHITE, _font(size), anchor="lm")


def render(view: View) -> bytes:
    """Keep the current task on screen and count the whole native list."""
    tasks = view.tasks
    current = next((i for i, t in enumerate(tasks) if t["status"] == "in_progress"), 0)
    start = max(0, min(current - 2, len(tasks) - _ROWS))
    visible = tasks[start:start + _ROWS]
    size, lines = _fit(view.goal or "Ready for a mission", 1200, 84, 62)
    top = 128 + len(lines) * (size + 12) + (52 if change_notice(view) else 0)
    height = top + 134 * len(visible) + 83 if tasks else top + 148
    image = Image.new("RGB", (_WIDTH, height), _BACKGROUND)
    draw = ImageDraw.Draw(image)
    _header(draw, view, size, lines)
    if not tasks:
        draw.rounded_rectangle((24, top, 1256, top + 116), 24, _PANEL)
        empty = "Choose Start to set a research goal" if view.phase == "idle" else progress(view)
        draw.text((60, top + 55), empty, _GRAY, _font(45), anchor="lm")
    for i, task in enumerate(visible):
        y = top + 60 + i * 134
        _row(draw, task, y)
        if i:
            draw.line((95, y - 100, 95, y - 34), "#60728F", 6)
    if tasks:
        draw.text((40, height - 50), progress(view), _GRAY, _font(37), anchor="lm")
        if len(tasks) > len(visible):
            omitted = f"+{len(tasks) - len(visible)} more"
            draw.text((1240, height - 50), omitted, _GRAY, _font(37), anchor="rm")
    output = BytesIO()
    image.save(output, format="PNG")
    return output.getvalue()
