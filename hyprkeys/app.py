"""Command-line entry point and application lifecycle."""
from __future__ import annotations
import argparse
import os
import sys

from .single_instance import SingleInstanceGuard


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="HyprKeys — global hotkey launcher for Windows")
    parser.add_argument(
        "--minimized", action="store_true",
        help="Запустить приложение скрытым в системном трее",
    )
    args = parser.parse_args(argv)
    if os.name != "nt":
        print("HyprKeys предназначен для Windows 10/11. GUI можно открыть для проверки оформления, но Windows-функции недоступны.", file=sys.stderr)

    from .ui.main_window import MainWindow

    guard: SingleInstanceGuard | None = None
    app: MainWindow | None = None
    try:
        is_primary, guard = SingleInstanceGuard.acquire()
        if not is_primary:
            return 0
        app = MainWindow(start_minimized=args.minimized, single_instance_guard=guard)
        app.run()
        return 0
    finally:
        if app is not None:
            app._release_single_instance()
        elif guard is not None:
            guard.close()
