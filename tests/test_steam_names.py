from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from app import BiliPulseWindow
from settings import AppConfig, SteamTarget
from steam_service import SteamMonitorService, build_game_message
from steam_store import SteamPriceStore
from task_control import TaskControl


class SteamNameTests(unittest.TestCase):
    def window(self):
        target = SteamTarget("588650", name_hint="Dead Cells")
        return SimpleNamespace(
            _busy=False, _steam_targets=[target],
            _steam_snapshots={"588650": {"name": "Dead Cells"}},
            steam_table=Mock(), _refresh_steam_table=Mock(),
            _refresh_summary=Mock(), _schedule_config_autosave=Mock(),
        )

    def test_rename_updates_only_display_name_and_can_be_cancelled_or_cleared(self):
        for value, accepted, expected in ((" 重生细胞 ", True, "重生细胞"),
                                          ("重生细胞", False, ""), ("", True, "")):
            with self.subTest(value=value, accepted=accepted):
                window = self.window()
                with patch("app.QInputDialog.getText", return_value=(value, accepted)):
                    BiliPulseWindow._rename_steam_target(window, 0)
                target = window._steam_targets[0]
                self.assertEqual(target.label, expected)
                self.assertEqual((target.game_ref, target.name_hint, target.enabled),
                                 ("588650", "Dead Cells", True))
                self.assertEqual(window._steam_snapshots["588650"]["name"], "Dead Cells")
                self.assertEqual(window._schedule_config_autosave.call_count, int(accepted))

    def test_telegram_uses_custom_name_instead_of_english_name_and_escapes_it(self):
        quote = {"appid": "588650", "name": "Dead Cells", "checked_at": 100000,
                 "regular": 8000, "current": 4000, "lowest": 4000,
                 "discount": 50, "low_status": "平史低"}
        renamed = build_game_message(quote, "重生细胞<&>")
        self.assertIn("<b>重生细胞&lt;&amp;&gt;</b>", renamed)
        self.assertNotIn("Dead Cells", renamed)
        self.assertIn("<b>Dead Cells</b>", build_game_message(quote))

    def test_normal_send_and_failed_retry_use_current_custom_name(self):
        with tempfile.TemporaryDirectory() as directory:
            db_path = Path(directory) / "steam.db"
            quote = {"appid": "588650", "name": "Dead Cells", "checked_at": 100000,
                     "regular": 8000, "current": 4000, "lowest": 4000, "currency": "CNY",
                     "discount": 50, "low_status": "平史低"}
            target = SteamTarget("588650", label="死亡细胞")
            config = AppConfig(steam_targets=[target])
            sender, price_client = Mock(), Mock()
            price_client.resolve_appid.return_value = "588650"
            price_client.fetch_quote.return_value = (quote, None)
            sender.send_message.side_effect = RuntimeError("offline")
            service = SteamMonitorService(config, sender, Mock(), Mock(), TaskControl())
            with patch("steam_store.STEAM_DB_PATH", db_path):
                with patch("steam_service.SteamPriceClient", return_value=price_client):
                    first = service.check_updates()
                self.assertEqual(first.sent_count, 0)
                self.assertIn("<b>死亡细胞</b>", sender.send_message.call_args.args[0])
                self.assertNotIn("Dead Cells", sender.send_message.call_args.args[0])
                target.label = "重生细胞"
                sender.reset_mock(side_effect=True)
                with patch("steam_service.SteamPriceClient") as fetch:
                    retry = service.retry_pending_send()
                self.assertEqual(retry.sent_count, 1)
                sender.send_message.assert_called_once()
                message = sender.send_message.call_args.args[0]
                self.assertIn("<b>重生细胞</b>", message)
                self.assertNotIn("死亡细胞", message)
                self.assertNotIn("Dead Cells", message)
                fetch.assert_not_called()

    def test_search_accepts_chinese_pinyin_initials_and_original_english_name(self):
        for keyword in ("重生细胞", "chongshengxibao", "csxb", "DEAD CELLS"):
            with self.subTest(keyword=keyword):
                window = self.window()
                window.search_edit = Mock()
                window.search_edit.text.return_value = keyword
                window.up_table = Mock()
                window.up_table.rowCount.return_value = 0
                window.steam_table.rowCount.return_value = 1
                window.steam_table.columnCount.return_value = 1
                item = Mock()
                item.text.return_value = "重生细胞"
                item.data.return_value = "Dead Cells"
                window.steam_table.item.return_value = item
                BiliPulseWindow._apply_search_filter(window)
                window.steam_table.setRowHidden.assert_called_once_with(0, False)

    def test_renaming_does_not_make_an_already_sent_low_price_pending_again(self):
        with tempfile.TemporaryDirectory() as directory:
            db_path = Path(directory) / "steam.db"
            quote = {"appid": "588650", "name": "Dead Cells", "regular": 8000,
                     "current": 4000, "lowest": 4000, "currency": "CNY"}
            store = SteamPriceStore(db_path)
            try:
                store.save_quote("588650", quote)
                store.mark_sent("588650")
            finally:
                store.close()
            config = AppConfig(steam_targets=[SteamTarget("588650", label="重生细胞")])
            sender = Mock()
            service = SteamMonitorService(config, sender, Mock(), Mock(), TaskControl())
            with patch("steam_store.STEAM_DB_PATH", db_path):
                result = service.retry_pending_send()
            self.assertEqual(result.sent_count, 0)
            sender.send_message.assert_not_called()


if __name__ == "__main__":
    unittest.main()
