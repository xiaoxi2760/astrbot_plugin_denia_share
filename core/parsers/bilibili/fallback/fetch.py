"""B站备用取流：网络层。

``streams.py`` 负责「从已有数据里挑流」（纯函数、可离线测），本模块负责
「把流取回来」。两者分开，测试不必碰网络。

本模块由项目作者维护，沿用 Apache-2.0 许可。网络请求使用 httpx，
代理与超时由调用方控制。
"""

from __future__ import annotations

import asyncio
import json
import re
from typing import Any, Dict, Optional, Tuple

import httpx

from ....base_parser import BaseParser
from ....budget import check_download_deadline
from ..headers import bili_headers

from .streams import PLAYURL_API, StreamPair, pick_single_file, pick_streams
from .wbi import WbiKeyProvider, sign_params

__all__ = [
    "PLAYURL_FALLBACK_API",
    "BiliApiError",
    "build_playurl_params",
    "fetch_streams",
    "fetch_single_file",
    "fetch_web_playinfo",
    "request_bili_json",
]

PLAYURL_FALLBACK_API = "https://api.bilibili.com/x/player/playurl"

#: 明确表示稿件不可看或无权限的业务错误码：遇到它们时不再无意义重打兜底接口。
_TERMINAL_BILI_CODES = frozenset({-404, -403, -10403, 62002, 62004, 62012})

_PLAYINFO_RE = re.compile(r"window\.__playinfo__\s*=\s*(\{.*?\})\s*</script>", re.S)


class BiliApiError(RuntimeError):
    """带 B 站接口错误码的运行时异常（保留与 RuntimeError 的兼容）。"""

    def __init__(self, message: str, *, code: Any = None) -> None:
        super().__init__(message)
        self.code = code

#: DASH 形态。fnval=4048 让接口同时给音视频分离流。
_FNVAL_DASH = 4048

#: 单文件形态。fnval=1 只给 durl（音视频合并好的完整文件），用于本机没有
#: ffmpeg 时的降级路径 —— DASH 分离流没有 ffmpeg 合并不了。
_FNVAL_DURL = 1


def build_playurl_params(
    bvid: str,
    cid: int,
    *,
    qn: int = 120,
    fnval: int = _FNVAL_DASH,
    platform: str = "pc",
) -> Dict[str, Any]:
    """playurl 的查询参数。

    注意 **只支持 bvid** —— 2026-10-06 实测 ``aid`` 参数已返回 ``-400``，
    新旧 av 号都不行，所以这里没有 aid 分支。

    ``fnval`` 决定返回形态：``4048`` 给音视频分离的 DASH（主力），
    ``1`` 给音视频一体的 durl 单文件（缺 ffmpeg 时的降级路径或匿名 720P 升档）。
    """
    return {
        "bvid": bvid,
        "cid": cid,
        "qn": qn or 120,
        "fnver": 0,
        "fnval": fnval,
        "fourk": 1,
        "otype": "json",
        "platform": platform or "pc",
        "high_quality": 1,
    }


def _merge_request_headers(
    headers: Optional[Dict[str, str]],
    cookie_header: str = "",
) -> Dict[str, str]:
    existing = next((v for k, v in (headers or {}).items() if k.lower() == "cookie"), "")
    return bili_headers(cookie=cookie_header or existing, extra=headers)


def _has_any_stream(data: Dict[str, Any]) -> bool:
    dash = data.get("dash")
    if isinstance(dash, dict) and (dash.get("video") or dash.get("audio")):
        return True
    if data.get("durl") or data.get("durls"):
        return True
    return False


async def fetch_web_playinfo(
    client_factory,
    bvid: str,
    *,
    headers: Optional[Dict[str, str]] = None,
    cookie_header: str = "",
) -> Dict[str, Any]:
    """从视频网页 SSR 的 ``window.__playinfo__`` 提取兜底播放数据；失败返回空字典。"""
    if not bvid:
        return {}
    request_headers = _merge_request_headers(headers, cookie_header)
    request_headers["Accept"] = "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8"
    try:
        check_download_deadline()
        async with client_factory() as client:
            response = await client.get(
                f"https://www.bilibili.com/video/{bvid}/",
                headers=request_headers,
            )
            if getattr(response, "status_code", 0) != 200:
                return {}
            html = response.text
    except Exception:
        return {}
    match = _PLAYINFO_RE.search(html or "")
    if not match:
        return {}
    try:
        payload = json.loads(match.group(1))
    except (TypeError, ValueError):
        return {}
    if not isinstance(payload, dict):
        return {}
    if payload.get("code") not in (None, 0):
        return {}
    data = payload.get("data")
    return data if isinstance(data, dict) else {}


async def fetch_streams(
    client_factory,
    bvid: str,
    cid: int,
    *,
    headers: Optional[Dict[str, str]] = None,
    cookie_header: str = "",
    codec_preference: str = "",
    max_qn: int = 0,
    key_provider: Optional[WbiKeyProvider] = None,
) -> Tuple[Optional[StreamPair], Optional[StreamPair], Dict[str, Any]]:
    """取一条视频的音视频流地址。

    :returns: ``(video, audio, raw_data)``。``video`` / ``audio`` 是
        ``(主地址, 备用地址列表)``；``raw_data`` 是 playurl 的原始 ``data``，
        供上层判断可访问性（会员专享 / 试看片段 / v_voucher）时使用。
    """
    data: Dict[str, Any] = {}
    primary_error: Optional[Exception] = None
    try:
        data = await _request_playurl(
            client_factory,
            build_playurl_params(bvid, cid),
            headers=headers,
            cookie_header=cookie_header,
            key_provider=key_provider,
        )
    except Exception as error:
        primary_error = error
        if getattr(error, "code", None) in _TERMINAL_BILI_CODES:
            raise

    video, audio = pick_streams(
        data.get("dash") or {}, codec_preference=codec_preference, max_qn=max_qn
    )
    if video is None and bvid:
        web_data = await fetch_web_playinfo(
            client_factory, bvid, headers=headers, cookie_header=cookie_header
        )
        if web_data:
            web_video, web_audio = pick_streams(
                web_data.get("dash") or {}, codec_preference=codec_preference, max_qn=max_qn
            )
            if web_video is not None:
                return web_video, web_audio, web_data

    if primary_error is not None:
        raise primary_error
    return video, audio, data


async def request_bili_json(client_factory, url, *, params, headers):
    """Retry one transient network or upstream failure on a public API request."""
    for attempt in range(2):
        check_download_deadline()
        try:
            async with client_factory() as client:
                response = await client.get(url, params=params, headers=headers)
                response.raise_for_status()
                payload = response.json()
        except httpx.TransportError as error:
            if attempt or BaseParser._permanent_network_error(error):
                raise
        except httpx.HTTPStatusError as error:
            if attempt or error.response.status_code not in {408, 500, 502, 503, 504}:
                raise
        else:
            if not isinstance(payload, dict):
                return {}
            if attempt or payload.get("code") != -504:
                return payload
        await asyncio.sleep(0.4)


async def _request_playurl(
    client_factory,
    params: Dict[str, Any],
    *,
    headers: Optional[Dict[str, str]] = None,
    cookie_header: str = "",
    key_provider: Optional[WbiKeyProvider] = None,
) -> Dict[str, Any]:
    """发一次 playurl 请求并返回 ``data``。DASH 与单文件两条路径共用。

    Cookie 要**贯穿三处**，不只是 playurl：
      1. nav（取 WBI key）—— 未登录时 nav 照样返回 key，但登录态下更稳
      2. playurl —— 这个决定清晰度（实测未登录只给到 32 档，登录能给 112）
      3. view（在 parser.parse_video 里）—— 决定标题/统计/分P
    只在 playurl 上带 cookie 而漏掉前两处，效果就是「用户扫码登录了，
    备用模式下却还是匿名解析」—— 见 parser.update_cookie 的说明。
    """
    provider = key_provider or WbiKeyProvider(client_factory)
    request_headers = _merge_request_headers(headers, cookie_header)

    # 拿不到 key 就**不签名照发**，不抛异常：实测该端点不校验签名。
    key = await provider.get(request_headers)
    signed_params = sign_params(params, key) if key else dict(params)

    payload = await request_bili_json(
        client_factory, PLAYURL_API, params=signed_params, headers=request_headers
    )
    code = (payload or {}).get("code")
    data = (payload or {}).get("data") or {}
    need_fallback_api = code in {-352, -412} or (
        code == 0 and bool(data.get("v_voucher")) and not _has_any_stream(data)
    )
    if need_fallback_api:
        try:
            fb_payload = await request_bili_json(
                client_factory,
                PLAYURL_FALLBACK_API,
                params=dict(params),
                headers=request_headers,
            )
            fb_code = (fb_payload or {}).get("code")
            fb_data = (fb_payload or {}).get("data") or {}
            if fb_code == 0 and (_has_any_stream(fb_data) or not data.get("v_voucher")):
                payload = fb_payload
                code = fb_code
                data = fb_data
        except Exception:
            pass

    if code != 0:
        if code in {-352, -412}:
            raise BiliApiError(
                f"B站暂时限制取流（{code}），请稍后重试或打开原视频",
                code=code,
            )
        raise BiliApiError(
            f"B站 playurl 返回 code={code}: {(payload or {}).get('message')}",
            code=code,
        )

    return data if isinstance(data, dict) else {}


async def fetch_single_file(
    client_factory,
    bvid: str,
    cid: int,
    *,
    headers: Optional[Dict[str, str]] = None,
    cookie_header: str = "",
    key_provider: Optional[WbiKeyProvider] = None,
) -> Tuple[Optional[StreamPair], Dict[str, Any]]:
    """取**单个完整**的音视频一体文件（durl 形态）。

    优先尝试 ``platform="pc"``（避免 html5 返回 ``v_voucher`` 风控占位），
    拿不到再回退 ``platform="html5"`` 试一次。
    """
    last_error: Optional[Exception] = None
    last_data: Dict[str, Any] = {}
    for platform in ("pc", "html5"):
        try:
            data = await _request_playurl(
                client_factory,
                build_playurl_params(bvid, cid, fnval=_FNVAL_DURL, platform=platform),
                headers=headers,
                cookie_header=cookie_header,
                key_provider=key_provider,
            )
        except Exception as error:
            last_error = error
            if getattr(error, "code", None) in _TERMINAL_BILI_CODES:
                raise
            continue
        last_data = data
        pair = pick_single_file(data)
        if pair is not None:
            return pair, data
    if not last_data and last_error is not None:
        raise last_error
    return None, last_data
