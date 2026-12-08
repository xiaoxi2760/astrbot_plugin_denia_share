# 本文件参考 astrbot_plugin_rika_share（MIT License）的分群稀疏覆写设计实现，
# 上游项目：https://github.com/iris1598/astrbot_plugin_rika_share
# 本仓库对其做过适配；完整归属与许可证见项目根目录 README「许可与致谢」。

"""分群 / 分会话稀疏配置覆写管理与持久化。

设计约束：
1. **白名单严格限制**：只允许覆写 :data:`GROUP_OVERRIDABLE_KEYS` 中声明的
   零重解析代价项（开关、交互行为、输出模式、卡片渲染、聚合/去重策略）；
   Cookie、Token、代理、清晰度、缓存路径等一律只读全局配置，从而保证
   **跨群 100% 复用解析结果缓存与媒体缓存，零重解析代价**。
2. **稀疏存储 + 只读启动**：未覆写字段一律继承全局配置；初始化时仅当
   ``group_configs.json`` 已存在才读取，绝不在构造或查询阶段写盘或建目录。
"""

from __future__ import annotations

from datetime import datetime
import fnmatch
import json
import os
from pathlib import Path
import threading
import time
from typing import Any

_FILE_NAME = "group_configs.json"
_SEEN_MAX = 256

#: 允许按群/会话覆盖的卡片渲染键（用于判断是否需要独立渲染器实例）。
RENDER_OVERRIDABLE_KEYS: tuple[str, ...] = (
    "RENDER_ENABLED",
    "RENDER_THEME",
    "RENDER_LAYOUT",
    "RENDER_WIDTH",
    "RENDER_COVER_FULL_SIZE",
    "RENDER_WATERMARK",
    "RENDER_SHOW_AVATAR",
    "RENDER_SHOW_PLAY_BUTTON",
    "RENDER_SHOW_AI_SUMMARY",
    "RENDER_ACCENT_COLOR",
)
_RENDER_OVERRIDABLE_SET: frozenset[str] = frozenset(RENDER_OVERRIDABLE_KEYS)

#: 允许按群/会话覆盖的零重解析代价配置键白名单。
GROUP_OVERRIDABLE_KEYS: tuple[str, ...] = (
    # 平台与行为
    "DISABLED_PLATFORMS",
    "SEND_ERROR_MESSAGES",
    "DUPLICATE_LINK_WINDOW_SECONDS",
    "DEDUP_HINT_TEXT",
    "SCREENSHOT_FALLBACK",
    "SCREENSHOT_FULL_PAGE",
    # 交互体验
    "REQUIRE_AT_IN_GROUP",
    "REPLY_PARSE_ENABLED",
    "REPLY_CARD_ACTIONS_ENABLED",
    "REACTION_ENABLED",
    "LLM_CONTEXT_INJECT_ENABLED",
    "LLM_MUSIC_SEARCH_TOOL_ENABLED",
    # 输出与投递
    "OUTPUT_TEXT_ENABLED",
    "OUTPUT_CARD_ENABLED",
    "OUTPUT_MEDIA_ENABLED",
    "MEDIA_DOWNLOAD_MODE",
    "AUDIO_SEND_MODE",
    "SEND_BACKGROUND_MUSIC",
    "AGGREGATION_MODE",
    "AGGREGATION_CONTENTS",
    "FORWARD_NODE_NICKNAME",
    "QQ_OFFICIAL_MEDIA_MODE",
    # 卡片渲染
    *RENDER_OVERRIDABLE_KEYS,
)
_GROUP_OVERRIDABLE_SET: frozenset[str] = frozenset(GROUP_OVERRIDABLE_KEYS)


def is_group_overridable(key: str) -> bool:
    """判断配置键是否允许按群覆写（严格限定零重解析代价项）。"""
    return key in _GROUP_OVERRIDABLE_SET


def is_render_override_key(key: str) -> bool:
    """判断配置键是否属于卡片渲染覆写项。"""
    return key in _RENDER_OVERRIDABLE_SET


def normalize_scope_id(raw: str | None) -> str:
    """规范化分群作用域标识。

    - ``""`` / ``"global"`` → ``""``（代表全局配置）；
    - 不含 ``":"`` 的纯群号 / ID（或 ``group:<id>``）→ ``"group:<id>"``；
    - 完整 ``umo``（``platform:type:session``）或通配规则保留原格式。
    """
    text = str(raw or "").strip()
    if not text or text.lower() == "global":
        return ""
    if ":" not in text:
        return f"group:{text}"
    return text


def _extract_group_id(umo: str | None, group_id: str | None = None) -> str:
    gid = str(group_id or "").strip()
    if gid:
        return gid
    raw = str(umo or "").strip()
    parts = raw.split(":", 2)
    if len(parts) == 3 and "group" in parts[1].lower():
        return parts[2].strip()
    return ""


def _split_umo_or_none(raw: str) -> tuple[str, str, str] | None:
    parts = raw.split(":", 2)
    if len(parts) != 3:
        return None
    return parts[0], parts[1], parts[2]


def _match_wildcard_umo(pattern: str, umo: str) -> bool:
    pat_parts = _split_umo_or_none(pattern)
    umo_parts = _split_umo_or_none(umo)
    if pat_parts is None or umo_parts is None:
        return False
    return all(
        p == "" or fnmatch.fnmatchcase(target, p)
        for p, target in zip(pat_parts, umo_parts)
    )


def _validate_override(key: str, raw: Any) -> tuple[Any, str | None]:
    if not is_group_overridable(key):
        return None, f"{key}：不支持按群覆写（可能影响缓存或凭据共享）"
    from .config import _ITEM_BY_KEY, coerce_value

    item = _ITEM_BY_KEY.get(key)
    if item is None:
        return None, f"未知配置项：{key}"
    return coerce_value(item, raw)


class GroupConfigManager:
    """按群组 / 会话 UMO 管理稀疏配置覆写与近期活跃群记录。"""

    def __init__(self, config_dir: Path) -> None:
        self.config_dir = Path(config_dir)
        self.file_path = self.config_dir / _FILE_NAME
        self._lock = threading.RLock()
        self._groups: dict[str, dict[str, Any]] = {}
        self._seen: dict[str, dict[str, Any]] = {}
        self.load()

    def load(self) -> None:
        """从磁盘加载分群配置并做白名单/类型校验（文件不存在时纯只读返回）。"""
        with self._lock:
            self._groups = {}
            if not self.file_path.exists():
                return
            try:
                raw = json.loads(self.file_path.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                from astrbot.api import logger

                logger.warning(
                    f"[denia_share] 读取分群配置 {self.file_path} 失败，已使用空配置",
                    exc_info=True,
                )
                return

            entries = raw.get("groups") if isinstance(raw, dict) else None
            if not isinstance(entries, dict):
                return

            for raw_scope, node in entries.items():
                scope_id = normalize_scope_id(raw_scope)
                if not scope_id or not isinstance(node, dict):
                    continue
                raw_overrides = node.get("overrides")
                if not isinstance(raw_overrides, dict):
                    continue
                cleaned: dict[str, Any] = {}
                for key, value in raw_overrides.items():
                    if not is_group_overridable(key):
                        continue
                    coerced, error = _validate_override(key, value)
                    if error is None:
                        cleaned[key] = coerced
                label = str(node.get("label") or "").strip()[:48]
                if not cleaned and not label:
                    continue
                self._groups[scope_id] = {
                    "label": label,
                    "overrides": cleaned,
                    "updated_at": str(node.get("updated_at") or ""),
                }

    def _save_locked(self) -> bool:
        try:
            self.config_dir.mkdir(parents=True, exist_ok=True)
            payload = {"version": 1, "groups": self._groups}
            data = json.dumps(payload, ensure_ascii=False, indent=2)
            tmp = self.file_path.with_name(f".{self.file_path.name}.{os.getpid()}.tmp")
            tmp.write_text(data, encoding="utf-8")
            tmp.replace(self.file_path)
            return True
        except OSError:
            from astrbot.api import logger

            logger.exception("[denia_share] 写入分群配置失败")
            return False

    # ==================== 运行期读取 ==================== #

    def resolve_overrides(
        self,
        umo: str | None,
        group_id: str | None = None,
    ) -> tuple[str | None, dict[str, Any]]:
        """解析 ``(匹配到的作用域, 生效覆写字典)``，未命中任何规则返回 ``(None, {})``。

        匹配优先级：精确 UMO → ``group:<group_id>`` → 通配 UMO 规则（``*``）。
        """
        raw_umo = str(umo or "").strip()
        gid = _extract_group_id(raw_umo, group_id)

        with self._lock:
            if raw_umo and raw_umo in self._groups:
                return raw_umo, dict(self._groups[raw_umo]["overrides"])

            if gid:
                gid_scope = f"group:{gid}"
                if gid_scope in self._groups:
                    return gid_scope, dict(self._groups[gid_scope]["overrides"])

            if raw_umo:
                for scope_id in sorted(self._groups):
                    if "*" in scope_id and _match_wildcard_umo(scope_id, raw_umo):
                        return scope_id, dict(self._groups[scope_id]["overrides"])

        return None, {}

    def observe_scope(
        self,
        umo: str | None,
        group_id: str | None = None,
        label: str = "",
    ) -> None:
        """记录近期在事件中出现过的群/会话，方便 WebUI 下拉选择（纯内存，不写盘）。"""
        gid = _extract_group_id(umo, group_id)
        raw_umo = str(umo or "").strip()
        scope_id = f"group:{gid}" if gid else raw_umo
        if not scope_id:
            return
        with self._lock:
            now = time.time()
            entry = self._seen.get(scope_id)
            if entry is None:
                while len(self._seen) >= _SEEN_MAX:
                    oldest = next(iter(self._seen))
                    self._seen.pop(oldest, None)
                self._seen[scope_id] = {
                    "scope_id": scope_id,
                    "group_id": gid,
                    "umo": raw_umo,
                    "label": str(label or "").strip()[:48],
                    "last_seen": now,
                }
            else:
                if raw_umo:
                    entry["umo"] = raw_umo
                if label:
                    entry["label"] = str(label).strip()[:48]
                entry["last_seen"] = now

    # ==================== 管理与持久化接口 ==================== #

    def list_seen_scopes(self) -> list[dict[str, Any]]:
        with self._lock:
            return sorted(
                (dict(item) for item in self._seen.values()),
                key=lambda item: float(item.get("last_seen") or 0),
                reverse=True,
            )

    def list_profiles(self) -> list[dict[str, Any]]:
        """返回全部已配置的分群覆写条目。"""
        with self._lock:
            items: list[dict[str, Any]] = []
            for scope_id, node in sorted(self._groups.items()):
                overrides = dict(node.get("overrides") or {})
                items.append(
                    {
                        "scope_id": scope_id,
                        "label": node.get("label") or "",
                        "override_keys": sorted(overrides),
                        "override_count": len(overrides),
                        "overrides": overrides,
                        "updated_at": node.get("updated_at") or "",
                    }
                )
            return items

    def get_profile(self, scope_id: str) -> dict[str, Any]:
        """读取单个分群覆写配置；不存在时返回空覆写视图。"""
        sid = normalize_scope_id(scope_id)
        if not sid:
            return {
                "scope_id": "",
                "label": "全局默认",
                "override_keys": [],
                "overrides": {},
                "updated_at": "",
            }
        with self._lock:
            node = self._groups.get(sid)
            if not node:
                return {
                    "scope_id": sid,
                    "label": "",
                    "override_keys": [],
                    "overrides": {},
                    "updated_at": "",
                }
            overrides = dict(node.get("overrides") or {})
            return {
                "scope_id": sid,
                "label": node.get("label") or "",
                "override_keys": sorted(overrides),
                "overrides": overrides,
                "updated_at": node.get("updated_at") or "",
            }

    def upsert_overrides(
        self,
        scope_id: str,
        updates: dict[str, Any] | None = None,
        *,
        unset: list[str] | tuple[str, ...] | None = None,
        label: str | None = None,
    ) -> tuple[list[str], list[str], dict[str, Any]]:
        """新增、更新或撤回指定分群的稀疏覆写键。

        Returns:
            ``(changed_keys, errors, current_overrides)``
        """
        sid = normalize_scope_id(scope_id)
        if not sid:
            return [], ["缺少有效的群组标识（UMO 或群号）"], {}

        changed: list[str] = []
        errors: list[str] = []

        with self._lock:
            existed = sid in self._groups
            old_node = self._groups.get(sid) or {"label": "", "overrides": {}, "updated_at": ""}
            overrides: dict[str, Any] = dict(old_node.get("overrides") or {})
            node_label = str(old_node.get("label") or "")

            if label is not None:
                clean_label = str(label).strip()[:48]
                if node_label != clean_label:
                    node_label = clean_label
                    changed.append("label")

            for key in unset or ():
                if key in overrides:
                    overrides.pop(key, None)
                    changed.append(key)

            if updates is not None and not isinstance(updates, dict):
                errors.append("overrides 必须是键值对象")
            elif isinstance(updates, dict):
                for key, raw in updates.items():
                    if raw is None:
                        if key in overrides:
                            overrides.pop(key, None)
                            changed.append(key)
                        continue
                    coerced, error = _validate_override(key, raw)
                    if error is not None:
                        errors.append(error)
                        continue
                    if overrides.get(key) != coerced or key not in overrides:
                        overrides[key] = coerced
                        changed.append(key)

            if errors:
                return [], errors, dict(old_node.get("overrides") or {})

            if not overrides and not node_label:
                if existed:
                    self._groups.pop(sid, None)
                    if not self._save_locked():
                        return [], ["保存分群配置失败"], dict(old_node.get("overrides") or {})
                return list(dict.fromkeys(changed)), [], {}

            self._groups[sid] = {
                "label": node_label,
                "overrides": overrides,
                "updated_at": datetime.now().isoformat(timespec="seconds"),
            }
            if changed or not existed:
                if not self._save_locked():
                    if not existed:
                        self._groups.pop(sid, None)
                    else:
                        self._groups[sid] = old_node
                    return [], ["保存分群配置失败"], dict(old_node.get("overrides") or {})

            return list(dict.fromkeys(changed)), [], dict(overrides)

    def delete_profile(self, scope_id: str) -> bool:
        """删除指定分群覆写条目（回归全部继承全局）。"""
        sid = normalize_scope_id(scope_id)
        if not sid:
            return False
        with self._lock:
            removed = self._groups.pop(sid, None)
            if removed is None:
                return False
            if not self._save_locked():
                self._groups[sid] = removed
                return False
            return True
