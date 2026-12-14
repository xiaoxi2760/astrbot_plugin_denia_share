"""解析器包 - 导出所有平台解析器。

平台实现概览（复杂平台收进独立包目录，简单平台保持单文件）：

- bilibili —— 包：``parser.py`` 主力 + ``models/`` 数据模型 + ``fallback/`` 自建备用
  + ``access.py`` 试看判定
- xiaohongshu / weibo / acfun / kuaishou —— 包：``parser.py`` + ``models/``
- douyin —— 包：``parser.py`` + ``session.py`` + ``sign.py`` + ``web.py`` + ``models/``
- twitter —— vxtwitter / fxtwitter 两级兜底（单文件）
- github / pixiv / steam —— 本仓库新增（单文件）
  （github 走官方 API；pixiv 走 Ajax 接口并强制过滤 R18；
   steam 走官方 appdetails + CheapShark 折扣 + ITAD 史低）
- nga —— 单文件

复杂平台在这里从 ``.<platform>.parser`` 导入。B站包的 ``__init__.py``
保持为纯文档，确保缺少主解析器依赖时仍能进入备用实现。
"""

from .douyin.parser import DouyinParser
from .kuaishou.parser import KuaiShouParser
from .weibo.parser import WeiBoParser
from .xiaohongshu.parser import XiaoHongShuParser
from .twitter import TwitterParser
from .youtube import YouTubeParser
from .nga import NGAParser
from .acfun.parser import AcfunParser
from .github import GitHubParser
from .pixiv import PixivParser
from .steam import SteamParser
from .xiaoheihe.parser import XiaoheiheParser
from .coolapk.parser import CoolapkParser

# bilibili 解析器现已彻底重构为纯自建 httpx 实现，不再依赖第三方 bilibili-api-python；
# 仍保留下列导入保护与状态标志，确保异常情况下不拖垮其余平台并兼容现有调用方。
BILIBILI_IMPORT_ERROR: Exception | None = None
BILIBILI_FALLBACK_ERROR: Exception | None = None
BILIBILI_IS_FALLBACK = False

try:
    from .bilibili.parser import BilibiliParser
except Exception as exc:  # noqa: BLE001
    BILIBILI_IMPORT_ERROR = exc
    try:
        from .bilibili.fallback.parser import FallbackBilibiliParser as BilibiliParser

        BILIBILI_IS_FALLBACK = True
    except Exception as fallback_exc:  # noqa: BLE001
        BilibiliParser = None
        BILIBILI_FALLBACK_ERROR = fallback_exc

from .music import NeteaseMusicParser, QQMusicParser

__all__ = [
    "NeteaseMusicParser", "QQMusicParser",
    "BilibiliParser",
    "BILIBILI_IMPORT_ERROR",
    "BILIBILI_IS_FALLBACK",
    "BILIBILI_FALLBACK_ERROR",
    "DouyinParser",
    "KuaiShouParser",
    "WeiBoParser",
    "XiaoHongShuParser",
    "TwitterParser",
    "YouTubeParser",
    "NGAParser",
    "AcfunParser",
    "GitHubParser",
    "PixivParser",
    "SteamParser",
    "XiaoheiheParser",
    "CoolapkParser",
]
