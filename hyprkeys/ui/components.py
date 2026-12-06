"""Reusable CustomTkinter controls shared by the HyprKeys UI."""
from __future__ import annotations
from typing import Any, Callable
try:
    import customtkinter as ctk
except ImportError:  # Static checks can run without GUI dependencies installed.
    ctk = None  # type: ignore[assignment]
from . import theme


def action_button(
    parent: Any,
    *,
    text: str,
    command: Callable[[], None],
    font_family: str,
    kind: str = "neutral",
    width: int = 120,
    height: int = 28,
) -> Any:
    if ctk is None:
        raise RuntimeError("Установите зависимости GUI: python -m pip install -r requirements.txt")
    styles = {
        "success": ("#243b35", "#315849", theme.GREEN, None),
        "accent": ("#30334b", "#414968", theme.BLUE, theme.BLUE),
        "danger": ("#402b39", "#633949", theme.RED, None),
        "neutral": ("#303044", "#44445d", theme.TEXT, theme.BORDER_SOFT),
    }
    fg, hover, color, border = styles.get(kind, styles["neutral"])
    return ctk.CTkButton(
        parent, text=text, command=command,
        width=width, height=height, corner_radius=9,
        fg_color=fg, hover_color=hover, text_color=color,
        border_width=1 if border else 0, border_color=border or fg,
        font=(font_family, 9, "bold"),
    )
