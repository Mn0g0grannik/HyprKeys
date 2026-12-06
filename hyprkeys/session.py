"""Windows application-window capture and session restore helpers.

The JSON version/state layout is unchanged from the original HyprKeys release.
"""
from __future__ import annotations
import json
import os
import subprocess
import time
from pathlib import Path
from typing import Any
import ctypes
from ctypes import wintypes

try:
    import psutil  # type: ignore
except ImportError:  # Allows importing and testing on non-Windows hosts.
    psutil = None  # type: ignore[assignment]

from .config import SESSION_SNAPSHOT_PATH
from .hotkeys import normalize_executable_path


def session_snapshot_is_pending(snapshot_path: Path = SESSION_SNAPSHOT_PATH) -> bool:
    """Return whether the saved snapshot still awaits its restore action."""
    try:
        payload = json.loads(snapshot_path.read_text(encoding="utf-8"))
        return isinstance(payload, dict) and payload.get("state") == "pending"
    except (OSError, json.JSONDecodeError, TypeError):
        return False

def capture_visible_application_windows() -> list[dict[str, Any]]:
    """Collect visible top-level application windows and their launch details."""
    if os.name != "nt":
        raise OSError("Сохранение сеанса поддерживается только в Windows 10/11")
    if psutil is None:
        raise RuntimeError("Не установлен psutil. Выполните: python -m pip install psutil")

    # Build the process lookup once; querying each PID separately is slower
    # and increases the chance that a short-lived process disappears midway.
    processes: dict[int, dict[str, Any]] = {}
    for process in psutil.process_iter(["pid", "name", "exe", "cmdline", "cwd"]):
        try:
            info = process.info
            pid = int(info.get("pid") or 0)
            executable = info.get("exe")
            if not pid or not executable:
                continue
            command_line = info.get("cmdline") or [executable]
            if not isinstance(command_line, (list, tuple)):
                command_line = [executable]
            command_line = [str(part) for part in command_line if part is not None]
            if not command_line:
                command_line = [str(executable)]
            processes[pid] = {
                "pid": pid,
                "name": str(info.get("name") or Path(executable).name),
                "exe": str(executable),
                "cmdline": command_line,
                "cwd": str(info.get("cwd") or ""),
            }
        except (psutil.NoSuchProcess, psutil.AccessDenied, psutil.ZombieProcess, OSError):
            continue
        except Exception:
            continue

    user32 = ctypes.WinDLL("user32", use_last_error=True)
    dwmapi = None
    try:
        dwmapi = ctypes.WinDLL("dwmapi", use_last_error=True)
    except OSError:
        pass

    enum_windows_proc = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
    user32.EnumWindows.argtypes = [enum_windows_proc, wintypes.LPARAM]
    user32.EnumWindows.restype = wintypes.BOOL
    user32.IsWindowVisible.argtypes = [wintypes.HWND]
    user32.IsWindowVisible.restype = wintypes.BOOL
    user32.GetWindow.argtypes = [wintypes.HWND, wintypes.UINT]
    user32.GetWindow.restype = wintypes.HWND
    user32.GetWindowTextLengthW.argtypes = [wintypes.HWND]
    user32.GetWindowTextLengthW.restype = ctypes.c_int
    user32.GetWindowTextW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
    user32.GetWindowTextW.restype = ctypes.c_int
    user32.GetWindowThreadProcessId.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.DWORD)]
    user32.GetWindowThreadProcessId.restype = wintypes.DWORD
    user32.GetWindowLongW.argtypes = [wintypes.HWND, ctypes.c_int]
    user32.GetWindowLongW.restype = ctypes.c_long

    if dwmapi is not None:
        try:
            dwmapi.DwmGetWindowAttribute.argtypes = [
                wintypes.HWND, wintypes.DWORD, ctypes.c_void_p, wintypes.DWORD
            ]
            dwmapi.DwmGetWindowAttribute.restype = ctypes.c_long
        except Exception:
            dwmapi = None

    GW_OWNER = 4
    GWL_EXSTYLE = -20
    WS_EX_TOOLWINDOW = 0x00000080
    DWMWA_CLOAKED = 14
    ignored_processes = {
        "applicationframehost.exe", "runtimebroker.exe", "shellexperiencehost.exe",
        "startmenuexperiencehost.exe", "searchhost.exe", "searchapp.exe",
        "textinputhost.exe", "lockapp.exe", "sihost.exe", "dwm.exe",
        "winlogon.exe", "csrss.exe", "services.exe", "svchost.exe",
    }
    own_pid = os.getpid()
    windows: list[dict[str, Any]] = []
    seen_pids: set[int] = set()

    def visit(hwnd: int, _lparam: int) -> bool:
        try:
            if not user32.IsWindowVisible(hwnd):
                return True
            # Owned popups/tool windows are usually dialogs, menus or palettes,
            # not independent applications that should be relaunched.
            if user32.GetWindow(hwnd, GW_OWNER):
                return True
            ex_style = int(user32.GetWindowLongW(hwnd, GWL_EXSTYLE))
            if ex_style & WS_EX_TOOLWINDOW:
                return True
            if dwmapi is not None:
                cloaked = wintypes.DWORD(0)
                result = dwmapi.DwmGetWindowAttribute(
                    hwnd, DWMWA_CLOAKED, ctypes.byref(cloaked), ctypes.sizeof(cloaked)
                )
                if result == 0 and cloaked.value:
                    return True

            title_length = user32.GetWindowTextLengthW(hwnd)
            if title_length <= 0:
                return True
            title_buffer = ctypes.create_unicode_buffer(min(title_length + 1, 32768))
            if not user32.GetWindowTextW(hwnd, title_buffer, len(title_buffer)):
                return True
            title = title_buffer.value.strip()
            if not title:
                return True

            pid = wintypes.DWORD(0)
            user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
            process_id = int(pid.value)
            process_info = processes.get(process_id)
            if not process_info or process_id == own_pid or process_id in seen_pids:
                return True
            if process_info["name"].casefold() in ignored_processes:
                return True

            windows.append({
                "name": process_info["name"],
                "exe": process_info["exe"],
                "cmdline": process_info["cmdline"],
                "cwd": process_info["cwd"],
                "window_title": title,
            })
            seen_pids.add(process_id)
        except Exception:
            # One inaccessible/disappearing window must not abort enumeration.
            return True
        return True

    callback = enum_windows_proc(visit)
    if not user32.EnumWindows(callback, 0):
        error_code = ctypes.get_last_error()
        if error_code:
            raise OSError(error_code, "Windows не удалось перечислить открытые окна")
    return windows

def capture_and_save_session(snapshot_path: Path = SESSION_SNAPSHOT_PATH) -> tuple[int, list[str]]:
    windows = capture_visible_application_windows()
    payload = {
        "version": 1,
        "state": "pending",
        "saved_at": time.strftime("%Y-%m-%d %H:%M:%S"),
        "windows": windows,
    }
    temporary_path = snapshot_path.with_suffix(".json.tmp")
    try:
        temporary_path.write_text(
            json.dumps(payload, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
        os.replace(temporary_path, snapshot_path)
    except OSError:
        try:
            temporary_path.unlink(missing_ok=True)
        except OSError:
            pass
        raise
    return len(windows), []

def restore_saved_session(snapshot_path: Path = SESSION_SNAPSHOT_PATH) -> tuple[int, int, list[str]]:
    if not snapshot_path.is_file():
        raise FileNotFoundError(
            f"Снимок сеанса не найден: {snapshot_path.name}. Сначала сохраните сеанс."
        )
    if psutil is None:
        raise RuntimeError("Не установлен psutil. Выполните: python -m pip install psutil")

    payload = json.loads(snapshot_path.read_text(encoding="utf-8"))
    if not isinstance(payload, dict) or not isinstance(payload.get("windows"), list):
        raise ValueError("Файл снимка сеанса имеет неверный формат")

    # Build this set once. An app the user deliberately left open (for
    # example, a browser while gaming) must not be launched a second time.
    running_executables: set[str] = set()
    for process in psutil.process_iter(["exe"]):
        try:
            executable_now = process.info.get("exe")
            key = normalize_executable_path(executable_now or "")
            if key:
                running_executables.add(key)
        except (psutil.NoSuchProcess, psutil.AccessDenied, psutil.ZombieProcess, OSError):
            continue
        except Exception:
            continue

    started = 0
    skipped = 0
    errors: list[str] = []
    for index, item in enumerate(payload["windows"], start=1):
        if not isinstance(item, dict):
            errors.append(f"Запись {index}: неверный формат")
            continue
        executable = os.path.expandvars(str(item.get("exe", "") or "").strip())
        if not executable or not os.path.isfile(executable):
            errors.append(f"{item.get('name') or f'Программа {index}'}: файл не найден")
            continue

        executable_key = normalize_executable_path(executable)
        if executable_key in running_executables:
            skipped += 1
            continue

        raw_args = item.get("cmdline")
        if isinstance(raw_args, list) and raw_args:
            command = [str(part) for part in raw_args]
            # The saved command line may contain a stale or relative argv[0].
            command[0] = executable
        else:
            command = [executable]

        working_directory = os.path.expandvars(str(item.get("cwd", "") or "").strip())
        if not working_directory or not os.path.isdir(working_directory):
            working_directory = None
        try:
            subprocess.Popen(command, executable=executable, cwd=working_directory)
            started += 1
            # Mark immediately to avoid duplicate launches for multiple saved
            # windows that share the same executable.
            running_executables.add(executable_key)
            # Give single-instance apps a moment to accept the next window request.
            time.sleep(0.25)
        except Exception as exc:
            errors.append(f"{item.get('name') or Path(executable).name}: {exc}")
            # Intentionally continue: one failed program must not block the rest.

    payload["state"] = "restored"
    temporary_path = snapshot_path.with_suffix(".json.tmp")
    try:
        temporary_path.write_text(
            json.dumps(payload, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
        os.replace(temporary_path, snapshot_path)
    except OSError as exc:
        try:
            temporary_path.unlink(missing_ok=True)
        except OSError:
            pass
        errors.append(f"Не удалось обновить состояние снимка: {exc}")
    return started, skipped, errors
