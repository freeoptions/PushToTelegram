from __future__ import annotations

from html import escape

from monitor_service import CheckResult
from steam_client import SteamPriceClient, SteamRateLimitError, normalize_game_ref
from steam_store import SteamPriceStore
from task_control import TaskCancelled, TaskControl


def format_price(cents: int | None) -> str:
    return "暂无数据" if cents is None else f"¥{cents / 100:.2f}"


def build_game_message(quote: dict, label: str = "") -> str:
    title = label or quote["name"]
    status = escape(quote["low_status"])
    if status == "平史低":
        status = f"<b>{status}</b>"
    return (
        f'<b>{escape(title[:250])}</b>\n'
        f'原价：{format_price(quote["regular"])}　现价：{format_price(quote["current"])}\n'
        f'优惠：{quote["discount"]}%　史低：{format_price(quote.get("lowest"))}\n'
        f'状态：{status}'
    )


class SteamMonitorService:
    def __init__(self, config, telegram, log, error_log, control: TaskControl) -> None:
        self._config, self._telegram = config, telegram
        self._log, self._error_log, self._control = log, error_log, control

    def check_updates(self) -> CheckResult:
        result = CheckResult()
        targets = [t for t in self._config.steam_targets if t.enabled]
        if not targets:
            return result
        self._control.raise_if_cancelled()
        store = SteamPriceStore()
        client = None
        try:
            self._log(f"Steam：开始检查 {len(targets)} 款游戏。")
            client = SteamPriceClient(self._config, store, self._control, self._log)
            seen_appids: set[str] = set()
            for target in targets:
                self._control.raise_if_cancelled()
                ref = normalize_game_ref(target.game_ref)
                self._log(f"Steam：检查 {target.label or ref}。")
                try:
                    cached = store.get_quote(ref)
                    appid = client.resolve_appid(ref, cached)
                    if appid in seen_appids:
                        self._log(f"Steam：AppID {appid} 已在本轮检查，跳过重复目标。")
                        continue
                    seen_appids.add(appid)
                    name_hint = (cached or {}).get("name") or target.name_hint or (ref if not ref.isdigit() else "")
                    quote, history_error = client.fetch_quote(appid, name_hint)
                    rate_limited = False
                    if isinstance(history_error, SteamRateLimitError):
                        rate_limited = True
                        result.failed_count += 1
                        self._error_log(f"Steam：{history_error}")
                    elif history_error is not None:
                        self._error_log(f"小黑盒：史低查询失败。{history_error} 已保留 Steam 现价。")
                    self._control.raise_if_cancelled()
                    store.save_quote(ref, quote)
                    if quote.get("lowest") is None:
                        result.unknown_price_count += 1
                    result.checked_count += 1
                    self._log(
                        f'Steam：{quote["name"]}，当前 {format_price(quote["current"])}，'
                        f'史低 {format_price(quote.get("lowest"))}，{quote["low_status"]}。'
                    )
                    if rate_limited:
                        break
                except TaskCancelled:
                    raise
                except SteamRateLimitError as exc:
                    result.failed_count += 1
                    self._error_log(f"Steam：{exc}")
                    break
                except Exception as exc:
                    result.failed_count += 1
                    self._error_log(f"Steam：{target.label or ref} 查询失败，跳过该游戏。{exc}")
            self._send_pending(store, result)
            return result
        finally:
            if client is not None:
                client.close()
            store.close()

    def retry_pending_send(self) -> CheckResult:
        self._control.raise_if_cancelled()
        store = SteamPriceStore()
        try:
            result = CheckResult()
            self._send_pending(store, result)
            return result
        finally:
            store.close()

    def _send_pending(self, store: SteamPriceStore, result: CheckResult) -> None:
        targets = {normalize_game_ref(t.game_ref): t for t in self._config.steam_targets if t.enabled}
        pending = store.pending_quotes(set(targets))
        if not pending:
            self._log("Steam：没有需要发送的史低游戏（仅推送平史低或新史低，已发送的相同价格不重复推送）。")
            return
        batches: list[list[tuple[str, dict, str]]] = [[]]
        length = 30
        for ref, quote in pending:
            message = build_game_message(quote, targets[ref].label)
            if length + len(message) > 3500 and batches[-1]:
                batches.append([])
                length = 30
            batches[-1].append((ref, quote, message))
            length += len(message) + 2
        for batch in batches:
            self._control.raise_if_cancelled()
            try:
                self._telegram.send_message("🎮 <b>Steam 国区价格</b>\n\n" + "\n\n".join(item[2] for item in batch))
            except TaskCancelled:
                raise
            except Exception as exc:
                result.failed_count += len(batch)
                result.send_failed_count += len(batch)
                self._error_log(f"Steam：Telegram 发送失败，报价已保留，可点击重试发送，无需重新抓取。{exc}")
                return
            # Once Telegram has accepted a message, record it even if cancellation arrived.
            for ref, quote, _ in batch:
                store.mark_sent(ref)
                result.sent_count += 1
                self._log(f'Steam：已成功发送到 Telegram：{quote["name"]}。')
