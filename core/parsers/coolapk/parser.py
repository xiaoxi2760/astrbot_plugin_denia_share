# 本文件包含衍生自 astrbot_plugin_rika_share（MIT License）的代码，
# 上游项目：https://github.com/iris1598/astrbot_plugin_rika_share
# 签名算法源自开源社区（RSSHub lib/routes/coolapk，MIT License）；
# 本仓库对其做过适配修改；完整归属与许可证见项目根目录 README「许可与致谢」。

"""酷安（CoolAPK）解析器。

优先走酷安 App ``/v6/feed/detail`` 接口（字段稳定、覆盖全部动态类型）；
接口受限或不可用时回退桌面版 SSR 页面（``#feed-detail``）解析。
"""

from __future__ import annotations

import base64
from datetime import datetime
import hashlib
import re
import time
from typing import ClassVar
import uuid

from bs4 import BeautifulSoup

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
    if not text:
        return None
    if text.startswith("//"):
        text = f"https:{text}"
    if text.startswith("http://image.coolapk.com"):
        text = "https://" + text[len("http://"):]
    return text


def _html_message_to_text(raw_html: str) -> str | None:
    """将酷安 API HTML 片段转为纯文本：保留话题文本、``<br>`` 转换行、表情转 ``[alt]``。"""
    if not raw_html:
        return None
    soup = BeautifulSoup(raw_html, "html.parser")
    for br in soup.find_all("br"):
        br.replace_with("\n")
    for emoji in soup.find_all("img", class_="feed-emoji"):
        emoji.replace_with(f"[{emoji.get('alt', '')}]")
    text = soup.get_text().strip()
    return text or None


class CoolapkParser(BaseParser):
    """酷安动态 / 图集解析器。"""

    platform: ClassVar[Platform] = platform_of(PlatformEnum.COOLAPK)

    def __init__(self, downloader):
        super().__init__(downloader)
        self.headers["User-Agent"] = DESKTOP_UA
        self.headers["Referer"] = "https://www.coolapk.com/"

    @classmethod
    def dedup_identity(cls, searched: re.Match[str]) -> str | None:
        feed_id = searched.groupdict().get("feed_id")
        return f"coolapk:feed:{feed_id}" if feed_id else None

    @handle("coolapk.com", r"(?:https?://)?(?:(?:www|m)\.)?coolapk\.com/(?:feed|picture)/(?P<feed_id>\d+)")
    async def _parse(self, searched: re.Match[str]):
        feed_id = searched.group("feed_id")
        url = f"https://www.coolapk.com/feed/{feed_id}"

        try:
            return await self._parse_by_api(feed_id, url)
        except Exception as exc:
            from astrbot.api import logger

            logger.warning(f"[denia_share] 酷安 App 接口解析失败，回退桌面网页解析: {type(exc).__name__}")
        return await self._parse_by_webpage(url)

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

    def _collect_api_result(self, feed: FeedInfo, url: str):
        raw_images = [u for u in feed.picArr if u]
        if not raw_images and feed.pic:
            raw_images = [feed.pic]
        image_urls = [u for raw in raw_images if (u := _normalize_coolapk_url(raw))]

        avatar_url = _normalize_coolapk_url(feed.userAvatar)
        author = self.create_author(feed.username or "酷安用户", avatar_url)

        stats_map = {
            "👍": feed.likenum,
            "💬": feed.replynum,
            "⭐": feed.favnum,
            "↩️": feed.forwardnum,
        }
        stats_line = " ".join(f"{k} {v}" for k, v in stats_map.items() if v > 0)

        contents = self.create_images(image_urls)
        title = (feed.message_title or "").strip() or None
        text = _html_message_to_text(feed.message or "")
        return self.result(
            title=title,
            text=text,
            timestamp=feed.dateline,
            url=url,
            contents=contents,
            author=author,
            extra={
                "content_type": "图文" if contents else "动态",
                "stats_line": stats_line,
                "include_post_text": True,
            },
        )

    async def _parse_by_webpage(self, url: str):
        async with self.new_client(headers=self.headers) as client:
            response = await client.get(url)
            if response.status_code == 404:
                raise ParseException("酷安动态不存在或已被删除")
            response.raise_for_status()
        soup = BeautifulSoup(response.text, "html.parser")
        detail = soup.select_one("#feed-detail") or soup
        return self._collect_webpage_result(detail, url)

    def _collect_webpage_result(self, detail, url: str):
        author = None
        timestamp: int | None = None
        userinfo = detail.select_one(".userinfo-item")
        if userinfo:
            avatar = userinfo.select_one(".avatar-item img")
            name_tag = userinfo.select_one(".username-item p")
            meta_tag = name_tag.find_next_sibling("p") if name_tag else None
            if name_tag:
                timestamp = _parse_relative_time(meta_tag.get_text()) if meta_tag else None
                avatar_url = _normalize_coolapk_url(avatar.get("src")) if avatar else None
                author = self.create_author(name_tag.get_text(strip=True), avatar_url)

        text: str | None = None
        message = detail.select_one(".feed-message")
        if message:
            for p in message.find_all("p"):
                for br in p.find_all("br"):
                    br.replace_with("\n")
                for emoji in p.find_all("img", class_="feed-emoji"):
                    emoji.replace_with(f"[{emoji.get('alt', '')}]")
            text = message.get_text().strip() or None

        image_urls: list[str] = []
        for img in detail.select(".message-image-group img.message-image"):
            if norm := _normalize_coolapk_url(img.get("src")):
                image_urls.append(norm)

        if not text and not image_urls:
            raise ParseException("酷安动态仅能在 App 内查看，网页端未提供内容")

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
