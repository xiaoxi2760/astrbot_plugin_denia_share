# 本文件包含衍生自 astrbot_plugin_rika_share（MIT License）的代码，
# 上游项目：https://github.com/iris1598/astrbot_plugin_rika_share
# 本仓库对其做过修改；完整归属见项目根目录 README「许可与致谢」。

from msgspec import Struct
from .common import Upper


class FavItem(Struct):
    title: str
    cover: str = ""
    intro: str = ""
    link: str = ""
    bvid: str = ""

    @property
    def url(self) -> str:
        if self.bvid:
            return f"https://www.bilibili.com/video/{self.bvid}"
        return self.link.replace("bilibili://video/", "https://bilibili.com/video/av")

    @property
    def desc(self) -> str:
        return f"标题: {self.title}\n简介: {self.intro}\n链接: {self.url}"

    @property
    def avid(self) -> int:
        return int(self.link.split("/")[-1])


class FavInfo(Struct):
    title: str
    upper: Upper
    cover: str = ""
    ctime: int = 0
    mtime: int = 0
    media_count: int = 0
    intro: str = ""


class FavData(Struct):
    info: FavInfo
    medias: list[FavItem]

    @property
    def title(self) -> str:
        return f"收藏夹 - {self.info.title}"

    @property
    def cover(self) -> str:
        return self.info.cover

    @property
    def desc(self) -> str:
        return self.info.intro

    @property
    def timestamp(self) -> int:
        return self.info.ctime
