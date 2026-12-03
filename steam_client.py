from __future__ import annotations

import random
import re
import time
import unicodedata
from concurrent.futures import ThreadPoolExecutor
from decimal import Decimal, InvalidOperation
from queue import SimpleQueue
from threading import Lock, get_ident
from urllib.parse import unquote, urlparse

import requests

from browser_cookies import BrowserCookieReadError, read_browser_login_cookies
from task_control import TaskCancelled, TaskControl


HEYBOX_SEARCH_URL = "https://api.xiaoheihe.cn/game/search/"


class SteamPriceError(RuntimeError):
    pass


class SteamRateLimitError(SteamPriceError):
    pass


def normalize_game_ref(value: str) -> str:
    value = value.strip()
    if value.isdigit():
        number = int(value)
        if not 0 < number <= 4294967295:
            raise ValueError("AppID 不合法。")
        return str(number)
    if "://" in value or value.startswith("store.steampowered.com/"):
        parsed = urlparse(value if "://" in value else "https://" + value)
        match = re.match(r"^/app/(\d+)(?:/|$)", parsed.path)
        if parsed.scheme not in ("http", "https") or parsed.hostname != "store.steampowered.com" or not match:
            raise ValueError("请使用 Steam 游戏商店链接（/app/），不支持捆绑包或其他网站。")
        return normalize_game_ref(match.group(1))
    if not value or len(value) > 200 or any(c in value for c in "\r\n|/\\"):
        raise ValueError("请输入 Steam 商店链接、AppID 或游戏名称。")
    return value


def steam_link_name(value: str) -> str:
    """Read the human-readable URL slug locally, without requesting the store."""
    value = value.strip()
    if not ("://" in value or value.startswith("store.steampowered.com/")):
        return ""
    try:
        normalize_game_ref(value)
    except ValueError:
        return ""
    parsed = urlparse(value if "://" in value else "https://" + value)
    parts = parsed.path.split("/")
    slug = parts[3] if len(parts) > 3 else ""
    return " ".join(unquote(slug).replace("_", " ").split())[:200]


def money_cents(value) -> int | None:
    try:
        number = Decimal(str(value))
        if not number.is_finite() or number < 0:
            return None
        return int((number * 100).quantize(Decimal("1")))
    except (InvalidOperation, ValueError, TypeError, OverflowError):
        return None


def normalize_title(value: str) -> str:
    return "".join(
        c for c in unicodedata.normalize("NFKC", value).casefold() if c.isalnum()
    )


def apply_history(quote: dict, games: list[dict]) -> dict:
    # Never use heybox_price: it describes the Heybox shop, not the Steam store.
    game = next(
        (g for g in games if str(g.get("steam_appid", g.get("appid", ""))) == str(quote["appid"])
         and "steam" in g.get("platforms", [])),
        None,
    )
    price = (game or {}).get("price") or {}
    raw = price.get("lowest_price_raw")
    if raw is None:
        # Some endpoints round lowest_price to a whole yuan. Only accept exact decimal strings.
        fallback = price.get("lowest_price")
        raw = fallback if isinstance(fallback, str) and "." in fallback else None
    lowest = money_cents(raw)
    quote["lowest"] = lowest
    quote["low_status"] = "史低未知"
    if lowest is not None:
        if quote["current"] < lowest:
            quote["low_status"] = "新史低"
        elif quote["current"] == lowest:
            same_price = money_cents(price.get("current")) == quote["current"]
            quote["low_status"] = "新史低" if same_price and price.get("new_lowest") == 1 else "平史低"
        else:
            quote["low_status"] = "未达史低"
    return quote


class SteamPriceClient:
    def __init__(self, config, store, control: TaskControl, log) -> None:
        self._config, self._store, self._control, self._log = config, store, control, log
        self._session = requests.Session()
        self._session.headers.update({"User-Agent": "PushToTelegram/1.0 (personal price tracker)"})
        self._history_session = requests.Session()
        self._history_session.headers.update(self._session.headers)
        self._history_login_ready: bool | None = None
        self._last_finished: dict[str, float] = {}
        self._request_locks = {"steam": Lock(), "heybox": Lock()}
        self._owner_thread = get_ident()
        self._request_records = SimpleQueue()
        self._executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="steam-history")

    def close(self) -> None:
        self._executor.shutdown(wait=True, cancel_futures=True)
        self._flush_request_records()
        self._session.close()
        self._history_session.close()

    def _record_request(self) -> None:
        # SQLite belongs to the service thread; workers only enqueue timestamps.
        if get_ident() == self._owner_thread:
            self._store.record_request()
        else:
            self._request_records.put(time.time())

    def _flush_request_records(self) -> None:
        while not self._request_records.empty():
            self._store.record_request(self._request_records.get_nowait())

    def _get(self, url: str, params: dict, *, referer: str | None = None) -> dict:
        platform = "heybox" if urlparse(url).hostname == "api.xiaoheihe.cn" else "steam"
        with self._request_locks[platform]:
            return self._get_serial(url, params, referer=referer, platform=platform)

    def _get_serial(self, url: str, params: dict, *, referer: str | None, platform: str) -> dict:
        source = "小黑盒" if platform == "heybox" else "Steam"
        self._control.raise_if_cancelled()
        last_finished = self._last_finished.get(platform)
        if last_finished is not None:
            minimum = max(0.0, self._config.steam_request_interval_seconds_min)
            maximum = max(minimum, self._config.steam_request_interval_seconds_max)
            interval = random.uniform(minimum, maximum)
            remaining = max(0.0, interval - (time.monotonic() - last_finished))
            if remaining:
                self._log(f"{source}：等待 {remaining:.1f} 秒后进行下一次请求。")
                self._control.wait(remaining)
        self._control.raise_if_cancelled()
        self._record_request()
        self._log(f"{source}：请求{'历史最低价' if platform == 'heybox' else '游戏信息'}。")
        try:
            session = self._history_session if platform == "heybox" else self._session
            response = session.get(
                url, params=params, timeout=(10, 20), allow_redirects=False,
                headers={"Referer": referer} if referer else {},
            )
            if response.status_code in (403, 429):
                raise SteamRateLimitError(f"{source}返回 HTTP {response.status_code}，停止本轮游戏请求。")
            response.raise_for_status()
            if response.is_redirect:
                raise SteamPriceError("价格接口发生重定向，本次不继续请求。")
            payload = response.json()
            if not isinstance(payload, dict):
                raise SteamPriceError("价格接口返回格式不正确。")
            return payload
        except (requests.RequestException, ValueError) as exc:
            raise SteamPriceError(f"价格查询失败：{type(exc).__name__}") from exc
        finally:
            self._last_finished[platform] = time.monotonic()
            self._record_request()

    def fetch_quote(self, appid: str, name_hint: str = "") -> tuple[dict, SteamPriceError | None]:
        """Overlap independent platforms when a searchable name is already known."""
        future = self._executor.submit(self.history_games, appid, name_hint) if name_hint else None
        try:
            try:
                quote = self.current_quote(appid)
            except TaskCancelled:
                raise
            except Exception:
                # A simultaneous history rate limit must still stop the round,
                # even when Steam itself fails before we consume the history.
                if future is not None:
                    try:
                        future.result()
                    except (SteamRateLimitError, TaskCancelled):
                        raise
                    except Exception:
                        pass
                raise
            self._control.raise_if_cancelled()
            try:
                games = future.result() if future else self.history_games(appid, quote["name"])
                # A stale/link name may miss; retry using the fresh official title.
                if not games and name_hint and name_hint != quote["name"]:
                    games = self.history_games(appid, quote["name"])
                return apply_history(quote, games), None
            except SteamPriceError as exc:
                return quote, exc
        finally:
            if future is not None:
                # Never leave a request running while advancing to the next game.
                future.cancel()
                if not future.cancelled():
                    try:
                        future.result()
                    except Exception:
                        pass  # The foreground error/cancellation takes precedence.
            self._flush_request_records()

    def resolve_appid(self, game_ref: str, cached: dict | None = None) -> str:
        if game_ref.isdigit():
            return game_ref
        if cached and cached.get("appid"):
            return str(cached["appid"])
        payload = self._get(
            "https://store.steampowered.com/api/storesearch/",
            {"term": game_ref, "cc": "cn", "l": "schinese"},
        )
        items = [g for g in payload.get("items", []) if g.get("id")]
        exact = [g for g in items if normalize_title(g.get("name", "")) == normalize_title(game_ref)]
        if len(exact) == 1:
            return str(exact[0]["id"])
        raise SteamPriceError("名称未能唯一匹配，请编辑目标，改用 Steam 商店链接或 AppID。")

    def current_quote(self, appid: str) -> dict:
        payload = self._get(
            "https://store.steampowered.com/api/appdetails",
            {"appids": appid, "cc": "cn", "l": "schinese"},
        )
        entry = payload.get(appid) or {}
        data = entry.get("data") or {}
        if not entry.get("success"):
            raise SteamPriceError("Steam 未返回游戏信息，可能已下架或国区不可用。")
        price = data.get("price_overview") or {}
        if data.get("is_free") and not price:
            price = {"initial": 0, "final": 0, "currency": "CNY", "discount_percent": 0}
        if price.get("currency") != "CNY" or not all(
            isinstance(price.get(k), int) and not isinstance(price.get(k), bool) and price[k] >= 0
            for k in ("initial", "final")
        ):
            raise SteamPriceError("暂未获取到国区人民币售价（可能未发售或无法单独购买）。")
        return {
            "appid": appid, "name": str(data.get("name") or appid),
            "regular": price["initial"], "current": price["final"], "currency": "CNY",
            "discount": int(price.get("discount_percent", 0)), "lowest": None,
            "low_status": "史低未知", "checked_at": int(time.time()),
        }

    def add_history(self, quote: dict) -> dict:
        return apply_history(quote, self.history_games(quote["appid"], quote["name"]))

    def _load_history_session(self) -> bool:
        try:
            cookies = read_browser_login_cookies(
                "xiaoheihe.cn", HEYBOX_SEARCH_URL, "user_pkey", control=self._control,
            )
        except BrowserCookieReadError as exc:
            message = str(exc)
        else:
            if cookies is not None:
                self._history_session.cookies.update(cookies)
                return True
            message = "未读到小黑盒登录会话，请先在浏览器登录。"

        self._log(f"小黑盒：{message} 本轮只更新 Steam 现价。")
        return False

    def history_games(self, appid: str, name: str) -> list[dict]:
        self._control.raise_if_cancelled()
        if self._history_login_ready is None:
            self._history_login_ready = self._load_history_session()
        if not self._history_login_ready:
            return []

        queries = [name]
        # Steam may append an English alias, e.g. 大富翁10 (RichMan 10).
        short_title = re.sub(r"\s*[(（][^()（）]*[)）]\s*", " ", name).strip()
        if short_title and short_title != name:
            queries.append(short_title)
        for query in queries:
            payload = self._get(
                HEYBOX_SEARCH_URL,
                {"os_type": "web", "version": "999.0.0", "q": query},
                referer="https://www.xiaoheihe.cn/",
            )
            status = payload.get("status")
            if status == "login":
                self._history_login_ready = False
                self._log("小黑盒：浏览器登录会话未通过校验，请重新登录。本轮只更新 Steam 现价。")
                return []
            if status != "ok":
                raise SteamPriceError("接口未返回有效价格数据。")
            result = payload.get("result") or {}
            games = result.get("games") or []
            if apply_history({"appid": appid, "current": 0}, games)["lowest"] is not None:
                return games
        return []
