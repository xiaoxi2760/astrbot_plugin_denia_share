# 本文件包含衍生自 astrbot_plugin_rika_share（MIT License）的代码，
# 上游项目：https://github.com/iris1598/astrbot_plugin_rika_share
# 本仓库对其做过修改；完整归属见项目根目录 README「许可与致谢」。

from msgspec import Struct, field
from msgspec.json import Decoder
from .common import Video
from ....exception import ParseException

#: 小红书图床原图候选地址：fileId 就是 imageList[n].fileId
ORIGINAL_IMAGE_URL = "https://ci.xiaohongshu.com/{file_id}?imageView2/2/format/jpg"


class ImageInfo(Struct):
    url: str = ""


class Image(Struct):
    fileId: str = ""
    url: str = ""
    urlDefault: str | None = None
    urlSizeLarge: str | None = None
    infoList: list[ImageInfo] = field(default_factory=list)

    @property
    def candidate_urls(self) -> list[str]:
        urls: list[str] = []
        if self.fileId:
            urls.append(ORIGINAL_IMAGE_URL.format(file_id=self.fileId))
        for candidate in (self.url, self.urlSizeLarge, self.urlDefault):
            if candidate:
                urls.append(candidate)
        urls.extend(item.url for item in self.infoList if item.url)
        return list(dict.fromkeys(urls))

    @property
    def best_url(self) -> str | None:
        urls = self.candidate_urls
        return urls[0] if urls else None


class User(Struct):
    nickName: str = ""
    avatar: str = ""


class NoteData(Struct):
    user: User
    noteId: str = ""
    type: str = "normal"
    title: str = ""
    desc: str = ""
    time: int = 0
    lastUpdateTime: int = 0
    imageList: list[Image] = field(default_factory=list)
    video: Video | None = None

    @property
    def image_urls(self) -> list[str]:
        return [url for item in self.imageList if (url := item.best_url)]

    @property
    def is_video_type(self) -> bool:
        return self.type == "video"

    @property
    def is_video(self) -> bool:
        return self.type == "video" and self.video is not None

    @property
    def url_and_duration(self):
        # 与 explore.NoteDetail.video_cover_duration 同形，但**这条真的会被调用到**：
        # parse_discovery（xiaohongshu.py）在 is_video 分支里直接用它。
        # 用 ParseException 而不是 assert：AssertionError 虽然也是 Exception 子类、
        # 会被 _process_url 最后一级接住，但日志只剩「解析异常」+ 堆栈，
        # 看不出是「这条作品的视频流是空的」。
        if self.video is None:
            raise ParseException("图文详情缺少 video 段")
        video_url, duration = self.video.url_and_duration
        if video_url is None:
            raise ParseException("图文详情的 video 段没有可用地址")
        return video_url, duration


class NormalNotePreloadData(Struct):
    title: str = ""
    desc: str = ""
    imagesList: list[Image] = field(default_factory=list)

    @property
    def image_urls(self) -> list[str]:
        return [
            url
            for item in self.imagesList
            if (url := item.urlSizeLarge or item.best_url)
        ]


class NoteDataWrapper(Struct):
    noteData: NoteData


class NoteDataContainer(Struct):
    data: NoteDataWrapper
    normalNotePreloadData: NormalNotePreloadData | None = None


class InitialState(Struct):
    noteData: NoteDataContainer


class LauncherPageData(Struct):
    noteData: NoteData


class SetupInitialState(Struct):
    """移动端页面 ``window.__SETUP_SERVER_STATE__``。

    桌面 UA 会被重定向到登录页；移动端匿名访问返回的 SSR 数据在这里。
    """

    LAUNCHER_SSR_STORE_PAGE_DATA: LauncherPageData | None = None


decoder = Decoder(InitialState)
setup_decoder = Decoder(SetupInitialState)
