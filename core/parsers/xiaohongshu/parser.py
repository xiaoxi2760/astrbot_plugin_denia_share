# 本文件包含衍生自 astrbot_plugin_rika_share（MIT License）的代码，
# 上游项目：https://github.com/iris1598/astrbot_plugin_rika_share
# 本仓库对其做过修改；完整归属见项目根目录 README「许可与致谢」。

"""小红书解析器"""
import re
from pathlib import Path
from typing import ClassVar
from urllib.parse import urlparse
from httpx import Cookies, AsyncClient
from astrbot.api import logger
from ...base_parser import BaseParser, PlatformEnum, ParseException, handle
from ...config import get_config
from ...data import Platform, ImageContent, platform_of
from ...task import PathTask

# 默认图宽（配置 XHS_IMAGE_WIDTH 未初始化时兜底，与旧硬编码 1080 一致）
_DEFAULT_IMAGE_WIDTH = 1080

#: 桌面 UA 容易被重定向到登录页；移动端访问更易拿到服务端渲染数据。
MOBILE_UA = (
    "Mozilla/5.0 (Linux; Android 14; Pixel 8) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Mobile Safari/537.36"
)

#: 重定向到这些路径说明链接不可用（失效 / 删除 / 风控 / 需要登录）
BLOCKED_PATH_MARKERS = ("/404", "/login", "/website-login", "/captcha")

#: 移动端笔记页导航头，不带 XHR 头以匹配普通页面导航。
NOTE_PAGE_HEADERS = {
    "User-Agent": MOBILE_UA,
    "Accept": (
        "text/html,application/xhtml+xml,application/xml;q=0.9,image/avif,"
        "image/webp,image/apng,*/*;q=0.8"
    ),
    "Accept-Language": "zh-CN,zh;q=0.9",
    "Cache-Control": "no-cache",
    "Pragma": "no-cache",
    "Upgrade-Insecure-Requests": "1",
    "Referer": "https://www.xiaohongshu.com/",
}

INITIAL_STATE_PATTERN = re.compile(r"window\.__INITIAL_STATE__=(.*?)</script>", re.S)
SETUP_STATE_PATTERN = re.compile(r"window\.__SETUP_SERVER_STATE__=(.*?)</script>", re.S)


def _image_width() -> int:
    """读配置的小红书图片宽度；0 = 不加 CDN 缩放/转码指令。"""
    try:
        cfg = get_config()
    except RuntimeError:
        return _DEFAULT_IMAGE_WIDTH
    try:
        return max(0, int(getattr(cfg, "XHS_IMAGE_WIDTH", _DEFAULT_IMAGE_WIDTH)))
    except (TypeError, ValueError):
        return _DEFAULT_IMAGE_WIDTH


class XiaoHongShuParser(BaseParser):
    platform: ClassVar[Platform] = platform_of(PlatformEnum.XIAOHONGSHU)

    def __init__(self, downloader, xhs_ck: str | None = None):
        super().__init__(downloader)
        explore_headers = {
            "accept": (
                "text/html,application/xhtml+xml,application/xml;q=0.9,image/avif,"
                "image/webp,image/apng,*/*;q=0.8,application/signed-exchange;v=b3;q=0.7"
            )
        }
        self.headers.update(explore_headers)

        discovery_headers = {
            "origin": "https://www.xiaohongshu.com",
            "x-requested-with": "XMLHttpRequest",
            "sec-fetch-site": "same-origin",
            "sec-fetch-mode": "cors",
            "sec-fetch-dest": "empty",
        }
        self.ios_headers.update(discovery_headers)
        self.page_headers = NOTE_PAGE_HEADERS.copy()

        if xhs_ck:
            self.headers["cookie"] = xhs_ck
            self.ios_headers["cookie"] = xhs_ck
            self.page_headers["cookie"] = xhs_ck

    @handle("xhslink.com", r"xhslink\.com/[A-Za-z0-9._?%&+=/#@-]+")
    async def _parse_short_link(self, searched: re.Match[str]):
        url = f"https://{searched.group(0)}"
        return await self.parse_with_redirect(url, self.page_headers)

    @handle("xhslink.cn", r"xhslink\.cn/[A-Za-z0-9._?%&+=/#@-]+")
    async def _parse_short_link_cn(self, searched: re.Match[str]):
        url = f"https://{searched.group(0)}"
        return await self.parse_with_redirect(url, self.page_headers)

    @handle("xiaohongshu.com", r"(explore|discovery/item)/(?P<query>(?P<xhs_id>[0-9a-zA-Z]+)(?:\?[A-Za-z0-9._%&+=/#@-]*)?)")
    async def _parse_common(self, searched: re.Match[str]):
        return await self._parse_note_match(searched, domain="https://www.xiaohongshu.com")

    @handle("rednote.com", r"(explore|discovery/item)/(?P<query>(?P<xhs_id>[0-9a-zA-Z]+)(?:\?[A-Za-z0-9._%&+=/#@-]*)?)")
    async def _parse_rednote(self, searched: re.Match[str]):
        return await self._parse_note_match(searched, domain="https://www.rednote.com")

    async def _parse_note_match(self, searched: re.Match[str], *, domain: str):
        query, xhs_id = searched.group("query", "xhs_id")
        xhs_domain = "https://www.xiaohongshu.com"

        try:
            result = await self.parse_explore(f"{domain}/explore/{query}", xhs_id)
        except Exception as e:
            logger.warning(f"parse_explore failed, error: {e}, fallback to parse_discovery")
            result = await self.parse_discovery(f"{domain}/discovery/item/{query}")

        # 补规范链接：两条路径返回的结果原本都不带 url，卡片页脚左侧因此空着。
        # 用 xhs_id 而不是 query —— query 连着 xsec_token 等一长串查询参数，
        # 页脚那点宽度只放得下作品号。短链、海外域名与安全落地页都经过这里，一处补齐。
        if not result.url:
            result.url = f"{xhs_domain}/explore/{xhs_id}"
        return result

    # originalUrl 参数的域名白名单（含子域）。见 _is_trusted_note_url 的说明。
    _TRUSTED_HOSTS: ClassVar[tuple[str, ...]] = (
        "xiaohongshu.com", "rednote.com", "xhslink.com", "xhslink.cn",
    )

    @handle("xiaohongshu.com", r"[?&]originalUrl=(?P<encoded>[^&\s]+)")
    @handle("rednote.com", r"[?&]originalUrl=(?P<encoded>[^&\s]+)")
    async def _parse_safe_landing(self, searched: re.Match[str]):
        """安全落地页：真正的作品 id 藏在 ``originalUrl`` 参数里，而且是 URL-encoded 的。

        这类链接的 path 只有 ``/explore``（没有 id），``(explore|discovery/item)/<id>``
        **完全匹配不上** → 落到「没有平台规则能匹配」→ 走截图兜底（默认关）→
        用户看不到任何反应。

        恢复出真实 URL 后交给 ``_parse_common`` 的同一条链路（含它的 explore →
        discovery 兜底）。

        两条 pattern 的**优先级**由 ``_key_patterns`` 的顺序决定：``_parse_common``
        与 ``_parse_rednote`` 排在前面（``__init_subclass__`` 按 ``dir()``，
        也就是方法名的字母序遍历），所以既带 id 又带 originalUrl 的链接按 path 里的
        id 走，不会被这里改写。
        """
        from urllib.parse import unquote

        recovered = unquote(searched.group("encoded"))
        if not self._is_trusted_note_url(recovered):
            # 不校验域名的话，一个构造出来的 originalUrl=https://evil.example/
            # 就能让解析器去请求任意外站 —— 这是 SSRF 的最小版本。
            raise ParseException("安全落地页里的 originalUrl 不是小红书域名，已拒绝")
        _, matched = self.search_url(recovered)
        # 恢复出来的 URL 必须由**带 id 的那条 pattern** 匹配上：``_parse_note_match`` 一进来
        # 就取 ``group("query", "xhs_id")``，拿别的 pattern 的 match 进去就是
        # IndexError。originalUrl 里再套一个落地页（只有 /explore、没有 id）就会走到这里。
        if "xhs_id" not in matched.re.groupindex:
            raise ParseException("安全落地页里的 originalUrl 没带作品 id")
        host = (urlparse(recovered).hostname or "").lower()
        domain = "https://www.rednote.com" if host == "rednote.com" or host.endswith(".rednote.com") else "https://www.xiaohongshu.com"
        return await self._parse_note_match(matched, domain=domain)

    @classmethod
    def _is_trusted_note_url(cls, url: str) -> bool:
        """``originalUrl`` 的域名白名单校验（含子域，拒绝非 http(s) 协议）。"""
        try:
            parsed = urlparse(str(url or ""))
        except (TypeError, ValueError):
            return False
        if parsed.scheme.lower() not in ("http", "https"):
            return False
        host = (parsed.hostname or "").lower().rstrip(".")
        return any(
            host == domain or host.endswith(f".{domain}") for domain in cls._TRUSTED_HOSTS
        )

    @staticmethod
    def _raise_if_blocked(final_url: str) -> None:
        if any(marker in final_url for marker in BLOCKED_PATH_MARKERS):
            raise ParseException(
                "小红书拒绝了本次访问（链接可能已过期、内容已删除或触发风控），"
                "请在 App 中重新分享后再试"
            )

    def _expand_image_candidates(self, raw_urls: list[str]) -> list[str]:
        """按无水印改写优先 + 原始候选降级的顺序去重排列图片地址。"""
        expanded: list[str] = []
        for raw_url in raw_urls:
            if not raw_url:
                continue
            rewritten = self._no_watermark(raw_url)
            if rewritten:
                expanded.append(rewritten)
            if raw_url != rewritten:
                expanded.append(raw_url)
        return list(dict.fromkeys(expanded))

    def _create_images_with_fallback(self, images) -> list[ImageContent]:
        """为每张图构建支持多候选地址降级的惰性下载任务，并遵守数量上限。"""
        candidate_groups: list[list[str]] = []
        for image in images:
            if isinstance(image, str):
                urls = self._expand_image_candidates([image])
            else:
                urls = self._expand_image_candidates(list(getattr(image, "candidate_urls", ()) or ()))
            if urls:
                candidate_groups.append(urls)

        contents: list[ImageContent] = []
        for urls in self.cap_image_urls(candidate_groups):
            contents.append(
                ImageContent(
                    PathTask.lazy(lambda candidates=urls: self._download_image_candidates(candidates)),
                    info_loader=self._probe_loader(urls[0]),
                )
            )
        return contents

    async def _download_image_candidates(self, urls: list[str]) -> Path:
        last_error: Exception | None = None
        for url in urls:
            try:
                return await self.downloader.download_img(url, ext_headers=self.headers)
            except Exception as exc:
                last_error = exc
                logger.debug(f"小红书图片下载失败，尝试下一候选地址: {url[:120]}")
        if last_error is not None:
            raise last_error
        raise ParseException("小红书图片地址为空")

    def _parse_setup_state(self, html: str, xhs_id: str | None = None):
        from .models.discovery import setup_decoder

        matched = SETUP_STATE_PATTERN.search(html)
        if not matched:
            return None
        raw = matched.group(1).replace("undefined", "null")
        try:
            state = setup_decoder.decode(raw)
        except Exception:
            logger.debug("小红书 __SETUP_SERVER_STATE__ 解析失败", exc_info=True)
            return None
        page = state.LAUNCHER_SSR_STORE_PAGE_DATA
        if page is None:
            return None
        note_data = page.noteData
        if note_data.noteId and xhs_id and note_data.noteId != xhs_id:
            logger.debug(f"小红书 SSR 笔记 ID 不匹配: {note_data.noteId} != {xhs_id}")
            return None
        return self._build_result_from_note_data(note_data)

    def _build_result_from_note_data(self, note_data, preload_data=None):
        author = self.create_author(note_data.user.nickName, note_data.user.avatar)
        result = self.result(
            author=author, title=note_data.title, text=note_data.desc,
            timestamp=note_data.time // 1000 if note_data.time else None,
            extra={"is_video": note_data.is_video_type},
        )
        if note_data.is_video_type:
            # 声明为视频笔记时若没有可用视频流，直接抛错走兜底，绝不退化成图集。
            video_url, duration = note_data.url_and_duration
            cover_url = None
            if preload_data and preload_data.image_urls:
                cover_url = preload_data.image_urls[0]
            elif note_data.image_urls:
                cover_url = note_data.image_urls[0]
            self._add_limit_warning(result, duration)
            result.video = self.create_video(video_url, self._no_watermark(cover_url), duration)
        elif note_data.imageList:
            result.contents.extend(self._create_images_with_fallback(note_data.imageList))
        else:
            raise ParseException("图文详情里既没有视频也没有图片")
        return result

    async def parse_explore(self, url: str, xhs_id: str):
        from .models.explore import decoder as explore_decoder

        async with AsyncClient(
            **self.client_kwargs(
                headers=self.page_headers,
                follow_redirects=True,
                cookies=Cookies(),
            )
        ) as client:
            response = await client.get(url)
            self._raise_if_blocked(str(response.url))
            if response.status_code >= 400:
                response.raise_for_status()

        html = response.text
        setup_result = self._parse_setup_state(html, xhs_id)
        if setup_result is not None:
            return setup_result

        raw = self._extract_initial_state_raw(html)
        init_state = explore_decoder.decode(raw)
        note_detail_wrapper = init_state.note.noteDetailMap.get(xhs_id)
        if not note_detail_wrapper:
            raise ParseException(f"can't find note detail for xhs_id: {xhs_id}")

        note_detail = note_detail_wrapper.note
        author = self.create_author(note_detail.nickname, note_detail.avatar_url)
        result = self.result(
            author=author, title=note_detail.title, text=note_detail.desc,
            extra={"is_video": note_detail.is_video_type},
        )
        if note_detail.is_video_type:
            video_url, cover_url, duration = note_detail.video_cover_duration
            self._add_limit_warning(result, duration)
            result.video = self.create_video(video_url, self._no_watermark(cover_url), duration)
        elif note_detail.imageList:
            result.contents.extend(self._create_images_with_fallback(note_detail.imageList))
        else:
            # 既不是视频也没有图片：抛出去让三级兜底继续。返回零媒体的空结果
            # 会让用户拿到只有标题的卡片且零警告（与抖音那类问题同一个形状）。
            raise ParseException("图文详情里既没有视频也没有图片")
        return result

    async def parse_discovery(self, url: str):
        from .models.discovery import decoder as discovery_decoder

        async with AsyncClient(
            **self.client_kwargs(
                headers=self.page_headers,
                follow_redirects=True,
                cookies=Cookies(),
            )
        ) as client:
            response = await client.get(url)
            self._raise_if_blocked(str(response.url))
            response.raise_for_status()
            html = response.text

        setup_result = self._parse_setup_state(html)
        if setup_result is not None:
            return setup_result

        raw = self._extract_initial_state_raw(html)
        init_state = discovery_decoder.decode(raw)
        note_data = init_state.noteData.data.noteData
        preload_data = init_state.noteData.normalNotePreloadData
        return self._build_result_from_note_data(note_data, preload_data=preload_data)

    @classmethod
    def _no_watermark(cls, url: str | None) -> str | None:
        """把带鉴权的 webpic 链接改写成公开的无水印原图链接。

        - ``sns-webpic-*`` 是鉴权 CDN，部分场景会叠加平台水印（画面中央「小红书」字样）
        - ``sns-img-hw`` 是公开原图 CDN，无水印

        改写只做一件事：**原样保留 path 里的完整 fileId**，丢掉鉴权段
        （``/{时间戳}/{32位hex}/``）与 ``!nd_*`` 变换后缀。sns-img-hw 上的
        对象名就是 fileId，而 fileId 的命名空间前缀不止一种
        （``notes_pre_post/``、``spectrum/``、``oss-sg/notes_pre_post/``、
        ``note_pre_post_uhdr/``…）—— 少带一段就是 404。

        实测（2026-08-23）fileId 需保留
        命名空间前缀。旧实现用正则只识别 ``notes_pre_post/``、``spectrum/``
        两个写死的前缀，其余前缀会被吞掉；2026-10-15 实测笔记
        xhslink.cn/o/raJQGfoLlq（``oss-sg/notes_pre_post/…`` 与
        ``note_pre_post_uhdr/…``）图集因此全部 404，改成按 path 结构定位。
        匹配不上时原样返回，不会把链接弄坏。

        图宽来自配置 ``XHS_IMAGE_WIDTH``（默认 1080，行为与旧硬编码一致）；
        配置为 **0** 时**完全去掉 CDN 变换指令**（``?imageView2/...``），直接取
        sns-img-hw 上的原始对象。**不保证是「原图」**：这是去掉本插件的缩放/转码
        指令，远端对象本身的格式与尺寸由 CDN 决定；fileId 的完整命名空间前缀
        （``notes_pre_post/``、``oss-sg/notes_pre_post/``…）必须照旧保留。
        """
        if not url or ("sns-webpic" not in url and "sns-img" not in url):
            return url
        file_id = cls._extract_file_id(url)
        if not file_id:
            return url
        width = _image_width()
        if width:
            return f"https://sns-img-hw.xhscdn.com/{file_id}?imageView2/2/w/{width}/format/jpg"
        return f"https://sns-img-hw.xhscdn.com/{file_id}"

    @staticmethod
    def _extract_file_id(url: str) -> str | None:
        """从 webpic 直链的 path 里取出完整 fileId（含全部命名空间前缀）。

        直链 path 结构为 ``/{时间戳}/{32位hex}/{fileId}!{变换}``；
        鉴权段 0~2 段（老链接可能没有）。只认「还有 ``1040g`` 开头的实链段」
        这一种形状，认不出返回 ``None``，由调用方原样保留链接。
        """
        from urllib.parse import urlparse

        segments = [s for s in urlparse(url).path.split("/") if s]
        while segments and re.fullmatch(r"\d{10,14}|[0-9a-fA-F]{32}", segments[0]):
            segments.pop(0)
        file_id = "/".join(segments).split("!", 1)[0]
        if not re.search(r"(?:^|/)1040g", file_id):
            return None
        return file_id

    def _extract_initial_state_raw(self, html: str) -> str:
        pattern = r"window\.__INITIAL_STATE__=(.*?)</script>"
        matched = re.search(pattern, html)
        if not matched:
            raise ParseException("小红书分享链接失效或内容已删除")
        return matched.group(1).replace("undefined", "null")
