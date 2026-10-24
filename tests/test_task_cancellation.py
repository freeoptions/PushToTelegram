from __future__ import annotations

import threading
import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch

import requests

from app import BiliPulseWindow, WorkerThread
from bili_client import BiliClient, VideoItem, export_browser_cookie_header
from monitor_service import CheckResult, MonitorService
from settings import AppConfig, UpTarget, YouTubeTarget
from task_control import TaskCancelled, TaskControl
from youtube_client import YouTubeClient


def video() -> VideoItem:
    return VideoItem("123", "测试UP", "BV-new", "新投稿", "https://example.invalid/video", 200)


class TaskCancellationTests(unittest.TestCase):
    def test_cancel_interrupts_a_long_wait(self) -> None:
        control = TaskControl()
        started = threading.Event()
        stopped = threading.Event()

        def wait() -> None:
            started.set()
            try:
                control.wait(3600)
            except TaskCancelled:
                stopped.set()

        thread = threading.Thread(target=wait, daemon=True)
        thread.start()
        self.assertTrue(started.wait(1))
        control.cancel()
        thread.join(1)
        self.assertTrue(stopped.is_set())
        self.assertFalse(thread.is_alive())

    def test_cancelled_initialization_does_not_read_cookies_or_start_requests(self) -> None:
        control = TaskControl()
        control.cancel()
        with patch("bili_client.requests.Session") as session:
            with self.assertRaises(TaskCancelled):
                BiliClient(control=control)
        session.assert_not_called()

    def test_cookie_cancel_does_not_try_another_browser(self) -> None:
        control = TaskControl()

        def cancel(**kwargs):
            control.cancel()
            raise RuntimeError("模拟浏览器读取失败")

        with (
            patch("bili_client.browser_cookie3.edge", side_effect=cancel),
            patch("bili_client.browser_cookie3.chrome") as chrome,
        ):
            with self.assertRaises(TaskCancelled):
                export_browser_cookie_header(control=control)
        chrome.assert_not_called()

    def test_bili_cancel_during_request_does_not_retry(self) -> None:
        client = BiliClient.__new__(BiliClient)
        client._control = TaskControl()
        client._session = Mock()
        client._timeout = 20

        def cancel(*args, **kwargs):
            client._control.cancel()
            raise requests.ConnectionError("模拟请求失败")

        client._session.get.side_effect = cancel
        with self.assertRaises(TaskCancelled):
            client._get_with_retry("https://example.invalid")
        self.assertEqual(client._session.get.call_count, 1)

    def test_cancel_during_page_delay_does_not_fetch_next_page(self) -> None:
        client = BiliClient.__new__(BiliClient)
        client._control = TaskControl()
        page = [VideoItem("123", "UP", f"BV{i}", "投稿", "url", 200) for i in range(30)]

        def cancel_at_wait(seconds):
            client._control.cancel()
            TaskControl.wait(client._control, seconds)

        with (
            patch.object(client, "_fetch_video_page", return_value=(page, 60)) as fetch,
            patch.object(client._control, "wait", side_effect=cancel_at_wait),
        ):
            with self.assertRaises(TaskCancelled):
                client.fetch_videos_since("123", 100, page_delay=3600)
        self.assertEqual(fetch.call_count, 1)

    def test_youtube_cancel_during_resolution_does_not_fetch_rss(self) -> None:
        control = TaskControl()
        client = YouTubeClient(control=control)

        def cancel(*args, **kwargs):
            control.cancel()
            return Mock()

        with patch.object(client._session, "get", side_effect=cancel) as get:
            with self.assertRaises(TaskCancelled):
                client.fetch_recent_videos("@test")
        self.assertEqual(get.call_count, 1)

    def test_monitor_cancel_discards_unsent_batch_without_advancing_checkpoint(self) -> None:
        for mode in ("check", "recent"):
            with self.subTest(mode=mode):
                control = TaskControl()
                store = Mock()
                store.get_checkpoint.return_value = 100
                store.was_sent.return_value = False
                bili = Mock()
                bili.fetch_videos_since.return_value = ([video()], True)
                bili.fetch_recent_videos.return_value = [video()]
                telegram = Mock()

                def log(message):
                    if "收集到待" in message:
                        control.cancel()

                service = MonitorService(
                    AppConfig(bot_token="test", chat_id="test", up_targets=[UpTarget("123"), UpTarget("456")]),
                    log=log,
                    control=control,
                )
                with (
                    patch("monitor_service.SentVideoStore", return_value=store),
                    patch.object(service, "_build_bili_client", return_value=bili),
                    patch.object(service, "_build_youtube_client", return_value=Mock()),
                    patch.object(service, "_build_telegram_client", return_value=telegram),
                ):
                    with self.assertRaises(TaskCancelled):
                        service._run_monitor(mode)
                self.assertEqual(bili.fetch_videos_since.call_count + bili.fetch_recent_videos.call_count, 1)
                telegram.send_message.assert_not_called()
                store.save_sent.assert_not_called()
                store.save_checkpoint.assert_not_called()
                store.close.assert_called_once()

    def test_monitor_propagates_cancel_from_client_initialization(self) -> None:
        service = MonitorService(AppConfig())
        with patch.object(service, "_build_bili_client", side_effect=TaskCancelled):
            with self.assertRaises(TaskCancelled):
                service._build_bili_client_safe(CheckResult())

    def test_cancel_before_send_does_not_write_history_or_retry_data(self) -> None:
        control = TaskControl()
        control.cancel()
        service = MonitorService(AppConfig(), control=control)
        telegram, store = Mock(), Mock()
        with patch("monitor_service.PendingTelegramRetryStore") as retry_store:
            with self.assertRaises(TaskCancelled):
                service._send_videos(telegram, store, [("bilibili", "", video())], CheckResult())
        telegram.send_message.assert_not_called()
        store.save_sent.assert_not_called()
        retry_store.assert_not_called()

    def test_cancel_after_send_started_still_records_success_to_prevent_duplicates(self) -> None:
        control = TaskControl()
        service = MonitorService(AppConfig(), control=control)
        telegram, store = Mock(), Mock()
        telegram.send_message.side_effect = lambda message: control.cancel()
        result = CheckResult()
        self.assertTrue(service._send_videos(telegram, store, [("bilibili", "", video())], result))
        self.assertEqual(result.sent_count, 1)
        store.save_sent.assert_called_once()


class StartupAndWorkerTests(unittest.TestCase):
    def test_startup_calls_same_check_action_with_periodic_checks_disabled(self) -> None:
        window = SimpleNamespace(
            _busy=False,
            config=AppConfig(bot_token="test", chat_id="test", up_targets=[UpTarget("123")], auto_check_hours=0),
            log=Mock(),
            check_updates=Mock(),
        )
        BiliPulseWindow._check_on_startup(window)
        window.check_updates.assert_called_once()

    def test_startup_skips_incomplete_or_disabled_targets(self) -> None:
        for config in (
            AppConfig(),
            AppConfig(bot_token="test", chat_id="test", up_targets=[UpTarget("123", enabled=False)]),
        ):
            window = SimpleNamespace(_busy=False, config=config, log=Mock(), check_updates=Mock())
            BiliPulseWindow._check_on_startup(window)
            window.check_updates.assert_not_called()

    def test_startup_supports_youtube_only_configuration(self) -> None:
        window = SimpleNamespace(
            _busy=False,
            config=AppConfig(bot_token="test", chat_id="test", youtube_targets=[YouTubeTarget("@test")]),
            log=Mock(),
            check_updates=Mock(),
        )
        BiliPulseWindow._check_on_startup(window)
        window.check_updates.assert_called_once()

    def test_worker_reports_cancel_as_completion_not_failure(self) -> None:
        worker = WorkerThread(AppConfig(), "check")
        done, error = Mock(), Mock()
        worker.task_done.connect(done)
        worker.task_error.connect(error)
        worker.stop()
        with patch("bili_client.export_browser_cookie_header") as cookies:
            worker.run()
        done.assert_called_once_with("当前抓取已中止。")
        error.assert_not_called()
        cookies.assert_not_called()

    def test_platform_buttons_dispatch_scoped_checks(self) -> None:
        window = SimpleNamespace(_start_task=Mock())
        BiliPulseWindow.check_bili_updates(window)
        window._start_task.assert_called_with("check_bili", "正在单独检查 B站投稿...")
        BiliPulseWindow.check_steam_updates(window)
        window._start_task.assert_called_with("check_steam", "正在单独检查 Steam 价格...")

    def test_worker_passes_selected_scope_to_coordinator(self) -> None:
        for scope in ("bili", "steam"):
            worker = WorkerThread(AppConfig(), f"check_{scope}")
            with patch("monitor_coordinator.MonitorCoordinator") as coordinator:
                coordinator.return_value.check_updates.return_value = CheckResult()
                worker.run()
            coordinator.return_value.check_updates.assert_called_once_with(scope=scope)

    def test_scoped_checks_can_be_cancelled(self) -> None:
        for action in ("check_bili", "check_steam"):
            worker = SimpleNamespace(_action=action, stop=Mock())
            window = SimpleNamespace(
                _busy=True, _worker=worker, stop_check_button=Mock(), _set_status_text=Mock(), log=Mock(),
            )
            BiliPulseWindow.stop_current_check(window)
            worker.stop.assert_called_once()

    def test_stop_button_is_disabled_until_worker_finishes(self) -> None:
        worker = SimpleNamespace(_action="check", stop=Mock())
        window = SimpleNamespace(
            _busy=True, _worker=worker, stop_check_button=Mock(), _set_status_text=Mock(), log=Mock(),
        )
        BiliPulseWindow.stop_current_check(window)
        worker.stop.assert_called_once()
        window.stop_check_button.setEnabled.assert_called_once_with(False)
        self.assertTrue(window._busy)


if __name__ == "__main__":
    unittest.main()
