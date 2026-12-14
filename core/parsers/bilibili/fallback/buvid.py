"""B站备用取流：匿名访客 ``buvid3`` / ``buvid4`` 获取与缓存。

仅在没有用户登录 Cookie 时按需向公开接口 ``/x/frontend/finger/spi`` 申请
一对访客标识，用于降低匿名解析触发 ``-352`` / ``-412`` 风控的概率。

- 纯 ``httpx`` 实现，沿用 Apache-2.0 许可，零 ``bilibili_api`` 依赖；
- **只服务匿名路径**：一旦拿到任何用户 Cookie 就原样透传，不发请求；
- **失败静默降级**：任何网络/解析异常一律返回空串，绝不阻塞主流程。
"""

from __future__ import annotations

import asyncio
import time
from typing import Dict, Optional

from ..headers import BILI_HEADERS

__all__ = ["SPI_API", "BUVID_TTL", "BuvidProvider", "merge_cookie_header"]

SPI_API = "https://api.bilibili.com/x/frontend/finger/spi"
BUVID_TTL = 6 * 3600


def merge_cookie_header(user_cookie: str, visitor_cookie: str) -> str:
    """用户已有 Cookie 时直接返回（绝不覆盖）；否则使用访客 ``buvid``。"""
    cleaned = str(user_cookie or "").strip()
    if cleaned:
        return cleaned
    return str(visitor_cookie or "").strip()


class BuvidProvider:
    """带并发锁与 TTL 缓存的访客 ``buvid3`` / ``buvid4`` 获取器。"""

    def __init__(self, client_factory, *, ttl_seconds: float = BUVID_TTL) -> None:
        self._client_factory = client_factory
        self._ttl_seconds = max(0.0, float(ttl_seconds))
        self._cached_cookie = ""
        self._expires_at = 0.0
        self._lock = asyncio.Lock()

    async def get(self, *, headers: Optional[Dict[str, str]] = None) -> str:
        """获取缓存的或新申请的访客 Cookie 串；失败返回空串。"""
        now = time.monotonic()
        if self._cached_cookie and now < self._expires_at:
            return self._cached_cookie

        async with self._lock:
            now = time.monotonic()
            if self._cached_cookie and now < self._expires_at:
                return self._cached_cookie
            cookie = await self._fetch_once(headers=headers)
            if cookie:
                self._cached_cookie = cookie
                self._expires_at = time.monotonic() + self._ttl_seconds
            return cookie

    async def _fetch_once(self, *, headers: Optional[Dict[str, str]] = None) -> str:
        req_headers = dict(headers or {})
        for key, value in BILI_HEADERS.items():
            req_headers.setdefault(key, value)
        try:
            async with self._client_factory() as client:
                response = await client.get(SPI_API, headers=req_headers)
                if getattr(response, "status_code", 0) != 200:
                    return ""
                payload = response.json()
        except Exception:
            return ""

        if not isinstance(payload, dict) or payload.get("code") != 0:
            return ""
        data = payload.get("data")
        if not isinstance(data, dict):
            return ""

        parts = []
        b3 = str(data.get("b_3") or "").strip()
        b4 = str(data.get("b_4") or "").strip()
        if b3:
            parts.append(f"buvid3={b3}")
        if b4:
            parts.append(f"buvid4={b4}")
        return "; ".join(parts)
