from __future__ import annotations

import hashlib
import time
import urllib.parse
from dataclasses import dataclass
from http.cookies import SimpleCookie

import requests
from requests.cookies import get_cookie_header

from browser_cookies import BrowserCookieReadError, read_browser_login_cookies
from task_control import TaskControl


MIXIN_KEY_ENC_TAB = [
    46, 47, 18, 2, 53, 8, 23, 32, 15, 50, 10, 31, 58, 3, 45, 35, 27, 43, 5, 49,
    33, 9, 42, 19, 29, 28, 14, 39, 12, 38, 41, 13, 37, 48, 7, 16, 24, 55, 40, 61,
    26, 17, 0, 1, 60, 51, 30, 4, 22, 25, 54, 21, 56, 59, 6, 63, 57, 62, 11, 36,
    20, 34, 44, 52,
]

DEFAULT_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/136.0.0.0 Safari/537.36"
    ),
    "Referer": "https://www.bilibili.com/",
    "Origin": "https://www.bilibili.com",
    "Accept": "application/json, text/plain, */*",
    "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
}

MAX_SYNC_PAGES = 10
BILI_NAV_URL = "https://api.bilibili.com/x/web-interface/nav"


class BiliClientError(RuntimeError):
    pass


class BiliRiskControlError(BiliClientError):
    pass


class BiliLoginRequiredError(BiliClientError):
    pass


@dataclass(slots=True)
class VideoItem:
    uid: str
    up_name: str
    bvid: str
    title: str
    video_url: str
    published_at: int

    @property
    def publish_text(self) -> str:
        return time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(self.published_at))


class BiliClient:
    def __init__(self, cookie: str = "", use_browser_cookie: bool = True, timeout: int = 20, *, control: TaskControl | None = None) -> None:
        self._control = control or TaskControl()
        self._control.raise_if_cancelled()
        if use_browser_cookie:
            try:
                cookie = export_browser_cookie_header(control=self._control)
            except BrowserCookieReadError as exc:
                raise BiliLoginRequiredError(str(exc)) from exc
            if not cookie:
                raise BiliLoginRequiredError("未从浏览器读取到 B 站登录 Cookie，请先在浏览器登录 B 站。")

        self._session = requests.Session()
        # B 站本身不需要代理，本机代理不稳定时会导致 SSL EOF 等连接中断。
        self._session.trust_env = False
        self._session.proxies.clear()
        self._session.headers.update(DEFAULT_HEADERS)
        self._timeout = timeout
        self._wbi_keys: tuple[str, str] | None = None
        self._wbi_key_at = 0.0

        try:
            self._load_cookie_string(cookie)
            self._bootstrap_cookies()
            # The first signing request already needs this response. Verify login in
            # the same session and cache the keys before starting any UP checks.
            self._get_wbi_keys()
        except Exception:
            self._session.close()
            raise

    def fetch_recent_videos(self, uid: str, count: int = 10) -> list[VideoItem]:
        uid = uid.strip()
        if not uid.isdigit():
            raise BiliClientError(f"UID 不合法：{uid}")

        videos, _total_count = self._fetch_video_page(
            uid,
            page=1,
            page_size=max(1, min(count, 30)),
        )
        return videos

    def fetch_videos_since(
        self,
        uid: str,
        since_timestamp: int | None,
        *,
        stop_bvids: set[str] | None = None,
        page_delay: float = 0.0,
    ) -> tuple[list[VideoItem], bool]:
        """Fetch videos newer than a checkpoint, walking pages until the boundary."""
        uid = uid.strip()
        if not uid.isdigit():
            raise BiliClientError(f"UID 不合法：{uid}")

        page = 1
        page_size = 30
        videos: list[VideoItem] = []
        seen_page_signatures: set[tuple[str, ...]] = set()
        known_bvids = stop_bvids or set()
        scan_complete = False

        for _page_index in range(MAX_SYNC_PAGES):
            self._control.raise_if_cancelled()
            page_videos, total_count = self._fetch_video_page(
                uid,
                page=page,
                page_size=page_size,
            )
            if not page_videos:
                scan_complete = True
                break

            page_signature = tuple(video.bvid for video in page_videos)
            if page_signature in seen_page_signatures:
                break
            seen_page_signatures.add(page_signature)

            boundary_reached = False
            for video in page_videos:
                if video.bvid in known_bvids:
                    boundary_reached = True
                    break
                if since_timestamp is not None and video.published_at < since_timestamp:
                    boundary_reached = True
                    break
                videos.append(video)

            if boundary_reached:
                scan_complete = True
                break

            reached_last_page = len(page_videos) < page_size
            if total_count > 0 and page * page_size >= total_count:
                reached_last_page = True
            if reached_last_page:
                scan_complete = True
                break

            page += 1
            if page_delay > 0:
                self._control.wait(page_delay)

        return videos, scan_complete

    def _fetch_video_page(
        self,
        uid: str,
        *,
        page: int,
        page_size: int,
    ) -> tuple[list[VideoItem], int]:
        params = {
            "mid": uid,
            "pn": str(max(1, page)),
            "ps": str(max(1, min(page_size, 30))),
            "order": "pubdate",
            "tid": "0",
            "platform": "web",
            "web_location": "1550101",
            "order_avoided": "true",
        }
        signed_params = self._sign_wbi(params)
        response = self._get(
            "https://api.bilibili.com/x/space/wbi/arc/search",
            params=signed_params,
            timeout=self._timeout,
        )
        response.raise_for_status()
        payload = response.json()
        code = int(payload.get("code", -1))
        if code != 0:
            message = self._friendly_error(code, str(payload.get("message", "未知错误")))
            if code in (-352, -412):
                raise BiliRiskControlError(message)
            if code == -101:
                raise BiliLoginRequiredError(message)
            raise BiliClientError(message)

        data = payload.get("data") or {}
        page_info = data.get("page") or {}
        total_count = int(page_info.get("count", 0) or 0)
        vlist = ((data.get("list") or {}).get("vlist")) or []
        videos: list[VideoItem] = []
        for item in vlist:
            bvid = str(item.get("bvid", "")).strip()
            if not bvid:
                continue
            up_name = str(item.get("author", "")).strip() or str(item.get("name", "")).strip() or uid
            videos.append(
                VideoItem(
                    uid=uid,
                    up_name=up_name,
                    bvid=bvid,
                    title=str(item.get("title", "")).strip() or bvid,
                    video_url=f"https://www.bilibili.com/video/{bvid}",
                    published_at=int(item.get("created", 0) or 0),
                )
            )
        return videos, total_count

    def _sign_wbi(self, params: dict[str, str]) -> dict[str, str]:
        img_key, sub_key = self._get_wbi_keys()
        mixin_key = self._get_mixin_key(img_key + sub_key)
        signed_params = {key: str(value) for key, value in params.items()}
        signed_params["wts"] = str(int(time.time()))
        sorted_params = {
            key: "".join(ch for ch in value if ch not in "!'()*")
            for key, value in sorted(signed_params.items(), key=lambda item: item[0])
        }
        query = "&".join(
            f"{urllib.parse.quote(key, safe='')}={urllib.parse.quote(value, safe='')}"
            for key, value in sorted_params.items()
        )
        sorted_params["w_rid"] = hashlib.md5(f"{query}{mixin_key}".encode("utf-8")).hexdigest()
        return sorted_params

    def _bootstrap_cookies(self) -> None:
        try:
            self._get_with_retry("https://www.bilibili.com/", retry_count=1)
        except requests.RequestException:
            pass

        try:
            self._ensure_cookie("buvid3", self._fetch_buvid3())
        except (requests.RequestException, ValueError):
            pass

        try:
            spi_response = self._get_with_retry(
                "https://api.bilibili.com/x/frontend/finger/spi",
                retry_count=1,
            )
            spi_response.raise_for_status()
            spi_payload = spi_response.json()
        except (requests.RequestException, ValueError):
            return

        if int(spi_payload.get("code", -1)) == 0:
            spi_data = spi_payload.get("data") or {}
            self._ensure_cookie("buvid3", str(spi_data.get("b_3", "")).strip())
            self._ensure_cookie("buvid4", str(spi_data.get("b_4", "")).strip())

    def _fetch_buvid3(self) -> str:
        response = self._get_with_retry(
            "https://api.bilibili.com/x/web-frontend/getbuvid",
            retry_count=1,
            retry_delay=5.0,
        )
        response.raise_for_status()
        payload = response.json()
        if int(payload.get("code", -1)) != 0:
            return ""
        return str((payload.get("data") or {}).get("buvid", "")).strip()

    def _get_with_retry(
        self,
        url: str,
        *,
        params: dict[str, str] | None = None,
        retry_count: int = 1,
        retry_delay: float = 5.0,
    ) -> requests.Response:
        for attempt in range(retry_count + 1):
            try:
                return self._get(url, params=params, timeout=self._timeout)
            except requests.RequestException:
                if attempt >= retry_count:
                    raise
                self._control.wait(retry_delay)

        raise BiliClientError("B 站请求重试失败")

    def _get(self, url: str, **kwargs) -> requests.Response:
        self._control.raise_if_cancelled()
        try:
            response = self._session.get(url, **kwargs)
        finally:
            self._control.raise_if_cancelled()
        # HTTP 412 can return an HTML block page before any JSON API code.
        # Raise outside requests' exception hierarchy so bootstrap/retry paths
        # cannot swallow the block or issue another request in this round.
        if response.status_code == 412:
            raise BiliRiskControlError(
                "B站触发 HTTP 412 风控：服务器拒绝了本次请求。请暂停抓取，稍后再试；"
                "可先在浏览器确认登录及验证状态，再重新读取 Cookie。"
            )
        return response

    def _ensure_cookie(self, name: str, value: str) -> None:
        if value:
            self._session.cookies.set(name, value, domain=".bilibili.com")

    def _load_cookie_string(self, cookie_header: str) -> None:
        cookie = SimpleCookie()
        cookie.load(cookie_header.strip())
        login_cookie = cookie.get("SESSDATA")
        if login_cookie is None or not login_cookie.value.strip():
            raise BiliLoginRequiredError("Cookie 缺少有效的 B 站登录凭据，请重新读取或填写登录 Cookie。")
        for name, morsel in cookie.items():
            self._session.cookies.set(
                name,
                morsel.value,
                domain=".bilibili.com",
                path="/",
            )

    def _get_wbi_keys(self) -> tuple[str, str]:
        if self._wbi_keys and (time.time() - self._wbi_key_at) < 3600:
            return self._wbi_keys

        response = self._get(
            BILI_NAV_URL,
            timeout=self._timeout,
        )
        response.raise_for_status()
        payload = response.json()
        code = int(payload.get("code", -1))
        if code in (-352, -412):
            raise BiliRiskControlError(self._friendly_error(code, str(payload.get("message", "未知错误"))))
        data = payload.get("data")
        if code == -101 or (code == 0 and (not isinstance(data, dict) or data.get("isLogin") is not True)):
            raise BiliLoginRequiredError("B 站未确认登录，请在浏览器重新登录后再抓取。")
        if code != 0:
            raise BiliClientError("B 站登录校验失败，请稍后再试。")

        wbi_img = data.get("wbi_img") or {}
        img_url = str(wbi_img.get("img_url", "")).strip()
        sub_url = str(wbi_img.get("sub_url", "")).strip()
        if not img_url or not sub_url:
            raise BiliClientError("获取 WBI key 失败：返回内容不完整")

        img_key = img_url.rsplit("/", 1)[-1].split(".", 1)[0]
        sub_key = sub_url.rsplit("/", 1)[-1].split(".", 1)[0]
        self._wbi_keys = (img_key, sub_key)
        self._wbi_key_at = time.time()
        return self._wbi_keys

    @staticmethod
    def _get_mixin_key(raw: str) -> str:
        return "".join(raw[index] for index in MIXIN_KEY_ENC_TAB)[:32]

    @staticmethod
    def _friendly_error(code: int, message: str) -> str:
        lower_message = message.lower()
        if code in (-101, -400) or "账号未登录" in message or "请先登录" in message or "not login" in lower_message:
            return "B站 Cookie 已失效或登录状态无效，请重新读取浏览器 Cookie 后再试。"
        if code in (-352, -412):
            return f"B 站接口返回风控错误 {code}：{message}。建议重新导入浏览器 Cookie 后再试。"
        return f"B 站接口错误 {code}：{message}"


def export_browser_cookie_header(*, control: TaskControl | None = None) -> str:
    jar = read_browser_login_cookies("bilibili.com", BILI_NAV_URL, "SESSDATA", control=control)
    if jar is None:
        return ""
    request = requests.Request("GET", BILI_NAV_URL).prepare()
    return get_cookie_header(jar, request) or ""
