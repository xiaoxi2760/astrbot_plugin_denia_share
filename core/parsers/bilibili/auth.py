"""B站纯 HTTP 登录凭据校验与自动续期（零 bilibili_api 依赖）。"""

from __future__ import annotations

import binascii
import re
import time
from typing import Any, Callable, Mapping

from astrbot.api import logger

from .headers import bili_headers

__all__ = [
    "VALIDATE_INTERVAL",
    "COOKIE_INFO_URL",
    "CORRESPOND_URL_TEMPLATE",
    "COOKIE_REFRESH_URL",
    "CONFIRM_REFRESH_URL",
    "NAV_URL",
    "normalize_bili_cookies",
    "format_cookie_header",
    "check_cookie_nav",
    "maybe_refresh_cookie",
]

VALIDATE_INTERVAL = 600.0

NAV_URL = "https://api.bilibili.com/x/web-interface/nav"
COOKIE_INFO_URL = "https://passport.bilibili.com/x/passport-login/web/cookie/info"
CORRESPOND_URL_TEMPLATE = "https://www.bilibili.com/correspond/1/{correspond_path}"
COOKIE_REFRESH_URL = "https://passport.bilibili.com/x/passport-login/web/cookie/refresh"
CONFIRM_REFRESH_URL = "https://passport.bilibili.com/x/passport-login/web/confirm/refresh"

_CANONICAL_COOKIE_KEYS: dict[str, str] = {
    "sessdata": "SESSDATA",
    "bili_jct": "bili_jct",
    "buvid3": "buvid3",
    "buvid4": "buvid4",
    "dedeuserid": "DedeUserID",
    "ac_time_value": "ac_time_value",
}
_IGNORED_ALIAS_KEYS = frozenset({"proxy"})
_CORRESPOND_CSRF_RE = re.compile(r'<div\s+id=["\']1-name["\'][^>]*>([^<]+)</div>')

# B站 Web 端官方 Cookie 续期 RSA 公钥（X.509 PEM）
_BILI_REFRESH_RSA_PEM = (
    "-----BEGIN PUBLIC KEY-----\n"
    "MIGfMA0GCSqGSIb3DQEBAQUAA4GNADCBiQKBgQDLgd2OAkcGVtoE3ThUREbio0Eg\n"
    "Uc/prcajMKXvkCKFCWhJYJcLkcM2DKKcSeFpD/j6Boy538YXnR6VhcuUJOhH2x71\n"
    "nzPjfdTcqMz7djHum0qSZA0AyCBDABUqCrfNgCiJ00Ra7GmRj+YCK1NJEuewlb40\n"
    "JNrRuoEUXpabUzGB8QIDAQAB\n"
    "-----END PUBLIC KEY-----"
)


def normalize_bili_cookies(cookies: Mapping[str, Any]) -> dict[str, str]:
    """容错规范化 B 站核心 Cookie 键名大小写（如 ``sessdata`` → ``SESSDATA``）。"""
    normalized: dict[str, str] = {}
    for key, value in cookies.items():
        raw_key = str(key).strip()
        if not raw_key or raw_key.lower() in _IGNORED_ALIAS_KEYS:
            continue
        clean_key = _CANONICAL_COOKIE_KEYS.get(raw_key.lower(), raw_key)
        clean_val = "" if value is None else str(value).strip()
        if clean_key and clean_val:
            normalized[clean_key] = clean_val
    return normalized


def format_cookie_header(cookies: Mapping[str, Any]) -> str:
    """将 Cookie 字典拼为请求头字符串，丢弃空值与无关属性键。"""
    normalized = normalize_bili_cookies(cookies)
    return "; ".join(f"{k}={v}" for k, v in normalized.items() if v)


def _headers_for_cookie(cookie_header: str, base_headers: Mapping[str, str] | None = None) -> dict[str, str]:
    return bili_headers(cookie=cookie_header, extra=base_headers)


def _extract_set_cookies(response: Any) -> dict[str, str]:
    """从 httpx.Response 的 Set-Cookie 头提取 KV。"""
    headers_obj = getattr(response, "headers", None)
    raw_headers: list[str] = []
    if headers_obj is not None and hasattr(headers_obj, "get_list"):
        raw_headers = list(headers_obj.get_list("set-cookie"))
    elif headers_obj is not None and hasattr(headers_obj, "get"):
        val = headers_obj.get("set-cookie")
        if val:
            raw_headers = [val]
    extracted: dict[str, str] = {}
    for item in raw_headers:
        first = str(item).split(";", 1)[0].strip()
        if "=" in first:
            k, v = first.split("=", 1)
            if k.strip():
                extracted[k.strip()] = v.strip()
    return extracted


def _compute_correspond_path(timestamp_ms: int) -> str:
    from Crypto.Cipher import PKCS1_OAEP
    from Crypto.Hash import SHA256
    from Crypto.PublicKey import RSA

    key = RSA.importKey(_BILI_REFRESH_RSA_PEM)
    cipher = PKCS1_OAEP.new(key, SHA256)
    encrypted = cipher.encrypt(f"refresh_{timestamp_ms}".encode("utf-8"))
    return binascii.b2a_hex(encrypted).decode("ascii")


async def check_cookie_nav(
    client_factory,
    cookie_header: str,
    *,
    headers: Mapping[str, str] | None = None,
) -> bool:
    """请求 nav 接口判断当前 Cookie 是否已登录。网络/协议错误向上抛出以便调用方降级。"""
    if not cookie_header:
        return False
    req_headers = _headers_for_cookie(cookie_header, headers)
    if not req_headers.get("Cookie"):
        return False
    async with client_factory() as client:
        resp = await client.get(NAV_URL, headers=req_headers, follow_redirects=False)
        resp.raise_for_status()
        payload = resp.json()
    if not isinstance(payload, dict):
        return False
    if payload.get("code") != 0:
        return False
    data = payload.get("data")
    return bool(isinstance(data, dict) and data.get("isLogin"))


async def maybe_refresh_cookie(
    client_factory,
    cookies: Mapping[str, Any],
    *,
    headers: Mapping[str, str] | None = None,
    is_current: Callable[[], bool] | None = None,
) -> dict[str, str] | None:
    """检查并在需要时刷新 B 站 Web 端 Cookie；无需刷新或刷新失败时返回 ``None``。"""
    current = normalize_bili_cookies(cookies)
    sessdata = current.get("SESSDATA", "")
    bili_jct = current.get("bili_jct", "")
    ac_time_value = current.get("ac_time_value", "")

    def stale() -> bool:
        return is_current is not None and not is_current()

    if stale() or not (sessdata and bili_jct and ac_time_value):
        return None

    req_headers = _headers_for_cookie(format_cookie_header(current), headers)
    try:
        async with client_factory() as client:
            info_resp = await client.get(
                COOKIE_INFO_URL,
                params={"csrf": bili_jct},
                headers=req_headers,
                follow_redirects=False,
            )
            if stale():
                return None
            info_resp.raise_for_status()
            info_payload = info_resp.json()
            if not isinstance(info_payload, dict) or info_payload.get("code") != 0:
                return None
            info_data = info_payload.get("data") or {}
            if not isinstance(info_data, dict) or not info_data.get("refresh"):
                return None

            timestamp_ms = int(info_data.get("timestamp") or int(time.time() * 1000))
            correspond_path = _compute_correspond_path(timestamp_ms)

            corr_headers = dict(req_headers)
            corr_headers["Accept"] = "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8"
            corr_resp = await client.get(
                CORRESPOND_URL_TEMPLATE.format(correspond_path=correspond_path),
                headers=corr_headers,
                follow_redirects=False,
            )
            if stale():
                return None
            corr_resp.raise_for_status()
            match = _CORRESPOND_CSRF_RE.search(corr_resp.text or "")
            if not match:
                raise ValueError("correspond 页面未返回 refresh_csrf")
            refresh_csrf = match.group(1).strip()

            refresh_resp = await client.post(
                COOKIE_REFRESH_URL,
                data={
                    "csrf": bili_jct,
                    "refresh_csrf": refresh_csrf,
                    "source": "main_web",
                    "refresh_token": ac_time_value,
                },
                headers=req_headers,
                follow_redirects=False,
            )
            if stale():
                return None
            refresh_resp.raise_for_status()
            refresh_payload = refresh_resp.json()
            if not isinstance(refresh_payload, dict) or refresh_payload.get("code") != 0:
                raise RuntimeError(f"cookie/refresh 返回 code={refresh_payload.get('code') if isinstance(refresh_payload, dict) else '?'}")
            refresh_data = refresh_payload.get("data")
            new_refresh_token = refresh_data.get("refresh_token") if isinstance(refresh_data, dict) else None
            fresh_cookies = normalize_bili_cookies(_extract_set_cookies(refresh_resp))
            if (
                not isinstance(new_refresh_token, str)
                or not new_refresh_token.strip()
                or any(c in new_refresh_token for c in ";\r\n")
                or not fresh_cookies.get("SESSDATA")
                or not fresh_cookies.get("bili_jct")
            ):
                return None

            updated = {**current, **fresh_cookies, "ac_time_value": new_refresh_token.strip()}
            new_jct = fresh_cookies["bili_jct"]
            confirm_headers = _headers_for_cookie(format_cookie_header(updated), headers)
            confirm_resp = await client.post(
                CONFIRM_REFRESH_URL,
                data={
                    "csrf": new_jct,
                    "refresh_token": ac_time_value,
                },
                headers=confirm_headers,
                follow_redirects=False,
            )
            if stale():
                return None
            confirm_resp.raise_for_status()
            confirm_payload = confirm_resp.json()
            if (
                not isinstance(confirm_payload, dict)
                or type(confirm_payload.get("code")) is not int
                or confirm_payload["code"] != 0
            ):
                logger.warning("B站未确认凭证续期，保留本地已有凭证")
                return None
            return normalize_bili_cookies(updated)
    except Exception as exc:
        # 异常可能包含请求参数，不能输出 csrf/refresh_token。
        logger.warning(f"B站凭证续期未完成，保留本地已有凭证 ({type(exc).__name__})")
        return None
