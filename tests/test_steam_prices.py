from __future__ import annotations

import json
import tempfile
import threading
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

import requests

from bili_client import BiliRiskControlError
from browser_cookies import BrowserCookieReadError, read_browser_login_cookies
from monitor_coordinator import MonitorCoordinator, QueuedTelegramClient
from monitor_service import CheckResult
from monitor_service import MonitorService
from settings import AppConfig, SteamTarget, UpTarget, YouTubeTarget
from steam_client import SteamPriceClient, SteamPriceError, SteamRateLimitError, apply_history, normalize_game_ref, steam_link_name
from steam_service import SteamMonitorService, build_game_message
from steam_store import SteamPriceStore
from task_control import TaskCancelled, TaskControl


def quote(current=8940, lowest=8940, status="平史低"):
    return {
        "appid": "1091500", "name": "赛博朋克2077", "regular": 29800,
        "current": current, "currency": "CNY", "discount": 70,
        "lowest": lowest, "low_status": status, "checked_at": 100000,
    }


def game(price=None, appid=1091500):
    return {
        "steam_appid": appid, "platforms": ["steam"],
        "price": price or {"lowest_price_raw": "89.40", "lowest_price": 89,
                           "current": "89.4", "is_lowest": 1, "new_lowest": 0},
    }


class SteamParsingTests(unittest.TestCase):
    def test_store_link_keeps_decoded_name_separate_from_appid(self):
        url = "https://store.steampowered.com/app/3014320/%E6%AD%A7%E8%B7%AF%E6%97%85%E4%BA%BA0_OCTOPATH_TRAVELER_0/"
        with patch("requests.sessions.Session.request", side_effect=AssertionError("Must stay offline")):
            target = SteamTarget.from_input(url)
        self.assertEqual(target.game_ref, "3014320")
        self.assertEqual(target.name_hint, "歧路旅人0 OCTOPATH TRAVELER 0")
        self.assertEqual(target.label, "")

    def test_name_hint_does_not_come_from_other_sites_or_query_strings(self):
        for value in (
            "3014320",
            "https://example.com/app/3014320/Fake_Name/",
            "https://store.steampowered.com/app/3014320/?name=Fake",
        ):
            self.assertEqual(steam_link_name(value), "")
        self.assertEqual(
            steam_link_name("store.steampowered.com/app/1091500/Cyberpunk_2077/?l=schinese#details"),
            "Cyberpunk 2077",
        )

    def test_normalizes_links_and_ids_without_network(self):
        for value in ("1091500", "001091500", "https://store.steampowered.com/app/1091500/name/?x=1"):
            self.assertEqual(normalize_game_ref(value), "1091500")
        self.assertEqual(normalize_game_ref("  赛博朋克2077  "), "赛博朋克2077")
        for value in ("", "0", "https://example.com/app/1091500/", "https://store.steampowered.com/bundle/1/"):
            with self.assertRaises(ValueError):
                normalize_game_ref(value)

    def test_exact_price_not_rounded_yuan(self):
        result = apply_history(quote(), [game()])
        self.assertEqual(result["lowest"], 8940)
        self.assertEqual(result["low_status"], "平史低")

    def test_dlc_and_other_shops_cannot_supply_history(self):
        other = game(appid=2138330)
        wrong = game()
        wrong["price"] = {}
        wrong["heybox_price"] = {"lowest_price_raw": "1.00", "new_lowest": 1}
        result = apply_history(quote(), [other, wrong])
        self.assertIsNone(result["lowest"])
        self.assertEqual(result["low_status"], "史低未知")

    def test_new_low_and_non_low(self):
        result = apply_history(quote(), [game({"lowest_price_raw": "89.40", "current": "89.4", "new_lowest": 1})])
        self.assertEqual(result["low_status"], "新史低")
        self.assertEqual(apply_history(quote(current=10000), [game()])["low_status"], "未达史低")
        self.assertEqual(apply_history(quote(current=8000), [game()])["low_status"], "新史低")

    def test_missing_and_invalid_history_is_unknown(self):
        for value in (None, "NaN", "Infinity", "-1", "bad"):
            result = apply_history(quote(), [game({"lowest_price_raw": value, "lowest_price": 89})])
            self.assertIsNone(result["lowest"])

    def test_stale_current_price_cannot_reuse_new_low_flag(self):
        result = apply_history(quote(), [game({"lowest_price_raw": "89.40", "current": "80", "new_lowest": 1})])
        self.assertEqual(result["low_status"], "平史低")

    def test_telegram_escapes_names(self):
        item = quote()
        item["name"] = "<script>&"
        text = build_game_message(item)
        self.assertIn("&lt;script&gt;&amp;", text)
        self.assertIn("¥89.40", text)
        self.assertNotIn("<script>", text)


class SteamStoreTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.path = Path(self.temp.name) / "steam.db"
        self.store = SteamPriceStore(self.path)

    def tearDown(self):
        self.store.close()
        self.temp.cleanup()

    def test_last_request_time_survives_restart_for_display(self):
        with patch("steam_store.time.time", return_value=1000):
            self.store.record_request()
        self.store.close()
        self.store = SteamPriceStore(self.path)
        _, last_request = SteamPriceStore.read_snapshot(self.path)
        self.assertEqual(last_request, 1000)

    def test_invalid_last_request_time_is_reported_in_snapshot(self):
        with self.store._conn:
            self.store._conn.execute(
                "INSERT INTO steam_state VALUES ('last_request_at', ?)", (float("inf"),)
            )
        with self.assertRaises(ValueError):
            SteamPriceStore.read_snapshot(self.path)

    def test_price_changes_can_return_to_previously_sent_price(self):
        for current, expected in ((8940, 1), (29800, 0), (8940, 1)):
            self.store.save_quote("1091500", quote(current=current))
            self.assertEqual(len(self.store.pending_quotes({"1091500"})), expected)
            if expected:
                self.store.mark_sent("1091500")
            self.assertEqual(self.store.pending_quotes({"1091500"}), [])
        self.store.save_quote("1091500", quote(status="新史低"))
        self.assertEqual(self.store.pending_quotes({"1091500"}), [])

    def test_read_only_snapshot_does_not_create_a_file(self):
        absent = Path(self.temp.name) / "absent.db"
        self.assertEqual(SteamPriceStore.read_snapshot(absent), ({}, 0.0))
        self.assertFalse(absent.exists())

    def test_snapshot_and_pending_survive_restart(self):
        self.store.save_quote("1091500", quote())
        self.assertEqual(SteamPriceStore.pending_count({"1091500"}, self.path), 1)
        self.assertEqual(SteamPriceStore.pending_count({"other"}, self.path), 0)
        snapshots, _ = SteamPriceStore.read_snapshot(self.path)
        self.assertEqual(snapshots["1091500"]["lowest"], 8940)

    def test_pending_and_retry_count_exclude_non_low_and_unknown_quotes(self):
        for current, lowest, status, expected in (
            (29800, 8940, "未达史低", 0),
            (8940, None, "史低未知", 0),
            (8940, 8940, "平史低", 1),
            (7900, 8940, "新史低", 1),
        ):
            with self.subTest(status=status):
                self.store.save_quote("1091500", quote(current, lowest, status))
                self.assertEqual(len(self.store.pending_quotes({"1091500"})), expected)
                self.assertEqual(SteamPriceStore.pending_count({"1091500"}, self.path), expected)
                self.assertEqual(self.store.get_quote("1091500")["current"], current)


class SteamClientTests(unittest.TestCase):
    def setUp(self):
        self.store = Mock()
        self.control = TaskControl()
        self.config = AppConfig(steam_request_interval_seconds_min=23, steam_request_interval_seconds_max=27)
        self.browser_cookies = requests.cookies.RequestsCookieJar()
        self.browser_cookies.set("user_pkey", "fixture-token", domain=".xiaoheihe.cn")
        self.browser_cookies.set("heybox_id", "fixture-account", domain=".xiaoheihe.cn")
        browser_read = patch("steam_client.read_browser_login_cookies", return_value=self.browser_cookies)
        self.read_browser_cookies = browser_read.start()
        self.addCleanup(browser_read.stop)
        self.client = SteamPriceClient(self.config, self.store, self.control, Mock())
        self.client._session.close()
        self.client._session = Mock()
        response = Mock(status_code=200, is_redirect=False)
        response.json.return_value = {}
        self.client._session.get.return_value = response
        self.client._history_session.close()
        self.client._history_session = Mock()
        self.client._history_session.get.return_value = response

    def tearDown(self):
        self.client.close()

    def test_all_origins_use_user_configured_request_interval(self):
        with (
            patch("steam_client.random.uniform", return_value=25) as random_delay,
            patch("steam_client.time.monotonic", return_value=100),
            patch.object(self.control, "wait") as wait,
        ):
            self.client._get("https://store.steampowered.com/api/appdetails", {})
            self.client._get("https://api.xiaoheihe.cn/game/search/", {})
            wait.assert_not_called()
            self.client._get("https://store.steampowered.com/api/appdetails", {})
            self.client._get("https://api.xiaoheihe.cn/game/search/", {})
        self.assertEqual(random_delay.call_args_list, [unittest.mock.call(23, 27)] * 2)
        self.assertEqual(wait.call_args_list, [unittest.mock.call(25)] * 2)
        self.assertEqual(self.store.record_request.call_count, 8)
        messages = [call.args[0] for call in self.client._log.call_args_list]
        self.assertTrue(any(message.startswith("小黑盒：等待") for message in messages))
        self.assertTrue(any(message.startswith("Steam：等待") for message in messages))

    def test_failure_records_request_without_retry(self):
        self.client._session.get.side_effect = requests.Timeout()
        with self.assertRaises(SteamPriceError):
            self.client._get("https://example.invalid", {})
        self.assertEqual(self.client._session.get.call_count, 1)
        self.assertEqual(self.store.record_request.call_count, 2)

    def test_429_stops_instead_of_retrying(self):
        self.client._session.get.return_value.status_code = 429
        with self.assertRaises(SteamRateLimitError):
            self.client._get("https://example.invalid", {})
        self.assertEqual(self.client._session.get.call_count, 1)

    def test_cancelled_wait_cannot_send_next_request(self):
        self.client._last_finished["steam"] = 0
        def cancel(seconds):
            self.control.cancel()
            TaskControl.wait(self.control, seconds)
        with patch("steam_client.time.monotonic", return_value=0), patch.object(self.control, "wait", side_effect=cancel):
            with self.assertRaises(TaskCancelled):
                self.client._get("https://example.invalid", {})
        self.client._session.get.assert_not_called()
        self.store.record_request.assert_not_called()

    def test_name_search_requires_unique_exact_result(self):
        with patch.object(self.client, "_get", return_value={"items": [
            {"id": 1, "name": "测试游戏 豪华版"}, {"id": 2, "name": "测试游戏 DLC"}
        ]}):
            with self.assertRaises(SteamPriceError):
                self.client.resolve_appid("测试游戏")
        with patch.object(self.client, "_get", return_value={"items": [
            {"id": 1091500, "name": "赛博朋克 2077"}
        ]}):
            self.assertEqual(self.client.resolve_appid("赛博朋克2077"), "1091500")

    def test_missing_price_is_not_free(self):
        with patch.object(self.client, "_get", return_value={"1": {"success": True, "data": {"name": "game"}}}):
            with self.assertRaises(SteamPriceError):
                self.client.current_quote("1")

    def test_history_can_match_title_without_steam_english_alias(self):
        item = quote()
        item["name"] = "赛博朋克2077 (Cyberpunk 2077)"
        with patch.object(self.client, "_get", side_effect=[
            {"status": "ok", "result": {"games": []}},
            {"status": "ok", "result": {"games": [game()]}},
        ]) as fetch:
            self.client.add_history(item)
        self.assertEqual(fetch.call_args_list[1].args[1]["q"], "赛博朋克2077")
        self.assertEqual(item["lowest"], 8940)

    def test_history_uses_full_scoped_browser_session_and_reads_it_once(self):
        with (
            patch("steam_client.read_browser_login_cookies", wraps=read_browser_login_cookies) as read,
            patch("browser_cookies.browser_cookie3.edge", return_value=self.browser_cookies),
            patch.object(self.client, "_get", return_value={"status": "ok", "result": {"games": [game()]}}),
        ):
            self.browser_cookies.set("foreign_cookie", "ignored", domain=".other.example")
            self.assertEqual(self.client.history_games("1091500", "赛博朋克2077"), [game()])
            self.assertEqual(self.client.history_games("1091500", "Cyberpunk 2077"), [game()])

        read.assert_called_once()
        update = self.client._history_session.cookies.update
        update.assert_called_once()
        sent_cookies = update.call_args.args[0]
        self.assertEqual(set(sent_cookies.keys()), {"user_pkey", "heybox_id"})
        self.client._session.cookies.update.assert_not_called()

    def test_unreadable_session_skips_history_once_and_keeps_steam_quotes(self):
        self.read_browser_cookies.side_effect = BrowserCookieReadError("浏览器 Cookie 数据库当前被占用。")
        with patch.object(self.client, "current_quote", side_effect=lambda _: quote()) as current:
            for _ in range(2):
                item, error = self.client.fetch_quote("1091500", "赛博朋克2077")
                self.assertEqual((item["current"], item["lowest"]), (8940, None))
                self.assertIsNone(error)
        self.assertEqual(current.call_count, 2)
        self.read_browser_cookies.assert_called_once()
        self.client._history_session.get.assert_not_called()
        self.client._log.assert_called_once()
        self.assertIn("数据库当前被占用", self.client._log.call_args.args[0])

    def test_session_rejected_by_heybox_stops_history_requests_for_round(self):
        with (
            patch.object(self.client, "current_quote", side_effect=lambda _: quote()),
            patch.object(self.client, "_get", return_value={"status": "login", "msg": "请登录后使用该功能"}) as fetch,
        ):
            for _ in range(2):
                item, error = self.client.fetch_quote("1091500", "旧名称 (英文名)")
                self.assertEqual((item["current"], item["lowest"]), (8940, None))
                self.assertIsNone(error)
        self.read_browser_cookies.assert_called_once()
        fetch.assert_called_once()
        self.client._log.assert_called_once()
        self.assertIn("请重新登录", self.client._log.call_args.args[0])

    def test_platform_requests_overlap_and_sqlite_stays_on_owner_thread(self):
        steam_started, history_started = threading.Event(), threading.Event()
        def current(*args, **kwargs):
            steam_started.set()
            if not history_started.wait(2):
                raise AssertionError("History did not overlap Steam")
            response = Mock(status_code=200, is_redirect=False)
            response.json.return_value = {"1091500": {"success": True, "data": {
                "name": "赛博朋克2077", "price_overview": {
                    "initial": 29800, "final": 8940, "currency": "CNY", "discount_percent": 70,
                },
            }}}
            return response
        def history(*args, **kwargs):
            history_started.set()
            if not steam_started.wait(2):
                raise AssertionError("Steam did not overlap history")
            response = Mock(status_code=200, is_redirect=False)
            response.json.return_value = {"status": "ok", "result": {"games": [game()]}}
            return response
        self.client._session.get.side_effect = current
        self.client._history_session.get.side_effect = history
        with tempfile.TemporaryDirectory() as directory:
            store = SteamPriceStore(Path(directory) / "steam.db")
            self.client._store = store
            try:
                item, error = self.client.fetch_quote("1091500", "赛博朋克2077")
                self.assertIsNone(error)
                self.assertEqual((item["current"], item["lowest"], item["low_status"]), (8940, 8940, "平史低"))
                self.assertGreater(SteamPriceStore.read_snapshot(store.path)[1], 0)
            finally:
                self.client.close()
                store.close()

    def test_first_query_without_name_uses_official_title(self):
        with patch.object(self.client, "current_quote", return_value=quote()) as current, patch.object(
            self.client, "history_games", return_value=[game()]
        ) as history:
            item, error = self.client.fetch_quote("1091500")
        current.assert_called_once_with("1091500")
        history.assert_called_once_with("1091500", "赛博朋克2077")
        self.assertIsNone(error)
        self.assertEqual(item["lowest"], 8940)

    def test_stale_name_falls_back_to_fresh_title(self):
        with patch.object(self.client, "current_quote", return_value=quote()), patch.object(
            self.client, "history_games", side_effect=[[], [game()]]
        ) as history:
            item, error = self.client.fetch_quote("1091500", "旧名称")
        self.assertEqual([call.args[1] for call in history.call_args_list], ["旧名称", "赛博朋克2077"])
        self.assertIsNone(error)
        self.assertEqual(item["lowest"], 8940)

    def test_parallel_history_failure_preserves_current_price(self):
        original = quote(lowest=None, status="史低未知")
        with patch.object(self.client, "current_quote", return_value=original), patch.object(
            self.client, "history_games", side_effect=SteamRateLimitError("429")
        ):
            item, error = self.client.fetch_quote("1091500", "赛博朋克2077")
        self.assertEqual(item["current"], 8940)
        self.assertIsNone(item["lowest"])
        self.assertIsInstance(error, SteamRateLimitError)

    def test_cancelling_foreground_also_stops_parallel_history_wait(self):
        history_started = threading.Event()
        def history(appid, name):
            history_started.set()
            self.control.wait(2)
            raise AssertionError("Cancellation did not interrupt history")
        def current(appid):
            self.assertTrue(history_started.wait(2))
            self.control.cancel()
            return quote()
        with patch.object(self.client, "current_quote", side_effect=current), patch.object(
            self.client, "history_games", side_effect=history
        ):
            with self.assertRaises(TaskCancelled):
                self.client.fetch_quote("1091500", "赛博朋克2077")
        self.client._session.get.assert_not_called()
        self.client._history_session.get.assert_not_called()

    def test_parallel_rate_limit_is_not_hidden_by_steam_failure(self):
        with patch.object(self.client, "current_quote", side_effect=SteamPriceError("timeout")), patch.object(
            self.client, "history_games", side_effect=SteamRateLimitError("429")
        ):
            with self.assertRaises(SteamRateLimitError):
                self.client.fetch_quote("1091500", "赛博朋克2077")


class SteamServiceTests(unittest.TestCase):
    def make_client(self):
        client = Mock()
        def fetch(appid, name_hint):
            item = client.current_quote(appid)
            self.control.raise_if_cancelled()
            try:
                client.add_history(item)
                return item, None
            except SteamPriceError as exc:
                return item, exc
        client.fetch_quote.side_effect = fetch
        return client

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.path = Path(self.temp.name) / "steam.db"
        self.config = AppConfig(steam_targets=[SteamTarget("1091500")])
        self.sender = Mock()
        self.control = TaskControl()
        self.log = Mock()
        self.service = SteamMonitorService(self.config, self.sender, self.log, self.log, self.control)

    def tearDown(self):
        self.temp.cleanup()

    def test_recent_request_does_not_block_consecutive_checks_or_duplicate_messages(self):
        store = SteamPriceStore(self.path)
        store.record_request()
        store.close()
        client = self.make_client()
        client.resolve_appid.return_value = "1091500"
        client.current_quote.return_value = quote()
        with patch("steam_store.STEAM_DB_PATH", self.path), patch("steam_service.SteamPriceClient", return_value=client):
            first = self.service.check_updates()
            second = self.service.check_updates()
        self.assertEqual(client.current_quote.call_count, 2)
        self.assertEqual(client.add_history.call_count, 2)
        self.assertEqual((first.checked_count, second.checked_count), (1, 1))
        self.assertEqual((first.sent_count, second.sent_count), (1, 0))
        self.sender.send_message.assert_called_once()

    def test_sent_failure_can_retry_without_fetch(self):
        client = self.make_client()
        client.resolve_appid.return_value = "1091500"
        client.current_quote.return_value = quote()
        self.sender.send_message.side_effect = RuntimeError("offline")
        with patch("steam_store.STEAM_DB_PATH", self.path), patch("steam_service.SteamPriceClient", return_value=client):
            first = self.service.check_updates()
        self.assertEqual(first.sent_count, 0)
        self.assertEqual(first.send_failed_count, 1)
        self.sender.send_message.side_effect = None
        with patch("steam_store.STEAM_DB_PATH", self.path), patch("steam_service.SteamPriceClient") as fetch:
            retry = self.service.retry_pending_send()
        self.assertEqual(retry.sent_count, 1)
        fetch.assert_not_called()

    def test_rate_limit_preserves_current_quote_and_stops_other_games(self):
        self.config.steam_targets.append(SteamTarget("1162520"))
        client = self.make_client()
        client.resolve_appid.return_value = "1091500"
        client.current_quote.return_value = quote(lowest=None, status="史低未知")
        client.add_history.side_effect = SteamRateLimitError("429")
        with patch("steam_store.STEAM_DB_PATH", self.path), patch("steam_service.SteamPriceClient", return_value=client):
            result = self.service.check_updates()
        self.assertEqual(client.current_quote.call_count, 1)
        self.assertEqual(result.sent_count, 0)
        self.assertEqual(result.unknown_price_count, 1)
        self.sender.send_message.assert_not_called()
        snapshots, _ = SteamPriceStore.read_snapshot(self.path)
        self.assertEqual(snapshots["1091500"]["current"], 8940)

    def test_only_historical_lows_are_sent_in_mixed_batch(self):
        appids = ["1091500", "1162520", "3014320", "921570"]
        self.config.steam_targets = [SteamTarget(appid) for appid in appids]
        client = self.make_client()
        client.resolve_appid.side_effect = lambda ref, _: ref
        quotes = [quote(), quote(7900, 8940, "新史低"),
                  quote(29800, 8940, "未达史低"), quote(29800, None, "史低未知")]
        for appid, item in zip(appids, quotes):
            item["appid"], item["name"] = appid, appid
        client.current_quote.side_effect = quotes
        with patch("steam_store.STEAM_DB_PATH", self.path), patch("steam_service.SteamPriceClient", return_value=client):
            result = self.service.check_updates()
        self.assertEqual((result.checked_count, result.sent_count), (4, 2))
        message = self.sender.send_message.call_args.args[0]
        self.assertIn("1091500", message)
        self.assertIn("1162520", message)
        self.assertNotIn("3014320", message)
        self.assertNotIn("921570", message)
        self.assertEqual(len(SteamPriceStore.read_snapshot(self.path)[0]), 4)

    def test_retry_skips_old_non_low_pending_quotes(self):
        store = SteamPriceStore(self.path)
        store.save_quote("1091500", quote(29800, 8940, "未达史低"))
        store.close()
        with patch("steam_store.STEAM_DB_PATH", self.path), patch("steam_service.SteamPriceClient") as fetch:
            result = self.service.retry_pending_send()
        self.assertEqual(result.sent_count, 0)
        self.sender.send_message.assert_not_called()
        fetch.assert_not_called()

    def test_cancel_prevents_more_queries_and_sending(self):
        self.config.steam_targets.append(SteamTarget("1162520"))
        client = self.make_client()
        client.resolve_appid.return_value = "1091500"
        client.current_quote.side_effect = lambda _: (self.control.cancel(), quote())[1]
        with patch("steam_store.STEAM_DB_PATH", self.path), patch("steam_service.SteamPriceClient", return_value=client):
            with self.assertRaises(TaskCancelled):
                self.service.check_updates()
        self.assertEqual(client.current_quote.call_count, 1)
        self.sender.send_message.assert_not_called()


class CoordinatorTests(unittest.TestCase):
    def config(self):
        return AppConfig(bot_token="test", chat_id="test",
                         up_targets=[UpTarget("123")], steam_targets=[SteamTarget("1091500")])

    def test_bili_only_excludes_steam_and_youtube_without_changing_config(self):
        config = self.config()
        config.youtube_targets = [YouTubeTarget("@test")]
        before_video = Mock()
        with (
            patch("monitor_coordinator.MonitorService") as videos,
            patch("monitor_coordinator.SteamMonitorService") as games,
            patch("monitor_coordinator.QueuedTelegramClient"),
        ):
            videos.return_value.check_updates.return_value = CheckResult(checked_count=1)
            result = MonitorCoordinator(config, before_video=before_video).check_updates(scope="bili")
        self.assertEqual(result.checked_count, 1)
        games.assert_not_called()
        before_video.assert_called_once()
        video_config = videos.call_args.args[0]
        self.assertEqual(video_config.up_targets, config.up_targets)
        self.assertEqual(video_config.youtube_targets, [])
        self.assertEqual(len(config.youtube_targets), 1)

    def test_steam_only_skips_video_service_and_cookie_refresh(self):
        before_video = Mock(side_effect=AssertionError("Video cookies must not be read"))
        with (
            patch("monitor_coordinator.MonitorService") as videos,
            patch("monitor_coordinator.SteamMonitorService") as games,
            patch("monitor_coordinator.QueuedTelegramClient"),
        ):
            games.return_value.check_updates.return_value = CheckResult(checked_count=1)
            result = MonitorCoordinator(self.config(), before_video=before_video).check_updates(scope="steam")
        self.assertEqual(result.checked_count, 1)
        videos.assert_not_called()
        before_video.assert_not_called()

    def test_missing_selected_platform_does_not_fall_back_to_other_platform(self):
        for scope, targets in (("bili", {"up_targets": []}), ("steam", {"steam_targets": []})):
            config = self.config()
            for name, value in targets.items():
                setattr(config, name, value)
            with self.subTest(scope=scope), patch("monitor_coordinator.QueuedTelegramClient") as sender:
                with self.assertRaises(ValueError):
                    MonitorCoordinator(config).check_updates(scope=scope)
                sender.assert_not_called()

    def test_platforms_start_concurrently_including_cookie_refresh(self):
        video_started, game_started = threading.Event(), threading.Event()
        def before_video():
            video_started.set()
            if not game_started.wait(2):
                raise AssertionError("Steam was blocked by video initialization")
        def game_check():
            game_started.set()
            if not video_started.wait(2):
                raise AssertionError("video was blocked by Steam")
            return CheckResult(checked_count=1)
        with (
            patch("monitor_coordinator.MonitorService") as videos,
            patch("monitor_coordinator.SteamMonitorService") as games,
            patch("monitor_coordinator.QueuedTelegramClient"),
        ):
            videos.return_value.check_updates.return_value = CheckResult(checked_count=1, youtube_skipped_count=1)
            games.return_value.check_updates.side_effect = game_check
            result = MonitorCoordinator(self.config(), before_video=before_video).check_updates()
        self.assertEqual(result.checked_count, 2)
        self.assertEqual(result.youtube_skipped_count, 1)

    def test_bili_risk_does_not_cancel_games(self):
        with (
            patch("monitor_coordinator.MonitorService") as videos,
            patch("monitor_coordinator.SteamMonitorService") as games,
            patch("monitor_coordinator.QueuedTelegramClient"),
        ):
            videos.return_value.check_updates.side_effect = BiliRiskControlError("test")
            games.return_value.check_updates.return_value = CheckResult()
            with self.assertRaises(BiliRiskControlError):
                MonitorCoordinator(self.config()).check_updates()
            games.return_value.check_updates.assert_called_once()

    def test_game_failure_does_not_cancel_video(self):
        with (
            patch("monitor_coordinator.MonitorService") as videos,
            patch("monitor_coordinator.SteamMonitorService") as games,
            patch("monitor_coordinator.QueuedTelegramClient"),
        ):
            videos.return_value.check_updates.return_value = CheckResult(sent_count=1)
            games.return_value.check_updates.side_effect = RuntimeError("offline")
            result = MonitorCoordinator(self.config()).check_updates()
        self.assertEqual(result.sent_count, 1)
        self.assertEqual(result.failed_count, 1)

    def test_telegram_sender_serializes_both_platforms(self):
        config = self.config()
        config.message_interval_seconds = 0
        control = TaskControl()
        sender = QueuedTelegramClient(config, control)
        sender._client = Mock()
        active = 0
        peak = 0
        def send(_):
            nonlocal active, peak
            active += 1
            peak = max(peak, active)
            threading.Event().wait(0.02)
            active -= 1
        sender._client.send_message.side_effect = send
        threads = [threading.Thread(target=sender.send_message, args=(str(i),)) for i in range(4)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(2)
        self.assertEqual(peak, 1)
        self.assertEqual(sender._client.send_message.call_count, 4)

    def test_cancelling_queued_video_send_does_not_write_retry_data(self):
        service = MonitorService(self.config())
        sender = Mock()
        sender.send_message.side_effect = TaskCancelled()
        video = SimpleNamespace(video_url="https://example.invalid")
        with patch("monitor_service.PendingTelegramRetryStore") as pending:
            with self.assertRaises(TaskCancelled):
                service._send_videos(sender, Mock(), [("bilibili", "", video)], CheckResult())
        pending.assert_not_called()

    def test_telegram_network_errors_do_not_leak_credentials(self):
        sender = QueuedTelegramClient(self.config(), TaskControl())
        sender._client = Mock()
        sender._client.send_message.side_effect = requests.ConnectionError("https://api.telegram.org/botSECRET/sendMessage")
        with self.assertRaisesRegex(Exception, "ConnectionError") as caught:
            sender.send_message("test")
        self.assertNotIn("SECRET", str(caught.exception))


class ConfigCompatibilityTests(unittest.TestCase):
    def test_link_name_survives_config_save_and_reload(self):
        with tempfile.TemporaryDirectory() as directory:
            config_path = Path(directory) / "config.json"
            url = "https://store.steampowered.com/app/3014320/歧路旅人0_OCTOPATH_TRAVELER_0/"
            target = SteamTarget.from_input(url, label="我的备注")
            with patch("settings.CONFIG_PATH", config_path), patch("settings._migrate_legacy_data"), patch("settings.ensure_data_dir"):
                AppConfig(steam_targets=[target]).save()
                loaded = AppConfig.load().steam_targets[0]
            self.assertEqual(loaded.game_ref, "3014320")
            self.assertEqual(loaded.name_hint, "歧路旅人0 OCTOPATH TRAVELER 0")
            self.assertEqual(loaded.label, "我的备注")

    def test_steam_config_round_trip_preserves_independent_intervals(self):
        with tempfile.TemporaryDirectory() as directory:
            config_path = Path(directory) / "config.json"
            config = AppConfig(
                up_targets=[UpTarget("123")], steam_targets=[SteamTarget("1091500", "测试游戏")],
                request_interval_seconds_min=8, request_interval_seconds_max=9,
                steam_request_interval_seconds_min=23, steam_request_interval_seconds_max=27,
            )
            with patch("settings.CONFIG_PATH", config_path), patch("settings._migrate_legacy_data"), patch("settings.ensure_data_dir"):
                config.save()
                loaded = AppConfig.load()
            self.assertEqual(loaded.steam_targets[0].label, "测试游戏")
            self.assertEqual((loaded.steam_request_interval_seconds_min, loaded.steam_request_interval_seconds_max), (23, 27))
            self.assertEqual((loaded.request_interval_seconds_min, loaded.request_interval_seconds_max), (8, 9))

    def test_old_backend_payload_does_not_erase_games_or_their_interval(self):
        from backend_api import _config_from_payload
        existing = AppConfig(
            steam_targets=[SteamTarget("1091500")],
            steam_request_interval_seconds_min=23, steam_request_interval_seconds_max=27,
            auto_exit_on_success=True, result_toast_seconds=24,
        )
        loaded = _config_from_payload({"up_targets": [{"uid": "123"}]}, existing)
        self.assertEqual(loaded.steam_targets[0].game_ref, "1091500")
        self.assertEqual(loaded.steam_request_interval_seconds_max, 27)
        self.assertTrue(loaded.auto_exit_on_success)
        self.assertEqual(loaded.result_toast_seconds, 24)

    def test_old_config_inherits_interval_without_changing_bili(self):
        with tempfile.TemporaryDirectory() as directory:
            config_path = Path(directory) / "config.json"
            config_path.write_text(json.dumps({
                "up_targets": [{"uid": "123", "enabled": True}],
                "request_interval_seconds_min": 17, "request_interval_seconds_max": 22,
            }), encoding="utf-8")
            with patch("settings.CONFIG_PATH", config_path), patch("settings._migrate_legacy_data"), patch("settings.ensure_data_dir"):
                config = AppConfig.load()
            self.assertEqual((config.steam_request_interval_seconds_min, config.steam_request_interval_seconds_max), (17, 22))
            self.assertEqual(config.up_targets[0].uid, "123")
            self.assertEqual(config.steam_targets, [])
            self.assertFalse(config.auto_exit_on_success)
            self.assertEqual(config.result_toast_seconds, 8)

    def test_result_preferences_round_trip(self):
        with tempfile.TemporaryDirectory() as directory:
            config_path = Path(directory) / "config.json"
            with (patch("settings.CONFIG_PATH", config_path),
                  patch("settings._migrate_legacy_data"), patch("settings.ensure_data_dir")):
                AppConfig(auto_exit_on_success=True, result_toast_seconds=24).save()
                loaded = AppConfig.load()
            self.assertTrue(loaded.auto_exit_on_success)
            self.assertEqual(loaded.result_toast_seconds, 24)

    def test_steam_only_configuration_can_start(self):
        from app import BiliPulseWindow
        window = SimpleNamespace(
            _busy=False,
            config=AppConfig(bot_token="test", chat_id="test", steam_targets=[SteamTarget("1091500")]),
            log=Mock(), check_updates=Mock(),
        )
        BiliPulseWindow._check_on_startup(window)
        window.check_updates.assert_called_once()


if __name__ == "__main__":
    unittest.main()
