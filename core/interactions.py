# 本文件部分交互与状态反馈设计参考了 nonebot-plugin-parser（MIT License，emoji ID 映射）
# 及 astrbot_plugin_multi_parser（MIT License，LLM 会话历史写入模式），
# 本仓库对其做过独立适配实现；完整归属与许可证见项目根目录 README「许可与致谢」。

"""聊天交互体验增强服务。

集中封装五项可配置交互能力，避免把大量消息组件解析与宿主适配逻辑堆进 ``main.py``：

1. **群聊仅 @ 触发门控**（``REQUIRE_AT_IN_GROUP``）：群聊中要求明确 ``@`` 机器人或唤醒前缀；
2. **引用消息解析**（``REPLY_PARSE_ENABLED``）：引用含链接或分享卡片的历史消息后，回复 ``解析`` 或 ``@机器人`` 重新提取并解析；
3. **回复卡片取原图 / 链接**（``REPLY_CARD_ACTIONS_ENABLED``）：追踪最近发出的分享结果，引用卡片回复 ``原图`` 或 ``链接`` 按需取回原件；
4. **状态表情回应**（``REACTION_ENABLED``）：OneBot 走 ``set_msg_emoji_like``，Telegram/Discord/飞书等子类原生 ``react`` 走平台反应，**绝不调用** 会发纯文本消息的 ``AstrMessageEvent.react`` 基类默认实现；
5. **写入 AI 对话上下文**（``LLM_CONTEXT_INJECT_ENABLED``）：把成功解析的内容摘要写入 AstrBot 当前会话历史（兼容 4.30+ ``add_message_pair`` 与旧版 ``update_conversation``）。
"""

from __future__ import annotations

import asyncio
from collections import OrderedDict
from dataclasses import dataclass, field
import html
import json
import re
import time
from typing import Any

from astrbot.api import logger
import astrbot.api.message_components as Comp

from .config import get_config
from .data import (
    AudioContent,
    ImageContent,
    ParseResult,
    VideoContent,
    clean_url,
)
from .delivery import DeliveryService
from .music.share_card import is_card_component, text_card_payloads
from .task import PathTask

URL_PATTERN = re.compile(r"https?://[^\s'\"<>]+")
_CQ_TAG_PATTERN = re.compile(r"\[CQ:[^\]]*\]")

PARSE_TRIGGER_KEYWORDS = frozenset({"解析", "解析一下", "解析下", "帮我解析", "parse"})
CARD_IMAGE_KEYWORDS = frozenset({"原图", "取原图", "拿原图", "看原图", "查看原图", "发原图"})
CARD_LINK_KEYWORDS = frozenset(
    {"链接", "原链接", "取链接", "拿链接", "看链接", "查看链接", "发链接", "源链接", "link", "url"}
)

# status -> (OneBot emoji_id, native unicode emoji)
REACTION_EMOJI_MAP: dict[str, tuple[str, str]] = {
    "resolving": ("424", "👀"),
    "done": ("144", "🎉"),
    "fail": ("10060", "❌"),
}

MAX_RECORDS_PER_SCOPE = 16
MAX_RECORDS_GLOBAL = 256
_DEFAULT_RECORD_TTL_SECONDS = 1800
_TIME_PROXIMITY_SECONDS = 30.0
_REACTION_TIMEOUT_SECONDS = 3.0
_GET_MSG_TIMEOUT_SECONDS = 5.0


def _cfg_bool(key: str, default: bool) -> bool:
    """安全读取布尔配置项；未初始化配置或测试桩环境自动回退默认值。"""
    try:
        cfg = get_config()
    except Exception:
        return default
    try:
        value = getattr(cfg, key, default)
    except Exception:
        return default
    if value is None:
        return default
    if isinstance(value, str):
        lowered = value.strip().lower()
        if not lowered:
            return default
        if lowered in {"true", "1", "yes", "on"}:
            return True
        if lowered in {"false", "0", "no", "off"}:
            return False
        return default
    return bool(value)


def _cfg_int(key: str, default: int) -> int:
    try:
        cfg = get_config()
        value = getattr(cfg, key, default)
        return int(value)
    except Exception:
        return default


def unwrap_event(event: Any) -> Any:
    """解包 ``_EventUrlWrapper`` 等轻量包装器，拿到真实平台事件对象。"""
    current = event
    for _ in range(4):
        inner = getattr(current, "_event", None)
        if inner is None or inner is current:
            break
        current = inner
    return current


def _event_messages(event: Any) -> list[Any]:
    real = unwrap_event(event)
    getter = getattr(real, "get_messages", None)
    if callable(getter):
        try:
            msgs = getter()
            if isinstance(msgs, (list, tuple)):
                return list(msgs)
        except Exception:
            pass
    msg_obj = getattr(real, "message_obj", None)
    msgs = getattr(msg_obj, "message", None)
    if isinstance(msgs, (list, tuple)):
        return list(msgs)
    return []


def _component_kind(comp: Any) -> str:
    if isinstance(comp, dict):
        raw = comp.get("type", "")
    else:
        raw = getattr(comp, "type", "")
        if not raw:
            raw = type(comp).__name__
    text = str(getattr(raw, "value", raw) or "").strip()
    if "." in text:
        text = text.rsplit(".", 1)[-1]
    return text.lower()


def _is_component(comp: Any, attr_name: str, kind_name: str) -> bool:
    cls = getattr(Comp, attr_name, None)
    if isinstance(cls, type) and isinstance(comp, cls):
        return True
    return _component_kind(comp) == kind_name


def _is_private(event: Any) -> bool:
    real = unwrap_event(event)
    checker = getattr(real, "is_private_chat", None)
    if callable(checker):
        try:
            return bool(checker())
        except Exception:
            pass
    getter = getattr(real, "get_group_id", None)
    if callable(getter):
        try:
            return not bool(str(getter() or "").strip())
        except Exception:
            pass
    return True


def _self_id_str(event: Any) -> str:
    real = unwrap_event(event)
    getter = getattr(real, "get_self_id", None)
    if callable(getter):
        try:
            return str(getter() or "").strip()
        except Exception:
            return ""
    msg_obj = getattr(real, "message_obj", None)
    return str(getattr(msg_obj, "self_id", "") or "").strip()


def extract_reply_component(event: Any) -> Any | None:
    """从消息段链中提取首条 ``Reply``（引用）组件。"""
    for comp in _event_messages(event):
        if _is_component(comp, "Reply", "reply"):
            return comp
    return None


def _at_target(comp: Any) -> str:
    if isinstance(comp, dict):
        data = comp.get("data") if isinstance(comp.get("data"), dict) else comp
        return str(data.get("qq") or data.get("id") or "").strip()
    return str(getattr(comp, "qq", None) or getattr(comp, "id", "") or "").strip()


def is_explicit_at_self(event: Any) -> bool:
    """消息中是否包含明确 ``@机器人`` 的 ``At`` 消息段。"""
    self_id = _self_id_str(event)
    if not self_id:
        return False
    for comp in _event_messages(event):
        if _is_component(comp, "At", "at"):
            if _at_target(comp) == self_id:
                return True
    return False


def has_at_all(event: Any) -> bool:
    """消息中是否包含 ``@全体成员``。"""
    for comp in _event_messages(event):
        if _is_component(comp, "AtAll", "atall") or _component_kind(comp) == "at_all":
            return True
        if _is_component(comp, "At", "at") and _at_target(comp).lower() == "all":
            return True
    return False


def has_consumed_wake_prefix(event: Any) -> bool:
    """AstrBot WakingStage 是否消费了唤醒前缀。"""
    real = unwrap_event(event)
    getter = getattr(real, "get_extra", None)
    if callable(getter):
        try:
            return bool(getter("_consumed_wake_prefix"))
        except Exception:
            return False
    return False


def is_reply_to_self(event: Any) -> bool:
    """当前消息是否引用了机器人自己发送的消息。"""
    self_id = _self_id_str(event)
    if not self_id:
        return False
    reply = extract_reply_component(event)
    if reply is None:
        return False
    sender_id = str(getattr(reply, "sender_id", None) or getattr(reply, "qq", "") or "").strip()
    if not sender_id and isinstance(reply, dict):
        data = reply.get("data") if isinstance(reply.get("data"), dict) else reply
        sender_id = str(data.get("sender_id") or data.get("qq") or "").strip()
    return bool(sender_id and sender_id == self_id)


def is_addressed_in_group(event: Any) -> bool:
    """群聊中用户是否在主动呼唤机器人（``@机器人``、唤醒前缀或引用机器人消息）。"""
    if is_explicit_at_self(event) or has_consumed_wake_prefix(event) or is_reply_to_self(event):
        return True
    real = unwrap_event(event)
    if bool(getattr(real, "is_at_or_wake_command", False)):
        return not has_at_all(real)
    return False


def should_skip_for_group_at(event: Any) -> bool:
    """当启用「群聊仅 @ 触发解析」且当前是未呼唤机器人的群消息时返回 True。"""
    if not _cfg_bool("REQUIRE_AT_IN_GROUP", False):
        return False
    if _is_private(event):
        return False
    return not is_addressed_in_group(event)


def extract_reply_user_text(event: Any) -> str:
    """提取用户在引用消息中实际输入的纯文本（剥除 Reply/At 噪声与已消费唤醒前缀）。"""
    real = unwrap_event(event)
    plain_parts: list[str] = []
    for comp in _event_messages(real):
        if _is_component(comp, "Plain", "plain") or _component_kind(comp) == "text":
            if isinstance(comp, dict):
                data = comp.get("data") if isinstance(comp.get("data"), dict) else comp
                txt = str(data.get("text") or "")
            else:
                txt = str(getattr(comp, "text", "") or "")
            if txt.strip():
                plain_parts.append(txt.strip())

    if plain_parts:
        combined = " ".join(plain_parts).strip()
        getter = getattr(real, "get_extra", None)
        if callable(getter):
            try:
                consumed = str(getter("_consumed_wake_prefix") or "")
            except Exception:
                consumed = ""
            if consumed and combined.startswith(consumed):
                combined = combined[len(consumed):].strip()
        return combined

    return str(getattr(real, "message_str", "") or "").strip()


def classify_card_action(text: str) -> str | None:
    """识别回复分享卡片时的动作关键词（``images`` / ``links`` / ``None``）。"""
    norm = (text or "").strip().lstrip("/").strip().lower()
    if not norm:
        return None
    if norm in CARD_IMAGE_KEYWORDS:
        return "images"
    if norm in CARD_LINK_KEYWORDS:
        return "links"
    return None


def is_reply_parse_trigger(event: Any, text: str) -> bool:
    """判断一条引用消息是否满足「触发引用解析」的条件。"""
    stripped = (text or "").strip()
    has_slash = stripped.startswith("/")
    norm = stripped.lstrip("/").strip().lower()
    if _is_private(event):
        return norm in PARSE_TRIGGER_KEYWORDS
    addressed = is_explicit_at_self(event) or has_consumed_wake_prefix(event)
    if addressed:
        return norm == "" or norm in PARSE_TRIGGER_KEYWORDS
    if _cfg_bool("REQUIRE_AT_IN_GROUP", False):
        return has_slash and norm in PARSE_TRIGGER_KEYWORDS
    return norm in PARSE_TRIGGER_KEYWORDS


def _collect_from_segment(comp: Any, plugin: Any, links: list[str], texts: list[str]) -> None:
    if isinstance(comp, dict):
        seg_type = _component_kind(comp)
        data = comp.get("data") if isinstance(comp.get("data"), dict) else comp
        if is_card_component(seg_type):
            raw = data.get("data", data)
            links.extend(plugin._extract_links_from_json(raw))
        elif seg_type in {"text", "plain"}:
            txt = str(data.get("text") or "").strip()
            if txt:
                texts.append(txt)
                for payload in text_card_payloads(txt):
                    links.extend(plugin._extract_links_from_json(payload))
                links.extend(URL_PATTERN.findall(txt))
        return

    kind = getattr(comp, "type", None)
    json_cls = getattr(Comp, "Json", ())
    if is_card_component(kind) or (isinstance(json_cls, type) and isinstance(comp, json_cls)):
        raw = getattr(comp, "data", None)
        links.extend(plugin._extract_links_from_json(raw))
        return

    if _is_component(comp, "Plain", "plain") or _component_kind(comp) == "text":
        txt = str(getattr(comp, "text", "") or "").strip()
        if txt:
            texts.append(txt)
            for payload in text_card_payloads(txt):
                links.extend(plugin._extract_links_from_json(payload))
            links.extend(URL_PATTERN.findall(txt))


async def extract_quoted_candidates(event: Any, reply: Any, plugin: Any) -> list[str]:
    """从被引用消息提取按优先级排列的候选 URL / 原文文本。

    优先使用 ``Reply.chain`` 与 ``Reply.message_str``；仅在两者均未提供任何文本或链接时，
    才对 OneBot 平台惰性调用一次 ``get_msg`` 回补原文。
    """
    real = unwrap_event(event)
    links: list[str] = []
    texts: list[str] = []

    chain = getattr(reply, "chain", None)
    if chain is None and isinstance(reply, dict):
        data = reply.get("data") if isinstance(reply.get("data"), dict) else reply
        chain = data.get("chain")
    for seg in chain or ():
        _collect_from_segment(seg, plugin, links, texts)

    for attr in ("message_str", "text"):
        raw = getattr(reply, attr, None)
        if not raw and isinstance(reply, dict):
            data = reply.get("data") if isinstance(reply.get("data"), dict) else reply
            raw = data.get(attr)
        text_val = str(raw or "").strip()
        if text_val:
            texts.append(text_val)
            for payload in text_card_payloads(text_val):
                links.extend(plugin._extract_links_from_json(payload))
            links.extend(URL_PATTERN.findall(text_val))

    if not links and not texts and DeliveryService.is_onebot(real):
        reply_id = getattr(reply, "id", None)
        if reply_id is None and isinstance(reply, dict):
            data = reply.get("data") if isinstance(reply.get("data"), dict) else reply
            reply_id = data.get("id")
        bot = getattr(real, "bot", None)
        call_action = getattr(bot, "call_action", None)
        if reply_id and callable(call_action):
            mid: Any = str(reply_id).strip()
            if mid.lstrip("-").isdigit():
                mid = int(mid)
            try:
                ret = await asyncio.wait_for(
                    call_action("get_msg", message_id=mid),
                    timeout=_GET_MSG_TIMEOUT_SECONDS,
                )
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.debug("[denia_share] 引用 get_msg 回补失败", exc_info=True)
                ret = None
            if isinstance(ret, dict):
                msg_data = ret.get("message")
                if isinstance(msg_data, list):
                    for seg in msg_data:
                        _collect_from_segment(seg, plugin, links, texts)
                elif isinstance(msg_data, str) and msg_data.strip():
                    raw_msg = html.unescape(msg_data.strip())
                    for payload in text_card_payloads(raw_msg):
                        links.extend(plugin._extract_links_from_json(payload))
                    links.extend(URL_PATTERN.findall(raw_msg))
                    plain_only = _CQ_TAG_PATTERN.sub(" ", raw_msg).strip()
                    if plain_only:
                        texts.append(plain_only)
                raw_fallback = ret.get("raw_message")
                if not links and not texts and isinstance(raw_fallback, str) and raw_fallback.strip():
                    unescaped = html.unescape(raw_fallback.strip())
                    links.extend(URL_PATTERN.findall(unescaped))
                    plain_only = _CQ_TAG_PATTERN.sub(" ", unescaped).strip()
                    if plain_only:
                        texts.append(plain_only)

    prioritized = plugin._prioritize_card_links(links) if links else []
    candidates: list[str] = []
    for item in [*prioritized, *texts]:
        cleaned = str(item or "").strip()
        if cleaned and cleaned not in candidates:
            candidates.append(cleaned)
    return candidates


def _extra_http_links(text: str | None, existing: set[str], limit: int = 6) -> list[str]:
    found: list[str] = []
    if not text:
        return found
    for raw in URL_PATTERN.findall(str(text)):
        trimmed = raw.rstrip(".,;:!?)）】》」』'\"")
        cleaned = clean_url(trimmed)
        if not cleaned or not cleaned.startswith(("http://", "https://")):
            continue
        if cleaned in existing:
            continue
        existing.add(cleaned)
        found.append(cleaned)
        if len(found) >= limit:
            break
    return found


def collect_result_links(result: ParseResult) -> list[tuple[str, str]]:
    """收集分享结果中的有效 HTTP(S) 原始链接及来源标签。"""
    entries: list[tuple[str, str]] = []
    seen: set[str] = set()

    main_url = clean_url(result.url)
    if main_url and main_url.startswith(("http://", "https://")):
        seen.add(main_url)
        entries.append(("原链接", main_url))

    repost = getattr(result, "repost", None)
    if repost is not None:
        repost_url = clean_url(repost.url)
        if repost_url and repost_url.startswith(("http://", "https://")) and repost_url not in seen:
            seen.add(repost_url)
            entries.append(("原帖链接", repost_url))

    for link in _extra_http_links(result.text, seen, limit=6):
        entries.append(("正文链接", link))
    if repost is not None and len(entries) < 8:
        for link in _extra_http_links(repost.text, seen, limit=8 - len(entries)):
            entries.append(("原帖正文链接", link))

    return entries


def collect_result_images(result: ParseResult) -> tuple[list[ImageContent], list[PathTask]]:
    """收集分享结果的原图列表；无图集时提取视频/音频封面作为保底图片。"""
    images: list[ImageContent] = []
    covers: list[PathTask] = []
    seen_img_tasks: set[int] = set()
    seen_cover_tasks: set[int] = set()

    nodes = [result]
    if getattr(result, "repost", None) is not None:
        nodes.append(result.repost)

    for node in nodes:
        for img in node.img_contents:
            tid = id(img.path_task)
            if tid not in seen_img_tasks:
                seen_img_tasks.add(tid)
                images.append(img)
        for gra in node.graphics:
            if isinstance(gra, ImageContent):
                tid = id(gra.path_task)
                if tid not in seen_img_tasks:
                    seen_img_tasks.add(tid)
                    images.append(gra)
        for cont in node.contents:
            if isinstance(cont, (VideoContent, AudioContent)) and cont.cover is not None:
                tid = id(cont.cover)
                if tid not in seen_cover_tasks:
                    seen_cover_tasks.add(tid)
                    covers.append(cont.cover)

    return images, covers


@dataclass(slots=True)
class CardRecord:
    """最近发出的单次解析结果追踪条目，供引用回复卡片取原图/原链接使用。"""

    scope: str
    cache_key: str
    result: ParseResult
    sent_mono: float
    sent_ts: float
    url: str = ""
    title: str = ""
    message_ids: set[str] = field(default_factory=set)


class CardReplyStore:
    """按物理会话范围保留近期已发送结果（内存 LRU/FIFO + TTL 自动过期）。"""

    def __init__(
        self,
        *,
        max_per_scope: int = MAX_RECORDS_PER_SCOPE,
        max_global: int = MAX_RECORDS_GLOBAL,
        clock: Any = time.monotonic,
    ) -> None:
        self._max_per_scope = max(1, int(max_per_scope))
        self._max_global = max(1, int(max_global))
        self._clock = clock
        self._scopes: dict[str, OrderedDict[str, CardRecord]] = {}
        self._order: list[tuple[str, str]] = []
        self._seq = 0

    def _ttl_seconds(self) -> int:
        configured = _cfg_int("RESULT_CACHE_TTL_SECONDS", 600)
        return max(_DEFAULT_RECORD_TTL_SECONDS, configured)

    def _prune(self, now: float | None = None) -> None:
        cutoff = (float(self._clock()) if now is None else now) - self._ttl_seconds()
        for scope in list(self._scopes):
            bucket = self._scopes[scope]
            stale = [rid for rid, rec in bucket.items() if rec.sent_mono < cutoff]
            for rid in stale:
                bucket.pop(rid, None)
            if not bucket:
                self._scopes.pop(scope, None)
        self._order = [
            (scope, rid)
            for scope, rid in self._order
            if scope in self._scopes and rid in self._scopes[scope]
        ]

    @staticmethod
    def scope_of(event: Any, plugin: Any) -> str:
        real = unwrap_event(event)
        confirm = getattr(plugin, "_confirm", None)
        scope_fn = getattr(confirm, "scope_of", None)
        if callable(scope_fn):
            try:
                scope = scope_fn(real)
                if scope:
                    return str(scope)
            except Exception:
                pass
        return str(plugin._event_scope(real))

    def clear(self) -> None:
        self._scopes.clear()
        self._order.clear()

    def record(
        self,
        event: Any,
        plugin: Any,
        cache_key: str,
        result: ParseResult,
        *,
        message_id: str | None = None,
        now_mono: float | None = None,
        now_ts: float | None = None,
    ) -> CardRecord:
        """登记一次已投递结果。"""
        mono = float(self._clock()) if now_mono is None else now_mono
        ts = time.time() if now_ts is None else now_ts
        self._prune(now=mono)
        scope = self.scope_of(event, plugin)
        bucket = self._scopes.setdefault(scope, OrderedDict())

        # 若同一会话里刚记过同 cache_key，先移出再插到最新端。
        existing_ids = [rid for rid, rec in bucket.items() if rec.cache_key == cache_key]
        merged_mids: set[str] = set()
        for rid in existing_ids:
            old = bucket.pop(rid)
            merged_mids.update(old.message_ids)
        if message_id:
            merged_mids.add(str(message_id).strip())

        self._seq += 1
        rec_id = f"r{self._seq}"
        rec = CardRecord(
            scope=scope,
            cache_key=cache_key,
            result=result,
            sent_mono=mono,
            sent_ts=ts,
            url=str(clean_url(result.url) or result.url or "").strip(),
            title=str(result.title or "").strip(),
            message_ids=merged_mids,
        )
        bucket[rec_id] = rec
        self._order.append((scope, rec_id))

        while len(bucket) > self._max_per_scope:
            bucket.popitem(last=False)

        while sum(len(b) for b in self._scopes.values()) > self._max_global and self._order:
            oldest_scope, oldest_rid = self._order.pop(0)
            target = self._scopes.get(oldest_scope)
            if target is not None:
                target.pop(oldest_rid, None)
                if not target:
                    self._scopes.pop(oldest_scope, None)

        return rec

    def find_for_reply(self, event: Any, plugin: Any, reply: Any) -> CardRecord | None:
        """按四级策略定位当前 ``Reply`` 指向的卡片结果。"""
        self._prune()
        scope = self.scope_of(event, plugin)
        bucket = self._scopes.get(scope)
        if not bucket:
            return None

        self_id = _self_id_str(event)
        reply_sender = str(getattr(reply, "sender_id", None) or getattr(reply, "qq", "") or "").strip()
        if not reply_sender and isinstance(reply, dict):
            data = reply.get("data") if isinstance(reply.get("data"), dict) else reply
            reply_sender = str(data.get("sender_id") or data.get("qq") or "").strip()

        # 绝对不劫持用户回复其他群友消息时的「原图/链接」。
        if self_id and reply_sender and reply_sender != "0" and reply_sender != self_id:
            return None

        reply_id = str(getattr(reply, "id", "") or "").strip()
        if not reply_id and isinstance(reply, dict):
            data = reply.get("data") if isinstance(reply.get("data"), dict) else reply
            reply_id = str(data.get("id") or "").strip()

        records = list(reversed(list(bucket.values())))
        matched: CardRecord | None = None

        # Tier 1: 精确 message_id 命中（已记忆或适配器补回）
        if reply_id:
            for rec in records:
                if reply_id in rec.message_ids:
                    matched = rec
                    break

        # Tier 2: 被引用文本匹配（文本模式或带摘要的转发消息）
        if matched is None:
            reply_text = str(getattr(reply, "message_str", None) or getattr(reply, "text", "") or "").strip()
            if reply_text:
                for rec in records:
                    if rec.url and rec.url in reply_text:
                        matched = rec
                        break
                    if rec.title and len(rec.title) >= 4 and rec.title in reply_text:
                        matched = rec
                        break

        # Tier 3: 发送时间戳邻近匹配（卡片发送后 30 秒内最接近者）
        if matched is None:
            raw_time = getattr(reply, "time", 0)
            if not raw_time and isinstance(reply, dict):
                data = reply.get("data") if isinstance(reply.get("data"), dict) else reply
                raw_time = data.get("time", 0)
            try:
                reply_ts = float(raw_time or 0)
            except (TypeError, ValueError):
                reply_ts = 0.0
            if reply_ts > 0:
                best_diff = _TIME_PROXIMITY_SECONDS + 1.0
                for rec in records:
                    diff = abs(rec.sent_ts - reply_ts)
                    if diff <= _TIME_PROXIMITY_SECONDS and diff < best_diff:
                        best_diff = diff
                        matched = rec

        # Tier 4: 已确认为回复机器人消息（或匿名图片卡片引用）时回落最近一条结果
        if matched is None:
            chain = getattr(reply, "chain", None) or ()
            has_media_seg = any(
                _is_component(seg, "Image", "image") or _is_component(seg, "Forward", "forward")
                for seg in chain
            )
            if (self_id and reply_sender == self_id) or (reply_sender in {"", "0"} and has_media_seg):
                matched = records[0]

        if matched is not None and reply_id:
            matched.message_ids.add(reply_id)
        return matched


class ReactionSession:
    """解析生命周期的表情回应控制器。

    仅在 OneBot v11 或重写了 ``react()`` 的平台子类上发送原生回应；
    **绝不调用** ``AstrMessageEvent.react`` 默认实现（那会在群里刷纯文本表情消息）。
    """

    def __init__(self, event: Any) -> None:
        self._event = unwrap_event(event)
        self._mode, self._message_id = self._detect_capability(self._event)
        self._started = False
        self._finished = False

    @staticmethod
    def _detect_capability(event: Any) -> tuple[str, Any]:
        if DeliveryService.is_onebot(event):
            bot = getattr(event, "bot", None)
            call_action = getattr(bot, "call_action", None)
            msg_id = getattr(getattr(event, "message_obj", None), "message_id", None)
            if callable(call_action) and msg_id not in (None, ""):
                return "onebot", msg_id
            return "none", None

        cls_react = getattr(type(event), "react", None)
        if not callable(cls_react):
            return "none", None
        if getattr(cls_react, "__qualname__", "") == "AstrMessageEvent.react":
            return "none", None
        try:
            from astrbot.api.event import AstrMessageEvent

            base_react = getattr(AstrMessageEvent, "react", None)
            if base_react is not None and cls_react is base_react:
                return "none", None
        except Exception:
            pass
        return "native", None

    @staticmethod
    def _normalize_onebot_msg_id(msg_id: Any) -> Any:
        if isinstance(msg_id, int):
            return msg_id
        text = str(msg_id or "").strip()
        if text.lstrip("-").isdigit():
            try:
                return int(text)
            except ValueError:
                return text
        return text

    async def _onebot_emoji_like(self, emoji_id: str, *, set_like: bool | None = None) -> bool:
        bot = getattr(self._event, "bot", None)
        call_action = getattr(bot, "call_action", None)
        if not callable(call_action):
            return False
        payload: dict[str, Any] = {
            "message_id": self._normalize_onebot_msg_id(self._message_id),
            "emoji_id": str(emoji_id),
        }
        if set_like is not None:
            payload["set"] = bool(set_like)
        try:
            await asyncio.wait_for(
                call_action("set_msg_emoji_like", **payload),
                timeout=_REACTION_TIMEOUT_SECONDS,
            )
            return True
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.debug("[denia_share] OneBot 表情回应失败（可能协议端不支持）", exc_info=True)
            return False

    async def start(self) -> None:
        """贴上「处理中」状态表情；去重拦截与无能力平台静默跳过。"""
        if self._started or self._mode == "none" or not _cfg_bool("REACTION_ENABLED", True):
            return
        emoji_id, unicode_emoji = REACTION_EMOJI_MAP["resolving"]
        if self._mode == "onebot":
            self._started = await self._onebot_emoji_like(emoji_id)
            return
        try:
            await asyncio.wait_for(
                self._event.react(unicode_emoji),
                timeout=_REACTION_TIMEOUT_SECONDS,
            )
            self._started = True
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.debug("[denia_share] 原生表情回应失败，忽略", exc_info=True)

    async def finish(self, status: str | None) -> None:
        """结束回应：先尝试撤回处理中表情，再按 ``done`` / ``fail`` 切换最终表情（``None`` 仅清理）。"""
        if not self._started or self._finished or self._mode == "none":
            return
        self._finished = True
        if self._mode == "onebot":
            resolving_id, _ = REACTION_EMOJI_MAP["resolving"]
            await self._onebot_emoji_like(resolving_id, set_like=False)
            if status in ("done", "fail"):
                target_id, _ = REACTION_EMOJI_MAP[status]
                await self._onebot_emoji_like(target_id)
            return

        if status in ("done", "fail"):
            _, unicode_emoji = REACTION_EMOJI_MAP[status]
            try:
                await asyncio.wait_for(
                    self._event.react(unicode_emoji),
                    timeout=_REACTION_TIMEOUT_SECONDS,
                )
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.debug("[denia_share] 原生结束表情回应失败，忽略", exc_info=True)
        elif status is None:
            # Telegram 原生 react(None) 可撤销机器人已贴表情；Discord/飞书传 None 会报错，跳过。
            try:
                platform_name = str(self._event.get_platform_name() or "").lower()
            except Exception:
                platform_name = ""
            if "telegram" in platform_name:
                try:
                    await asyncio.wait_for(
                        self._event.react(None),
                        timeout=_REACTION_TIMEOUT_SECONDS,
                    )
                except asyncio.CancelledError:
                    raise
                except Exception:
                    logger.debug("[denia_share] 清理 Telegram 回应失败，忽略", exc_info=True)


def build_llm_context_summary(result: ParseResult) -> str:
    """构建写入 AstrBot 会话历史的简洁摘要（仅含公开信息，不泄露本地路径或凭据）。"""
    lines = ["[希望解析器已解析链接]", f"平台: {result.platform.display_name}"]
    if result.title:
        lines.append(f"标题: {str(result.title).strip()[:200]}")
    if result.author and result.author.name:
        lines.append(f"作者: {str(result.author.name).strip()[:100]}")
    cleaned = clean_url(result.url)
    if cleaned:
        lines.append(f"链接: {cleaned}")
    if result.text:
        body = " ".join(str(result.text).split())
        if len(body) > 800:
            body = body[:799] + "…"
        if body:
            lines.append(f"正文: {body}")

    meta_parts: list[str] = []
    if result.extra.get("duration"):
        meta_parts.append(f"时长 {result.extra['duration']}")
    if result.extra.get("stats_line"):
        meta_parts.append(str(result.extra["stats_line"]))
    if result.extra.get("info"):
        info_txt = " ".join(str(result.extra["info"]).split())
        if len(info_txt) > 400:
            info_txt = info_txt[:399] + "…"
        meta_parts.append(info_txt)
    if meta_parts:
        lines.append("信息: " + " · ".join(meta_parts))

    images, _ = collect_result_images(result)
    videos = sum(1 for c in result.contents if isinstance(c, VideoContent))
    audios = sum(1 for c in result.contents if isinstance(c, AudioContent))
    media_counts: list[str] = []
    if images:
        media_counts.append(f"图片 {len(images)} 张")
    if videos:
        media_counts.append(f"视频 {videos} 个")
    if audios:
        media_counts.append(f"音频 {audios} 个")
    if media_counts:
        lines.append("媒体: " + "、".join(media_counts))

    repost = getattr(result, "repost", None)
    if repost is not None:
        repost_head = repost.title or (repost.author.name if repost.author else "") or clean_url(repost.url) or ""
        repost_body = " ".join(str(repost.text or "").split())[:300]
        combined_repost = " | ".join(part for part in (repost_head, repost_body) if part)
        if combined_repost:
            lines.append(f"转发原帖: {combined_repost[:400]}")

    summary = "\n".join(lines)
    if len(summary) > 2000:
        summary = summary[:1999] + "…"
    return summary


async def inject_parse_result_to_context(
    context: Any,
    event: Any,
    source_text: str,
    result: ParseResult,
) -> bool:
    """将成功解析的结果摘要写入当前会话的 AstrBot LLM 对话历史。"""
    if not _cfg_bool("LLM_CONTEXT_INJECT_ENABLED", False):
        return False

    conv_mgr = getattr(context, "conversation_manager", None)
    if conv_mgr is None:
        return False

    real = unwrap_event(event)
    umo = str(getattr(real, "unified_msg_origin", "") or "").strip()
    if not umo:
        return False

    try:
        cid = await conv_mgr.get_curr_conversation_id(umo)
        if not cid:
            platform_id = ""
            getter = getattr(real, "get_platform_id", None)
            if callable(getter):
                platform_id = str(getter() or "").strip()
            try:
                cid = await conv_mgr.new_conversation(umo, platform_id=platform_id or None)
            except TypeError:
                cid = await conv_mgr.new_conversation(umo)
        if not cid:
            return False

        user_text = str(source_text or clean_url(result.url) or "分享链接").strip()
        if len(user_text) > 500:
            user_text = user_text[:500]
        summary = build_llm_context_summary(result)
        user_msg = {"role": "user", "content": user_text}
        assistant_msg = {"role": "assistant", "content": summary}

        add_pair = getattr(conv_mgr, "add_message_pair", None)
        if callable(add_pair):
            await add_pair(cid, user_msg, assistant_msg)
            return True

        # 兼容未提供 add_message_pair 的旧版 AstrBot ConversationManager。
        get_conv = getattr(conv_mgr, "get_conversation", None)
        update_conv = getattr(conv_mgr, "update_conversation", None)
        if callable(get_conv) and callable(update_conv):
            conv = await get_conv(umo, cid)
            raw_hist = getattr(conv, "history", None)
            if isinstance(raw_hist, str):
                try:
                    history = json.loads(raw_hist)
                except ValueError:
                    history = []
            elif isinstance(raw_hist, list):
                history = list(raw_hist)
            else:
                history = []
            if not isinstance(history, list):
                history = []
            history.extend([user_msg, assistant_msg])
            await update_conv(umo, cid, history=history)
            return True
    except asyncio.CancelledError:
        raise
    except Exception as exc:
        logger.warning(f"[denia_share] 解析结果写入 AI 对话历史失败: {type(exc).__name__}")
    return False
