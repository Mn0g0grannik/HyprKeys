"""Main application window and Tk event orchestration."""
from __future__ import annotations

import os
import queue
import threading
import uuid
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any
import tkinter as tk
from tkinter import filedialog

try:
    import customtkinter as ctk
except ImportError:  # Keep static imports usable off Windows and without GUI extras.
    ctk = None  # type: ignore[assignment]

try:
    import keyboard  # type: ignore
except ImportError:
    keyboard = None  # type: ignore[assignment]
try:
    from PIL import Image, ImageTk
except ImportError:
    Image = ImageTk = None  # type: ignore[assignment]

from ..config import (
    SESSION_SNAPSHOT_PATH, SESSION_TOGGLE_ID, DEFAULT_SESSION_HOTKEY,
    ConfigStore, desktop_directory, expand_portable_path,
    read_autostart_state, set_autostart,
)
from ..hotkeys import HotkeyManager, normalize_hotkey, normalize_key_name
from ..session import (
    capture_visible_application_windows, capture_and_save_session,
    restore_saved_session, session_snapshot_is_pending,
)
from ..single_instance import SingleInstanceGuard
from ..tray import TrayController
from ..wallpaper import WallpaperRenderer
from .hotkey_list import HotkeyListView
from . import theme
from .theme import (
    BG, SURFACE_ALT, SURFACE_HOVER, TEXT, MUTED, PURPLE,
    BLUE, GREEN, RED, YELLOW,
)


class MainWindow:
    def __init__(
        self,
        start_minimized: bool = False,
        single_instance_guard: SingleInstanceGuard | None = None,
    ):
        if ctk is None:
            raise RuntimeError("Не найдена библиотека customtkinter. Установите зависимости: python -m pip install -r requirements.txt")
        ctk.set_appearance_mode("dark")
        ctk.set_default_color_theme("blue")

        self.root = ctk.CTk()
        self.root.title("HyprKeys  —  Global Hotkeys")
        self.root.geometry(theme.WINDOW_SIZE)
        self.root.minsize(*theme.MIN_WINDOW_SIZE)
        self.root.configure(fg_color=BG)
        try:
            self.root.attributes("-alpha", 1.0)
        except Exception:
            pass
        self.root.protocol("WM_DELETE_WINDOW", self.hide_to_tray)

        self.ui_queue: queue.Queue[tuple[str, Any]] = queue.Queue()
        self.single_instance_guard = single_instance_guard
        self._single_instance_stop = threading.Event()
        self._single_instance_thread: threading.Thread | None = None
        self._show_requested = False
        if self.single_instance_guard is not None:
            self._single_instance_thread = threading.Thread(
                target=self._watch_single_instance_requests,
                name="HyprKeys-SingleInstance",
                daemon=True,
            )
            self._single_instance_thread.start()
        self.entries: list[dict[str, Any]] = []
        self.new_hotkey = ""
        self.selected_path = ""
        self.recording_hook: Any = None
        self.recording_target: tuple[str, str | None] | None = None
        self.recording_pending = False
        self.recorded_keys: list[str] = []
        self.recorded_keys_set: set[str] = set()
        self.recording_lock = threading.Lock()
        self.tray_icon: Any = None
        self.tray_thread: threading.Thread | None = None
        self.tray_controller = TrayController(
            on_open=self._tray_open,
            on_exit=self._tray_exit,
            on_error=lambda message: self.ui_queue.put(("tray_error", message)),
        )
        self.is_shutting_down = False
        self.font_family = self._detect_monospace_font()
        self.background_path = ""
        self.session_hotkey = DEFAULT_SESSION_HOTKEY
        self.session_restore_pending = False
        self.session_capture_running = False
        self.session_restore_running = False
        self._session_executor = ThreadPoolExecutor(max_workers=2, thread_name_prefix="HyprKeys-Session")
        # The wallpaper renderer owns decoded Pillow images on a single worker.
        # Tk PhotoImage objects are created and replaced only on the GUI thread.
        self._wallpaper_executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="HyprKeys-Wallpaper")
        self._wallpaper_renderer = WallpaperRenderer()
        self._wallpaper_last_rendered: Any = None
        self._wallpaper_generation = 0
        self.background_image_ref: Any = None
        self.background_canvas: Any = None
        self._background_canvas_item: Any = None
        self._background_after_id: Any = None
        self._layout_after_id: Any = None
        self._background_last_size: tuple[int, int] | None = None
        self._background_cache_key: tuple[Any, ...] | None = None
        self._background_request_key: tuple[Any, ...] | None = None
        self._ui_items: dict[str, int] = {}
        self._scroll_offset = 0
        self._entry_row_height = theme.ROW_HEIGHT
        self._list_top = 394
        self._list_bottom = 728
        self._canvas_width = 1040
        self._canvas_height = 760

        self.startup_messages: list[str] = []
        self.config_store = ConfigStore()
        self._load_config()
        self.session_restore_pending = self._session_snapshot_is_pending()
        self.hotkeys = HotkeyManager(keyboard, self._queue_hotkey_launch)
        hotkey_errors = self.hotkeys.load(
            self.entries,
            {SESSION_TOGGLE_ID: self.session_hotkey},
        )

        self._build_ui()
        self.root.bind("<Configure>", self._on_root_configure, add="+")
        self.root.bind_all("<MouseWheel>", self._on_mousewheel, add="+")
        self._refresh_entries()
        self.root.after(50, self._process_ui_queue)
        self.root.after(100, self._schedule_background_render)

        if keyboard is None:
            self._set_status("Пакет keyboard не установлен — глобальные хоткеи недоступны", RED)
        elif hotkey_errors:
            self._set_status(f"Не удалось зарегистрировать хоткеи: {len(hotkey_errors)}", RED)
        elif self.startup_messages:
            self._set_status(self.startup_messages[0], YELLOW)
        else:
            self._set_status("Готово · глобальные хоткеи активны", GREEN)

        if start_minimized:
            self.root.after(300, self._hide_to_tray_after_startup)

    def _on_root_configure(self, event: Any) -> None:
        """Debounce expensive wallpaper work; moving the window is a no-op."""
        if event.widget is not self.root or event.width <= 1 or event.height <= 1:
            return
        size = (event.width, event.height)
        if size == self._background_last_size:
            return
        self._background_last_size = size

        if self._layout_after_id is not None:
            try:
                self.root.after_cancel(self._layout_after_id)
            except Exception:
                pass
        self._layout_after_id = self.root.after_idle(self._layout_ui)

        if self._background_after_id is not None:
            try:
                self.root.after_cancel(self._background_after_id)
            except Exception:
                pass
        # Pillow resize + blur runs once after the resize burst has settled.
        self._background_after_id = self.root.after(220, self._schedule_background_render)

    def _schedule_background_render(self) -> None:
        self._background_after_id = None
        if self.is_shutting_down or self.background_canvas is None or Image is None:
            return
        width = max(1, self.root.winfo_width())
        height = max(1, self.root.winfo_height())
        if width <= 1 or height <= 1:
            self._background_after_id = self.root.after(100, self._schedule_background_render)
            return

        path_value = self.background_path
        if path_value:
            try:
                stat = os.stat(path_value)
                mtime_ns, file_size = stat.st_mtime_ns, stat.st_size
            except OSError as exc:
                self._set_status(f"Не удалось прочитать обои: {exc}", RED)
                path_value = ""
                mtime_ns = file_size = 0
        else:
            mtime_ns = file_size = 0

        cache_key = (os.path.abspath(path_value) if path_value else "", mtime_ns, file_size, width, height)
        if cache_key == self._background_cache_key and self.background_image_ref is not None:
            return
        if cache_key == self._background_request_key:
            return

        self._wallpaper_generation += 1
        generation = self._wallpaper_generation
        self._background_request_key = cache_key
        future = self._wallpaper_executor.submit(
            self._render_wallpaper, path_value, mtime_ns, file_size, width, height
        )

        def completed(done_future: Any, request_id: int = generation, key: tuple[Any, ...] = cache_key) -> None:
            # Future callbacks run on a worker thread: they only enqueue data.
            self.ui_queue.put(("wallpaper_ready", (request_id, key, done_future)))

        future.add_done_callback(completed)

    def _render_wallpaper(self, path_value: str, mtime_ns: int, file_size: int, width: int, height: int) -> Any:
        return self._wallpaper_renderer.render(path_value, mtime_ns, file_size, width, height)

    def _apply_background(self) -> None:
        """Backward-compatible entry point used by background actions."""
        self._schedule_background_render()

    def _accept_wallpaper_result(self, payload: Any) -> None:
        generation, cache_key, future = payload
        if self.is_shutting_down or generation != self._wallpaper_generation:
            return
        try:
            rendered = future.result()
            photo = ImageTk.PhotoImage(rendered, master=self.root)
            # Update the Tk item before releasing the previous strong reference.
            if self._background_canvas_item is not None:
                self.background_canvas.itemconfigure(self._background_canvas_item, image=photo)
                self.background_canvas.tag_lower("wallpaper")
            old_photo = self.background_image_ref
            self.background_image_ref = photo
            self._wallpaper_last_rendered = rendered
            if hasattr(self, "hotkey_list"):
                self.hotkey_list.set_backdrop(rendered)
            self._background_cache_key = cache_key
            self._background_request_key = None
            del old_photo
        except Exception as exc:
            self._background_request_key = None
            self._set_status(f"Не удалось подготовить фон: {exc}", RED)

    def _reset_wallpaper_worker_cache(self) -> None:
        self._wallpaper_renderer.reset()

    def _choose_background(self) -> None:
        selected = filedialog.askopenfilename(
            parent=self.root,
            title="Выберите фоновое изображение",
            filetypes=[
                ("Изображения", "*.png *.jpg *.jpeg *.webp *.bmp"),
                ("Все файлы", "*.*"),
            ],
        )
        if not selected:
            return
        if Image is None:
            self._set_status("Для фона необходим Pillow: python -m pip install Pillow", RED)
            return
        try:
            with Image.open(selected) as image:
                image.verify()
            self.background_path = selected
            self._background_cache_key = None
            self._schedule_background_render()
            self.save_config()
            self._set_status("Фоновое изображение установлено", GREEN)
        except Exception as exc:
            self._set_status(f"Не удалось открыть изображение: {exc}", RED)

    def _remove_background(self) -> None:
        self.background_path = ""
        self._background_cache_key = None
        self._background_request_key = None
        self._wallpaper_generation += 1  # invalidate a render already in flight
        if self.background_canvas is not None and self._background_canvas_item is not None:
            self.background_canvas.itemconfigure(self._background_canvas_item, image="")
        old_photo = self.background_image_ref
        self.background_image_ref = None
        del old_photo
        # Reset source/cache on the renderer thread after any currently running task.
        self._wallpaper_executor.submit(self._reset_wallpaper_worker_cache)
        self._schedule_background_render()
        self.save_config()
        self._set_status("Фоновое изображение удалено", GREEN)

    def _detect_monospace_font(self) -> str:
        preferred = theme.MONO_FONT_CANDIDATES
        try:
            families = set(self.root.tk.call("font", "families"))
            for family in preferred:
                if family in families:
                    return family
        except Exception:
            pass
        return theme.DEFAULT_FONT

    def _load_config(self) -> None:
        self.entries, self.background_path, self.session_hotkey, messages = self.config_store.load()
        self.startup_messages.extend(messages)

    def save_config(self) -> bool:
        return self.config_store.save(
            self.entries, self.background_path, self.session_hotkey,
            on_error=lambda message: self._set_status(message, RED),
        )

    def _build_ui(self) -> None:
        """Create a Canvas-rendered glass UI with normal CTk controls on top."""
        self.background_canvas = tk.Canvas(
            self.root, bd=0, highlightthickness=0, bg=BG, relief="flat"
        )
        self.background_canvas.place(x=0, y=0, relwidth=1, relheight=1)
        self._background_canvas_item = self.background_canvas.create_image(
            0, 0, anchor="nw", image="", tags=("wallpaper",)
        )
        self.hotkey_list = HotkeyListView(
            self.root, self.font_family,
            on_launch=self._launch_entry,
            on_edit=self._edit_hotkey,
            on_delete=self._delete_entry,
        )
        self.entries_scrollbar = self.hotkey_list.scrollbar

        canvas = self.background_canvas
        mono = self.font_family
        self._ui_items = {
            "brand": canvas.create_text(0, 0, anchor="w", text="⌘  HYPRKEYS", fill=PURPLE,
                                        font=(mono, 19, "bold")),
            "subtitle": canvas.create_text(0, 0, anchor="w", text="WINDOWS  /  GLOBAL HOTKEY DAEMON",
                                           fill=MUTED, font=(mono, 9)),
            "add_title": canvas.create_text(0, 0, anchor="w", text="＋  НОВОЕ НАЗНАЧЕНИЕ",
                                            fill=PURPLE, font=(mono, 12, "bold")),
            "name_label": canvas.create_text(0, 0, anchor="w", text="Название", fill=MUTED,
                                             font=(mono, 10)),
            "path_label": canvas.create_text(0, 0, anchor="w", text="Файл не выбран", fill=MUTED,
                                             font=(mono, 9), width=500),
            "key_label": canvas.create_text(0, 0, anchor="w", text="Горячая клавиша", fill=MUTED,
                                            font=(mono, 10)),
            "hotkey_badge_bg": canvas.create_rectangle(0, 0, 0, 0, fill="#313244",
                                                        outline="#45475a", width=1),
            "hotkey_badge_text": canvas.create_text(0, 0, anchor="center", text="НЕ ЗАДАНО",
                                                    fill=YELLOW, font=(mono, 10, "bold")),
            "list_title": canvas.create_text(0, 0, anchor="w", text="АКТИВНЫЕ НАЗНАЧЕНИЯ",
                                             fill=BLUE, font=(mono, 11, "bold")),
            "count": canvas.create_text(0, 0, anchor="e", text="0 ITEMS", fill=MUTED,
                                        font=(mono, 9)),
            "status_dot": canvas.create_text(0, 0, anchor="center", text="●", fill=GREEN,
                                             font=(mono, 12, "bold")),
            "status": canvas.create_text(0, 0, anchor="w", text="Инициализация…", fill=MUTED,
                                         font=(mono, 9)),
            "config": canvas.create_text(0, 0, anchor="e", text="CONFIG  ·  config.json",
                                         fill="#6c7086", font=(mono, 9)),
        }

        # Header controls are intentionally compact and opaque for contrast.
        self.background_button = ctk.CTkButton(
            self.root, text="▧  Фон", width=90, height=30, corner_radius=9,
            fg_color="#313244", hover_color="#45475a", border_width=1,
            border_color=PURPLE, font=(mono, 10, "bold"), command=self._choose_background,
        )
        self.remove_background_button = ctk.CTkButton(
            self.root, text="×", width=30, height=30, corner_radius=9,
            fg_color="#313244", hover_color="#633949", text_color=RED,
            font=(mono, 13, "bold"), command=self._remove_background,
        )
        self.autostart_switch = ctk.CTkSwitch(
            self.root, text="AUTOSTART", width=160, height=30,
            font=(mono, 10, "bold"), text_color=TEXT,
            progress_color=PURPLE, button_color=BLUE, button_hover_color=PURPLE,
            command=self._on_autostart_toggle,
        )
        if read_autostart_state():
            self.autostart_switch.select()
        if os.name != "nt":
            self.autostart_switch.configure(state="disabled")

        self.name_entry = ctk.CTkEntry(
            self.root, placeholder_text="Например: Browser / Game / Editor",
            fg_color=SURFACE_ALT, border_color="#59607e", text_color=TEXT,
            placeholder_text_color="#6c7086", corner_radius=9, height=34,
            font=(mono, 11),
        )
        self.path_button = ctk.CTkButton(
            self.root, text="Выбрать ярлык / файл", command=self._choose_file,
            width=185, height=34, corner_radius=9, fg_color=SURFACE_HOVER,
            hover_color="#45475a", text_color=TEXT, border_width=1,
            border_color=BLUE, font=(mono, 10, "bold"),
        )
        self.record_button = ctk.CTkButton(
            self.root, text="⏺  Записать хоткей",
            command=lambda: self._start_recording(("new", None)),
            width=180, height=34, corner_radius=9, fg_color="#313244",
            hover_color="#45475a", text_color=TEXT, border_width=1,
            border_color=PURPLE, font=(mono, 10, "bold"),
        )
        self.finish_record_button = ctk.CTkButton(
            self.root, text="✓  Готово", command=self._complete_recording,
            width=105, height=34, corner_radius=9, fg_color="#243b35",
            hover_color="#315849", text_color=GREEN, border_width=1,
            border_color=GREEN, font=(mono, 10, "bold"),
        )
        self.finish_record_button.place_forget()
        self.add_button = ctk.CTkButton(
            self.root, text="＋  Добавить", command=self._add_entry,
            width=145, height=34, corner_radius=9, fg_color="#3b2f55",
            hover_color="#594078", text_color="#f5e9ff", border_width=1,
            border_color=PURPLE, font=(mono, 10, "bold"),
        )
        self.session_button = ctk.CTkButton(
            self.root,
            text="",
            command=lambda: self._start_recording(("session_toggle", None)),
            height=30, corner_radius=9, fg_color="#243b35", hover_color="#315849",
            text_color=GREEN, border_width=1, border_color=GREEN,
            font=(mono, 9, "bold"),
        )
        self._update_session_hotkey_button()
        self._layout_ui()

    @staticmethod
    def _place_ctk(widget: Any, x: int, y: int, width: int, height: int) -> None:
        """Size a CustomTkinter widget before placing it.

        CTkBaseClass deliberately rejects width/height in ``place()``.  These
        dimensions belong to the widget itself, so update them with configure()
        and pass only positional options to the geometry manager.
        """
        widget.configure(width=max(1, int(width)), height=max(1, int(height)))
        widget.place(x=int(x), y=int(y))

    def _layout_ui(self) -> None:
        """Lay out the glass panels and controls on a shared, responsive grid."""
        self._layout_after_id = None
        if self.is_shutting_down or self.background_canvas is None:
            return

        width = max(850, self.root.winfo_width())
        height = max(620, self.root.winfo_height())
        self._canvas_width, self._canvas_height = width, height
        c = self.background_canvas

        def move(name: str, x: float, y: float, anchor: str | None = None) -> None:
            item = self._ui_items.get(name)
            if item is not None:
                c.coords(item, x, y)
                if anchor:
                    c.itemconfigure(item, anchor=anchor)

        # Header: left-aligned brand, right-aligned utility controls.
        move("brand", 32, 34)
        move("subtitle", 34, 63)
        background_x = width - 375
        remove_background_x = background_x + 100
        autostart_x = remove_background_x + 40
        self._place_ctk(self.background_button, background_x, 22, 90, 30)
        self._place_ctk(self.remove_background_button, remove_background_x, 22, 30, 30)
        self._place_ctk(self.autostart_switch, autostart_x, 21, 205, 32)

        # Add/edit panel: labels, inputs and actions share three clear rows.
        move("add_title", 30, 124)
        move("name_label", 30, 165)
        move("path_label", 232, 207)
        move("key_label", 30, 255)

        self._place_ctk(self.name_entry, 140, 147, width - 170, 34)
        self._place_ctk(self.path_button, 30, 190, 185, 34)
        c.itemconfigure(self._ui_items["path_label"], width=max(160, width - 270))

        c.coords(self._ui_items["hotkey_badge_bg"], 150, 239, 314, 271)
        move("hotkey_badge_text", 232, 255, "center")

        recording = self.recording_target is not None
        record_width = 220 if recording else 180
        self._place_ctk(self.record_button, 330, 238, record_width, 34)
        if recording:
            self._place_ctk(
                self.finish_record_button, 330 + record_width + 8, 238, 105, 34
            )
        else:
            self.finish_record_button.place_forget()
        self._place_ctk(self.add_button, width - 175, 238, 145, 34)

        self._place_ctk(self.session_button, 30, 290, width - 60, 34)

        # List: the heading and scrollbar stay inside the same panel gutters.
        move("list_title", 24, 373)
        move("count", width - 28, 373, "e")
        self._list_top = 394
        self._list_bottom = max(self._list_top + 100, height - 72)
        scrollbar_height = max(100, self._list_bottom - self._list_top)
        if hasattr(self, "hotkey_list"):
            self.hotkey_list.layout(
                26, self._list_top, max(140, width - 68), scrollbar_height,
                self._wallpaper_last_rendered,
            )

        # Footer: keep the status text clear of the right-side config label.
        move("status_dot", 30, height - 27, "center")
        move("status", 47, height - 27)
        move("config", width - 28, height - 27, "e")
        c.itemconfigure(self._ui_items["status"], width=max(180, width - 280))

        self._render_entry_list()

    def _update_session_hotkey_button(self) -> None:
        """Show the next session action and its single configurable shortcut."""
        if not hasattr(self, "session_button"):
            return
        if self.session_capture_running:
            label, color = "СОХРАНЯЮ СЕАНС…", YELLOW
        elif self.session_restore_running:
            label, color = "ВОССТАНАВЛИВАЮ СЕАНС…", YELLOW
        elif self.session_restore_pending:
            label, color = "↻ ВОССТАНОВИТЬ СОХРАНЁННЫЙ СЕАНС", BLUE
        else:
            label, color = "💾 СОХРАНИТЬ ТЕКУЩИЙ СЕАНС", GREEN
        self.session_button.configure(
            text=f"{label}  ·  {self.session_hotkey.upper()}",
            border_color=color,
            text_color=color,
            state="disabled" if (self.session_capture_running or self.session_restore_running) else "normal",
        )

    def _update_path_label(self, text: str, color: str = MUTED) -> None:
        item = self._ui_items.get("path_label")
        if item is not None:
            self.background_canvas.itemconfigure(item, text=text, fill=color)

    def _update_hotkey_badge(self, text: str, color: str = YELLOW, fill: str = "#313244") -> None:
        bg = self._ui_items.get("hotkey_badge_bg")
        label = self._ui_items.get("hotkey_badge_text")
        if bg is not None:
            self.background_canvas.itemconfigure(bg, fill=fill)
        if label is not None:
            self.background_canvas.itemconfigure(label, text=text, fill=color)

    def _set_status(self, message: str, color: str = MUTED) -> None:
        item = self._ui_items.get("status")
        if item is not None:
            self.background_canvas.itemconfigure(item, text=message, fill=color)
        dot = self._ui_items.get("status_dot")
        if dot is not None:
            self.background_canvas.itemconfigure(dot, fill=color)

    def _on_mousewheel(self, event: Any) -> str | None:
        if not hasattr(self, "hotkey_list"):
            return None
        return self.hotkey_list.handle_global_mousewheel(event)

    def _on_scrollbar_command(self, *args: Any) -> None:
        if hasattr(self, "hotkey_list"):
            self.hotkey_list._on_scrollbar(*args)

    def _set_scroll_offset(self, value: int) -> None:
        if hasattr(self, "hotkey_list"):
            self.hotkey_list.set_scroll_offset(value)

    def _render_entry_list(self) -> None:
        count_item = self._ui_items.get("count")
        if count_item is not None and self.background_canvas is not None:
            self.background_canvas.itemconfigure(
                count_item, text=f"{len(self.entries)} ITEMS"
            )
        if hasattr(self, "hotkey_list"):
            self.hotkey_list.set_entries(self.entries, self.hotkeys.errors)

    def _choose_file(self) -> None:
        file_path = filedialog.askopenfilename(
            parent=self.root,
            title="Выберите ярлык или файл",
            initialdir=str(desktop_directory()),
            filetypes=[
                ("Ярлыки и приложения", "*.lnk *.url *.exe"),
                ("Ярлыки Windows (*.lnk)", "*.lnk"),
                ("Интернет-ярлыки (*.url)", "*.url"),
                ("Программы (*.exe)", "*.exe"),
                ("Все файлы", "*.*"),
            ],
        )
        if not file_path:
            return
        self.selected_path = os.path.normpath(file_path)
        self._update_path_label(self.selected_path, TEXT)
        if not self.name_entry.get().strip():
            self.name_entry.insert(0, Path(file_path).stem)
        self._set_status("Файл выбран · назначьте комбинацию клавиш", BLUE)

    def _hotkey_in_use(
        self,
        hotkey: str,
        exclude_id: str | None = None,
        exclude_session: str | None = None,
    ) -> bool:
        wanted = normalize_hotkey(hotkey).casefold()
        for entry in self.entries:
            if entry["id"] == exclude_id:
                continue
            try:
                if normalize_hotkey(entry.get("hotkey", "")).casefold() == wanted:
                    return True
            except ValueError:
                continue
        if exclude_session != "session_toggle":
            try:
                if normalize_hotkey(self.session_hotkey).casefold() == wanted:
                    return True
            except ValueError:
                pass
        return False

    def _start_recording(self, target: tuple[str, str | None]) -> None:
        if keyboard is None:
            self._set_status("Для записи комбинаций установите пакет keyboard", RED)
            return

        if self.recording_hook is not None:
            self._stop_recording_hook()
        self.hotkeys.pause()
        self.recording_target = target
        with self.recording_lock:
            self.recording_pending = False
            self.recorded_keys.clear()
            self.recorded_keys_set.clear()
        try:
            self.recording_hook = keyboard.hook(self._on_recording_event)
        except Exception as exc:
            self.recording_target = None
            self.hotkeys.resume()
            self._set_status(f"Не удалось начать запись клавиатуры: {exc}", RED)
            return

        self._update_hotkey_badge("НАЖМИТЕ КЛАВИШИ…", YELLOW, "#3b2f20")
        self.record_button.configure(
            text="● Запись активна…  (Esc — отмена)",
            border_color=YELLOW,
            width=235,
        )
        if target[0] == "session_toggle":
            self.session_button.configure(
                text="● НАЖМИТЕ НОВУЮ КОМБИНАЦИЮ · ESC — ОТМЕНА",
                border_color=YELLOW, text_color=YELLOW,
            )
        self._layout_ui()
        self.add_button.configure(state="disabled")
        self._set_status(
            "Нажимайте нужные клавиши по очереди (например Ctrl, Alt, 1), затем нажмите «Готово»",
            YELLOW,
        )
        self._refresh_entries()

    def _on_recording_event(self, event: Any) -> None:
        """Collect every distinct key-down until the user confirms the chord."""
        if getattr(event, "event_type", None) != "down":
            return
        key_name = normalize_key_name(getattr(event, "name", "") or "")
        if not key_name:
            return

        with self.recording_lock:
            if self.recording_pending or self.recording_target is None:
                return

            # Escape on its own cancels. Escape after another key is a valid
            # member of the chord, just like any other non-modifier key.
            if key_name == "esc" and not self.recorded_keys:
                self.recording_pending = True
                self.ui_queue.put(("record_cancel", None))
                return

            if key_name not in self.recorded_keys_set:
                self.recorded_keys_set.add(key_name)
                self.recorded_keys.append(key_name)
                preview = "  +  ".join(key.upper() for key in self.recorded_keys)
                self.ui_queue.put(("record_preview", preview))

    def _complete_recording(self) -> None:
        """Finish recording from the UI after the user has pressed all keys."""
        with self.recording_lock:
            keys = list(self.recorded_keys)
            if not keys:
                self._set_status("Пока не нажато ни одной клавиши", YELLOW)
                return
            self.recording_pending = True

        try:
            combo = normalize_hotkey("+".join(keys))
        except ValueError as exc:
            with self.recording_lock:
                self.recording_pending = False
            self._set_status(str(exc), YELLOW)
            return
        self._finish_recording(combo)

    def _stop_recording_hook(self) -> None:
        hook = self.recording_hook
        self.recording_hook = None
        if keyboard is not None and hook is not None:
            try:
                keyboard.unhook(hook)
            except Exception:
                pass

    def _finish_recording(self, hotkey: str | None) -> None:
        target = self.recording_target
        self._stop_recording_hook()
        self.recording_target = None
        with self.recording_lock:
            self.recording_pending = False
            self.recorded_keys.clear()
            self.recorded_keys_set.clear()
        self.record_button.configure(
            text="⏺  Записать хоткей", border_color=PURPLE, width=180
        )
        self._update_session_hotkey_button()
        self.finish_record_button.place_forget()
        self._layout_ui()
        self.add_button.configure(state="normal")

        if hotkey is None:
            if target and target[0] == "new":
                previous = self.new_hotkey.upper() if self.new_hotkey else "НЕ ЗАДАНО"
                self._update_hotkey_badge(
                    previous, PURPLE if self.new_hotkey else YELLOW, "#313244"
                )
        else:
            self._update_hotkey_badge(hotkey.upper(), PURPLE, "#3b2f55")

        if hotkey is None or target is None:
            self.hotkeys.resume()
            errors = self.hotkeys.errors
            if errors:
                self._set_status(f"Запись отменена · ошибки регистрации: {len(errors)}", YELLOW)
            else:
                self._set_status("Запись отменена · предыдущие хоткеи восстановлены", MUTED)
            self._refresh_entries()
            return

        try:
            hotkey = normalize_hotkey(hotkey)
        except ValueError as exc:
            self.hotkeys.resume()
            self._set_status(f"Некорректная комбинация: {exc}", RED)
            self._refresh_entries()
            return

        target_type, entry_id = target
        if target_type == "new":
            if self._hotkey_in_use(hotkey):
                self.hotkeys.resume()
                self._set_status(f"Комбинация {hotkey} уже назначена другому файлу", RED)
            else:
                self.new_hotkey = hotkey
                self._update_hotkey_badge(hotkey.upper(), PURPLE, "#3b2f55")
                self.hotkeys.resume()
                self._set_status(f"Записана комбинация {hotkey} · теперь нажмите «Добавить»", GREEN)
        elif target_type == "session_toggle":
            old_hotkey = self.session_hotkey
            if self._hotkey_in_use(hotkey, exclude_session="session_toggle"):
                self.hotkeys.resume()
                self._set_status(f"Комбинация {hotkey} уже используется", RED)
            else:
                try:
                    self.hotkeys.update_entry(SESSION_TOGGLE_ID, hotkey)
                    errors = self.hotkeys.resume()
                    if SESSION_TOGGLE_ID in errors:
                        self.hotkeys.pause()
                        self.hotkeys.update_entry(SESSION_TOGGLE_ID, old_hotkey)
                        self.hotkeys.resume()
                        self._set_status(
                            f"Не удалось зарегистрировать {hotkey}; оставлена прежняя комбинация",
                            RED,
                        )
                    else:
                        self.session_hotkey = hotkey
                        self.save_config()
                        self._update_session_hotkey_button()
                        self._set_status(f"Хоткей сеанса обновлён: {hotkey}", GREEN)
                except Exception as exc:
                    self.hotkeys.pause()
                    self.hotkeys.update_entry(SESSION_TOGGLE_ID, old_hotkey)
                    self.hotkeys.resume()
                    self._set_status(f"Не удалось заменить хоткей: {exc}", RED)
        elif target_type == "edit" and entry_id:
            entry = next((item for item in self.entries if item["id"] == entry_id), None)
            if entry is None:
                self.hotkeys.resume()
                self._set_status("Запись уже удалена", RED)
            elif self._hotkey_in_use(hotkey, exclude_id=entry_id):
                self.hotkeys.resume()
                self._set_status(f"Комбинация {hotkey} уже используется", RED)
            else:
                old_hotkey = entry["hotkey"]
                try:
                    self.hotkeys.update_entry(entry_id, hotkey)
                    entry["hotkey"] = hotkey
                    errors = self.hotkeys.resume()
                    if entry_id in errors:
                        # Roll back the model and the registration if the replacement failed.
                        self.hotkeys.pause()
                        entry["hotkey"] = old_hotkey
                        self.hotkeys.update_entry(entry_id, old_hotkey)
                        self.hotkeys.resume()
                        self._set_status(
                            f"Не удалось зарегистрировать {hotkey}; оставлена прежняя комбинация",
                            RED,
                        )
                    else:
                        self.save_config()
                        self._set_status(f"Хоткей обновлён: {hotkey}", GREEN)
                except Exception as exc:
                    self.hotkeys.pause()
                    entry["hotkey"] = old_hotkey
                    self.hotkeys.update_entry(entry_id, old_hotkey)
                    self.hotkeys.resume()
                    self._set_status(f"Не удалось заменить хоткей: {exc}", RED)
        self._refresh_entries()

    def _add_entry(self) -> None:
        name = self.name_entry.get().strip()
        path_value = self.selected_path.strip()
        hotkey = self.new_hotkey.strip()
        if not name:
            self._set_status("Введите название назначения", YELLOW)
            self.name_entry.focus_set()
            return
        if not path_value:
            self._set_status("Сначала выберите файл или ярлык", YELLOW)
            return
        if not Path(path_value).is_file():
            self._set_status("Выбранный файл больше не существует", RED)
            return
        if not hotkey:
            self._set_status("Сначала запишите горячую клавишу", YELLOW)
            return
        try:
            hotkey = normalize_hotkey(hotkey)
        except ValueError as exc:
            self._set_status(f"Некорректная комбинация: {exc}", RED)
            return
        if self._hotkey_in_use(hotkey):
            self._set_status(f"Комбинация {hotkey} уже используется", RED)
            return

        entry = {
            "id": str(uuid.uuid4()),
            "name": name,
            "path": os.path.normpath(path_value),
            "hotkey": hotkey,
        }
        try:
            self.hotkeys.add_entry(entry["id"], hotkey)
        except Exception as exc:
            self._set_status(f"Не удалось зарегистрировать {hotkey}: {exc}", RED)
            return

        self.entries.append(entry)
        self.save_config()
        self.name_entry.delete(0, "end")
        self.selected_path = ""
        self._update_path_label("Файл не выбран", MUTED)
        self.new_hotkey = ""
        self._update_hotkey_badge("НЕ ЗАДАНО", YELLOW, "#313244")
        self._refresh_entries()
        self._set_status(f"Добавлено: {name}  ·  {hotkey}", GREEN)

    def _edit_hotkey(self, entry_id: str) -> None:
        self._start_recording(("edit", entry_id))

    def _delete_entry(self, entry_id: str) -> None:
        entry = next((item for item in self.entries if item["id"] == entry_id), None)
        if entry is None:
            return
        self.hotkeys.remove_entry(entry_id)
        self.entries = [item for item in self.entries if item["id"] != entry_id]
        self.save_config()
        self._refresh_entries()
        self._set_status(f"Удалено назначение: {entry['name']} · старый хоткей отключён", GREEN)

    def _launch_entry(self, entry_id: str) -> None:
        entry = next((item for item in self.entries if item["id"] == entry_id), None)
        if entry is None:
            return
        path_value = expand_portable_path(entry["path"])
        if not os.path.isfile(path_value):
            self._set_status(f"Файл не найден: {entry['name']}", RED)
            from tkinter import messagebox

            messagebox.showwarning(
                "Файл не найден",
                "Этот путь недоступен на данном компьютере:\n\n"
                f"{path_value}\n\n"
                "Проверьте config.json или выберите файл заново.",
                parent=self.root,
            )
            self._refresh_entries()
            return
        try:
            if os.name != "nt":
                raise OSError("Запуск ярлыков через os.startfile поддерживается только в Windows")
            os.startfile(path_value)  # type: ignore[attr-defined]
            self._set_status(f"Запущено: {entry['name']}", GREEN)
        except OSError as exc:
            from tkinter import messagebox

            if getattr(exc, "winerror", None) == 1223:
                details = (
                    "Windows отменила запуск приложения (ошибка 1223).\n\n"
                    "Такое бывает, если запрос UAC был отклонён/закрыт или сам\n"
                    "лаунчер Roblox отменил запуск. Проверьте, появляется ли запрос\n"
                    "подтверждения Windows, и попробуйте открыть ярлык вручную."
                )
            else:
                details = str(exc)
            messagebox.showerror(
                "Не удалось запустить файл",
                f"{entry['name']}\n\n{path_value}\n\n{details}",
                parent=self.root,
            )
            self._set_status(f"Ошибка запуска: {entry['name']}", RED)
        except Exception as exc:
            from tkinter import messagebox
            messagebox.showerror(
                "Не удалось запустить файл",
                f"{entry['name']}\n\n{path_value}\n\n{exc}",
                parent=self.root,
            )
            self._set_status(f"Ошибка запуска: {entry['name']}", RED)

    def _refresh_entries(self) -> None:
        self._render_entry_list()

    def _on_autostart_toggle(self) -> None:
        desired = bool(self.autostart_switch.get())
        try:
            set_autostart(desired)
            self.save_config()
            self._set_status(
                "Автозапуск включён · приложение будет стартовать в трее"
                if desired else "Автозапуск отключён",
                GREEN,
            )
        except Exception as exc:
            if desired:
                self.autostart_switch.deselect()
            else:
                self.autostart_switch.select()
            self._set_status(f"Не удалось изменить автозапуск: {exc}", RED)

    def _queue_hotkey_launch(self, entry_id: str) -> None:
        if entry_id == SESSION_TOGGLE_ID:
            self.ui_queue.put(("session_toggle", None))
        else:
            self.ui_queue.put(("launch", entry_id))

    def _watch_single_instance_requests(self) -> None:
        """Wait for secondary launches and ask the existing UI to come forward."""
        guard = self.single_instance_guard
        if guard is None:
            return
        while not self._single_instance_stop.is_set():
            try:
                signaled = guard.wait_for_show_request(500)
            except Exception:
                break
            if signaled and not self._single_instance_stop.is_set():
                self.ui_queue.put(("tray_open", None))

    def _hide_to_tray_after_startup(self) -> None:
        # If another launch requested the existing instance during startup,
        # don't immediately hide it again due to the --minimized callback.
        if not self._show_requested:
            self.hide_to_tray()

    def _release_single_instance(self) -> None:
        self._single_instance_stop.set()
        guard = self.single_instance_guard
        if guard is not None:
            guard.wake()
        thread = self._single_instance_thread
        if thread is not None and thread.is_alive() and thread is not threading.current_thread():
            thread.join(timeout=1.0)
        if guard is not None:
            guard.close()
            self.single_instance_guard = None

    def _process_ui_queue(self) -> None:
        if self.is_shutting_down:
            return
        try:
            while True:
                event_name, payload = self.ui_queue.get_nowait()
                if event_name == "launch":
                    self._launch_entry(str(payload))
                elif event_name == "session_toggle":
                    self._begin_session_toggle()
                elif event_name == "session_capture_done":
                    self._finish_session_capture(payload)
                elif event_name == "session_restore_done":
                    self._finish_session_restore(payload)
                elif event_name == "wallpaper_ready":
                    self._accept_wallpaper_result(payload)
                elif event_name == "record_cancel":
                    self._finish_recording(None)
                elif event_name == "record_preview":
                    self._update_hotkey_badge(str(payload), PURPLE, "#3b2f55")
                elif event_name == "tray_open":
                    self._restore_window()
                elif event_name == "tray_exit":
                    self._shutdown()
                elif event_name == "tray_error":
                    # Do not leave the user with an invisible process if the tray backend fails.
                    self.root.deiconify()
                    self._set_status(f"Ошибка системного трея: {payload}", RED)
        except queue.Empty:
            pass
        self.root.after(50, self._process_ui_queue)

    @staticmethod
    def _session_snapshot_is_pending() -> bool:
        return session_snapshot_is_pending(SESSION_SNAPSHOT_PATH)

    def _begin_session_toggle(self) -> None:
        if self.session_capture_running or self.session_restore_running:
            self._set_status("Операция с сеансом уже выполняется", YELLOW)
            return
        if self.session_restore_pending:
            self._begin_session_restore()
        else:
            self._begin_session_capture()

    @staticmethod
    def _capture_visible_application_windows() -> list[dict[str, Any]]:
        return capture_visible_application_windows()

    def _capture_and_save_session(self) -> tuple[int, list[str]]:
        return capture_and_save_session(SESSION_SNAPSHOT_PATH)

    def _begin_session_capture(self) -> None:
        if self.session_capture_running:
            self._set_status("Сохранение сеанса уже выполняется", YELLOW)
            return
        if os.name != "nt":
            self._set_status("Сохранение сеанса доступно только в Windows 10/11", RED)
            return
        self.session_capture_running = True
        self._update_session_hotkey_button()
        self._set_status("Собираю открытые программы и сохраняю сеанс…", BLUE)
        future = self._session_executor.submit(self._capture_and_save_session)
        future.add_done_callback(
            lambda completed: self.ui_queue.put(("session_capture_done", completed))
        )

    def _finish_session_capture(self, future: Any) -> None:
        self.session_capture_running = False
        try:
            count, _warnings = future.result()
            self.session_restore_pending = True
            self._update_session_hotkey_button()
            self._set_status(
                f"Сеанс сохранён: {count} программ · теперь то же сочетание восстановит его",
                GREEN if count else YELLOW,
            )
        except Exception as exc:
            self._update_session_hotkey_button()
            self._set_status(f"Не удалось сохранить сеанс: {exc}", RED)

    @staticmethod
    def _restore_saved_session() -> tuple[int, int, list[str]]:
        return restore_saved_session(SESSION_SNAPSHOT_PATH)

    def _begin_session_restore(self) -> None:
        if self.session_restore_running:
            self._set_status("Восстановление сеанса уже выполняется", YELLOW)
            return
        self.session_restore_running = True
        self._update_session_hotkey_button()
        self._set_status("Запускаю программы из сохранённого сеанса…", BLUE)
        future = self._session_executor.submit(self._restore_saved_session)
        future.add_done_callback(
            lambda completed: self.ui_queue.put(("session_restore_done", completed))
        )

    def _finish_session_restore(self, future: Any) -> None:
        self.session_restore_running = False
        try:
            started, skipped, errors = future.result()
            self.session_restore_pending = False
            self._update_session_hotkey_button()
            if errors:
                preview = " · ".join(errors[:2])
                suffix = f" · ещё ошибок: {len(errors) - 2}" if len(errors) > 2 else ""
                self._set_status(
                    f"Запущено: {started} · уже открыто: {skipped} · ошибок: {len(errors)} · {preview}{suffix}",
                    YELLOW if started or skipped else RED,
                )
            else:
                self._set_status(
                    f"Сеанс восстановлен · запущено: {started} · уже открыто: {skipped}",
                    GREEN,
                )
        except Exception as exc:
            self._update_session_hotkey_button()
            self._set_status(f"Не удалось восстановить сеанс: {exc}", RED)

    def _make_tray_image(self) -> Any:
        return self.tray_controller._make_image()

    def _ensure_tray(self) -> bool:
        result = self.tray_controller.start()
        self.tray_icon = self.tray_controller.icon
        self.tray_thread = self.tray_controller.thread
        if not result:
            self._set_status("Не удалось запустить системный трей", RED)
        return result

    def _tray_open(self, _icon: Any, _item: Any) -> None:
        self.ui_queue.put(("tray_open", None))

    def _tray_exit(self, _icon: Any, _item: Any) -> None:
        self.ui_queue.put(("tray_exit", None))

    def hide_to_tray(self) -> None:
        if self.is_shutting_down:
            return
        if not self._ensure_tray():
            # Keep the application accessible if the tray backend is unavailable.
            self.root.iconify()
            return
        self.root.withdraw()
        self._set_status("Работа продолжается в системном трее", GREEN)

    def _restore_window(self) -> None:
        if self.is_shutting_down:
            return
        self._show_requested = True
        self.root.deiconify()
        self.root.lift()
        try:
            self.root.focus_force()
        except Exception:
            pass
        self._set_status("Окно открыто · глобальные хоткеи активны", GREEN)

    def _shutdown(self) -> None:
        if self.is_shutting_down:
            return
        self.is_shutting_down = True
        self._stop_recording_hook()
        try:
            self.hotkeys.shutdown()
        except Exception:
            pass
        self.save_config()
        try:
            self.tray_controller.stop()
        except Exception:
            pass
        # Detach the Tk image first; only then release our final strong reference.
        try:
            if self.background_canvas is not None and self._background_canvas_item is not None:
                self.background_canvas.itemconfigure(self._background_canvas_item, image="")
        except Exception:
            pass
        old_photo = self.background_image_ref
        self.background_image_ref = None
        del old_photo
        try:
            self._wallpaper_executor.shutdown(wait=False, cancel_futures=True)
        except Exception:
            pass
        try:
            self._session_executor.shutdown(wait=False, cancel_futures=True)
        except Exception:
            pass
        self._release_single_instance()
        try:
            self.root.destroy()
        except Exception:
            pass

    def run(self) -> None:
        self.root.mainloop()
