from __future__ import annotations

from http.cookiejar import CookieJar
from pathlib import Path

import browser_cookie3
from requests import Request
from requests.cookies import RequestsCookieJar, get_cookie_header
from shadowcopy.exceptions import RequiresAdminError

from task_control import TaskControl


class BrowserCookieReadError(RuntimeError):
    pass


def read_browser_login_cookies(
    domain: str, endpoint: str, login_cookie: str, *, control: TaskControl | None = None,
) -> RequestsCookieJar | None:
    control = control or TaskControl()
    request = Request("GET", endpoint).prepare()
    cent_error = ""
    for loader, options in _browser_cookie_sources():
        control.raise_if_cancelled()
        try:
            browser_jar = loader(domain_name=domain, **options)
        except RequiresAdminError:
            control.raise_if_cancelled()
            if options:
                cent_error = "百分浏览器的 Cookie 数据库当前被占用，请完全退出浏览器（含后台）后再试。"
            continue
        except Exception:
            control.raise_if_cancelled()
            if options and not cent_error:
                cent_error = "无法读取百分浏览器的 Cookie，请确认浏览器已登录后再试。"
            continue

        control.raise_if_cancelled()
        jar = _site_cookies(browser_jar, domain)
        header = get_cookie_header(jar, request) or ""
        if any(part.strip().startswith(f"{login_cookie}=") for part in header.split(";")):
            return jar

    if cent_error:
        raise BrowserCookieReadError(cent_error)
    return None


def _site_cookies(browser_jar: CookieJar, domain: str) -> RequestsCookieJar:
    jar = RequestsCookieJar()
    for cookie in browser_jar:
        host = (cookie.domain or "").lstrip(".").lower()
        if (host == domain or host.endswith(f".{domain}")) and cookie.value and not cookie.is_expired():
            jar.set_cookie(cookie)
    return jar


def _browser_cookie_sources():
    for loader in (browser_cookie3.edge, browser_cookie3.chrome, browser_cookie3.brave):
        yield loader, {}

    user_data = Path.home() / "AppData" / "Local" / "CentBrowser" / "User Data"
    state = user_data / "Local State"
    if state.is_file():
        profiles = [user_data / "Default", *sorted(user_data.glob("Profile *"))]
        for profile in profiles:
            database = profile / "Network" / "Cookies"
            if database.is_file():
                yield browser_cookie3.chrome, {"cookie_file": str(database), "key_file": str(state)}
