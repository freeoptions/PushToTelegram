from __future__ import annotations

import random
import re
import time
import unicodedata
from decimal import Decimal, InvalidOperation
from urllib.parse import unquote, urlparse

import requests

from task_control import TaskControl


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
        self._last_finished: float | None = None

    def close(self) -> None:
        self._session.close()

    def _get(self, url: str, params: dict, *, referer: str | None = None) -> dict:
        self._control.raise_if_cancelled()
        if self._last_finished is not None:
            minimum = max(0.0, self._config.steam_request_interval_seconds_min)
            maximum = max(minimum, self._config.steam_request_interval_seconds_max)
            interval = random.uniform(minimum, maximum)
            remaining = max(0.0, interval - (time.monotonic() - self._last_finished))
            if remaining:
                self._log(f"Steam：等待 {remaining:.1f} 秒后进行下一次请求。")
                self._control.wait(remaining)
        self._control.raise_if_cancelled()
        self._store.record_request()
        try:
            response = self._session.get(
                url, params=params, timeout=(10, 20), allow_redirects=False,
                headers={"Referer": referer} if referer else {},
            )
            if response.status_code in (403, 429):
                raise SteamRateLimitError(f"价格服务返回 HTTP {response.status_code}，停止本轮游戏请求。")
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
            self._last_finished = time.monotonic()
            self._store.record_request()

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
        queries = [quote["name"]]
        # Steam may append an English alias, e.g. 大富翁10 (RichMan 10).
        short_title = re.sub(r"\s*[(（][^()（）]*[)）]\s*", " ", quote["name"]).strip()
        if short_title and short_title != quote["name"]:
            queries.append(short_title)
        for query in queries:
            payload = self._get(
                "https://api.xiaoheihe.cn/game/search/",
                {"os_type": "web", "version": "999.0.0", "q": query},
                referer="https://www.xiaoheihe.cn/",
            )
            if payload.get("status") != "ok":
                raise SteamPriceError("小黑盒暂未返回有效价格数据。")
            result = payload.get("result") or {}
            apply_history(quote, result.get("games") or [])
            if quote["lowest"] is not None:
                break
        return quote
