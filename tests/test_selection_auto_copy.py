from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from PySide6.QtCore import Qt
from PySide6.QtWidgets import QLineEdit

import settings
from selection_auto_copy import SelectionCopyPolicy, _read_selection, is_selection_shortcut
from settings import AppConfig


class SelectionCopyConfigTests(unittest.TestCase):
    def setUp(self):
        directory = self.enterContext(tempfile.TemporaryDirectory())
        base = Path(directory)
        self.config_path = base / "config.json"
        self.enterContext(patch.multiple(
            settings,
            APP_DIR=base,
            DATA_DIR=base / "data",
            CONFIG_PATH=self.config_path,
            DB_PATH=base / "history.db",
            LOG_PATH=base / "app.log",
            CHECK_MARK_PATH=base / "check_mark_green.png",
        ))

    def test_legacy_config_defaults_to_enabled(self):
        self.config_path.write_text('{"fetch_count": 5}', encoding="utf-8")

        config = AppConfig.load()

        self.assertTrue(config.auto_copy_on_select)
        self.assertEqual(config.fetch_count, 5)

    def test_disabled_setting_round_trips(self):
        AppConfig(auto_copy_on_select=False).save()

        payload = json.loads(self.config_path.read_text(encoding="utf-8"))
        self.assertIs(payload["auto_copy_on_select"], False)
        self.assertFalse(AppConfig.load().auto_copy_on_select)


class SelectionCopyPolicyTests(unittest.TestCase):
    def setUp(self):
        self.policy = SelectionCopyPolicy()
        self.write_text = Mock()

    def test_only_shift_navigation_counts_as_selection(self):
        shift = Qt.KeyboardModifier.ShiftModifier
        ctrl = Qt.KeyboardModifier.ControlModifier
        for key in (
            Qt.Key.Key_Left, Qt.Key.Key_Right, Qt.Key.Key_Up, Qt.Key.Key_Down,
            Qt.Key.Key_Home, Qt.Key.Key_End, Qt.Key.Key_PageUp, Qt.Key.Key_PageDown,
        ):
            with self.subTest(key=key):
                self.assertTrue(is_selection_shortcut(key, shift))
                self.assertTrue(is_selection_shortcut(key, ctrl | shift))
                self.assertFalse(is_selection_shortcut(key, ctrl))

    def test_select_all_and_editing_shortcuts_are_ignored(self):
        ctrl = Qt.KeyboardModifier.ControlModifier
        shift = Qt.KeyboardModifier.ShiftModifier
        for key in (Qt.Key.Key_A, Qt.Key.Key_V, Qt.Key.Key_X, Qt.Key.Key_C):
            with self.subTest(key=key):
                self.assertFalse(is_selection_shortcut(key, ctrl))
                self.assertFalse(is_selection_shortcut(key, ctrl | shift))
        for key in (
            Qt.Key.Key_Backspace, Qt.Key.Key_Delete, Qt.Key.Key_Return,
            Qt.Key.Key_Enter, Qt.Key.Key_Escape,
        ):
            with self.subTest(key=key):
                self.assertFalse(is_selection_shortcut(key, Qt.KeyboardModifier.NoModifier))
                self.assertFalse(is_selection_shortcut(key, shift))

    def test_focus_auto_select_without_a_gesture_is_ignored(self):
        self.policy.copy_if_selected(None, (0, "all"), composing=False, write_text=self.write_text)

        self.write_text.assert_not_called()

    def test_ime_composition_is_ignored(self):
        self.policy.copy_if_selected((-1, ""), (0, "拼音"), composing=True, write_text=self.write_text)

        self.write_text.assert_not_called()

    def test_blank_text_is_ignored(self):
        self.policy.copy_if_selected((-1, ""), (0, " \t\n　"), composing=False, write_text=self.write_text)

        self.write_text.assert_not_called()

    def test_same_selection_is_ignored(self):
        selection = (0, "example")
        self.policy.copy_if_selected(selection, selection, composing=False, write_text=self.write_text)

        self.write_text.assert_not_called()

    def test_repeated_text_is_deduplicated_briefly(self):
        with patch("selection_auto_copy.monotonic", side_effect=[10.0, 10.2, 11.0]):
            self.policy.copy_if_selected((-1, ""), (0, "example"), composing=False, write_text=self.write_text)
            self.policy.copy_if_selected((-1, ""), (10, "example"), composing=False, write_text=self.write_text)
            self.write_text.assert_called_once_with("example")
            self.policy.copy_if_selected((-1, ""), (10, "example"), composing=False, write_text=self.write_text)

        self.assertEqual(self.write_text.call_count, 2)

    def test_password_echo_modes_use_the_selected_text(self):
        for mode in (QLineEdit.EchoMode.Password, QLineEdit.EchoMode.PasswordEchoOnEdit):
            with self.subTest(mode=mode):
                line = Mock(spec=QLineEdit)
                line.echoMode.return_value = mode
                line.selectionStart.return_value = 1
                line.selectedText.return_value = " 密码 "
                write_text = Mock()

                SelectionCopyPolicy().copy_if_selected(
                    (-1, ""), _read_selection(line), composing=False, write_text=write_text,
                )

                write_text.assert_called_once_with(" 密码 ")
                line.echoMode.assert_not_called()

    def test_disabled_setting_skips_copy(self):
        self.policy.enabled = False
        self.policy.copy_if_selected((-1, ""), (0, "example"), composing=False, write_text=self.write_text)

        self.write_text.assert_not_called()

    def test_clipboard_error_is_silent_and_does_not_prevent_retries(self):
        self.write_text.side_effect = [RuntimeError("clipboard is busy"), None]
        for _ in range(2):
            self.policy.copy_if_selected((-1, ""), (0, "example"), composing=False, write_text=self.write_text)

        self.assertEqual(self.write_text.call_count, 2)
