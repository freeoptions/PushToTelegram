from __future__ import annotations

import unittest
from unittest.mock import Mock, patch

import requests

from app import WorkerThread
from bili_client import BiliClient, BiliRiskControlError
from monitor_coordinator import MonitorCoordinator
from monitor_service import CheckResult, MonitorService
from settings import AppConfig, SteamTarget, UpTarget, YouTubeTarget
from task_control import TaskControl


def response(status: int = 200, payload: dict | None = None) -> requests.Response:
    import json

    item = requests.Response()
    item.status_code = status
    item.url = "https://api.bilibili.com/test?private=value"
    item._content = b"<html>blocked</html>" if status == 412 else json.dumps(payload or {}).encode()
    return item


def client() -> BiliClient:
    item = BiliClient.__new__(BiliClient)
    item._control = TaskControl()
    item._timeout = 20
    item._session = Mock()
    item._session.get.return_value = response(412)
    return item


class BiliHttpRiskTests(unittest.TestCase):
    def test_html_http_412_is_friendly_risk_error_without_url(self):
        bili = client()
        with self.assertRaisesRegex(BiliRiskControlError, "HTTP 412") as caught:
            bili._get("https://api.bilibili.com/test")
        self.assertNotIn("private", str(caught.exception))
        self.assertNotIn("未预期", str(caught.exception))

    def test_http_412_is_not_retried(self):
        bili = client()
        with patch.object(bili._control, "wait") as wait:
            with self.assertRaises(BiliRiskControlError):
                bili._get_with_retry("https://api.bilibili.com/test", retry_count=3)
        self.assertEqual(bili._session.get.call_count, 1)
        wait.assert_not_called()

    def test_bootstrap_stops_at_each_http_412_without_requesting_next_endpoint(self):
        for blocked_index in range(3):
            bili = client()
            successful = [response(payload={"code": 0}),
                          response(payload={"code": 0, "data": {"buvid": "test-buvid"}})]
            bili._session.get.side_effect = successful[:blocked_index] + [response(412)]
            with self.subTest(blocked_index=blocked_index):
                with self.assertRaises(BiliRiskControlError):
                    bili._bootstrap_cookies()
                self.assertEqual(bili._session.get.call_count, blocked_index + 1)

    def test_non_412_responses_keep_existing_status_handling(self):
        bili = client()
        for status in (200, 403, 500):
            item = response(status)
            bili._session.get.return_value = item
            with self.subTest(status=status):
                self.assertIs(bili._get("https://api.bilibili.com/test"), item)
                if status >= 400:
                    with self.assertRaises(requests.HTTPError):
                        item.raise_for_status()

    def test_http_412_from_wbi_keys_is_also_recognized(self):
        bili = client()
        bili._wbi_keys = None
        with self.assertRaises(BiliRiskControlError):
            bili._get_wbi_keys()
        self.assertEqual(bili._session.get.call_count, 1)


class BiliRiskPropagationTests(unittest.TestCase):
    def config(self) -> AppConfig:
        return AppConfig(bot_token="test", chat_id="test",
                         up_targets=[UpTarget("123"), UpTarget("456")],
                         steam_targets=[SteamTarget("1091500")])

    def test_http_412_stops_other_ups_and_does_not_advance_checkpoint_or_stop_steam(self):
        bili = client()
        log = Mock()
        with (
            patch.object(bili, "_sign_wbi", side_effect=lambda params: params),
            patch("monitor_service.MonitorService._build_bili_client", return_value=bili),
            patch("monitor_service.MonitorService._build_youtube_client", return_value=Mock()),
            patch("monitor_service.SentVideoStore") as stores,
            patch("monitor_coordinator.SteamMonitorService") as games,
            patch("monitor_coordinator.QueuedTelegramClient") as sender,
        ):
            stores.return_value.get_checkpoint.return_value = None
            stores.return_value.get_sent_bvids.return_value = set()
            games.return_value.check_updates.return_value = CheckResult(checked_count=1)
            with self.assertRaises(BiliRiskControlError):
                MonitorCoordinator(self.config(), log=log, error_log=log).check_updates()
            self.assertEqual(bili._session.get.call_count, 1)
            self.assertEqual(bili._session.get.call_args.kwargs["params"]["mid"], "123")
            games.return_value.check_updates.assert_called_once()
            stores.return_value.save_checkpoint.assert_not_called()
            stores.return_value.close.assert_called_once()
            sender.return_value.send_message.assert_not_called()
        self.assertTrue(any("触发风控" in call.args[0] for call in log.call_args_list))
        self.assertFalse(any("未预期" in call.args[0] for call in log.call_args_list))

    def test_bootstrap_risk_reaches_existing_risk_handler(self):
        service = MonitorService(self.config())
        with patch.object(service, "_build_bili_client", side_effect=BiliRiskControlError("HTTP 412")):
            with self.assertRaises(BiliRiskControlError):
                service._build_bili_client_safe(CheckResult())

    def test_unused_bili_initialization_risk_does_not_block_youtube_only_config(self):
        config = AppConfig(youtube_targets=[YouTubeTarget("@test")])
        service = MonitorService(config)
        with patch.object(service, "_build_bili_client", side_effect=BiliRiskControlError("HTTP 412")):
            self.assertIsNone(service._build_bili_client_safe(CheckResult()))

    def test_worker_reports_http_412_as_bili_risk(self):
        worker = WorkerThread(self.config(), "check_bili")
        failed, done = Mock(), Mock()
        worker.task_error.connect(failed)
        worker.task_done.connect(done)
        with patch("monitor_coordinator.MonitorCoordinator") as coordinator:
            coordinator.return_value.check_updates.side_effect = BiliRiskControlError("HTTP 412")
            worker.run()
        failed.assert_called_once_with("__BILI_RISK__HTTP 412")
        done.assert_not_called()


if __name__ == "__main__":
    unittest.main()
