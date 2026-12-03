from __future__ import annotations

import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import replace

import requests

from bili_client import BiliRiskControlError
from monitor_service import CheckResult, MonitorService
from steam_service import SteamMonitorService
from task_control import TaskCancelled, TaskControl
from telegram_client import TelegramClient, TelegramError


class QueuedTelegramClient:
    """Fetch independently; share a paced Telegram sender."""

    def __init__(self, config, control: TaskControl) -> None:
        self._client = TelegramClient(config.bot_token, config.chat_id)
        self._control = control
        self._interval = max(0.0, config.message_interval_seconds)
        self._lock = threading.Lock()
        self._last_finished: float | None = None

    def send_message(self, text: str) -> None:
        self._control.raise_if_cancelled()
        while not self._lock.acquire(timeout=0.1):
            self._control.raise_if_cancelled()
        try:
            self._control.raise_if_cancelled()
            if self._last_finished is not None:
                self._control.wait(max(0.0, self._interval - (time.monotonic() - self._last_finished)))
            try:
                self._client.send_message(text)
            except requests.RequestException as exc:
                # Requests exceptions may contain the Bot Token in the URL.
                raise TelegramError(f"Telegram 请求失败：{type(exc).__name__}") from None
            finally:
                self._last_finished = time.monotonic()
        finally:
            self._lock.release()


class MonitorCoordinator:
    def __init__(self, config, log=None, error_log=None, control=None, before_video=None) -> None:
        self._config = config
        self._log = log or (lambda _: None)
        self._error_log = error_log or self._log
        self._control = control or TaskControl()
        self._before_video = before_video

    def check_updates(self, scope: str = "all") -> CheckResult:
        return self._run("check", scope)

    def retry_pending_send(self) -> CheckResult:
        return self._run("retry")

    def _run(self, action: str, scope: str = "all") -> CheckResult:
        self._control.raise_if_cancelled()
        if scope not in ("all", "bili", "steam"):
            raise ValueError(f"未知抓取范围：{scope}")
        if not self._config.bot_token or not self._config.chat_id:
            raise ValueError("请先填写 Telegram Bot Token 和 Chat ID。")
        has_bili = any(t.enabled for t in self._config.up_targets)
        has_video = scope != "steam" and (has_bili or (scope == "all" and bool(self._config.youtube_targets)))
        has_steam = scope != "bili" and any(t.enabled for t in self._config.steam_targets)
        if action == "check" and not has_video and not has_steam:
            platform = {"all": "", "bili": " B站", "steam": " Steam"}[scope]
            raise ValueError(f"请至少启用一个{platform}监控目标。")
        sender = QueuedTelegramClient(self._config, self._control)

        def videos():
            if action == "check" and self._before_video is not None:
                self._before_video()
            video_config = replace(self._config, youtube_targets=[]) if scope == "bili" else self._config
            service = MonitorService(
                video_config, self._log, self._error_log, self._control, telegram_client=sender
            )
            return service.check_updates() if action == "check" else service.retry_pending_send()

        def games():
            service = SteamMonitorService(
                self._config, sender, self._log, self._error_log, self._control
            )
            return service.check_updates() if action == "check" else service.retry_pending_send()

        jobs = []
        if has_video or action == "retry":
            jobs.append(("B站 / YouTube", videos))
        if has_steam:
            jobs.append(("Steam", games))
        result = CheckResult()
        risk_error = None
        cancelled = False
        with ThreadPoolExecutor(max_workers=2, thread_name_prefix="price-video-check") as executor:
            futures = {executor.submit(run): platform for platform, run in jobs}
            for future in as_completed(futures):
                platform = futures[future]
                try:
                    part = future.result()
                    result.checked_count += part.checked_count
                    result.sent_count += part.sent_count
                    result.failed_count += part.failed_count
                    result.unknown_price_count += part.unknown_price_count
                    result.send_failed_count += part.send_failed_count
                    result.youtube_skipped_count += part.youtube_skipped_count
                except TaskCancelled:
                    cancelled = True
                except BiliRiskControlError as exc:
                    risk_error = exc
                except Exception as exc:
                    result.failed_count += 1
                    self._error_log(f"{platform}：任务失败，其他平台继续执行。{exc}")
        if cancelled:
            raise TaskCancelled("当前抓取已中止。")
        self._control.raise_if_cancelled()
        if risk_error is not None:
            raise risk_error
        return result
