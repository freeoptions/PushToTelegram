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
from youtube_client import YouTubeClient, YouTubeClientError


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
            patch("browser_cookies.browser_cookie3.edge", side_effect=cancel),
            patch("browser_cookies.browser_cookie3.chrome") as chrome,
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

    def test_youtube_request_failure_skips_one_channel_and_continues(self) -> None:
        youtube = Mock()
        youtube.fetch_recent_videos.side_effect = [YouTubeClientError("RSS 超时"), ("channel2", [])]
        log, errors, sender = Mock(), Mock(), Mock()
        service = MonitorService(
            AppConfig(bot_token="test", chat_id="test", youtube_targets=[YouTubeTarget("@one"), YouTubeTarget("@two")]),
            log=log, error_log=errors, telegram_client=sender,
        )
        with (patch("monitor_service.SentVideoStore"),
              patch.object(service, "_build_youtube_client", return_value=youtube),
              patch.object(service, "_sleep_before_next_up")):
            result = service.check_updates()
        self.assertEqual(result, CheckResult(checked_count=1, youtube_skipped_count=1))
        self.assertTrue(any("YouTube：跳过 @one" in call.args[0] for call in log.call_args_list))
        errors.assert_not_called()
        sender.send_message.assert_not_called()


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
        worker.fetch_done.connect(done)
        worker.task_error.connect(error)
        worker.stop()
        with patch("bili_client.export_browser_cookie_header") as cookies:
            worker.run()
        done.assert_called_once_with("cancelled", "已停止后续请求，已完成的发送记录会保留。")
        error.assert_not_called()
        cookies.assert_not_called()

    def test_worker_distinguishes_required_failures_from_optional_skips(self) -> None:
        cases = (
            (CheckResult(checked_count=2), "success", "没有需要发送的通知"),
            (CheckResult(checked_count=2, sent_count=1), "success", "Telegram 已发送 1 条"),
            (CheckResult(checked_count=2, failed_count=1, send_failed_count=1),
             "incomplete", "Telegram 发送失败 1 条"),
            (CheckResult(checked_count=2, unknown_price_count=1), "success", "1 款游戏史低未知"),
            (CheckResult(checked_count=32, sent_count=3, unknown_price_count=2, youtube_skipped_count=1),
             "success", "Telegram 已发送 3 条，YouTube 跳过 1 个频道，2 款游戏史低未知"),
            (CheckResult(youtube_skipped_count=1), "success", "本轮未发送通知，YouTube 跳过 1 个频道"),
            (CheckResult(failed_count=1), "failure", "1 项处理失败"),
        )
        for result, expected_status, expected_detail in cases:
            with self.subTest(result=result):
                worker = WorkerThread(AppConfig(), "check")
                done = Mock()
                worker.fetch_done.connect(done)
                with patch("monitor_coordinator.MonitorCoordinator") as coordinator:
                    coordinator.return_value.check_updates.return_value = result
                    worker.run()
                done.assert_called_once()
                status, detail = done.call_args.args
                self.assertEqual(status, expected_status)
                self.assertIn(expected_detail, detail)

    def test_worker_finish_only_exits_for_opted_in_success(self) -> None:
        cases = (("success", True, False), ("success", False, False), ("incomplete", True, False),
                 ("failure", True, False), ("cancelled", True, False), ("success", True, True))
        for status, auto_exit, editing in cases:
            with self.subTest(status=status, auto_exit=auto_exit, editing=editing):
                worker = Mock()
                window = SimpleNamespace(
                    _busy=True, _worker=worker, _fetch_completion=(status, "summary"),
                    config=AppConfig(auto_exit_on_success=auto_exit), stop_check_button=Mock(),
                    youtube_editor=SimpleNamespace(isHidden=lambda: not editing),
                    _set_controls_enabled=Mock(), _refresh_retry_button=Mock(), _refresh_steam_table=Mock(),
                    _refresh_summary=Mock(), _show_fetch_result=Mock(), _schedule_auto_check=Mock(),
                    exit_application=Mock(),
                )

                def verify_exit_state() -> None:
                    self.assertIsNone(window._worker)
                    self.assertFalse(window._busy)
                    worker.deleteLater.assert_called_once()

                window.exit_application.side_effect = verify_exit_state
                BiliPulseWindow._handle_worker_finished(window)
                should_exit = status == "success" and auto_exit and not editing
                window._show_fetch_result.assert_called_once_with(status, "summary", show_toast=not should_exit)
                if should_exit:
                    window.exit_application.assert_called_once()
                    window._schedule_auto_check.assert_not_called()
                else:
                    window.exit_application.assert_not_called()
                    window._schedule_auto_check.assert_called_once_with(log_message=False)

    def test_fetch_result_uses_the_configured_toast_duration(self) -> None:
        screen = object()
        window = SimpleNamespace(
            _set_status_text=Mock(), logger=Mock(), log_text=Mock(), screen=Mock(return_value=screen),
            _fetch_toast=Mock(), config=AppConfig(result_toast_seconds=23),
        )
        BiliPulseWindow._show_fetch_result(window, "incomplete", "Telegram 发送失败 1 条")
        window._set_status_text.assert_called_once_with("本轮抓取未完全成功")
        self.assertEqual(window.log_text.append_message.call_args.kwargs["marker"], "!")
        window._fetch_toast.present.assert_called_once_with("incomplete", "Telegram 发送失败 1 条", screen, 23)

    def test_platform_buttons_dispatch_scoped_checks(self) -> None:
        window = SimpleNamespace(_start_task=Mock())
        BiliPulseWindow.check_bili_updates(window)
        window._start_task.assert_called_with("check_bili", "正在单独检查 B站投稿...")
        BiliPulseWindow.check_steam_updates(window)
        window._start_task.assert_called_with("check_steam", "正在单独检查 Steam 价格...")

    def test_youtube_tab_adds_a_channel_without_replacing_existing_entries(self) -> None:
        existing = YouTubeTarget("https://www.youtube.com/@old", "旧频道")
        window = SimpleNamespace(
            _youtube_targets=[existing], _youtube_edit_row=None,
            youtube_ref_edit=Mock(), youtube_label_edit=Mock(), youtube_editor_hint=Mock(),
            _close_youtube_editor=Mock(), _refresh_youtube_table=Mock(), _refresh_summary=Mock(),
            _schedule_config_autosave=Mock(),
        )
        window.youtube_ref_edit.text.return_value = " @new "
        window.youtube_label_edit.text.return_value = " 新频道 "
        BiliPulseWindow._save_youtube_target(window)
        self.assertEqual(window._youtube_targets, [existing, YouTubeTarget("@new", "新频道")])
        window._refresh_youtube_table.assert_called_once_with(1)
        window._schedule_config_autosave.assert_called_once()

    def test_youtube_search_matches_pinyin_and_channel_ref_across_fields(self) -> None:
        window = SimpleNamespace(
            _youtube_targets=[YouTubeTarget("@laogao", "老高与小茉"), YouTubeTarget("@other", "老高与小茉")],
            youtube_table=Mock(), youtube_empty_label=Mock(),
        )
        BiliPulseWindow._filter_youtube_targets(window, ["lgyxm", "@laogao"])
        self.assertEqual([call.args for call in window.youtube_table.setRowHidden.call_args_list], [(0, False), (1, True)])
        window.youtube_empty_label.setVisible.assert_called_once_with(False)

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
