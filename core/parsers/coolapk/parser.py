# 本文件包含衍生自 astrbot_plugin_rika_share（MIT License）的代码，
# 上游项目：https://github.com/iris1598/astrbot_plugin_rika_share
# 签名算法源自开源社区（RSSHub lib/routes/coolapk，MIT License）；
# 本仓库对其做过适配修改；完整归属与许可证见项目根目录 README「许可与致谢」。

"""酷安（CoolAPK）解析器。

优先走酷安 App ``/v6/feed/detail`` 接口（字段稳定、覆盖全部动态类型并可拿原图）；
接口受限或不可用时回退桌面版 SSR 页面（``#feed-detail``）解析，并原样保留 ``?s=`` 分享令牌。
"""

from __future__ import annotations

import asyncio
import base64
from datetime import datetime
import hashlib
import json
import re
import time
from typing import ClassVar
from urllib.parse import urlsplit
import uuid

from bs4 import BeautifulSoup, NavigableString

from ...base_parser import BaseParser, PlatformEnum, handle
from ...data import Platform, platform_of
from ...exception import ParseException
from .models import FeedInfo, feed_decoder

_RELATIVE_TIME_RE = re.compile(
    r"(?:(\d+)\s*(秒|分钟|小时|天|月|年)前)|(刚刚)|(昨天)|(前天)"
)
_UNIT_SECONDS = {
    "秒": 1,
    "分钟": 60,
    "小时": 3600,
    "天": 86400,
    "月": 86400 * 30,
    "年": 86400 * 365,
}
_BAD_URL_CHARS_RE = re.compile(r"[\s\x00-\x1f\x7f\\]")

_COOLAPK_URL_PATTERN = (
    r"(?i)(?<![A-Za-z0-9_./:=?&%#@+~-])"
    r"(?:https?://)?(?:(?:www|m)\.)?coolapk(?:1s)?\.com/"
    r"(?P<kind>feed|picture|question|vote)/(?P<feed_id>\d{1,32})(?!\d)"
    r"(?P<query>\?[A-Za-z0-9._~%!$&()*+,;=:/?@#-]+)?"
)

# 桌面端网页仅在桌面 UA 下输出 #feed-detail SSR DOM。
DESKTOP_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/132.0.0.0 Safari/537.36"
)

_TOKEN_SALT = "token://com.coolapk.market/c67ef5943784d09750dcfbb31020f0ab"
_APP_UA = (
    "Dalvik/2.1.0 (Linux; U; Android 10; Redmi K30 5G MIUI/V12.0.3.0.QGICMXM) "
    "(#Build; Redmi; Redmi K30 5G; QKQ1.191222.002 test-keys; 10) "
    "+CoolMarket/11.0-2101202"
)


def _get_app_token() -> str:
    """生成酷安请求头 ``X-App-Token``（md5(base64(...)) + device_id + hex_ts）。"""
    device_id = str(uuid.uuid4())
    now = int(time.time())
    hex_now = "0x" + format(now, "x")
    md5_now = hashlib.md5(str(now).encode("utf-8")).hexdigest()
    raw = f"{_TOKEN_SALT}?{md5_now}${device_id}&com.coolapk.market"
    encoded = base64.b64encode(raw.encode("utf-8"))
    md5_s = hashlib.md5(encoded).hexdigest()
    return md5_s + device_id + hex_now


def _api_headers() -> dict[str, str]:
    return {
        "X-Requested-With": "XMLHttpRequest",
        "X-App-Id": "com.coolapk.market",
        "X-App-Token": _get_app_token(),
        "X-Sdk-Int": "29",
        "X-Sdk-Locale": "zh-CN",
        "X-App-Version": "11.0",
        "X-Api-Version": "11",
        "X-App-Code": "2101202",
        "User-Agent": _APP_UA,
    }


def _parse_relative_time(text: str) -> int | None:
    """解析酷安网页版作者栏时间文案（如 ``3小时前`` / ``昨天`` / ``2026-11-01``）。"""
    matched = _RELATIVE_TIME_RE.search(text or "")
    if not matched:
        for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M", "%Y-%m-%d"):
            part = (text or "").strip().split()[0] if (text or "").strip() else ""
            if not part:
                break
            candidate = (text or "").strip() if "%" in fmt and " " in fmt else part
            try:
                return int(datetime.strptime(candidate[:19], fmt).timestamp())
            except ValueError:
                continue
        return None
    n, unit, just_now, yesterday, before_yesterday = matched.groups()
    if just_now:
        return int(time.time())
    if yesterday:
        return int(time.time() - 86400)
    if before_yesterday:
        return int(time.time() - 86400 * 2)
    delta = int(n) * _UNIT_SECONDS.get(unit, 0) if (n and unit) else 0
    return int(time.time() - delta) if delta else int(time.time())


def _normalize_coolapk_url(src: str | None) -> str | None:
    text = str(src or "").strip()
    if not text or _BAD_URL_CHARS_RE.search(text):
        return None
    if text.startswith("//"):
        text = f"https:{text}"
    if text.startswith("http://"):
        host = (urlsplit(text).hostname or "").lower()
        if host in ("coolapk.com", "coolapkmarket.com") or host.endswith(
            (".coolapk.com", ".coolapkmarket.com")
        ):
            text = "https://" + text[len("http://"):]
    return text


def _replace_br_tags(container) -> None:
    """将 ``<br>`` 转为换行；若紧随其后的文本节点已以换行开头（如 PHP ``nl2br`` 输出的 ``<br/>\\n``），只移除标签避免多出一层空行。"""
    for br in container.find_all("br"):
        nxt = br.next_sibling
        if isinstance(nxt, NavigableString) and nxt.startswith(("\n", "\r\n")):
            br.decompose()
        else:
            br.replace_with("\n")


def _tidy_blank_lines(text: str) -> str:
    """将连续空行压成最多一行并去掉行尾空白，保留原有换行。"""
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    lines = [line.rstrip() for line in text.split("\n")]
    tidied: list[str] = []
    blank = False
    for line in lines:
        if line:
            blank = False
            tidied.append(line)
        elif not blank and tidied:
            blank = True
            tidied.append("")
    return "\n".join(tidied).strip()


def _html_message_to_text(raw_html: str) -> str | None:
    """将酷安 API HTML 片段转为纯文本：保留话题文本、``<br>`` 转换行、表情转 ``[alt]``。"""
    if not raw_html:
        return None
    soup = BeautifulSoup(raw_html, "html.parser")
    _replace_br_tags(soup)
    for emoji in soup.find_all("img", class_="feed-emoji"):
        emoji.replace_with(f"[{emoji.get('alt', '')}]")
    text = _tidy_blank_lines(soup.get_text())
    return text or None


def _parse_raw_output_blocks(raw_output: str | None) -> tuple[str | None, list[str]]:
    """解析酷安长图文 ``message_raw_output`` JSON 数组，返回 (正文, 内嵌图片列表)。"""
    if not raw_output:
        return None, []
    try:
        raw = json.loads(raw_output)
    except ValueError:
        return None, []
    if not (
        isinstance(raw, list)
        and raw
        and all(
            isinstance(item, dict) and item.get("type") in {"text", "image", "shareUrl"}
            for item in raw
        )
    ):
        return None, []

    text_parts: list[str] = []
    image_urls: list[str] = []
    for item in raw:
        kind = item["type"]
        if kind == "text":
            msg = item.get("message")
            if isinstance(msg, str) and msg.strip():
                text_parts.append(msg)
        elif kind == "image":
            if url := _normalize_coolapk_url(item.get("url") or item.get("uri")):
                image_urls.append(url)
            caption = item.get("description")
            if isinstance(caption, str) and caption.strip():
                text_parts.append(caption.strip())
        else:
            title = item.get("title")
            if isinstance(title, str) and title.strip():
                text_parts.append(title.strip())
            link = item.get("url")
            if isinstance(link, str) and link.strip():
                text_parts.append(link.strip())

    text = _tidy_blank_lines("\n".join(text_parts)) or None
    return text, image_urls


def _dedupe_urls(raw_urls: list[str]) -> list[str]:
    seen: set[str] = set()
    urls: list[str] = []
    for raw in raw_urls:
        norm = _normalize_coolapk_url(raw)
        if not norm or norm in seen:
            continue
        seen.add(norm)
        urls.append(norm)
    return urls


def _strip_page_title_suffix(page_title: str | None) -> str | None:
    title = (page_title or "").strip()
    for suffix in (" - 酷安", "-酷安"):
        if title.endswith(suffix):
            title = title[: -len(suffix)].strip()
    return title or None


class CoolapkParser(BaseParser):
    """酷安动态 / 图集解析器。"""

    platform: ClassVar[Platform] = platform_of(PlatformEnum.COOLAPK)

    def __init__(self, downloader):
        super().__init__(downloader)
        self.headers.update(
            {
                "User-Agent": DESKTOP_UA,
                "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.5",
                "Accept-Language": "zh-CN,zh;q=0.9",
                "Referer": "https://www.coolapk.com/",
            }
        )

    @classmethod
    def dedup_identity(cls, searched: re.Match[str]) -> str | None:
        feed_id = searched.groupdict().get("feed_id")
        return f"coolapk:feed:{feed_id}" if feed_id else None

    @handle("coolapk1s.com", _COOLAPK_URL_PATTERN)
    @handle("coolapk.com", _COOLAPK_URL_PATTERN)
    async def _parse(self, searched: re.Match[str]):
        feed_id = searched.group("feed_id")
        query = searched.group("query") or ""
        canonical_url = f"https://www.coolapk.com/feed/{feed_id}"
        fetch_url = f"{canonical_url}{query}"

        try:
            return await self._parse_by_api(feed_id, canonical_url)
        except Exception as exc:
            from astrbot.api import logger

            logger.warning(f"[denia_share] 酷安 App 接口解析失败，回退桌面网页解析: {type(exc).__name__}")
        return await self._parse_by_webpage(fetch_url, canonical_url)

    async def _parse_by_api(self, feed_id: str, url: str):
        api_url = f"https://api2.coolapk.com/v6/feed/detail?id={feed_id}"
        async with self.new_client(headers=_api_headers()) as client:
            response = await client.get(api_url)
            if response.status_code == 404:
                raise ParseException("酷安动态不存在或已被删除")
            if response.status_code in (403, 429):
                raise ParseException("酷安接口请求受限")
            response.raise_for_status()
        payload = feed_decoder.decode(response.content)
        if payload.data is None or payload.data.entityType not in (None, "feed"):
            raise ParseException("酷安接口未返回动态内容")
        return self._collect_api_result(payload.data, url)

    def _collect_api_result(
        self,
        feed: FeedInfo,
        url: str | None,
        *,
        include_repost: bool = True,
    ):
        raw_text, inline_images = _parse_raw_output_blocks(feed.message_raw_output)
        attachment_images = [u for u in feed.picArr if u]
        if not attachment_images and feed.pic:
            attachment_images = [feed.pic]
        image_urls = _dedupe_urls([*inline_images, *attachment_images])

        avatar_url = _normalize_coolapk_url(feed.userAvatar)
        device = (feed.device_title or "").strip() or None
        author = self.create_author(feed.username or "酷安用户", avatar_url, device)

        stats_map = {
            "👍": feed.likenum,
            "💬": feed.replynum,
            "⭐": feed.favnum,
            "↩️": feed.forwardnum,
        }
        stats_line = " ".join(f"{k} {v}" for k, v in stats_map.items() if v > 0)

        contents = self.create_images(image_urls)
        title = (feed.message_title or "").strip() or None
        text = raw_text if raw_text is not None else _html_message_to_text(feed.message or "")

        repost = None
        if include_repost and feed.sourceFeed is not None:
            source_id = str(feed.sourceFeed.id or "").strip()
            source_url = f"https://www.coolapk.com/feed/{source_id}" if source_id.isdigit() else None
            candidate = self._collect_api_result(
                feed.sourceFeed, source_url, include_repost=False
            )
            if candidate.title or candidate.text or candidate.contents:
                repost = candidate

        return self.result(
            title=title,
            text=text,
            timestamp=feed.dateline,
            url=url,
            contents=contents,
            author=author,
            repost=repost,
            extra={
                "content_type": "图文" if contents else "动态",
                "stats_line": stats_line,
                "include_post_text": True,
            },
        )

    async def _parse_by_webpage(self, fetch_url: str, canonical_url: str):
        has_query = "?" in fetch_url
        max_attempts = 2 if has_query else 1
        for attempt in range(max_attempts):
            async with self.new_client(headers=self.headers) as client:
                response = await client.get(fetch_url)
                if response.status_code in (400, 404):
                    raise ParseException("酷安动态不存在或已被删除")
                response.raise_for_status()
            soup = BeautifulSoup(response.text, "html.parser")
            detail = soup.select_one("#feed-detail")
            if detail is not None:
                page_title = soup.title.get_text(strip=True) if soup.title else None
                return self._collect_webpage_result(
                    detail, canonical_url, page_title=page_title
                )
            if attempt + 1 < max_attempts:
                await asyncio.sleep(0.5)
        raise ParseException("酷安动态仅能在 App 内查看，网页端未提供内容")

    def _collect_webpage_result(
        self,
        detail,
        url: str,
        *,
        page_title: str | None = None,
    ):
        author = None
        timestamp: int | None = None
        userinfo = (
            detail.select_one(".userinfo-item")
            or detail.select_one(".common-userinfo-group")
            or detail
        )
        avatar = userinfo.select_one(".avatar-item img")
        username_box = userinfo.select_one(".username-item")
        if username_box:
            paragraphs = username_box.find_all("p")
            name = paragraphs[0].get_text(strip=True) if paragraphs else ""
            meta_tag = paragraphs[1] if len(paragraphs) > 1 else None
            if name:
                timestamp = _parse_relative_time(meta_tag.get_text()) if meta_tag else None
                device_tag = meta_tag.find("span") if meta_tag else None
                device = device_tag.get_text(" ", strip=True) if device_tag else None
                avatar_src = (avatar.get("src") or avatar.get("data-src")) if avatar else None
                avatar_url = _normalize_coolapk_url(avatar_src)
                author = self.create_author(name, avatar_url, device or None)

        text: str | None = None
        message = detail.select_one(".feed-message")
        if message:
            _replace_br_tags(message)
            for emoji in message.find_all("img", class_="feed-emoji"):
                emoji.replace_with(f"[{emoji.get('alt', '')}]")
            text = _tidy_blank_lines(message.get_text()) or None

        image_urls = _dedupe_urls(
            [
                img.get("src") or img.get("data-src") or ""
                for img in detail.select(".message-image-group img.message-image")
            ]
        )

        if not text and not image_urls:
            raise ParseException("酷安动态仅能在 App 内查看，网页端未提供内容")

        title = _strip_page_title_suffix(page_title) if (not text and image_urls) else None

        stats_map: dict[str, int] = {}
        for key, cls in (("👍", "feed-like"), ("💬", "feed-reply"), ("⭐", "feed-favorite")):
            tag = detail.select_one(f".feed-status .{cls} a")
            if tag:
                try:
                    stats_map[key] = int(tag.get_text(strip=True))
                except ValueError:
                    pass
        stats_line = " ".join(f"{k} {v}" for k, v in stats_map.items() if v > 0)

        contents = self.create_images(image_urls)
        return self.result(
            title=title,
            text=text,
            timestamp=timestamp,
            url=url,
            contents=contents,
            author=author,
            extra={
                "content_type": "图文" if contents else "动态",
                "stats_line": stats_line,
                "include_post_text": True,
            },
        )
