"""Clipped, independently scrollable hotkey list with canvas-hosted actions."""
from __future__ import annotations

import math
import os
import tkinter as tk
import tkinter.font as tkfont
from typing import Any, Callable

try:
    import customtkinter as ctk
except ImportError:  # Static checks can run without GUI dependencies installed.
    ctk = None  # type: ignore[assignment]
try:
    from PIL import Image, ImageDraw, ImageTk
except ImportError:
    Image = ImageDraw = ImageTk = None  # type: ignore[assignment]

from . import theme
from .components import action_button


class HotkeyListView:
    """Canvas viewport that clips card drawings and their child action widgets."""

    def __init__(
        self,
        parent: Any,
        font_family: str,
        on_launch: Callable[[str], None],
        on_edit: Callable[[str], None],
        on_delete: Callable[[str], None],
    ) -> None:
        if ctk is None:
            raise RuntimeError("Установите зависимости GUI: python -m pip install -r requirements.txt")
        self.parent = parent
        self.font_family = font_family
        self.name_font = tkfont.Font(root=parent, family=font_family, size=11, weight="bold")
        self.path_font = tkfont.Font(root=parent, family=font_family, size=8)
        self.on_launch = on_launch
        self.on_edit = on_edit
        self.on_delete = on_delete
        self.entries: list[dict[str, Any]] = []
        self.errors: dict[str, str] = {}
        self.widgets: list[Any] = []
        self.backdrop_ref: Any = None
        self.backdrop_item: int | None = None
        self.backdrop_image: Any = None
        self.card_image_refs: list[Any] = []
        self.view_x, self.view_y = 26, 394
        self.view_width, self.view_height = 900, 300
        self.scroll_offset = 0
        self.row_height = theme.ROW_HEIGHT

        self.canvas = tk.Canvas(
            parent, bg=theme.SURFACE, bd=0, highlightthickness=0,
            relief="flat", takefocus=0,
        )
        self.scrollbar = ctk.CTkScrollbar(
            parent, orientation="vertical", width=12,
            command=self._on_scrollbar,
            fg_color=theme.SURFACE_ALT,
            button_color=theme.SURFACE_HOVER,
            button_hover_color=theme.PURPLE,
        )
        self.canvas.bind("<Configure>", self._on_canvas_configure, add="+")
        self.canvas.bind("<MouseWheel>", self._on_mousewheel, add="+")
        self.canvas.bind("<Button-4>", self._on_linux_wheel, add="+")
        self.canvas.bind("<Button-5>", self._on_linux_wheel, add="+")

    def layout(self, x: int, y: int, width: int, height: int, backdrop: Any = None) -> None:
        self.view_x, self.view_y = int(x), int(y)
        self.view_width, self.view_height = max(120, int(width)), max(80, int(height))
        self.canvas.place(x=self.view_x, y=self.view_y, width=self.view_width, height=self.view_height)
        self.scrollbar.configure(width=12, height=self.view_height)
        self.scrollbar.place(x=self.view_x + self.view_width + 13, y=self.view_y)
        if backdrop is not None:
            self.set_backdrop(backdrop, render=False)
        self._clamp_offset()
        self.render()

    def set_backdrop(self, image: Any, *, render: bool = True) -> None:
        """Keep a local wallpaper crop behind cards, including while scrolling."""
        if ImageTk is None:
            self.canvas.configure(bg=theme.SURFACE)
            return
        try:
            crop = image.crop((
                self.view_x, self.view_y,
                self.view_x + self.view_width, self.view_y + self.view_height,
            )).convert("RGB")
            photo = ImageTk.PhotoImage(crop, master=self.parent)
            if self.backdrop_item is None:
                self.backdrop_item = self.canvas.create_image(
                    0, 0, anchor="nw", image=photo, tags=("backdrop",),
                )
            else:
                self.canvas.itemconfigure(self.backdrop_item, image=photo)
            self.backdrop_ref = photo
            self.backdrop_image = crop
            self.canvas.tag_lower("backdrop")
            if render:
                self.render()
        except Exception:
            self.backdrop_image = None
            self.canvas.configure(bg=theme.SURFACE)

    def set_entries(self, entries: list[dict[str, Any]], errors: dict[str, str]) -> None:
        self.entries = list(entries)
        self.errors = dict(errors)
        self._clamp_offset()
        self.render()

    def _on_canvas_configure(self, _event: Any = None) -> None:
        # Layout changes are coalesced by Tk's idle queue; no image processing here.
        try:
            self.parent.after_idle(self.render)
        except Exception:
            pass

    def _destroy_action_widgets(self) -> None:
        for widget in self.widgets:
            try:
                widget.destroy()
            except Exception:
                pass
        self.widgets.clear()
        self.card_image_refs.clear()

    def _visible_range(self) -> tuple[int, int, float]:
        top = float(self.canvas.canvasy(0))
        bottom = top + max(1, self.canvas.winfo_height())
        first = max(0, int(top // self.row_height) - 1)
        last = min(len(self.entries), int(math.ceil(bottom / self.row_height)) + 1)
        return first, last, top

    @staticmethod
    def _rgb(hex_color: str) -> tuple[int, int, int]:
        value = hex_color.lstrip("#")
        return tuple(int(value[i:i+2], 16) for i in (0, 2, 4))  # type: ignore[return-value]

    @staticmethod
    def _fit_text(value: str, font: Any, max_width: int, *, middle: bool = False) -> str:
        """Keep long technical labels on one line without hiding useful path ends."""
        text = str(value)
        max_width = max(0, int(max_width))
        if max_width == 0:
            return ""
        if font.measure(text) <= max_width:
            return text
        ellipsis = "…"
        if font.measure(ellipsis) > max_width:
            return ""

        low, high = 0, len(text)
        while low < high:
            keep = (low + high + 1) // 2
            if middle:
                left = (keep + 1) // 2
                right = keep // 2
                candidate = text[:left] + ellipsis + (text[-right:] if right else "")
            else:
                candidate = text[:keep] + ellipsis
            if font.measure(candidate) <= max_width:
                low = keep
            else:
                high = keep - 1

        if middle:
            left = (low + 1) // 2
            right = low // 2
            return text[:left] + ellipsis + (text[-right:] if right else "")
        return text[:low] + ellipsis

    def _make_card_glass(self, left: int, screen_y: int, width: int, height: int, border: str) -> Any:
        """Blend the blurred wallpaper into a rounded card patch when Pillow exists."""
        if self.backdrop_image is None or Image is None or ImageDraw is None or ImageTk is None:
            return None
        try:
            patch = self.backdrop_image.crop((left, screen_y, left + width, screen_y + height)).convert("RGB")
            tint = Image.new("RGB", patch.size, (39, 38, 59))
            glass = Image.blend(patch, tint, 0.42).convert("RGBA")
            mask = Image.new("L", patch.size, 0)
            ImageDraw.Draw(mask).rounded_rectangle(
                (0, 0, width - 1, height - 1), radius=15, fill=244,
            )
            glass.putalpha(mask)
            draw = ImageDraw.Draw(glass)
            draw.rounded_rectangle(
                (0, 0, width - 1, height - 1), radius=15,
                outline=(*self._rgb(border), 215), width=1,
            )
            draw.rounded_rectangle(
                (1, 1, width - 2, height - 2), radius=14,
                outline=(104, 101, 139, 95), width=1,
            )
            return ImageTk.PhotoImage(glass, master=self.parent)
        except Exception:
            return None

    def _rounded_rect(self, x1: int, y1: int, x2: int, y2: int, radius: int, **kwargs: Any) -> int:
        radius = max(3, min(radius, (x2 - x1) // 2, (y2 - y1) // 2))
        points = [
            x1+radius, y1, x2-radius, y1, x2, y1+radius,
            x2, y2-radius, x2-radius, y2, x1+radius, y2,
            x1, y2-radius, x1, y1+radius,
        ]
        return self.canvas.create_polygon(points, smooth=True, splinesteps=18, **kwargs)

    def render(self) -> None:
        if not self.canvas.winfo_exists():
            return
        self.canvas.delete("entry")
        self._destroy_action_widgets()
        width = max(120, self.canvas.winfo_width())
        height = max(80, self.canvas.winfo_height())
        total_height = max(height, len(self.entries) * self.row_height + 12)
        self.canvas.configure(scrollregion=(0, 0, width, total_height))

        first, last, top = self._visible_range()
        if self.backdrop_item is not None:
            # The wallpaper crop stays fixed at the viewport's top while the
            # cards and embedded child widgets move through the scrollregion.
            self.canvas.coords(self.backdrop_item, 0, top)

        if not self.entries:
            self.canvas.create_text(
                width // 2, top + height // 2 - 14, text="ПОКА НЕТ НАЗНАЧЕНИЙ",
                fill=theme.MUTED, font=(self.font_family, 13, "bold"), tags=("entry",),
            )
            self.canvas.create_text(
                width // 2, top + height // 2 + 16,
                text="Выберите ярлык, запишите комбинацию и добавьте первое правило.",
                fill=theme.SUBTLE, font=(self.font_family, 9), tags=("entry",),
            )
            self.scrollbar.set(0.0, 1.0)
            return

        card_left, card_right = 5, width - 5
        card_width = max(100, card_right - card_left)
        text_left = card_left + 16
        badge_left = max(text_left + 190, card_right - 194)
        badge_right = card_right - 14
        for index in range(first, last):
            entry = self.entries[index]
            entry_id = str(entry["id"])
            row_top = 6 + index * self.row_height
            row_bottom = row_top + theme.CARD_HEIGHT
            screen_y = int(row_top - top)
            path_value = os.path.expandvars(str(entry.get("path", "")))
            file_exists = os.path.isfile(path_value)
            registration_error = self.errors.get(entry_id)
            border = theme.RED if not file_exists else (theme.YELLOW if registration_error else theme.BORDER_SOFT)
            status_text = "ФАЙЛ НЕ НАЙДЕН" if not file_exists else (
                "ХОТКЕЙ НЕ ЗАРЕГИСТРИРОВАН" if registration_error else "ACTIVE"
            )
            status_color = theme.RED if not file_exists else (theme.YELLOW if registration_error else theme.GREEN)

            card_photo = self._make_card_glass(card_left, screen_y, card_width, theme.CARD_HEIGHT, border)
            if card_photo is not None:
                self.card_image_refs.append(card_photo)
                self.canvas.create_image(card_left, row_top, anchor="nw", image=card_photo, tags=("entry",))
            else:
                self._rounded_rect(
                    card_left, row_top, card_right, row_bottom, 15,
                    fill="#222235", outline=border, width=1, tags=("entry",),
                )

            name_width = max(150, card_right - text_left - 252)
            self.canvas.create_text(
                text_left, row_top + 18, anchor="w",
                text=self._fit_text(str(entry.get("name", "Без названия")), self.name_font, name_width),
                fill=theme.TEXT, font=self.name_font,
                width=name_width, tags=("entry",),
            )
            self.canvas.create_text(
                card_right - 14, row_top + 18, anchor="e", text=status_text,
                fill=status_color, font=(self.font_family, 8, "bold"), tags=("entry",),
            )
            path_width = max(180, badge_left - text_left - 16)
            self.canvas.create_text(
                text_left, row_top + 45, anchor="w",
                text=self._fit_text(path_value, self.path_font, path_width, middle=True),
                fill=theme.RED if not file_exists else theme.MUTED,
                font=self.path_font, width=path_width, tags=("entry",),
            )
            self._rounded_rect(
                badge_left, row_top + 32, badge_right, row_top + 58, 8,
                fill="#342d4a" if not registration_error else "#43382d",
                outline=theme.PURPLE if not registration_error else theme.YELLOW,
                width=1, tags=("entry",),
            )
            self.canvas.create_text(
                (badge_left + badge_right) / 2, row_top + 45,
                text=str(entry.get("hotkey") or "—").upper(),
                fill=theme.PURPLE if not registration_error else theme.YELLOW,
                font=(self.font_family, 8, "bold"), tags=("entry",),
            )
            if registration_error:
                self.canvas.create_text(
                    text_left, row_top + 70, anchor="w",
                    text=f"Ошибка регистрации: {str(registration_error)[:62]}",
                    fill=theme.YELLOW, font=(self.font_family, 8),
                    width=max(180, badge_left - text_left - 16), tags=("entry",),
                )

            # CTk buttons are real child widgets of the list Canvas. Tk clips
            # every embedded window at the viewport boundary automatically.
            button_y = row_top + 88
            launch = action_button(
                self.canvas, text="▶  Запустить", command=lambda item_id=entry_id: self.on_launch(item_id),
                font_family=self.font_family, kind="success", width=125,
            )
            edit = action_button(
                self.canvas, text="Изменить хоткей", command=lambda item_id=entry_id: self.on_edit(item_id),
                font_family=self.font_family, kind="accent", width=150,
            )
            delete = action_button(
                self.canvas, text="Удалить", command=lambda item_id=entry_id: self.on_delete(item_id),
                font_family=self.font_family, kind="danger", width=90,
            )
            self.widgets.extend((launch, edit, delete))
            self.canvas.create_window(21, button_y, anchor="nw", window=launch, width=125, height=28, tags=("entry",))
            self.canvas.create_window(155, button_y, anchor="nw", window=edit, width=150, height=28, tags=("entry",))
            self.canvas.create_window(card_right - 94, button_y, anchor="nw", window=delete, width=90, height=28, tags=("entry",))

        self.scrollbar.set(*self.canvas.yview())

    def _clamp_offset(self) -> None:
        total = max(self.view_height, len(self.entries) * self.row_height + 12)
        maximum = max(0, total - max(1, self.view_height))
        self.scroll_offset = max(0, min(maximum, self.scroll_offset))
        try:
            self.canvas.yview_moveto(self.scroll_offset / max(1, total))
        except Exception:
            pass

    def set_scroll_offset(self, value: int) -> None:
        total = max(self.view_height, len(self.entries) * self.row_height + 12)
        maximum = max(0, total - max(1, self.view_height))
        self.scroll_offset = max(0, min(maximum, int(value)))
        self.canvas.yview_moveto(self.scroll_offset / max(1, total))
        self.render()

    def _on_scrollbar(self, *args: Any) -> None:
        if not args:
            return
        if args[0] == "moveto":
            self.canvas.yview_moveto(float(args[1]))
        elif args[0] == "scroll":
            amount = int(args[1])
            if len(args) > 2 and args[2] == "pages":
                self.canvas.yview_scroll(amount, "pages")
            else:
                self.canvas.yview_scroll(amount * 4, "units")
        self._after_scroll()

    def _on_mousewheel(self, event: Any) -> str:
        self.canvas.yview_scroll((-1 if event.delta > 0 else 1) * 5, "units")
        self._after_scroll()
        return "break"

    def _on_linux_wheel(self, event: Any) -> str:
        self.canvas.yview_scroll(-5 if event.num == 4 else 5, "units")
        self._after_scroll()
        return "break"

    def handle_global_mousewheel(self, event: Any) -> str | None:
        """Route wheel input only when pointer is over this viewport or its controls."""
        try:
            widget = self.parent.winfo_containing(event.x_root, event.y_root)
            while widget is not None:
                if widget is self.canvas or widget is self.scrollbar:
                    return self._on_mousewheel(event)
                widget = getattr(widget, "master", None)
        except Exception:
            pass
        return None

    def _after_scroll(self) -> None:
        self.scroll_offset = int(self.canvas.canvasy(0))
        self.render()

    def destroy(self) -> None:
        self._destroy_action_widgets()
        try:
            self.canvas.destroy()
            self.scrollbar.destroy()
        except Exception:
            pass
