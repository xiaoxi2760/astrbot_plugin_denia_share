"""B站专用请求头常量与构造辅助函数（无第三方库依赖）。

将接口请求头（可携带 Cookie）与媒体下载/探测请求头（绝不携带 Cookie）分开，
避免将 SESSDATA 等凭据泄露到第三方或边缘 CDN 节点，同时确保附带标准桌面
Chrome UA 与 B 站 Referer/Origin 以避免 CDN 403 Forbidden。
"""

from __future__ import annotations

from typing import Mapping

__all__ = [
    "BILI_USER_AGENT",
    "BILI_REFERER",
    "BILI_ORIGIN",
    "BILI_HEADERS",
    "BILI_MEDIA_HEADERS",
    "bili_headers",
    "request_cookie_header",
]

BILI_USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/131.0.0.0 Safari/537.36"
)
BILI_REFERER = "https://www.bilibili.com/"
BILI_ORIGIN = "https://www.bilibili.com"

BILI_HEADERS: dict[str, str] = {
    "User-Agent": BILI_USER_AGENT,
    "Referer": BILI_REFERER,
    "Origin": BILI_ORIGIN,
    "Accept": "application/json, text/plain, */*",
    "Accept-Language": "zh-CN,zh;q=0.9",
}

BILI_MEDIA_HEADERS: dict[str, str] = {
    "User-Agent": BILI_USER_AGENT,
    "Referer": BILI_REFERER,
    "Origin": BILI_ORIGIN,
}


def request_cookie_header(cookie: str) -> str:
    """ac_time_value 是本地续期凭据，不属于普通 HTTP Cookie 请求头。"""
    pairs: list[str] = []
    for part in str(cookie or "").split(";"):
        key, sep, value = part.strip().partition("=")
        if sep and key.strip().lower() != "ac_time_value" and not any(c in part for c in "\r\n"):
            pairs.append(f"{key.strip()}={value.strip()}")
    return "; ".join(pairs)


def bili_headers(
    cookie: str = "",
    extra: Mapping[str, str] | None = None,
) -> dict[str, str]:
    """构造一份 B 站接口请求头，仅在 cookie 非空时附加 Cookie 头。"""
    headers = dict(BILI_HEADERS)
    if extra:
        headers.update({str(k): str(v) for k, v in extra.items() if str(k).lower() != "cookie"})
    clean_cookie = request_cookie_header(cookie)
    if clean_cookie:
        headers["Cookie"] = clean_cookie
    else:
        headers.pop("Cookie", None)
    return headers
