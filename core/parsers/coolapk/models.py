# 本文件衍生自 astrbot_plugin_rika_share（MIT License），
# 上游项目：https://github.com/iris1598/astrbot_plugin_rika_share
# 本仓库对其做过适配修改；完整归属与许可证见项目根目录 README「许可与致谢」。

"""酷安 API ``/v6/feed/detail`` 返回数据模型。"""

from __future__ import annotations

from msgspec import Struct, field
from msgspec.json import Decoder


class FeedInfo(Struct, kw_only=True):
    id: int | str | None = None
    entityType: str | None = None
    feedType: str | None = None
    username: str = ""
    userAvatar: str | None = None
    dateline: int | None = None
    dateline_text: str | None = None
    message: str | None = None
    message_title: str | None = None
    message_raw_output: str | None = None
    picArr: list[str] = field(default_factory=list)
    pic: str | None = None
    likenum: int = 0
    replynum: int = 0
    favnum: int = 0
    forwardnum: int = 0
    viewnum: int = 0
    feedTypeName: str | None = None
    device_title: str | None = None
    forwardid: str | int | None = None
    sourceFeed: "FeedInfo | None" = None


class FeedResponse(Struct, kw_only=True):
    """``/v6/feed/detail`` 响应信封，动态主体在 ``data`` 键下。"""

    status: int | None = None
    message: str | None = None
    data: FeedInfo | None = None


feed_decoder: Decoder[FeedResponse] = Decoder(FeedResponse)
