"""Configuration files, portable paths and Windows autostart integration."""
from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path
from typing import Any


APP_NAME = "HyprKeys"
REGISTRY_KEY = r"Software\Microsoft\Windows\CurrentVersion\Run"
REGISTRY_VALUE = "HyprKeys"
DEFAULT_SESSION_HOTKEY = "ctrl+alt+shift+s"
SESSION_TOGGLE_ID = "__hyprkeys_session_toggle__"


def app_directory() -> Path:
    """Return project/executable directory, not the package directory."""
    if getattr(sys, "frozen", False):
        return Path(sys.executable).resolve().parent
    # __file__ is .../hyprkeys/config.py; the project root is its parent.parent.
    return Path(__file__).resolve().parents[1]


APP_DIRECTORY = app_directory()
CONFIG_PATH = APP_DIRECTORY / "config.json"
SESSION_SNAPSHOT_PATH = APP_DIRECTORY / "session_snapshot.json"


def expand_portable_path(path_value: str) -> str:
    """Expand environment variables and the portable USERPROFILE token."""
    value = os.path.expandvars(str(path_value or "").strip())
    profile = os.environ.get("USERPROFILE") or str(Path.home())
    # expandvars on Windows is case-insensitive for the platform's variables;
    # explicit replacement also makes old files behave consistently elsewhere.
    import re
    value = re.sub(r"%USERPROFILE%", lambda _match: profile, value, flags=re.IGNORECASE)
    return os.path.normpath(value) if value else ""


def make_portable_path(path_value: str) -> str:
    """Store paths below the current profile with the %USERPROFILE% token."""
    expanded = expand_portable_path(path_value)
    if not expanded:
        return ""
    absolute_path = os.path.abspath(expanded)
    profile = os.environ.get("USERPROFILE") or str(Path.home())
    absolute_profile = os.path.abspath(profile)
    try:
        common = os.path.commonpath([absolute_profile, absolute_path])
        if os.path.normcase(common) == os.path.normcase(absolute_profile):
            relative = os.path.relpath(absolute_path, absolute_profile)
            return "%USERPROFILE%" if relative == "." else "%USERPROFILE%" + os.sep + relative
    except (OSError, ValueError):
        pass
    return absolute_path


def desktop_directory() -> Path:
    desktop = Path.home() / "Desktop"
    return desktop if desktop.is_dir() else Path.home()


def get_pythonw_executable() -> str:
    """Prefer pythonw.exe for a registry Run entry without a console window."""
    executable = Path(sys.executable)
    if getattr(sys, "frozen", False):
        return str(executable)
    if executable.name.lower() == "pythonw.exe":
        return str(executable)
    if executable.name.lower() == "python.exe":
        candidate = executable.with_name("pythonw.exe")
        if candidate.exists():
            return str(candidate)
    return str(executable)


def _winreg_module() -> Any:
    if os.name != "nt":
        raise OSError("Автозапуск через реестр доступен только в Windows")
    import winreg
    return winreg


def read_autostart_state() -> bool:
    if os.name != "nt":
        return False
    winreg = _winreg_module()
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, REGISTRY_KEY, 0, winreg.KEY_READ) as key:
            winreg.QueryValueEx(key, REGISTRY_VALUE)
        return True
    except OSError:
        return False


def set_autostart(enabled: bool) -> None:
    winreg = _winreg_module()
    with winreg.CreateKeyEx(
        winreg.HKEY_CURRENT_USER, REGISTRY_KEY, 0, winreg.KEY_SET_VALUE
    ) as key:
        if enabled:
            executable = get_pythonw_executable()
            if getattr(sys, "frozen", False):
                command = subprocess.list2cmdline([executable, "--minimized"])
            else:
                # Keep the compatibility launcher at project root so old Run
                # entries pointing to hypr_hotkeys.py continue to work too.
                script = str(APP_DIRECTORY / "main.py")
                command = subprocess.list2cmdline([executable, script, "--minimized"])
            winreg.SetValueEx(key, REGISTRY_VALUE, 0, winreg.REG_SZ, command)
        else:
            try:
                winreg.DeleteValue(key, REGISTRY_VALUE)
            except FileNotFoundError:
                pass


class ConfigStore:
    """Read/write the existing version-1 JSON shape atomically."""

    def __init__(self, path: Path = CONFIG_PATH):
        self.path = Path(path)

    def load(self) -> tuple[list[dict[str, Any]], str, str, list[str]]:
        entries: list[dict[str, Any]] = []
        background_path = ""
        session_hotkey = DEFAULT_SESSION_HOTKEY
        messages: list[str] = []
        if not self.path.exists():
            return entries, background_path, session_hotkey, messages
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
            if not isinstance(raw, dict):
                raise ValueError("Корень config.json должен быть объектом")
            background_path = expand_portable_path(str(raw.get("background_path", "") or ""))
            configured = str(raw.get("session_hotkey", DEFAULT_SESSION_HOTKEY) or DEFAULT_SESSION_HOTKEY).strip()
            from .hotkeys import normalize_hotkey
            try:
                session_hotkey = normalize_hotkey(configured)
            except ValueError:
                session_hotkey = DEFAULT_SESSION_HOTKEY
                messages.append("Некорректная комбинация session_hotkey; восстановлено значение по умолчанию")
            source_entries = raw.get("entries", [])
            if not isinstance(source_entries, list):
                raise ValueError("Поле entries должно быть списком")
            from uuid import uuid4
            for item in source_entries:
                if not isinstance(item, dict):
                    continue
                path_value = str(item.get("path", "")).strip()
                if not path_value:
                    continue
                hotkey_value = str(item.get("hotkey", "")).strip()
                try:
                    if hotkey_value:
                        hotkey_value = normalize_hotkey(hotkey_value)
                except ValueError:
                    # Keep malformed imported values visible; HotkeyManager reports them.
                    pass
                entries.append({
                    "id": str(item.get("id") or uuid4()),
                    "name": str(item.get("name") or Path(path_value).stem or "Без названия"),
                    "path": expand_portable_path(path_value),
                    "hotkey": hotkey_value,
                })
        except (OSError, json.JSONDecodeError, ValueError, TypeError) as exc:
            messages.append(f"Не удалось прочитать config.json: {exc}")
            entries = []
        return entries, background_path, session_hotkey, messages

    def save(
        self,
        entries: list[dict[str, Any]],
        background_path: str,
        session_hotkey: str,
        on_error: Any = None,
    ) -> bool:
        payload = {
            "version": 1,
            "autostart": read_autostart_state(),
            "background_path": make_portable_path(background_path) if background_path else "",
            "session_hotkey": session_hotkey,
            "entries": [
                {
                    "id": entry["id"],
                    "name": entry["name"],
                    "path": make_portable_path(entry["path"]),
                    "hotkey": entry["hotkey"],
                }
                for entry in entries
            ],
        }
        temporary_path = self.path.with_suffix(".json.tmp")
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            temporary_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
            os.replace(temporary_path, self.path)
            return True
        except OSError as exc:
            try:
                temporary_path.unlink(missing_ok=True)
            except OSError:
                pass
            if on_error:
                on_error(f"Не удалось сохранить config.json: {exc}")
            return False
