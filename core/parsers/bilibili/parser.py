# 本文件包含衍生自 astrbot_plugin_rika_share（MIT License）的代码，
# 上游项目：https://github.com/iris1598/astrbot_plugin_rika_share
# 本仓库对其做过修改；完整归属见项目根目录 README「许可与致谢」。

"""Bilibili 解析器（纯自建 httpx 实现，零 bilibili-api-python 依赖）

支持视频（BV/av/短链/分P）、动态、图文（opus）、直播、专栏、收藏夹及登录态续期。
"""

from __future__ import annotations

import asyncio
import json
import re
import time
from typing import Any, ClassVar

import httpx
from astrbot.api import logger
from msgspec import ValidationError, convert

from ...base_parser import (
    BaseParser,
    DownloadException,
    IgnoreException,
    ParseException,
    PlatformEnum,
    handle,
)
from ...budget import is_ignoring_duration_limit, is_ignoring_size_limit
from ...cookie_utils import ck2dict
from ...data import ImageContent, MediaContent, Platform, platform_of
from ...download import HARD_MAX_MEDIA_BYTES, validate_cached_media
from ...exception import DownloadTotalTimeout, MediaProcessException
from ...media_utils import ffmpeg_available, fmt_duration
from ...task import PathTask
from .access import (
    STATUS_BLOCKED,
    STATUS_FULL,
    analyze_play_access,
    expand_bili_short_link,
    video_dedup_identity,
)
from .auth import (
    VALIDATE_INTERVAL,
    check_cookie_nav,
    format_cookie_header,
    maybe_refresh_cookie,
    normalize_bili_cookies,
)
from .fallback.buvid import BuvidProvider, merge_cookie_header
from .fallback.fetch import (
    BiliApiError,
    fetch_single_file,
    fetch_streams,
    request_bili_json,
)
from .fallback.streams import quality_label, single_file_size_bytes, stream_meta
from .fallback.video import ResolvedPage, VideoInfo, fetch_video_info
from .fallback.wbi import WbiKeyProvider, sign_params
from .headers import BILI_HEADERS, BILI_MEDIA_HEADERS, bili_headers
from .live import LIVE_PATTERN, parse_live_room

_QUALITY_BY_NAME: dict[str, int] = {
    "360P": 16,
    "480P": 32,
    "720P": 64,
    "1080P": 80,
    "1080P+": 112,
    "4K": 120,
    "8K": 127,
}
_DEFAULT_QN = 80
_LABEL_TO_QN: dict[str, int] = {
    "360P": 16,
    "480P": 32,
    "720P": 64,
    "1080P": 80,
    "1080P+": 112,
    "1080P60": 116,
    "4K": 120,
    "HDR": 125,
    "杜比": 126,
    "8K": 127,
}

ONLINE_TOTAL_API = "https://api.bilibili.com/x/player/online/total"
AI_CONCLUSION_API = "https://api.bilibili.com/x/web-interface/view/conclusion/get"
DYNAMIC_DETAIL_API = "https://api.bilibili.com/x/polymer/web-dynamic/v1/detail"
OPUS_DETAIL_API = "https://api.bilibili.com/x/polymer/web-dynamic/v1/opus/detail"
ARTICLE_VIEWINFO_API = "https://api.bilibili.com/x/article/viewinfo"
FAVLIST_API = "https://api.bilibili.com/x/v3/fav/resource/list"

_OPUS_URL_RE = re.compile(r"bilibili\.com/opus/(?P<opus_id>\d+)")
_DURL_SAFE_BYTES_PER_SECOND = 700_000


class _UnusableOpus(ParseException):
    """接口响应成功，但图文内容缺失或结构无效。"""


def _effective_video_limit_bytes(maximum_mb: int) -> int:
    if is_ignoring_size_limit():
        return HARD_MAX_MEDIA_BYTES
    try:
        mb = int(maximum_mb or 0)
    except (TypeError, ValueError):
        mb = 0
    configured = mb * 1024 * 1024 if mb > 0 else 0
    if configured <= 0:
        return HARD_MAX_MEDIA_BYTES
    return min(configured, HARD_MAX_MEDIA_BYTES)


def _max_single_file_upgrade_bytes(pconfig, size_limit_bytes: int = -1) -> int:
    """结合体积上限与 durl 限速下载超时预算，计算 DASH 升级单文件 MP4 的安全字节上限。"""
    limit = (
        _effective_video_limit_bytes(getattr(pconfig, "VIDEO_SIZE_MAXIMUM_MB", 100))
        if size_limit_bytes < 0
        else size_limit_bytes
    )
    try:
        timeout_sec = float(getattr(pconfig, "DOWNLOAD_MEDIA_TIMEOUT_SECONDS", 120) or 120)
    except (TypeError, ValueError):
        timeout_sec = 120.0
    timeout_cap = int(max(10.0, timeout_sec) * _DURL_SAFE_BYTES_PER_SECOND)
    if limit > 0:
        return min(limit, timeout_cap)
    return timeout_cap


def _fmt_num(n: int) -> str:
    return f"{n / 10000:.1f}万" if n >= 10000 else str(n)


class BilibiliParser(BaseParser):
    platform: ClassVar[Platform] = platform_of(PlatformEnum.BILIBILI)

    # 清晰度档位 qn → 展示名。**这是「实际取到的档位」的映射**。
    _BILI_QN_LABELS = {
        16: "360P", 32: "480P", 64: "720P", 80: "1080P",
        112: "1080P+", 116: "1080P60", 120: "4K",
        125: "HDR", 126: "杜比", 127: "8K",
    }

    @staticmethod
    def _codec_order(codecs_enum: type, preference: str) -> list:
        """按配置项决定编码优先顺序（兼容测试契约与三档配置映射）。"""
        order = {
            "H.264 优先": ("AVC", "HEV", "AV1"),
            "H.265 优先": ("HEV", "AVC", "AV1"),
            "AV1 优先": ("AV1", "AVC", "HEV"),
        }.get(str(preference or "").strip(), ("AVC", "HEV", "AV1"))
        return [getattr(codecs_enum, name) for name in order]

    @staticmethod
    def _is_transient_api_error(error: Exception) -> bool:
        """判断 B站接口错误是否适合重试（-504 超时或网络层瞬时异常）。"""
        if isinstance(error, httpx.TransportError):
            return not BaseParser._permanent_network_error(error)
        if isinstance(error, (asyncio.TimeoutError, TimeoutError)):
            return True

        code = getattr(error, "code", None)
        if code is None:
            code = getattr(error, "retcode", None)
        try:
            if int(code) == -504:
                return True
        except (TypeError, ValueError):
            pass

        message = str(error).lower()
        return (
            "-504" in message
            or "服务调用超时" in message
            or "timeout" in message
            or "timed out" in message
        )

    async def _call_bili_api_with_retry(self, call, *, operation: str, retries: int = 2):
        """对 B站临时超时做少量退避重试，避免瞬时故障直接导致解析失败。"""
        for attempt in range(retries + 1):
            try:
                return await call()
            except Exception as error:
                if not self._is_transient_api_error(error) or attempt >= retries:
                    raise

                delay = 0.8 * (attempt + 1)
                logger.warning(
                    f"B站{operation}接口临时超时，{delay:.1f}秒后重试 "
                    f"({attempt + 1}/{retries})：{error}"
                )
                await asyncio.sleep(delay)

    def __init__(self, downloader, bili_ck: str | None = None, config_dir=None):
        super().__init__(downloader)
        self.headers = BILI_HEADERS.copy()
        self._bili_ck: str | None = bili_ck
        self._cookies_file = (config_dir / "bilibili_cookies.json") if config_dir else None
        self._cookie_dict: dict[str, str] | None = None
        self._validated_at: float = 0.0
        self._cookie_lock: asyncio.Lock | None = None
        self._cookie_epoch = 0
        self._cookie_file_allowed = True
        self._cookie_retired = False
        self._key_provider = WbiKeyProvider(lambda: self.new_client())
        self._buvid_provider = BuvidProvider(lambda: self.new_client())

    def _get_key_provider(self) -> WbiKeyProvider:
        provider = getattr(self, "_key_provider", None)
        if provider is None:
            provider = getattr(self, "_fallback_key_provider", None)
        if provider is None:
            provider = WbiKeyProvider(lambda: self.new_client())
            self._key_provider = provider
        return provider

    def _get_buvid_provider(self) -> BuvidProvider:
        provider = getattr(self, "_buvid_provider", None)
        if provider is None:
            provider = getattr(self, "_fallback_buvid_provider", None)
        if provider is None:
            provider = BuvidProvider(lambda: self.new_client())
            self._buvid_provider = provider
        return provider

    @staticmethod
    def _media_headers() -> dict[str, str]:
        """媒体下载与探测专用请求头：包含 Referer 与桌面 UA，绝不携带 Cookie。"""
        return BILI_MEDIA_HEADERS.copy()

    # ---------- 路由匹配 ----------

    @handle("b23.tv", r"b23\.tv/[0-9a-zA-Z._?%&+-=/#]+")
    @handle("bili2233", r"bili2233\.cn/[0-9a-zA-Z._?%&+-=/#]+")
    async def _parse_short_link(self, searched: re.Match[str]):
        url = f"https://{searched.group(0)}"
        return await self.parse_with_redirect(url)

    @handle("BV", r"^(?P<bvid>BV[0-9a-zA-Z]{10})(?:\s)?(?P<page_num>\d{1,3})?$")
    @handle("/BV", r"bilibili\.com(?:/zh-Hans)?(?:/video)?/(?P<bvid>BV[0-9A-Za-z]{10})(?:.*?(?:[?&]|&amp;)p=(?P<page_num>\d{1,3}))?")
    async def _parse_bv(self, searched: re.Match[str]):
        bvid = str(searched.group("bvid"))
        page_num = int(searched.group("page_num") or 1)
        return await self.parse_video(bvid=bvid, page_num=page_num)

    @handle("av", r"^av(?P<avid>\d{6,})(?:\s)?(?P<page_num>\d{1,3})?$")
    @handle("/av", r"bilibili\.com(?:/zh-Hans)?(?:/video)?/av(?P<avid>\d{6,})(?:.*?(?:[?&]|&amp;)p=(?P<page_num>\d{1,3}))?")
    async def _parse_av(self, searched: re.Match[str]):
        avid = int(searched.group("avid"))
        page_num = int(searched.group("page_num") or 1)
        return await self.parse_video(avid=avid, page_num=page_num)

    @classmethod
    def dedup_identity(cls, searched: re.Match[str]) -> str | None:
        return video_dedup_identity(searched)

    async def dedup_expand(self, keyword: str, searched: re.Match[str]):
        return await expand_bili_short_link(self, keyword, searched)

    @handle("/dynamic/", r"bilibili\.com/dynamic/(?P<dynamic_id>\d+)")
    @handle("t.bili", r"t\.bilibili\.com/(?P<dynamic_id>\d+)")
    async def _parse_dynamic(self, searched: re.Match[str]):
        dynamic_id = int(searched.group("dynamic_id"))
        return await self.parse_dynamic_or_opus(dynamic_id)

    @handle("/opus/", r"bilibili\.com/opus/(?P<dynamic_id>\d+)")
    async def _parse_opus(self, searched: re.Match[str]):
        opus_id = int(searched.group("dynamic_id"))
        return await self.parse_opus_by_id(opus_id)

    @handle("live.bili", LIVE_PATTERN)
    async def _parse_live(self, searched: re.Match[str]):
        room_id = int(searched.group("room_id"))
        return await self.parse_live(room_id)

    @handle("/favlist", r"favlist\?fid=(?P<fav_id>\d+)")
    async def _parse_favlist(self, searched: re.Match[str]):
        fav_id = int(searched.group("fav_id"))
        return await self.parse_favlist(fav_id)

    @handle("/read/", r"bilibili\.com/read/cv(?P<read_id>\d+)")
    async def _parse_read(self, searched: re.Match[str]):
        read_id = int(searched.group("read_id"))
        return await self.parse_article(read_id)

    # ---------- Cookie 与访客会话 ----------

    @staticmethod
    def _normalize_bili_cookies(cookies: dict[str, str]) -> dict[str, str]:
        """容错规范化 B 站核心 Cookie 键名大小写（如 ``sessdata`` → ``SESSDATA``）。"""
        return normalize_bili_cookies(cookies)

    def _save_cookie_dict(self, ck_dict: dict[str, str]) -> None:
        cookies_file = getattr(self, "_cookies_file", None)
        if cookies_file is None or not ck_dict:
            return
        try:
            cookies_file.parent.mkdir(parents=True, exist_ok=True)
            cookies_file.write_text(
                json.dumps(self._normalize_bili_cookies(ck_dict), ensure_ascii=False),
                encoding="utf-8",
            )
        except Exception as e:
            logger.error(f"保存 Cookie 失败: {e}")

    def _load_cookie_dict(self) -> dict[str, str] | None:
        cookies_file = getattr(self, "_cookies_file", None)
        if cookies_file is None or not cookies_file.exists():
            return None
        try:
            raw = json.loads(cookies_file.read_text(encoding="utf-8"))
            if isinstance(raw, dict):
                normalized = self._normalize_bili_cookies(raw)
                return normalized or None
        except Exception as e:
            logger.error(f"加载已保存的凭证失败: {e}")
        return None

    def _save_cookie_str(self, cookie_str: str) -> None:
        """将 cookie 字符串持久化保存，供下次启动时自动加载。"""
        cookies_file = getattr(self, "_cookies_file", None)
        if cookies_file is None:
            return
        try:
            ck_dict = self._normalize_bili_cookies(ck2dict(cookie_str))
            self._save_cookie_dict(ck_dict)
            logger.info("B站 Cookie 已持久化保存")
        except Exception as e:
            logger.error(f"保存 Cookie 失败: {e}")

    def update_cookie(self, cookie_str: str) -> None:
        """运行时更新 B站 Cookie，立即生效。"""
        if not cookie_str:
            return
        self._cookie_epoch = getattr(self, "_cookie_epoch", 0) + 1
        self._cookie_file_allowed = False
        self._bili_ck = cookie_str
        self._cookie_dict = None
        self._validated_at = 0.0
        self._save_cookie_str(cookie_str)
        logger.info("B站 Cookie 已更新，将在下次请求时重新初始化凭证")

    def clear_cookie(self) -> bool:
        """清除运行时与持久化的 Cookie。"""
        self._cookie_epoch = getattr(self, "_cookie_epoch", 0) + 1
        self._cookie_file_allowed = False
        self._bili_ck = None
        self._cookie_dict = None
        self._validated_at = 0.0
        cookies_file = getattr(self, "_cookies_file", None)
        if cookies_file is not None:
            try:
                cookies_file.unlink(missing_ok=True)
            except OSError:
                logger.warning("删除 B站 Cookie 文件失败", exc_info=True)
                return False
        logger.info("B站 Cookie 已清除")
        return True

    def retire_cookie(self, successor=None) -> None:
        """热重建后，旧解析器不能再发布等待中的续期结果。"""
        if isinstance(successor, BilibiliParser) and not getattr(self, "_cookie_retired", False):
            successor._bili_ck = self._bili_ck
            successor._cookie_dict = self._cookie_dict
            successor._validated_at = self._validated_at
            successor._cookie_file_allowed = getattr(self, "_cookie_file_allowed", True)
        self._cookie_retired = True
        self._cookie_epoch = getattr(self, "_cookie_epoch", 0) + 1
        self._bili_ck = None
        self._cookie_dict = None

    @property
    def has_cookie(self) -> bool:
        return bool(getattr(self, "_bili_ck", None) or getattr(self, "_cookie_dict", None))

    async def _resolve_user_cookie(self) -> str:
        """获取并按 TTL 校验/续期用户 Cookie（600 秒时间窗缓存，网络异常降级继续）。"""
        lock = getattr(self, "_cookie_lock", None)
        if lock is None:
            lock = asyncio.Lock()
            self._cookie_lock = lock

        async with lock:
            while not getattr(self, "_cookie_retired", False):
                result = await self._resolve_cookie_epoch(getattr(self, "_cookie_epoch", 0))
                if result is not None:
                    return result
            return ""

    async def _resolve_cookie_epoch(self, epoch: int) -> str | None:
        # None 表示本次响应已经过期；空字符串才表示本代没有已登录 Cookie。
        def is_current() -> bool:
            return epoch == getattr(self, "_cookie_epoch", 0)

        now = time.monotonic()
        cached_dict = getattr(self, "_cookie_dict", None)
        validated_at = getattr(self, "_validated_at", 0.0)
        if cached_dict and validated_at > 0 and (now - validated_at) < VALIDATE_INTERVAL:
            return format_cookie_header(cached_dict)

        raw_ck = getattr(self, "_bili_ck", None)
        candidates: list[tuple[str, dict[str, str]]] = []
        if cached_dict:
            candidates.append(("cached", dict(cached_dict)))
        elif raw_ck:
            parsed = self._normalize_bili_cookies(ck2dict(raw_ck))
            if parsed:
                candidates.append(("config", parsed))
        if not cached_dict and getattr(self, "_cookie_file_allowed", True):
            saved = self._load_cookie_dict()
            if saved and (not candidates or saved != candidates[0][1]):
                candidates.append(("file", saved))

        for source, ck_dict in candidates:
            cookie_header = format_cookie_header(ck_dict)
            if not cookie_header:
                continue
            try:
                valid = await check_cookie_nav(
                    lambda: self.new_client(),
                    cookie_header,
                    headers=self.headers,
                )
            except Exception as exc:
                if not is_current():
                    return None
                logger.warning(f"校验 B站 Cookie ({source}) 暂未完成 ({type(exc).__name__})")
                self._cookie_dict = ck_dict
                self._validated_at = now
                return cookie_header

            if not is_current():
                return None
            if not valid:
                logger.info(f"B站 Cookie ({source}) 已失效")
                continue

            if source == "config":
                logger.info("B站配置中的 Cookie 有效, 已持久化保存")
                self._save_cookie_dict(ck_dict)
            elif source == "file":
                logger.info("从持久化文件加载的 B站 Cookie 有效")

            refreshed = await maybe_refresh_cookie(
                lambda: self.new_client(),
                ck_dict,
                headers=self.headers,
                is_current=is_current,
            )
            if not is_current():
                return None
            if refreshed:
                ck_dict = refreshed
                cookie_header = format_cookie_header(ck_dict)
                self._bili_ck = cookie_header
                self._save_cookie_dict(ck_dict)
                logger.info("哔哩哔哩凭证续期成功")

            self._cookie_dict = ck_dict
            self._validated_at = time.monotonic()
            return cookie_header

        self._cookie_dict = None
        self._validated_at = 0.0
        return ""

    async def _effective_cookie(self) -> str:
        """有用户 Cookie 时返回用户 Cookie（不打 spi）；否则申请访客 buvid3/buvid4。"""
        user_cookie = await self._resolve_user_cookie()
        if user_cookie:
            return user_cookie
        visitor_cookie = await self._get_buvid_provider().get(headers=self.headers)
        return merge_cookie_header("", visitor_cookie)

    async def _api_headers(self, *, cookie: str | None = None) -> dict[str, str]:
        effective = cookie if cookie is not None else await self._effective_cookie()
        return bili_headers(cookie=effective, extra=getattr(self, "headers", None))

    # ---------- 视频解析与下载 ----------

    @staticmethod
    def _append_access_warning(warnings: list[str] | None, message: str) -> None:
        if not message or warnings is None:
            return
        if message not in warnings:
            warnings.append(message)

    @classmethod
    def _qn_label(cls, qn) -> str:
        try:
            qn = int(qn)
        except (TypeError, ValueError):
            return ""
        return cls._BILI_QN_LABELS.get(qn, "")

    @staticmethod
    def _selection(
        video_url: str,
        video_backups: list,
        audio_url: str | None,
        audio_backups: list,
        kind: str,
        quality: str,
        width: int | None,
        height: int | None,
    ) -> dict:
        return {
            "video_url": video_url,
            "video_backups": list(video_backups or []),
            "audio_url": audio_url,
            "audio_backups": list(audio_backups or []),
            "kind": kind,
            "quality": quality or "",
            "width": width,
            "height": height,
        }

    async def _fetch_online(self, bvid: str, cid: int | None, *, headers: dict[str, str] | None = None) -> str:
        if cid is None or not bvid:
            return ""
        req_headers = headers if headers is not None else await self._api_headers()
        payload = await request_bili_json(
            lambda: self.new_client(),
            ONLINE_TOTAL_API,
            params={"bvid": bvid, "cid": cid},
            headers=req_headers,
        )
        data = (payload or {}).get("data") or {}
        if not isinstance(data, dict):
            return ""
        total = int(data.get("total") or 0)
        count = int(data.get("count") or 0)
        if total > 0:
            return f"🏄‍♂️ {total} 人正在观看，{count} 人在网页端观看"
        return ""

    async def _fetch_ai_conclusion(
        self,
        bvid: str,
        cid: int | None,
        up_mid: int,
        user_cookie: str,
    ) -> tuple[str, str]:
        if not user_cookie:
            return "", "no_credential"
        if cid is None or not up_mid or not bvid:
            return "", "unavailable"
        req_headers = await self._api_headers(cookie=user_cookie)
        base_params = {"bvid": bvid, "cid": cid, "up_mid": up_mid}
        key = await self._get_key_provider().get(req_headers)
        params = sign_params(base_params, key) if key else base_params
        payload = await self._call_bili_api_with_retry(
            lambda: request_bili_json(
                lambda: self.new_client(),
                AI_CONCLUSION_API,
                params=params,
                headers=req_headers,
            ),
            operation="AI总结",
        )
        if not isinstance(payload, dict) or payload.get("code") != 0:
            return "", "unavailable"
        data = payload.get("data") or {}
        if not isinstance(data, dict):
            return "", "unavailable"
        model_result = data.get("model_result") or {}
        summary_text = (
            str(model_result.get("summary") or "").strip()
            if isinstance(model_result, dict)
            else ""
        )
        if not summary_text:
            return "", "unavailable"
        return summary_text, "ok"

    async def parse_video(self, *, bvid: str | None = None, avid: int | None = None, page_num: int = 1):
        from ...config import get_config

        user_cookie = await self._resolve_user_cookie()
        effective_cookie = user_cookie or await self._get_buvid_provider().get(headers=self.headers)
        api_headers = bili_headers(cookie=effective_cookie, extra=self.headers)

        info: VideoInfo = await self._call_bili_api_with_retry(
            lambda: fetch_video_info(
                lambda: self.new_client(),
                bvid=bvid or "",
                avid=avid or 0,
                headers=api_headers,
                key_provider=self._get_key_provider(),
            ),
            operation="视频信息",
        )
        if not info.bvid:
            raise ParseException("无法从接口响应中取得 BV 号")

        page: ResolvedPage | None = info.resolve_page(page_num)
        if page is None:
            raise ParseException("接口未返回分P信息")

        pconfig = get_config()
        cid = page.cid
        author = self.create_author(info.author_name, info.author_face)

        url = f"https://bilibili.com/{info.bvid}"
        if page.index > 0:
            url += f"?p={page.index + 1}"

        duration_str = fmt_duration(page.duration)

        s = info.stat
        stats_map = {
            "👍": s.get("like", 0),
            "🪙": s.get("coin", 0),
            "⭐": s.get("favorite", 0),
            "↩️": s.get("share", 0),
            "💬": s.get("reply", 0),
            "👀": s.get("view", 0),
            "💭": s.get("danmaku", 0),
        }
        stats_line = " ".join(f"{k} {_fmt_num(v)}" for k, v in stats_map.items() if v > 0)

        if cid is None:
            logger.debug("cid 为 None，跳过在线人数获取")

        limit_warnings: list[str] = []
        if not is_ignoring_duration_limit() and page.duration > pconfig.VIDEO_DURATION_MAXIMUM:
            limit_warnings.append(
                f"⚠️ 视频时长({duration_str})超过限制({fmt_duration(pconfig.VIDEO_DURATION_MAXIMUM)})，不会下载视频"
            )

        extra = {
            "stats_line": stats_line,
            "duration": duration_str,
            "online": "",
            "content_type": "视频",
            "limit_warnings": limit_warnings,
        }

        async def fetch_online() -> str:
            return await self._fetch_online(info.bvid, cid, headers=api_headers)

        async def fetch_ai() -> tuple[str, str]:
            ck = user_cookie or await self._resolve_user_cookie()
            return await self._fetch_ai_conclusion(info.bvid, cid, info.owner_mid, ck)

        async def download_video():
            if not is_ignoring_duration_limit() and page.duration > pconfig.VIDEO_DURATION_MAXIMUM:
                raise IgnoreException
            output_path = pconfig.cache_dir / f"{info.bvid}-{page.index + 1}.mp4"
            if output_path.exists():
                return validate_cached_media(output_path, pconfig.VIDEO_SIZE_MAXIMUM_MB)

            v_url, v_backups, a_url, a_backups = await self.extract_download_urls(
                bvid=info.bvid,
                page_index=page.index,
                warnings=limit_warnings,
                rights=info.rights,
                cid=cid,
            )
            if not is_ignoring_duration_limit() and page.duration > pconfig.VIDEO_DURATION_MAXIMUM:
                raise IgnoreException

            v_all = [v_url, *(v_backups or [])]
            if a_url is not None:
                a_all = [a_url, *(a_backups or [])]
                pairs = [
                    (v_all[i % len(v_all)], a_all[i % len(a_all)])
                    for i in range(max(len(v_all), len(a_all)))
                ]
            else:
                pairs = [(v_try, None) for v_try in v_all]

            media_headers = self._media_headers()
            last_error = None
            for idx, (v_try, a_try) in enumerate(pairs):
                try:
                    if idx > 0:
                        logger.info(f"B站 CDN 重试 ({idx + 1}/{len(pairs)})")
                    if a_try is not None:
                        return await self.downloader.download_av_and_merge(
                            v_try, a_try, output_path=output_path, ext_headers=media_headers,
                        )
                    return await self.downloader._download_file(
                        v_try,
                        file_name=output_path.name,
                        ext_headers=media_headers,
                        slots=self.downloader._media_slots,
                    )
                except (IgnoreException, MediaProcessException, DownloadTotalTimeout):
                    raise
                except Exception as e:
                    if idx > 0:
                        logger.warning(f"B站 CDN 重试 ({idx + 1}/{len(pairs)}) 失败: {e}")
                    last_error = e
                    continue

            raise DownloadException("视频下载失败，已尝试所有CDN") from last_error

        video_content = self.create_video(
            PathTask(lambda: download_video()),
            page.cover,
            page.duration,
        )
        video_content.info_loader = lambda: self.describe_video_streams(
            page_index=page.index,
            warnings=limit_warnings,
            rights=info.rights,
            bvid=info.bvid,
            cid=cid,
        )

        result = self.result(
            url=url,
            title=page.title,
            timestamp=page.timestamp,
            text=info.description,
            author=author,
            contents=[video_content],
            extra=extra,
        )
        from ...card_extras import CardInfoLoader

        result.card_info_loader = CardInfoLoader(
            result,
            fetch_online=fetch_online,
            fetch_ai=fetch_ai,
            timeout=float(getattr(pconfig, "BILI_EXTRA_INFO_TIMEOUT_SECONDS", 5.0)),
        )
        return result

    async def _select_streams(
        self,
        *,
        bvid: str | None = None,
        avid: int | None = None,
        page_index: int = 0,
        warnings: list[str] | None = None,
        rights: dict | None = None,
        cid: int | None = None,
    ) -> dict:
        """纯 HTTP 选流（DASH + 无 ffmpeg / 匿名 720P 单文件降档与限额守卫），只取地址不下载。"""
        from ...config import get_config

        pconfig = get_config()
        raw_quality = str(getattr(pconfig, "BILI_QUALITY", "1080P") or "1080P").strip().upper().replace("＋", "+")
        target_qn = _QUALITY_BY_NAME.get(raw_quality, _DEFAULT_QN)
        codec_pref = str(getattr(pconfig, "BILI_CODEC", "H.264 优先") or "H.264 优先")
        size_limit_bytes = _effective_video_limit_bytes(getattr(pconfig, "VIDEO_SIZE_MAXIMUM_MB", 100))

        user_cookie = await self._resolve_user_cookie()
        effective_cookie = user_cookie or await self._get_buvid_provider().get(headers=self.headers)

        resolved_bvid = str(bvid or "").strip()
        resolved_cid = cid
        resolved_rights = rights
        if not resolved_bvid or resolved_cid is None:
            if not resolved_bvid and not avid:
                raise DownloadException("缺少视频标识，无法获取视频流")
            info = await self._call_bili_api_with_retry(
                lambda: fetch_video_info(
                    lambda: self.new_client(),
                    bvid=resolved_bvid,
                    avid=int(avid or 0),
                    headers=bili_headers(cookie=effective_cookie, extra=self.headers),
                    key_provider=self._get_key_provider(),
                ),
                operation="视频信息",
            )
            resolved_bvid = info.bvid
            if resolved_rights is None:
                resolved_rights = info.rights
            resolved_page = info.resolve_page(page_index + 1)
            if resolved_page is None:
                raise DownloadException("未找到对应分P信息")
            resolved_cid = resolved_page.cid

        key_provider = self._get_key_provider()
        video = audio = None
        raw: dict[str, Any] = {}
        stream_error: Exception | None = None

        try:
            video, audio, raw = await self._call_bili_api_with_retry(
                lambda: fetch_streams(
                    lambda: self.new_client(),
                    resolved_bvid,
                    int(resolved_cid),
                    headers=self.headers,
                    cookie_header=effective_cookie,
                    codec_preference=codec_pref,
                    max_qn=target_qn,
                    key_provider=key_provider,
                ),
                operation="视频流地址",
            )
        except IgnoreException:
            raise
        except Exception as error:
            stream_error = error
            access = analyze_play_access(
                error=error, rights=resolved_rights, has_cookie=bool(user_cookie),
            )
            if access["restriction_type"]:
                self._append_access_warning(warnings, access["message"])
                unavailable = IgnoreException(access["message"] or "无法获取视频流")
                unavailable.unavailable = True
                raise unavailable from error

        access = (
            analyze_play_access(raw, rights=resolved_rights, has_cookie=bool(user_cookie))
            if stream_error is None
            else analyze_play_access(error=stream_error, rights=resolved_rights, has_cookie=bool(user_cookie))
        )
        if stream_error is None:
            self._append_access_warning(warnings, access["message"])
            if access["status"] == STATUS_BLOCKED and access["restriction_type"]:
                unavailable = IgnoreException(access["message"] or "无法获取视频流")
                unavailable.unavailable = True
                raise unavailable

        dash_meta = stream_meta((raw or {}).get("dash") or {}, video[0]) if video else {}
        dash_quality = dash_meta.get("quality") or ""
        dash_qn = _LABEL_TO_QN.get(dash_quality, 0)
        ffmpeg_missing = audio is not None and not ffmpeg_available()
        below_target = bool(video) and target_qn > 0 and 0 < dash_qn < target_qn
        need_single_check = video is None or ffmpeg_missing or below_target

        if need_single_check:
            try:
                pair, single_raw = await fetch_single_file(
                    lambda: self.new_client(),
                    resolved_bvid,
                    int(resolved_cid),
                    headers=self.headers,
                    cookie_header=effective_cookie,
                    key_provider=key_provider,
                )
            except Exception:
                pair, single_raw = None, {}

            if pair is not None:
                single_access = analyze_play_access(
                    single_raw, rights=resolved_rights, has_cookie=bool(user_cookie),
                )
                if single_access["status"] == STATUS_FULL:
                    served_qn = int((single_raw or {}).get("quality") or 0)
                    single_size = single_file_size_bytes(single_raw)
                    upgrading_from_dash = video is not None and not ffmpeg_missing

                    accept_single = True
                    if upgrading_from_dash:
                        upgrade_cap = _max_single_file_upgrade_bytes(pconfig, size_limit_bytes)
                        if dash_qn > 0 and served_qn > 0 and served_qn <= dash_qn:
                            accept_single = False
                        elif (
                            single_size is not None
                            and upgrade_cap > 0
                            and single_size > upgrade_cap
                        ):
                            logger.info(
                                f"[bili] 单文件 MP4 ({quality_label(served_qn)}, "
                                f"{single_size / 1024 / 1024:.1f}MB) 超过升级安全上限 "
                                f"({upgrade_cap / 1024 / 1024:.1f}MB)，保留 DASH 流"
                            )
                            accept_single = False

                    if accept_single:
                        logger.info(
                            f"[bili] 使用单文件 MP4 流（actual={quality_label(served_qn) or served_qn}）"
                        )
                        return self._selection(
                            pair[0], pair[1], None, [], "mp4",
                            quality_label(served_qn), None, None,
                        )

        if stream_error is not None:
            self._append_access_warning(warnings, access["message"])
            unavailable = IgnoreException(access["message"] or "无法获取视频流")
            unavailable.unavailable = bool(access["restriction_type"])
            raise unavailable from stream_error

        if access["status"] == STATUS_BLOCKED:
            unavailable = IgnoreException(access["message"] or "无法获取视频流")
            unavailable.unavailable = True
            raise unavailable

        if video is None:
            raise DownloadException("未找到可下载的视频流")

        if ffmpeg_missing:
            message = (
                "本机未安装 ffmpeg，无法合并B站音视频分离流，"
                "且未取到可用的单文件视频，已跳过下载"
            )
            self._append_access_warning(warnings, message)
            unavailable = IgnoreException(message)
            unavailable.unavailable = True
            raise unavailable

        v_url, v_backups = video
        a_url = audio[0] if audio else None
        a_backups = audio[1] if audio else []
        return self._selection(
            v_url,
            v_backups,
            a_url,
            a_backups,
            "dash",
            dash_quality,
            dash_meta.get("width"),
            dash_meta.get("height"),
        )

    async def extract_download_urls(
        self,
        *,
        bvid: str | None = None,
        avid: int | None = None,
        page_index: int = 0,
        warnings: list[str] | None = None,
        rights: dict | None = None,
        cid: int | None = None,
    ):
        """取视频/音频流地址，返回 ``(v_url, v_backups, a_url, a_backups)``。"""
        selection = await self._select_streams(
            bvid=bvid,
            avid=avid,
            page_index=page_index,
            warnings=warnings,
            rights=rights,
            cid=cid,
        )
        return (
            selection["video_url"],
            selection["video_backups"],
            selection["audio_url"],
            selection["audio_backups"],
        )

    async def describe_video_streams(
        self,
        *,
        page_index: int = 0,
        warnings: list[str] | None = None,
        rights: dict | None = None,
        bvid: str | None = None,
        cid: int | None = None,
    ) -> dict:
        """确认下载预览：选流但不下载源媒体，对选中地址及备选镜像做有预算 HEAD 探测。"""
        from ...media_probe import empty_description, probe_url

        desc = empty_description(1)
        try:
            selection = await self._select_streams(
                page_index=page_index,
                warnings=warnings,
                rights=rights,
                bvid=bvid,
                cid=cid,
            )
        except IgnoreException as exc:
            if getattr(exc, "unavailable", False):
                desc["unavailable_reason"] = (
                    getattr(exc, "message", None) or str(exc) or "无法获取视频流"
                )
            return desc
        except (DownloadException, MediaProcessException):
            return desc

        desc["quality"] = selection.get("quality") or ""
        video_url = selection.get("video_url")
        audio_url = selection.get("audio_url")
        if not video_url:
            return desc

        media_headers = self._media_headers()

        async def _probe_any(primary: str, backups: list[str]) -> int | None:
            for candidate in [primary, *(backups or [])]:
                if not candidate:
                    continue
                res = await probe_url(self.downloader, candidate, headers=media_headers)
                size = res.get("size_bytes")
                if size is not None:
                    return int(size)
            return None

        v_size = await _probe_any(video_url, selection.get("video_backups") or [])
        sizes: list[int | None] = [v_size]
        if audio_url:
            a_size = await _probe_any(audio_url, selection.get("audio_backups") or [])
            sizes.append(a_size)

        if all(size is not None for size in sizes):
            desc["size_bytes"] = int(sum(size for size in sizes if size is not None))
            desc["estimated"] = bool(audio_url)
        return desc

    # ---------- 动态 / 图文 / 专栏 / 直播 / 收藏夹 ----------

    async def parse_dynamic_or_opus(self, dynamic_id: int, *, _allow_opus: bool = True):
        from .models.dynamic import DynamicWrapper

        headers = await self._api_headers()
        payload = await self._call_bili_api_with_retry(
            lambda: request_bili_json(
                lambda: self.new_client(),
                DYNAMIC_DETAIL_API,
                params={"id": str(dynamic_id), "features": "itemOpusStyle,opusBigCover"},
                headers=headers,
            ),
            operation="动态详情",
        )
        if not isinstance(payload, dict) or payload.get("code") != 0:
            msg = (payload or {}).get("message") if isinstance(payload, dict) else "未知错误"
            raise ParseException(f"获取动态详情失败: {msg}")
        data = payload.get("data")
        if not isinstance(data, dict) or not isinstance(data.get("item"), dict):
            raise ParseException("动态内容为空或不存在")

        item = data["item"]
        if _allow_opus and item.get("type") == "DYNAMIC_TYPE_ARTICLE":
            try:
                return await self.parse_opus_by_id(dynamic_id, _allow_dynamic_fallback=False)
            except _UnusableOpus:
                pass

        dynamic_info = convert(data, DynamicWrapper).item
        return await self._parse_dynamic_info(dynamic_info)

    async def _parse_dynamic_info(self, dynamic_info):
        if dynamic_info.is_video():
            if (major := dynamic_info.modules.major) and (archive := major.archive):
                result = await self.parse_video(bvid=archive.bvid)
                result.text = dynamic_info.text
                result.extra["content_type"] = "动态"
                return result

        author = self.create_author(dynamic_info.name, dynamic_info.avatar)
        contents: list[MediaContent] = []
        contents.extend(self.create_images(dynamic_info.image_urls))

        repost = None
        if dynamic_info.type == "DYNAMIC_TYPE_FORWARD" and dynamic_info.orig is not None:
            repost = await self._parse_dynamic_info(dynamic_info.orig)

        return self.result(
            url=f"https://t.bilibili.com/{dynamic_info.id_str}",
            title=dynamic_info.title,
            text=dynamic_info.text,
            timestamp=dynamic_info.timestamp,
            author=author,
            contents=contents,
            repost=repost,
            extra={"content_type": "动态"},
        )

    async def parse_opus_by_id(self, opus_id: int, *, _allow_dynamic_fallback: bool = True):
        headers = await self._api_headers()
        payload = await self._call_bili_api_with_retry(
            lambda: request_bili_json(
                lambda: self.new_client(),
                OPUS_DETAIL_API,
                params={"id": str(opus_id), "timezone_offset": -480},
                headers=headers,
            ),
            operation="图文动态",
        )
        if not isinstance(payload, dict) or payload.get("code") != 0:
            # 权限、限流、删除等业务失败不应被当成空成功结果。
            raise ParseException("获取图文动态信息失败")

        try:
            return await self._parse_opus_payload(opus_id, payload.get("data"))
        except (ValidationError, _UnusableOpus) as exc:
            if _allow_dynamic_fallback:
                return await self.parse_dynamic_or_opus(opus_id, _allow_opus=False)
            raise _UnusableOpus("图文动态内容为空或数据结构异常") from exc

    async def _parse_opus_payload(self, opus_id: int, data):
        from .models.dynamic import DynamicWrapper
        from .models.opus import OpusItem

        item = data.get("item") if isinstance(data, dict) else None
        if not isinstance(item, dict):
            raise _UnusableOpus("图文动态内容为空")
        modules = item.get("modules")
        if isinstance(modules, dict) and "module_content" not in modules:
            dynamic_info = convert(data, DynamicWrapper).item
            if not (
                dynamic_info.title
                or dynamic_info.text
                or dynamic_info.image_urls
                or dynamic_info.is_video()
                or dynamic_info.orig
            ):
                raise _UnusableOpus("图文动态没有正文或媒体")
            result = await self._parse_dynamic_info(dynamic_info)
            result.url = f"https://www.bilibili.com/opus/{opus_id}"
            if item.get("type") == "DYNAMIC_TYPE_ARTICLE":
                result.extra["content_type"] = "专栏"
            return result

        normalized_data = data
        if isinstance(modules, dict):
            module_list = [
                {"module_type": f"MODULE_TYPE_{k[7:].upper()}", k: v}
                for k, v in modules.items()
                if isinstance(k, str) and k.startswith("module_") and isinstance(v, dict)
            ]
            normalized_data = {**data, "item": {**item, "modules": module_list}}

        opus_data = convert(normalized_data, OpusItem)
        nodes = list(opus_data.extract_nodes())
        if not (opus_data.title or nodes):
            raise _UnusableOpus("图文动态没有正文或媒体")
        author = self.create_author(*opus_data.name_avatar)
        is_article = False
        if opus_data.item.basic and opus_data.item.basic.article_type:
            try:
                is_article = int(opus_data.item.basic.article_type) > 0
            except (TypeError, ValueError):
                is_article = False
        result = self.result(
            url=f"https://www.bilibili.com/opus/{opus_id}",
            author=author,
            title=opus_data.title,
            timestamp=opus_data.timestamp,
            extra={"content_type": "专栏" if is_article else "动态"},
        )
        for node in nodes:
            if isinstance(node, str):
                result.graphics.append(node)
            else:
                result.graphics.append(self.create_image(node.url, alt=node.alt))
        return result

    async def parse_article(self, read_id: int):
        cv_url = f"https://www.bilibili.com/read/cv{read_id}"
        headers = await self._api_headers()
        redirect_url = None
        try:
            redirect_url = await self.get_redirect_url(cv_url, headers=headers, proxy=self.proxies)
        except Exception:
            redirect_url = None

        if redirect_url:
            matched = _OPUS_URL_RE.search(redirect_url)
            if matched:
                return await self.parse_opus_by_id(int(matched.group("opus_id")))

        payload = await self._call_bili_api_with_retry(
            lambda: request_bili_json(
                lambda: self.new_client(),
                ARTICLE_VIEWINFO_API,
                params={"id": read_id},
                headers=headers,
            ),
            operation="专栏信息",
        )
        if not isinstance(payload, dict) or payload.get("code") != 0 or not isinstance(payload.get("data"), dict):
            msg = (payload or {}).get("message") if isinstance(payload, dict) else "未知错误"
            raise ParseException(f"获取专栏信息失败: {msg}")

        data = payload["data"]
        title = str(data.get("title") or "").strip() or f"专栏 cv{read_id}"
        author_name = str(data.get("author_name") or "").strip() or "未知作者"
        author = self.create_author(author_name, None)

        image_urls: list[str] = []
        for candidate in [
            data.get("banner_url"),
            *(data.get("image_urls") or []),
            *(data.get("origin_image_urls") or []),
        ]:
            if isinstance(candidate, str) and candidate.strip() and candidate not in image_urls:
                image_urls.append(candidate.strip())

        contents = self.create_images(image_urls)
        stats = data.get("stats") or {}
        stats_parts = []
        for k, icon in (("like", "👍"), ("coin", "🪙"), ("favorite", "⭐"), ("reply", "💬"), ("view", "👀")):
            val = int(stats.get(k) or 0) if isinstance(stats, dict) else 0
            if val > 0:
                stats_parts.append(f"{icon} {_fmt_num(val)}")

        return self.result(
            url=cv_url,
            title=title,
            author=author,
            contents=contents,
            extra={
                "content_type": "专栏",
                "stats_line": " ".join(stats_parts),
            },
        )

    async def parse_live(self, room_id: int):
        return await parse_live_room(self, room_id)

    async def parse_favlist(self, fav_id: int):
        from .models.favlist import FavData

        headers = await self._api_headers()
        payload = await self._call_bili_api_with_retry(
            lambda: request_bili_json(
                lambda: self.new_client(),
                FAVLIST_API,
                params={"media_id": fav_id, "pn": 1, "ps": 20},
                headers=headers,
            ),
            operation="收藏夹",
        )
        if not isinstance(payload, dict) or payload.get("code") != 0:
            raise ParseException("收藏夹内容为空, 或被风控")
        fav_dict = payload.get("data")
        if not isinstance(fav_dict, dict) or fav_dict.get("medias") is None:
            raise ParseException("收藏夹内容为空, 或被风控")

        favdata = convert(fav_dict, FavData)
        author = self.create_author(favdata.info.upper.name, favdata.info.upper.face)
        graphics: list[str | ImageContent] = []
        for fav in favdata.medias:
            graphics.append(self.create_image(fav.cover, alt=fav.desc))
            graphics.append(fav.desc)
        return self.result(
            url=f"https://www.bilibili.com/medialist/detail/ml{fav_id}",
            title=favdata.title,
            timestamp=favdata.timestamp,
            author=author,
            graphics=graphics,
            extra={"content_type": "收藏夹"},
        )
