"""Bounded wallpaper rendering and glass-panel compositing."""
from __future__ import annotations
from collections import OrderedDict
import os
from typing import Any

try:
    from PIL import Image, ImageDraw, ImageFilter, ImageOps
except ImportError:  # The rest of the app remains importable without Pillow.
    Image = ImageDraw = ImageFilter = ImageOps = None  # type: ignore[assignment]


class WallpaperRenderer:
    """Stateful renderer; call only from its single-worker executor thread."""
    def __init__(self, max_entries: int = 3, max_cache_bytes: int = 48 * 1024 * 1024):
        self.cache: OrderedDict[tuple[Any, ...], Any] = OrderedDict()
        self.source: Any = None
        self.source_key: tuple[str, int, int] | None = None
        self.max_entries = max_entries
        self.max_cache_bytes = max_cache_bytes

    def render(self, path_value: str, mtime_ns: int, file_size: int, width: int, height: int) -> Any:
        if Image is None or ImageDraw is None or ImageFilter is None or ImageOps is None:
            raise RuntimeError("Для обработки обоев необходим Pillow")
        width, height = max(1, int(width)), max(1, int(height))
        cache_key = (path_value, mtime_ns, file_size, width, height)
        cached = self.cache.get(cache_key)
        if cached is not None:
            self.cache.move_to_end(cache_key)
            return cached

        if path_value:
            source_key = (os.path.abspath(path_value), mtime_ns, file_size)
            if self.source is None or self.source_key != source_key:
                with Image.open(path_value) as opened:
                    oriented = ImageOps.exif_transpose(opened)
                    oriented.thumbnail((2560, 2560), Image.Resampling.LANCZOS)
                    decoded = oriented.convert("RGB")
                self.source = decoded.copy()
                self.source_key = source_key
                self.cache.clear()
            source = self.source
            base = ImageOps.fit(source, (width, height), method=Image.Resampling.LANCZOS, centering=(0.5, 0.5))
            blur_radius = max(4, min(9, int(min(width, height) / 150)))
            base = base.filter(ImageFilter.GaussianBlur(radius=blur_radius))
            base = Image.blend(base, Image.new("RGB", (width, height), (17, 17, 27)), 0.28)
        else:
            base = Image.new("RGB", (width, height), (17, 17, 27))

        output = base.copy()
        panel_boxes = [
            (12, 12, width - 12, 90, 18),
            (12, 100, width - 12, 340, 18),
            (12, 352, width - 12, max(360, height - 56), 18),
            (12, max(0, height - 44), width - 12, max(1, height - 10), 12),
        ]
        for x1, y1, x2, y2, radius in panel_boxes:
            if x2 - x1 < 8 or y2 - y1 < 8:
                continue
            patch = output.crop((x1, y1, x2, y2))
            tint = Image.new("RGB", patch.size, (30, 30, 46))
            glass = Image.blend(patch, tint, 0.53)
            mask = Image.new("L", patch.size, 0)
            ImageDraw.Draw(mask).rounded_rectangle((0, 0, patch.width - 1, patch.height - 1), radius=radius, fill=255)
            output.paste(glass, (x1, y1), mask)

            # Reduced two-pass outline: soft glow plus a fine cool edge.
            glow = Image.new("RGBA", patch.size, (0, 0, 0, 0))
            ImageDraw.Draw(glow).rounded_rectangle(
                (1, 1, patch.width - 2, patch.height - 2), radius=radius,
                outline=(203, 166, 247, 62), width=2,
            )
            glow = glow.filter(ImageFilter.GaussianBlur(radius=4))
            output_rgba = output.convert("RGBA")
            output_rgba.alpha_composite(glow, dest=(x1, y1))
            output = output_rgba.convert("RGB")
            edge = ImageDraw.Draw(output)
            edge.rounded_rectangle((x1, y1, x2 - 1, y2 - 1), radius=radius, outline=(116, 105, 155), width=1)
            edge.rounded_rectangle((x1 + 1, y1 + 1, x2 - 2, y2 - 2), radius=max(2, radius - 1), outline=(75, 99, 143), width=1)

        self.cache[cache_key] = output
        self.cache.move_to_end(cache_key)
        cache_bytes = sum(image.width * image.height * 3 for image in self.cache.values())
        while self.cache and (len(self.cache) > self.max_entries or cache_bytes > self.max_cache_bytes):
            _old_key, old_image = self.cache.popitem(last=False)
            cache_bytes -= old_image.width * old_image.height * 3
        return output

    def reset(self) -> None:
        """Release retained Pillow images; call on the renderer worker."""
        self.cache.clear()
        self.source = None
        self.source_key = None
