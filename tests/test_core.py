from __future__ import annotations
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from hyprkeys.hotkeys import HotkeyManager, normalize_hotkey, normalize_key_name
from hyprkeys.config import ConfigStore, expand_portable_path, make_portable_path
from hyprkeys.session import session_snapshot_is_pending, capture_and_save_session, restore_saved_session


class HotkeyNormalizationTests(unittest.TestCase):
    def test_modifier_aliases_and_order(self):
        self.assertEqual(normalize_hotkey("Shift+Control+a"), "ctrl+shift+a")
        self.assertEqual(normalize_key_name("Left Windows"), "windows")

    def test_order_independent_regular_keys(self):
        self.assertEqual(normalize_hotkey("ctrl+s+a"), normalize_hotkey("a+ctrl+s"))

    def test_rejects_modifier_only_chord(self):
        with self.assertRaises(ValueError):
            normalize_hotkey("ctrl+alt")

    def test_rejects_empty_chord(self):
        with self.assertRaises(ValueError):
            normalize_hotkey(" + ")


class HotkeyManagerTests(unittest.TestCase):
    def test_register_pause_resume_and_remove(self):
        keyboard = Mock()
        keyboard.add_hotkey.side_effect = ["h1", "h2"]
        manager = HotkeyManager(keyboard, lambda _entry: None)
        self.assertEqual(manager.load([{"id": "a", "hotkey": "ctrl+a"}]), {})
        self.assertIn("a", manager.handles)
        manager.pause()
        self.assertTrue(manager.paused)
        self.assertEqual(manager.handles, {})
        self.assertEqual(manager.resume(), {})
        self.assertIn("a", manager.handles)
        manager.remove_entry("a")
        self.assertNotIn("a", manager.specs)

    def test_conflicting_registration_is_reported(self):
        keyboard = Mock()
        keyboard.add_hotkey.side_effect = RuntimeError("busy")
        manager = HotkeyManager(keyboard, lambda _entry: None)
        errors = manager.load([{"id": "a", "hotkey": "ctrl+a"}])
        self.assertIn("a", errors)

    def test_failed_update_keeps_old_hotkey_active(self):
        keyboard = Mock()
        keyboard.add_hotkey.side_effect = ["old-handle", RuntimeError("busy")]
        manager = HotkeyManager(keyboard, lambda _entry: None)
        manager.load([{"id": "a", "hotkey": "ctrl+a"}])
        with self.assertRaises(RuntimeError):
            manager.update_entry("a", "ctrl+b")
        self.assertEqual(manager.handles["a"], "old-handle")
        self.assertEqual(manager.specs["a"], "ctrl+a")


class ConfigStoreTests(unittest.TestCase):
    def test_reads_legacy_v1_config_and_keeps_assignments(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "config.json"
            path.write_text(json.dumps({
                "version": 1,
                "autostart": False,
                "background_path": "",
                "session_hotkey": "ctrl+alt+shift+s",
                "entries": [{"id": "id-1", "name": "Editor", "path": "/tmp/editor.exe", "hotkey": "ctrl+e"}],
            }), encoding="utf-8")
            entries, background, session_hotkey, messages = ConfigStore(path).load()
            self.assertEqual(len(entries), 1)
            self.assertEqual(entries[0]["id"], "id-1")
            self.assertEqual(entries[0]["hotkey"], "ctrl+e")
            self.assertEqual(background, "")
            self.assertEqual(session_hotkey, "ctrl+alt+shift+s")
            self.assertEqual(messages, [])

    def test_atomic_save_writes_compatible_json_shape(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "config.json"
            store = ConfigStore(path)
            entries = [{"id": "id-2", "name": "Browser", "path": str(Path(tmp) / "browser.exe"), "hotkey": "ctrl+b"}]
            self.assertTrue(store.save(entries, "", "ctrl+alt+shift+s"))
            payload = json.loads(path.read_text(encoding="utf-8"))
            self.assertEqual(payload["version"], 1)
            self.assertEqual(payload["entries"][0]["id"], "id-2")
            self.assertFalse(path.with_suffix(".json.tmp").exists())

    def test_portable_profile_placeholder_roundtrip(self):
        original = os.environ.get("USERPROFILE")
        try:
            os.environ["USERPROFILE"] = str(Path.home())
            portable = make_portable_path(str(Path.home() / "Documents" / "sample.lnk"))
            self.assertTrue(portable.upper().startswith("%USERPROFILE%"))
            expanded = expand_portable_path(portable)
            self.assertEqual(Path(expanded), Path.home() / "Documents" / "sample.lnk")
        finally:
            if original is None:
                os.environ.pop("USERPROFILE", None)
            else:
                os.environ["USERPROFILE"] = original


class SessionSnapshotTests(unittest.TestCase):
    def test_pending_state(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "session_snapshot.json"
            path.write_text('{"state":"pending","windows":[]}', encoding="utf-8")
            self.assertTrue(session_snapshot_is_pending(path))
            path.write_text('{"state":"restored","windows":[]}', encoding="utf-8")
            self.assertFalse(session_snapshot_is_pending(path))

    def test_missing_or_invalid_snapshot_is_not_pending(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "session_snapshot.json"
            self.assertFalse(session_snapshot_is_pending(path))
            path.write_text("not-json", encoding="utf-8")
            self.assertFalse(session_snapshot_is_pending(path))

    def test_capture_saves_legacy_pending_snapshot_shape(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "session_snapshot.json"
            captured = [{"name": "editor.exe", "exe": "C:/editor.exe", "cmdline": ["C:/editor.exe"], "cwd": ""}]
            with patch("hyprkeys.session.capture_visible_application_windows", return_value=captured):
                count, warnings = capture_and_save_session(path)
            self.assertEqual(count, 1)
            self.assertEqual(warnings, [])
            payload = json.loads(path.read_text(encoding="utf-8"))
            self.assertEqual(payload["version"], 1)
            self.assertEqual(payload["state"], "pending")
            self.assertEqual(payload["windows"], captured)

    def test_restore_marks_snapshot_restored_and_skips_running_program(self):
        import hyprkeys.session as session_module
        class FakePsutil:
            class NoSuchProcess(Exception): pass
            class AccessDenied(Exception): pass
            class ZombieProcess(Exception): pass
            @staticmethod
            def process_iter(_attrs):
                return []
        with tempfile.TemporaryDirectory() as tmp:
            exe = Path(tmp) / "tool.exe"
            exe.write_text("test", encoding="utf-8")
            path = Path(tmp) / "session_snapshot.json"
            path.write_text(json.dumps({
                "version": 1, "state": "pending", "windows": [
                    {"name": "Tool", "exe": str(exe), "cmdline": [str(exe)], "cwd": tmp}
                ]
            }), encoding="utf-8")
            with patch.object(session_module.os, "name", "nt"), \
                 patch.object(session_module, "psutil", FakePsutil), \
                 patch.object(session_module.subprocess, "Popen") as popen:
                started, skipped, errors = restore_saved_session(path)
            self.assertEqual((started, skipped), (1, 0))
            self.assertEqual(errors, [])
            popen.assert_called_once()
            saved = json.loads(path.read_text(encoding="utf-8"))
            self.assertEqual(saved["state"], "restored")


class WallpaperRendererTests(unittest.TestCase):
    def test_fallback_background_has_requested_size_and_cache_is_reused(self):
        from hyprkeys.wallpaper import WallpaperRenderer
        renderer = WallpaperRenderer(max_entries=2, max_cache_bytes=1024 * 1024)
        first = renderer.render("", 0, 0, 160, 90)
        second = renderer.render("", 0, 0, 160, 90)
        self.assertEqual(first.size, (160, 90))
        self.assertIs(first, second)
        renderer.render("", 0, 0, 180, 90)
        renderer.render("", 0, 0, 200, 90)
        self.assertLessEqual(len(renderer.cache), 2)
        renderer.reset()
        self.assertEqual(len(renderer.cache), 0)


class HotkeyListViewportTests(unittest.TestCase):
    def test_visible_range_tracks_scroll_position_and_overscans_edges(self):
        from hyprkeys.ui.hotkey_list import HotkeyListView

        view = HotkeyListView.__new__(HotkeyListView)
        view.canvas = Mock()
        view.canvas.canvasy.return_value = 548
        view.canvas.winfo_height.return_value = 330
        view.entries = [{} for _ in range(40)]
        view.row_height = 132

        first, last, top = view._visible_range()
        self.assertEqual(top, 548)
        self.assertEqual(first, 3)
        self.assertEqual(last, 8)

    def test_long_label_is_elided_without_losing_path_filename(self):
        from hyprkeys.ui.hotkey_list import HotkeyListView

        class CharacterFont:
            @staticmethod
            def measure(text):
                return len(text)

        fitted = HotkeyListView._fit_text(
            r"C:\Users\Person\Documents\Applications\Editor.exe",
            CharacterFont(), 24, middle=True,
        )
        self.assertLessEqual(len(fitted), 24)
        self.assertIn("…", fitted)
        self.assertTrue(fitted.endswith("Editor.exe"))


class PlatformImportTests(unittest.TestCase):
    def test_single_instance_guard_is_noop_outside_windows(self):
        if os.name != "nt":
            from hyprkeys.single_instance import SingleInstanceGuard
            self.assertEqual(SingleInstanceGuard.acquire(), (True, None))

    def test_windows_specific_modules_import_without_loading_winreg(self):
        import importlib
        for module_name in (
            "hyprkeys.config", "hyprkeys.single_instance", "hyprkeys.session",
            "hyprkeys.tray", "hyprkeys.app", "hyprkeys.ui.main_window",
        ):
            importlib.import_module(module_name)


if __name__ == "__main__":
    unittest.main()
