from __future__ import annotations

import unittest
from unittest.mock import Mock, patch

import requests

from app import WorkerThread
from bili_client import BiliClient, BiliLoginRequiredError, BiliRiskControlError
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


class BiliLoginTests(unittest.TestCase):
    def test_auto_read_skips_anonymous_or_expired_browser_and_reuses_verified_session(self):
        domain = ".bilibili.com"
        edge = requests.cookies.RequestsCookieJar()
        edge.set("buvid3", "anonymous-device", domain=domain)
        edge.set("SESSDATA", "expired-test-value", domain=domain, expires=1)
        chrome = requests.cookies.RequestsCookieJar()
        chrome.set("SESSDATA", "browser-test-value", domain=domain)
        nav = response(payload={"code": 0, "data": {"isLogin": True, "wbi_img": {
            "img_url": f"https://example.invalid/{'a' * 32}.png",
            "sub_url": f"https://example.invalid/{'b' * 32}.png",
        }}})
        session = requests.Session()

        with (
            patch("browser_cookies.browser_cookie3.edge", return_value=edge),
            patch("browser_cookies.browser_cookie3.chrome", return_value=chrome),
            patch("browser_cookies.browser_cookie3.brave") as brave,
            patch("bili_client.requests.Session", return_value=session),
            patch.object(BiliClient, "_bootstrap_cookies"),
            patch.object(session, "get", side_effect=[nav, response(payload={"code": 0})]) as get,
        ):
            bili = BiliClient(cookie="SESSDATA=saved-test-value")
            self.assertEqual(bili.fetch_recent_videos("123"), [])
        brave.assert_not_called()
        urls = [call.args[0] for call in get.call_args_list]
        self.assertEqual(urls, [
            "https://api.bilibili.com/x/web-interface/nav",
            "https://api.bilibili.com/x/space/wbi/arc/search",
        ])
        for url in urls:
            prepared = session.prepare_request(requests.Request("GET", url))
            self.assertEqual(prepared.headers["Cookie"], "SESSDATA=browser-test-value")

    def test_auto_read_empty_never_falls_back_to_saved_cookie(self):
        with (
            patch("bili_client.export_browser_cookie_header", return_value=""),
            patch("bili_client.requests.Session") as session,
        ):
            with self.assertRaises(BiliLoginRequiredError):
                BiliClient(cookie="SESSDATA=saved-test-value")
        session.assert_not_called()

    def test_manual_cookie_requires_explicit_login_confirmation(self):
        cases = [
            ({"code": 0, "data": {"isLogin": False}}, BiliLoginRequiredError),
            ({"code": 0, "data": {}}, BiliLoginRequiredError),
            ({"code": 0, "data": "不完整的响应"}, BiliLoginRequiredError),
            ({"code": -101}, BiliLoginRequiredError),
            ({"code": -352}, BiliRiskControlError),
        ]
        for payload, error in cases:
            with (
                self.subTest(payload=payload),
                patch("bili_client.export_browser_cookie_header") as browser,
                patch("bili_client.requests.Session") as session,
                patch.object(BiliClient, "_bootstrap_cookies"),
            ):
                session.return_value.get.return_value = response(payload=payload)
                with self.assertRaises(error):
                    BiliClient(cookie="SESSDATA=manual-test-value", use_browser_cookie=False)
                browser.assert_not_called()
                session.return_value.get.assert_called_once_with(
                    "https://api.bilibili.com/x/web-interface/nav", timeout=20,
                )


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
        errors = Mock()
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
                MonitorCoordinator(self.config(), error_log=errors).check_updates()
            self.assertEqual(bili._session.get.call_count, 1)
            self.assertEqual(bili._session.get.call_args.kwargs["params"]["mid"], "123")
            games.return_value.check_updates.assert_called_once()
            stores.return_value.save_checkpoint.assert_not_called()
            stores.return_value.close.assert_called_once()
            sender.return_value.send_message.assert_not_called()
        errors.assert_not_called()

    def test_bootstrap_risk_reaches_existing_risk_handler(self):
        service = MonitorService(self.config())
        with patch.object(service, "_build_bili_client", side_effect=BiliRiskControlError("HTTP 412")):
            with self.assertRaises(BiliRiskControlError):
                service._build_bili_client_safe(CheckResult())

    def test_unverified_login_skips_up_checks_and_steam_continues(self):
        errors = Mock()
        with (
            patch.object(MonitorService, "_build_bili_client", side_effect=BiliLoginRequiredError("未登录")),
            patch("monitor_service.SentVideoStore") as stores,
            patch("monitor_coordinator.SteamMonitorService") as games,
            patch("monitor_coordinator.QueuedTelegramClient") as sender,
        ):
            games.return_value.check_updates.return_value = CheckResult(checked_count=1)
            result = MonitorCoordinator(self.config(), error_log=errors).check_updates()
            self.assertEqual(result, CheckResult(checked_count=1, failed_count=2))
            games.return_value.check_updates.assert_called_once()
            stores.return_value.get_checkpoint.assert_not_called()
            sender.return_value.send_message.assert_not_called()
        errors.assert_called_once()
        self.assertIn("已跳过本轮 B 站抓取", errors.call_args.args[0])

    def test_login_expired_during_fetch_stops_checking_remaining_ups(self):
        bili = client()
        bili._session.get.return_value = response(payload={"code": -101})
        errors = Mock()
        service = MonitorService(self.config(), error_log=errors, telegram_client=Mock())
        with (
            patch.object(bili, "_sign_wbi", side_effect=lambda params: params),
            patch.object(service, "_build_bili_client", return_value=bili),
            patch.object(service, "_build_youtube_client", return_value=Mock()),
            patch("monitor_service.SentVideoStore") as stores,
        ):
            stores.return_value.get_checkpoint.return_value = None
            stores.return_value.get_sent_bvids.return_value = set()
            result = service.check_updates()
        self.assertEqual(result, CheckResult(failed_count=2))
        self.assertEqual(bili._session.get.call_count, 1)
        errors.assert_called_once()
        self.assertIn("已停止本轮 B 站抓取", errors.call_args.args[0])

    def test_unused_bili_initialization_risk_does_not_block_youtube_only_config(self):
        config = AppConfig(youtube_targets=[YouTubeTarget("@test")])
        service = MonitorService(config)
        with patch.object(service, "_build_bili_client", side_effect=BiliRiskControlError("HTTP 412")):
            self.assertIsNone(service._build_bili_client_safe(CheckResult()))

    def test_worker_reports_bili_risk_as_one_failed_fetch(self):
        for detail in ("HTTP 412", "B 站接口返回风控错误 -352"):
            with self.subTest(detail=detail):
                worker = WorkerThread(self.config(), "check_bili")
                completion, other_error, error_log = Mock(), Mock(), Mock()
                worker.fetch_done.connect(completion)
                worker.task_error.connect(other_error)
                worker.error_message.connect(error_log)
                with patch("monitor_coordinator.MonitorCoordinator") as coordinator:
                    coordinator.return_value.check_updates.side_effect = BiliRiskControlError(detail)
                    worker.run()
                completion.assert_called_once_with("failure", f"本轮已停止 B站抓取。{detail}")
                other_error.assert_not_called()
                error_log.assert_not_called()


if __name__ == "__main__":
    unittest.main()
