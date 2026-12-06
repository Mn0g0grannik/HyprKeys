"""System tray lifecycle isolated from the application window."""
from __future__ import annotations
import threading
from typing import Any, Callable

try:
    import pystray  # type: ignore
except ImportError:
    pystray = None  # type: ignore[assignment]
try:
    from PIL import Image, ImageDraw, ImageFont
except ImportError:
    Image = ImageDraw = ImageFont = None  # type: ignore[assignment]


class TrayController:
    def __init__(self, on_open: Callable[..., None], on_exit: Callable[..., None], on_error: Callable[[str], None]):
        self.on_open = on_open
        self.on_exit = on_exit
        self.on_error = on_error
        self.icon: Any = None
        self.thread: threading.Thread | None = None

    @staticmethod
    def _make_image() -> Any:
        if Image is None or ImageDraw is None:
            raise RuntimeError("Для системного трея необходим Pillow")
        image = Image.new("RGBA", (64, 64), (0, 0, 0, 0))
        draw = ImageDraw.Draw(image)
        draw.rounded_rectangle((3, 3, 60, 60), radius=15, fill="#1e1e2e", outline="#cba6f7", width=2)
        try:
            font = ImageFont.truetype(r"C:\Windows\Fonts\consola.ttf", 39)
        except Exception:
            font = ImageFont.load_default()
        draw.text((13, 6), "H", font=font, fill="#89b4fa", stroke_width=1, stroke_fill="#cba6f7")
        return image

    def start(self) -> bool:
        if pystray is None or Image is None:
            self.on_error("Для системного трея установите pystray и Pillow")
            return False
        if self.icon is not None and self.thread is not None and self.thread.is_alive():
            return True
        try:
            menu = pystray.Menu(
                pystray.MenuItem("Открыть", self.on_open, default=True),
                pystray.MenuItem("Выход", self.on_exit),
            )
            icon = pystray.Icon("HyprKeys", self._make_image(), "HyprKeys — Global Hotkeys", menu)
            self.icon = icon

            def run() -> None:
                try:
                    icon.run()
                except Exception as exc:
                    self.on_error(str(exc))

            self.thread = threading.Thread(target=run, name="HyprKeys-SystemTray", daemon=True)
            self.thread.start()
            return True
        except Exception as exc:
            self.on_error(f"Не удалось создать иконку трея: {exc}")
            self.icon = None
            self.thread = None
            return False

    def stop(self) -> None:
        icon = self.icon
        self.icon = None
        if icon is not None:
            try:
                icon.stop()
            except Exception:
                pass
        thread = self.thread
        self.thread = None
        if thread is not None and thread.is_alive() and thread is not threading.current_thread():
            thread.join(timeout=1.0)
