"""B站自建解析器 —— ``bilibili-api-python`` 缺失时的替补。

**这不是主力，是替补。** 主力在 :mod:`core.parsers.bilibili`，有登录态、有
AI 总结、在线人数、番剧、动态、直播、收藏夹、专栏。本模块只在那个依赖
压根装不上时顶班（见 :mod:`core.parsers` 的隔离说明）。

## 刻意不做的功能

支持 **BV / av 视频**和直播间预览。动态、opus、收藏夹、专栏、AI 总结、
在线人数。理由不是省事，而是**备用路径一旦开始复刻主力，就会跟着主力一起腐化**
—— 它存在的意义是「主力彻底不能用时仍能下载视频」，不是「功能对等」。

**零 ``bilibili_api`` 依赖**：本模块及其 import 链里不允许出现那个名字。
一旦有人在里面偷偷 import 回来，替补在真正的关键时刻会直接 import 失败 ——
那正是它要防的场景。

## 匹配范围必须与主力一致

``@handle`` 的 pattern 与 :mod:`core.parsers.bilibili` 逐条对齐。否则会出现
「依赖正常时能解析、依赖缺失时匹配不上」这种最难查的不一致。
:mod:`tests.test_bili_fallback_parser` 有对照用例钉住这一点。
"""

from __future__ import annotations

import re
from typing import Any, ClassVar, Dict, List, Optional

from ....base_parser import (
    BaseParser,
    ParseException,
    ParseResult,
    PlatformEnum,
    handle,
)
from ..live import LIVE_PATTERN, parse_live_room
from ..headers import BILI_HEADERS, BILI_MEDIA_HEADERS, bili_headers, request_cookie_header
from ..access import (
    STATUS_FULL,
    STATUS_BLOCKED,
    analyze_play_access,
    expand_bili_short_link,
    video_dedup_identity,
)
from ....budget import is_ignoring_duration_limit, is_ignoring_size_limit
from ....data import Platform, platform_of
from ....exception import DownloadTotalTimeout, MediaProcessException
from ....download import HARD_MAX_MEDIA_BYTES, validate_cached_media
from ....media_utils import ffmpeg_available
from ....task import PathTask
from .buvid import BuvidProvider, merge_cookie_header
from .fetch import fetch_single_file, fetch_streams
from .streams import quality_label, single_file_size_bytes, stream_meta
from .video import ResolvedPage, VideoInfo, fetch_video_info
from .wbi import WbiKeyProvider

__all__ = ["FallbackBilibiliParser"]

# 与本平台 parser.py 的 _codec_order 同源的清晰度档位映射
_QUALITY_BY_NAME: Dict[str, int] = {
    "360P": 16,
    "480P": 32,
    "720P": 64,
    "1080P": 80,
    "1080P+": 112,
    "4K": 120,
    "8K": 127,
}
_DEFAULT_QN = 80
_DURL_SAFE_BYTES_PER_SECOND = 700_000


def _max_single_file_upgrade_bytes(pconfig) -> int:
    """结合体积上限与 durl 限速下载超时预算，计算 DASH 升级单文件 MP4 的安全字节上限。"""
    if is_ignoring_size_limit():
        size_limit = HARD_MAX_MEDIA_BYTES
    else:
        try:
            max_mb = int(getattr(pconfig, "VIDEO_SIZE_MAXIMUM_MB", 100) or 0)
        except (TypeError, ValueError):
            max_mb = 100
        size_limit = max(0, max_mb) * 1024 * 1024
    try:
        timeout_sec = float(getattr(pconfig, "DOWNLOAD_MEDIA_TIMEOUT_SECONDS", 120) or 120)
    except (TypeError, ValueError):
        timeout_sec = 120.0
    timeout_cap = int(max(10.0, timeout_sec) * _DURL_SAFE_BYTES_PER_SECOND)
    if size_limit > 0:
        return min(size_limit, timeout_cap)
    return timeout_cap
_LABEL_TO_QN: Dict[str, int] = {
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

_STAT_ICONS = (
    ("like", "👍"),
    ("coin", "🪙"),
    ("favorite", "⭐"),
    ("share", "↩️"),
    ("reply", "💬"),
    ("view", "👀"),
    ("danmaku", "💭"),
)


def _fmt_count(value: Any) -> str:
    try:
        n = int(value or 0)
    except (TypeError, ValueError):
        return "0"
    if n >= 10000:
        text = f"{n / 10000:.1f}万"
        return text[:-1] if text.endswith(".0万") else text
    return str(n)


def _fmt_stats(stat: Dict[str, int]) -> str:
    parts = []
    for key, icon in _STAT_ICONS:
        text = _fmt_count(stat.get(key))
        if text != "0":
            parts.append(f"{icon} {text}")
    return " ".join(parts)


class FallbackBilibiliParser(BaseParser):
    """不依赖 ``bilibili-api-python`` 的 B站视频解析器。"""

    platform: ClassVar[Platform] = platform_of(PlatformEnum.BILIBILI)

    #: 替补解析器的对外提示。展示在结果里，别让用户以为功能完整。
    _NOTICE = "ℹ️ B站自建备用解析：动态 / 收藏夹 / 专栏暂不可用"

    def __init__(self, downloader, bili_ck: str = "", config_dir=None):
        super().__init__(downloader)
        self.headers = BILI_HEADERS.copy()
        self._bili_ck = str(bili_ck or "")
        self._config_dir = config_dir
        self._key_provider = WbiKeyProvider(lambda: self.new_client())
        self._buvid_provider = BuvidProvider(lambda: self.new_client())

    @staticmethod
    def _media_headers() -> Dict[str, str]:
        """媒体下载与探测专用请求头（带 Referer 与桌面 UA，不携带 Cookie）。"""
        return BILI_MEDIA_HEADERS.copy()

    # ---- 登录态 ----
    #
    # 这两个方法是 main.py 用 `hasattr(parser, "update_cookie")` 探测后调用的。
    # 替补**必须**实现它们，否则 `hasattr` 为 False → 扫码登录拿到的 cookie
    # 被**静默丢弃**（不报错、不留痕），而 WebUI 仍显示「已配置」——
    # 用户看到「登录成功了」，实际解析器一直是匿名，清晰度默默降档。
    #
    # 这里刻意不碰 Credential / 扫码刷新：替补只把 cookie 当字符串透传，
    # 用完即弃。少即是多 —— 复刻主力那套登录态机制就等于把备用路径拖进
    # 同样的腐化里。

    def update_cookie(self, cookie_str: str) -> None:
        """接收扫码登录得到的 cookie。"""
        self._bili_ck = str(cookie_str or "").strip()

    def clear_cookie(self) -> None:
        """清除 cookie（``/bili_logout`` 会调）。"""
        self._bili_ck = ""

    @property
    def has_cookie(self) -> bool:
        return bool(self._bili_ck)

    def _headers_with_cookie(self) -> Dict[str, str]:
        """带用户 Cookie 的请求头。``view`` / ``nav`` / ``playurl`` 三处共用。"""
        return bili_headers(cookie=self._bili_ck, extra=self.headers)

    async def _effective_cookie(self) -> str:
        """用户已配置 Cookie 时原样返回；匿名时补充访客 ``buvid3`` / ``buvid4``。"""
        cookie = request_cookie_header(self._bili_ck)
        if cookie:
            return cookie
        provider = getattr(self, "_buvid_provider", None)
        if provider is None:
            provider = BuvidProvider(lambda: self.new_client())
            self._buvid_provider = provider
        visitor_cookie = await provider.get(headers=self.headers)
        return merge_cookie_header(request_cookie_header(self._bili_ck), visitor_cookie)

    async def _effective_headers(self) -> Dict[str, str]:
        return bili_headers(cookie=await self._effective_cookie(), extra=self.headers)

    # ---- 与主力一致的 @handle pattern ----

    @handle("b23.tv", r"b23\.tv/[0-9a-zA-Z._?%&+-=/#]+")
    @handle("bili2233", r"bili2233\.cn/[0-9a-zA-Z._?%&+-=/#]+")
    async def _parse_short_link(self, searched: re.Match[str]):
        return await self.parse_with_redirect(f"https://{searched.group(0)}")

    @handle("BV", r"^(?P<bvid>BV[0-9a-zA-Z]{10})(?:\s)?(?P<page_num>\d{1,3})?$")
    @handle("/BV", r"bilibili\.com(?:/zh-Hans)?(?:/video)?/(?P<bvid>BV[0-9A-Za-z]{10})(?:.*?(?:[?&]|&amp;)p=(?P<page_num>\d{1,3}))?")
    async def _parse_bv(self, searched: re.Match[str]):
        return await self.parse_video(
            bvid=str(searched.group("bvid")),
            page_num=int(searched.group("page_num") or 1),
        )

    @handle("av", r"^av(?P<avid>\d{6,})(?:\s)?(?P<page_num>\d{1,3})?$")
    @handle("/av", r"bilibili\.com(?:/zh-Hans)?(?:/video)?/av(?P<avid>\d{6,})(?:.*?(?:[?&]|&amp;)p=(?P<page_num>\d{1,3}))?")
    async def _parse_av(self, searched: re.Match[str]):
        return await self.parse_video(
            avid=int(searched.group("avid")),
            page_num=int(searched.group("page_num") or 1),
        )

    @handle("live.bili", LIVE_PATTERN)
    async def _parse_live(self, searched: re.Match[str]):
        return await parse_live_room(self, int(searched.group("room_id")))

    @classmethod
    def dedup_identity(cls, searched: re.Match[str]) -> str | None:
        """与主力同源的同群去重身份（见 :func:`access.video_dedup_identity`）。

        主力 / 替补两条路径的 ``@handle`` 逐条对齐，去重身份也必须一致，否则
        「依赖装没装上」会让同一个群的去重行为分叉。
        """
        return video_dedup_identity(searched)

    async def dedup_expand(self, keyword: str, searched: re.Match[str]):
        """短链先跳一次展开（见 :func:`access.expand_bili_short_link`）。

        与主力同一份实现；跳转结果直接交给 ``parse``，只跳一次。
        """
        return await expand_bili_short_link(self, keyword, searched)

    # ---- 主流程 ----

    async def parse_video(
        self, *, bvid: str = "", avid: int = 0, page_num: int = 1
    ) -> ParseResult:
        from ....config import get_config
        from ....media_utils import fmt_duration

        pconfig = get_config()

        info = await fetch_video_info(
            lambda: self.new_client(),
            bvid=bvid,
            avid=avid,
            # view 也要带 cookie（匿名时补充访客 buvid）：登录态下它决定标题/统计/分P 这些元数据的
            # 完整度。只在 playurl 上带、这里不带，等于「用户扫码登录了但看到的
            # 还是匿名视角的内容」。
            headers=await self._effective_headers(),
        )
        if not info.bvid:
            raise ParseException("无法从接口响应中取得 BV 号")

        page = info.resolve_page(page_num)
        if page is None:
            raise ParseException("接口未返回分P信息")

        url = f"https://bilibili.com/{info.bvid}"
        if page.index > 0:
            url += f"?p={page.index + 1}"

        limit_warnings: List[str] = []
        duration_str = fmt_duration(page.duration)
        if not is_ignoring_duration_limit() and page.duration > pconfig.VIDEO_DURATION_MAXIMUM:
            limit_warnings.append(
                f"⚠️ 视频时长({duration_str})超过限制("
                f"{fmt_duration(pconfig.VIDEO_DURATION_MAXIMUM)})，不会下载视频"
            )
        # 备用模式的告知**要放进 limit_warnings**，不能只放 extra["info"] ——
        # card_renderer 只渲染 stats_line / duration / online / limit_warnings
        # 四个字段，info 在默认的出图模式下**根本不显示**（只有文本回退路径会读）。
        # 放这里用户才能在卡片上看到「现在解析能力是打折的」。
        limit_warnings.insert(0, self._NOTICE)

        author = self.create_author(info.author_name, info.author_face)

        async def download_video():
            return await self._download(
                info, page, pconfig, limit_warnings,
            )

        video_content = self.create_video(
            # **传工厂而不是 create_task(...)**：只在真正需要这份视频时才下载。
            # 只发文本 / 卡片时不该为了「万一要发」先把整段视频拉下来。
            PathTask(lambda: download_video()),
            page.cover,
            page.duration,
        )
        # 确认下载预览的描述 loader：选流但**不下载源媒体**。auto 模式没有
        # 调用方会 await 它，因此不改变默认网络时序。
        video_content.info_loader = lambda: self.describe_video_streams(
            info, page, limit_warnings,
        )

        return self.result(
            url=url,
            title=page.title,
            timestamp=page.timestamp,
            text=info.description,
            author=author,
            contents=[video_content],
            extra={
                "info": self._NOTICE,
                "stats_line": _fmt_stats(info.stat),
                "duration": duration_str,
                "content_type": "视频",
                "limit_warnings": limit_warnings,
            },
        )

    async def describe_video_streams(
        self,
        info: VideoInfo,
        page: ResolvedPage,
        limit_warnings: Optional[List[str]] = None,
    ) -> Dict[str, Any]:
        """确认预览：选流但**不下载源媒体**，有预算 HEAD 得到大小。

        与 :meth:`_download` 共用同一份备用取流逻辑，但**不调用**下载器：

        - 正常 DASH：视频 + 音频两路都 HEAD 到长度才给合计，合并后体积算
          ``estimated=True``；任一未知则合计未知；
        - 本机缺 ffmpeg：改取单文件并 HEAD 单文件（精确大小），档位取接口
          实际返回的 ``quality``，**不是**配置目标 ``BILI_QUALITY``；
        - 平台业务明确不可用（受限 / 缺 ffmpeg 且无单文件）才给
          ``unavailable_reason``；网络/HEAD 失败只报未知。

        字典不含 URL / Cookie；本方法由 ``VideoContent.info_loader`` 惰性调用。
        """
        from ....config import get_config
        from ....media_probe import empty_description, probe_url

        desc = empty_description(1)
        target_qn = _QUALITY_BY_NAME.get(
            str(get_config().BILI_QUALITY).strip().upper().replace("＋", "+"),
            _DEFAULT_QN,
        )
        cookie_header = await self._effective_cookie()
        try:
            video, audio, raw = await fetch_streams(
                lambda: self.new_client(),
                info.bvid,
                page.cid,
                headers=self.headers,
                cookie_header=cookie_header,
                codec_preference=get_config().BILI_CODEC,
                max_qn=target_qn,
                key_provider=self._key_provider,
            )
        except Exception:
            # 网络 / 接口失败只能未知，不能武断说「无权限」。
            return desc

        if not video:
            return desc

        access = analyze_play_access(payload=raw, has_cookie=bool(self._bili_ck))
        if access.get("status") == STATUS_BLOCKED:
            desc["unavailable_reason"] = (
                access.get("message") or "当前无法获取该视频的完整流"
            )
            return desc

        media_headers = self._media_headers()
        meta = stream_meta((raw or {}).get("dash") or {}, video[0])
        dash_quality = meta.get("quality") or ""
        dash_qn = _LABEL_TO_QN.get(dash_quality, 0)
        if audio is not None and not ffmpeg_available():
            try:
                pair, single_raw = await fetch_single_file(
                    lambda: self.new_client(),
                    info.bvid,
                    page.cid,
                    headers=self.headers,
                    cookie_header=cookie_header,
                    key_provider=self._key_provider,
                )
            except Exception:
                return desc
            single_access = analyze_play_access(
                payload=single_raw, has_cookie=bool(self._bili_ck)
            )
            if single_access.get("status") != STATUS_FULL:
                desc["unavailable_reason"] = (
                    single_access.get("message")
                    or "当前无法获取可发送的完整单文件视频"
                )
                return desc
            if not pair:
                desc["unavailable_reason"] = (
                    "本机未安装 ffmpeg，无法合并B站音视频分离流，"
                    "且未取到可用的单文件视频"
                )
                return desc
            desc["quality"] = quality_label((single_raw or {}).get("quality"))
            for candidate in [pair[0], *pair[1]]:
                probed = await probe_url(
                    self.downloader, candidate, headers=media_headers,
                )
                if probed.get("size_bytes") is not None:
                    desc["size_bytes"] = probed.get("size_bytes")
                    break
            desc["estimated"] = False
            return desc

        if target_qn > 0 and 0 < dash_qn < target_qn:
            try:
                pair, single_raw = await fetch_single_file(
                    lambda: self.new_client(),
                    info.bvid,
                    page.cid,
                    headers=self.headers,
                    cookie_header=cookie_header,
                    key_provider=self._key_provider,
                )
            except Exception:
                pair, single_raw = None, {}
            if pair is not None:
                single_access = analyze_play_access(
                    payload=single_raw, has_cookie=bool(self._bili_ck)
                )
                served_qn = int((single_raw or {}).get("quality") or 0)
                single_size = single_file_size_bytes(single_raw)
                upgrade_cap = _max_single_file_upgrade_bytes(get_config())
                if (
                    single_access.get("status") == STATUS_FULL
                    and served_qn > dash_qn
                    and (upgrade_cap <= 0 or single_size is None or single_size <= upgrade_cap)
                ):
                    desc["quality"] = quality_label(served_qn)
                    for candidate in [pair[0], *pair[1]]:
                        probed = await probe_url(
                            self.downloader, candidate, headers=media_headers,
                        )
                        if probed.get("size_bytes") is not None:
                            desc["size_bytes"] = probed.get("size_bytes")
                            break
                    desc["estimated"] = False
                    return desc

        desc["quality"] = dash_quality
        sizes: List[Optional[int]] = []
        v_size = None
        for candidate in [video[0], *video[1]]:
            video_probe = await probe_url(
                self.downloader, candidate, headers=media_headers,
            )
            if video_probe.get("size_bytes") is not None:
                v_size = video_probe.get("size_bytes")
                break
        sizes.append(v_size)
        if audio:
            a_size = None
            for candidate in [audio[0], *audio[1]]:
                audio_probe = await probe_url(
                    self.downloader, candidate, headers=media_headers,
                )
                if audio_probe.get("size_bytes") is not None:
                    a_size = audio_probe.get("size_bytes")
                    break
            sizes.append(a_size)
        if all(size is not None for size in sizes):
            desc["size_bytes"] = int(sum(size for size in sizes if size is not None))
            desc["estimated"] = bool(audio)
        return desc

    async def _download(
        self,
        info: VideoInfo,
        page: ResolvedPage,
        pconfig,
        limit_warnings: List[str],
    ):
        """取流 + 下载。备用路径拿不到流时给一句人话，而不是裸异常。"""
        from ....base_parser import DownloadException, IgnoreException

        if not is_ignoring_duration_limit() and page.duration > pconfig.VIDEO_DURATION_MAXIMUM:
            raise IgnoreException

        # **已有完整缓存直接用**：它已经是一个成品文件，不需要再合并、不需要
        # 探测 ffmpeg，也不该因为本机后来变了环境就被判死。所以放在最前面，
        # 早于取流与 ffmpeg 探测。
        output_path = pconfig.cache_dir / f"{info.bvid}-{page.index + 1}.mp4"
        if output_path.exists():
            return validate_cached_media(output_path, pconfig.VIDEO_SIZE_MAXIMUM_MB)

        target_qn = _QUALITY_BY_NAME.get(
            str(pconfig.BILI_QUALITY).strip().upper().replace("＋", "+"),
            _DEFAULT_QN,
        )
        cookie_header = await self._effective_cookie()
        try:
            video, audio, _raw = await fetch_streams(
                lambda: self.new_client(),
                info.bvid,
                page.cid,
                headers=self.headers,
                cookie_header=cookie_header,
                codec_preference=pconfig.BILI_CODEC,
                max_qn=target_qn,
                key_provider=self._key_provider,
            )
        except Exception as error:
            msg = f"自建取流失败：{error}"
            if msg not in limit_warnings:
                limit_warnings.append(msg)
            raise IgnoreException(msg) from error

        if not video:
            msg = "自建取流没有拿到可下载的视频流"
            if msg not in limit_warnings:
                limit_warnings.append(msg)
            raise IgnoreException(msg)

        access = analyze_play_access(payload=_raw, has_cookie=bool(self._bili_ck))
        message = access.get("message")
        if message and message not in limit_warnings:
            limit_warnings.append(message)
        if access.get("status") == STATUS_BLOCKED:
            raise IgnoreException(message or "无法获取视频流")

        # DASH 是音视频**分离**流，`audio` 存在就意味着必须合并才能播 —— 而合并
        # 需要 ffmpeg。缺 ffmpeg 时改取「单个完整的音视频一体文件」，允许降画质：
        # 有一个能发的完整视频，比有一个高清但发不出去的视频强。
        #
        # 必须在**下载之前**决定：走合并就是先把整段视频（往往上百 MB）下完，
        # 再发现合并不了。
        if audio is not None and not ffmpeg_available():
            return await self._download_single_file(
                info, page, output_path, limit_warnings
            )

        meta = stream_meta((_raw or {}).get("dash") or {}, video[0])
        dash_qn = _LABEL_TO_QN.get(meta.get("quality") or "", 0)
        if target_qn > 0 and 0 < dash_qn < target_qn:
            try:
                pair, single_raw = await fetch_single_file(
                    lambda: self.new_client(),
                    info.bvid,
                    page.cid,
                    headers=self.headers,
                    cookie_header=cookie_header,
                    key_provider=self._key_provider,
                )
            except Exception:
                pair, single_raw = None, {}
            if pair is not None:
                single_access = analyze_play_access(
                    payload=single_raw, has_cookie=bool(self._bili_ck)
                )
                served_qn = int((single_raw or {}).get("quality") or 0)
                single_size = single_file_size_bytes(single_raw)
                upgrade_cap = _max_single_file_upgrade_bytes(pconfig)
                if (
                    single_access.get("status") == STATUS_FULL
                    and served_qn > dash_qn
                    and (upgrade_cap <= 0 or single_size is None or single_size <= upgrade_cap)
                ):
                    media_headers = self._media_headers()
                    for idx, candidate in enumerate([pair[0], *pair[1]]):
                        try:
                            return await self.downloader._download_file(
                                candidate,
                                file_name=output_path.name,
                                ext_headers=media_headers,
                                slots=self.downloader._media_slots,
                            )
                        except (IgnoreException, MediaProcessException, DownloadTotalTimeout):
                            raise
                        except Exception:
                            continue

        v_all = [video[0], *video[1]]
        if audio:
            a_all = [audio[0], *audio[1]]
            url_pairs = [
                (v_all[i % len(v_all)], a_all[i % len(a_all)])
                for i in range(max(len(v_all), len(a_all)))
            ]
        else:
            url_pairs = [(v_try, None) for v_try in v_all]

        media_headers = self._media_headers()
        last_error: Optional[Exception] = None
        for idx, (v_try, a_try) in enumerate(url_pairs):
            try:
                if idx > 0:
                    from astrbot.api import logger

                    logger.info(f"[bili-fallback] CDN 重试 ({idx + 1}/{len(url_pairs)})")
                if a_try is not None:
                    return await self.downloader.download_av_and_merge(
                        v_try, a_try, output_path=output_path, ext_headers=media_headers,
                    )
                return await self.downloader._download_file(
                    v_try, file_name=output_path.name, ext_headers=media_headers,
                    slots=self.downloader._media_slots,
                )
            except (IgnoreException, MediaProcessException, DownloadTotalTimeout):
                # 策略跳过 / 本机环境问题：换地址也不会变好，直接打断
                raise
            except Exception as error:
                last_error = error
                continue

        raise DownloadException("视频下载失败，已尝试所有CDN") from last_error

    async def _download_single_file(
        self,
        info: VideoInfo,
        page: ResolvedPage,
        output_path,
        limit_warnings: List[str],
    ):
        """缺 ffmpeg 时的降级：取一个**单个完整**的音视频一体文件。

        取不到就如实跳过并说明原因 —— **绝不能把只有画面、没有声音的半条流
        当成正常视频发出去**。原因是写进 ``limit_warnings``（既有提示通道），
        用户在已选的文本 / 卡片里能看到，不会因为这里失败就自动切换别的输出。
        """
        from astrbot.api import logger

        from ....base_parser import IgnoreException

        cookie_header = await self._effective_cookie()
        try:
            pair, raw = await fetch_single_file(
                lambda: self.new_client(),
                info.bvid,
                page.cid,
                headers=self.headers,
                cookie_header=cookie_header,
                key_provider=self._key_provider,
            )
        except Exception as error:
            logger.warning("[bili-fallback] 单文件取流失败", exc_info=True)
            msg = "未安装 ffmpeg，无法获取可直接发送的视频，已跳过下载"
            if msg not in limit_warnings:
                limit_warnings.append(msg)
            raise IgnoreException(msg) from error

        access = analyze_play_access(payload=raw, has_cookie=bool(self._bili_ck))
        if access.get("status") != STATUS_FULL:
            msg = access.get("message") or "无法获取完整视频，已跳过下载"
            if msg not in limit_warnings:
                limit_warnings.append(msg)
            raise IgnoreException(msg)

        if not pair:
            # 没有 durl，或者 durl 不是恰好一个完整分段（多项分段 / 畸形项）
            msg = (
                "本机未安装 ffmpeg，无法合并B站音视频分离流，"
                "且未取到可用的单文件视频，已跳过下载"
            )
            if msg not in limit_warnings:
                limit_warnings.append(msg)
            raise IgnoreException(msg)

        # **先看可访问性再下载**：单文件响应可能是试看片段或被限制，地址本身
        # 看着完全正常。不检查就下，等于把截断内容当完整视频发出去。
        # 提示只用「人能看懂」的说法，不把接口原始报错塞进卡片。
        logger.info("[bili-fallback] 缺 ffmpeg，改用单文件 MP4 回退（允许降画质）")

        media_headers = self._media_headers()
        url, backups = pair
        last_error: Optional[Exception] = None
        for idx, candidate in enumerate([url, *backups]):
            try:
                if idx > 0:
                    logger.info(
                        f"[bili-fallback] 单文件 CDN 重试 ({idx + 1}/{len(backups) + 1})"
                    )
                return await self.downloader._download_file(
                    candidate,
                    file_name=output_path.name,
                    ext_headers=media_headers,
                    slots=self.downloader._media_slots,
                )
            except (IgnoreException, MediaProcessException, DownloadTotalTimeout):
                raise
            except Exception as error:
                last_error = error
                continue

        msg = "单文件视频下载失败，已尝试所有CDN"
        if msg not in limit_warnings:
            limit_warnings.append(msg)
        raise IgnoreException(msg) from last_error
