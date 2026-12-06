"""Hotkey normalization and registration, isolated from Tkinter."""
from __future__ import annotations
from typing import Any, Callable

MODIFIER_ORDER = ("ctrl", "alt", "shift", "windows")
MODIFIER_ALIASES = {
    "control": "ctrl", "left ctrl": "ctrl", "right ctrl": "ctrl",
    "left control": "ctrl", "right control": "ctrl", "left alt": "alt",
    "right alt": "alt", "left shift": "shift", "right shift": "shift",
    "win": "windows", "left windows": "windows", "right windows": "windows",
    "left win": "windows", "right win": "windows",
}


def normalize_key_name(name: str) -> str:
    value = " ".join(str(name).strip().lower().split())
    return MODIFIER_ALIASES.get(value, value)


def normalize_hotkey(value: str) -> str:
    """Canonicalize a simultaneous multi-key chord for the keyboard package."""
    parts = [normalize_key_name(part) for part in str(value).split("+")]
    parts = [part for part in parts if part]
    if not parts:
        raise ValueError("Пустая комбинация клавиш")
    unique_parts = list(dict.fromkeys(parts))
    modifiers = {part for part in unique_parts if part in MODIFIER_ORDER}
    ordinary = sorted(part for part in unique_parts if part not in MODIFIER_ORDER)
    if not ordinary:
        raise ValueError("Добавьте хотя бы одну основную клавишу помимо Ctrl / Alt / Shift / Win")
    return "+".join([m for m in MODIFIER_ORDER if m in modifiers] + ordinary)


def normalize_executable_path(path_value: str) -> str:
    import os
    expanded = os.path.expandvars(str(path_value or "").strip())
    if not expanded:
        return ""
    return os.path.normcase(os.path.abspath(os.path.normpath(expanded))).casefold()


class HotkeyManager:
    """Own only this application's global hotkey registrations."""
    def __init__(self, keyboard_module: Any, callback: Callable[[str], None]):
        self.keyboard = keyboard_module
        self.callback = callback
        self.handles: dict[str, Any] = {}
        self.specs: dict[str, str] = {}
        self.errors: dict[str, str] = {}
        self.paused = False

    def _create_handle(self, entry_id: str, hotkey: str) -> Any:
        if self.keyboard is None:
            raise RuntimeError("Не установлен пакет keyboard")
        canonical = normalize_hotkey(hotkey)
        return self.keyboard.add_hotkey(
            canonical, lambda item_id=entry_id: self.callback(item_id),
            suppress=False, trigger_on_release=False,
        )

    def _remove_handle(self, handle: Any) -> None:
        if self.keyboard is None or handle is None:
            return
        try:
            self.keyboard.remove_hotkey(handle)
        except Exception:
            try:
                self.keyboard.unhook(handle)
            except Exception:
                pass

    def load(self, entries: list[dict[str, Any]], extra_specs: dict[str, str] | None = None) -> dict[str, str]:
        self.specs = {
            str(entry["id"]): str(entry.get("hotkey", ""))
            for entry in entries if entry.get("hotkey")
        }
        for action_id, hotkey in (extra_specs or {}).items():
            if hotkey:
                self.specs[str(action_id)] = str(hotkey)
        return self.resume()

    def add_entry(self, entry_id: str, hotkey: str) -> None:
        canonical = normalize_hotkey(hotkey)
        if self.paused:
            self.specs[entry_id] = canonical
            self.errors.pop(entry_id, None)
            return
        handle = self._create_handle(entry_id, canonical)
        self.handles[entry_id] = handle
        self.specs[entry_id] = canonical
        self.errors.pop(entry_id, None)

    def update_entry(self, entry_id: str, hotkey: str) -> None:
        canonical = normalize_hotkey(hotkey)
        if self.paused:
            self.specs[entry_id] = canonical
            self.errors.pop(entry_id, None)
            return
        # Register first: if replacement fails, keep the old binding active.
        new_handle = self._create_handle(entry_id, canonical)
        old_handle = self.handles.get(entry_id)
        self.handles[entry_id] = new_handle
        self.specs[entry_id] = canonical
        self.errors.pop(entry_id, None)
        self._remove_handle(old_handle)

    def remove_entry(self, entry_id: str) -> None:
        self.specs.pop(entry_id, None)
        self.errors.pop(entry_id, None)
        self._remove_handle(self.handles.pop(entry_id, None))

    def pause(self) -> None:
        if self.paused:
            return
        self.paused = True
        for handle in list(self.handles.values()):
            self._remove_handle(handle)
        self.handles.clear()

    def resume(self) -> dict[str, str]:
        if not self.paused and self.handles:
            return dict(self.errors)
        self.paused = False
        self.errors.clear()
        for entry_id, hotkey in list(self.specs.items()):
            try:
                self.handles[entry_id] = self._create_handle(entry_id, hotkey)
            except Exception as exc:
                self.errors[entry_id] = str(exc)
        return dict(self.errors)

    def shutdown(self) -> None:
        self.pause()
        self.specs.clear()
        self.errors.clear()
