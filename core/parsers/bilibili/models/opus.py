# 本文件包含衍生自 astrbot_plugin_rika_share（MIT License）的代码，
# 上游项目：https://github.com/iris1598/astrbot_plugin_rika_share
# 本仓库对其做过修改；完整归属见项目根目录 README「许可与致谢」。

from typing import Any
from dataclasses import dataclass
from msgspec import Struct, field


class Author(Struct):
    name: str
    face: str = ""
    mid: int = 0
    pub_time: str = ""
    pub_ts: int | str = 0


class Image(Struct):
    url: str


class Pic(Struct):
    pics: list[Image] = field(default_factory=list)
    style: int = 0


class Text(Struct):
    nodes: list[dict[str, Any]] = field(default_factory=list)


class Paragraph(Struct):
    para_type: int
    text: Text | None = None
    pic: Pic | None = None
    heading: Text | None = None
    blockquote: Text | None = None
    list: dict[str, Any] | None = None


class Content(Struct):
    paragraphs: list[Paragraph] = field(default_factory=list)


class Stat(Struct):
    like: dict[str, Any] | None = None
    comment: dict[str, Any] | None = None
    forward: dict[str, Any] | None = None
    favorite: dict[str, Any] | None = None
    coin: dict[str, Any] | None = None


class Module(Struct):
    module_type: str
    module_author: Author | None = None
    module_content: Content | None = None
    module_title: dict[str, Any] | None = None
    module_top: dict[str, Any] | None = None


class Basic(Struct):
    title: str | None = None
    article_type: int | str | None = None


class Info(Struct):
    id_str: str
    type: int = 0
    modules: list[Module] = field(default_factory=list)
    basic: Basic | None = None


@dataclass(slots=True)
class ImageNode:
    url: str
    alt: str | None = None


class OpusItem(Struct):
    item: Info

    @property
    def title(self) -> str | None:
        if self.item.basic and self.item.basic.title:
            return self.item.basic.title
        for module in self.item.modules:
            if module.module_type == "MODULE_TYPE_TITLE" and isinstance(module.module_title, dict):
                title_text = str(module.module_title.get("text") or "").strip()
                if title_text:
                    return title_text
        return None

    @property
    def name_avatar(self) -> tuple[str, str | None]:
        """作者名与头像；取不到作者时给占位名，而不是抛 ``StopIteration``。

        调用点直接 ``create_author(*opus_data.name_avatar)`` 解包，而
        ``_parse_bilibli_api_opus`` 是专栏 / 动态 / 图文 / ``t.bili`` 四条入口的
        共同出口 —— 抛异常会让四条入口一起退化成「解析异常」+堆栈，尽管正文与
        图片其实都已经拿到了。作者是装饰性字段，缺了不该毁掉整条结果。
        占位名与渲染层的兜底措辞保持一致（``card_renderer`` 用的就是「未知作者」）。
        """
        author_module = next(
            (module.module_author for module in self.item.modules if module.module_author),
            None,
        )
        if author_module is None:
            return "未知作者", None
        return author_module.name, author_module.face

    @property
    def timestamp(self) -> int | None:
        for module in self.item.modules:
            if module.module_type == "MODULE_TYPE_AUTHOR" and module.module_author:
                ts = module.module_author.pub_ts
                if isinstance(ts, str):
                    try:
                        return int(ts)
                    except (ValueError, TypeError):
                        return None
                return ts
        return None

    def extract_nodes(self):
        seen_urls: set[str] = set()
        for module in self.item.modules:
            if module.module_type == "MODULE_TYPE_TOP" and isinstance(module.module_top, dict):
                display = module.module_top.get("display")
                album = module.module_top.get("album")
                if not isinstance(album, dict) and isinstance(display, dict):
                    album = display.get("album")
                if isinstance(album, dict):
                    for pic in album.get("pics") or []:
                        if isinstance(pic, dict) and pic.get("url"):
                            url = str(pic["url"]).strip()
                            if url and url not in seen_urls:
                                seen_urls.add(url)
                                yield ImageNode(url=url)

        for module in self.item.modules:
            if module.module_type == "MODULE_TYPE_CONTENT" and module.module_content:
                iterator = iter(module.module_content.paragraphs)
                for paragraph in iterator:
                    for text_holder in (paragraph.text, paragraph.heading, paragraph.blockquote):
                        if text_holder and text_holder.nodes:
                            cur_text = "".join(
                                text for text, _ in self._extract_texts_from_nodes(text_holder.nodes)
                            ).strip()
                            if cur_text:
                                yield cur_text
                    if isinstance(paragraph.list, dict):
                        lines: list[str] = []
                        for item in paragraph.list.get("items") or []:
                            if not isinstance(item, dict):
                                continue
                            nodes = item.get("nodes") or []
                            line = "".join(t for t, _ in self._extract_texts_from_nodes(nodes)).strip()
                            if line:
                                lines.append(f"• {line}")
                        if lines:
                            yield "\n".join(lines)
                    if paragraph.pic and paragraph.pic.pics:
                        pics = paragraph.pic.pics
                        if len(pics) == 1:
                            image_node = ImageNode(url=pics[0].url)
                            next_text = ""
                            if (next_par := next(iterator, None)) and next_par.text and next_par.text.nodes:
                                for text, color in self._extract_texts_from_nodes(next_par.text.nodes):
                                    if color == "#999999":
                                        image_node.alt = text
                                    else:
                                        next_text += text
                            if image_node.url and image_node.url not in seen_urls:
                                seen_urls.add(image_node.url)
                                yield image_node
                            next_text = next_text.strip()
                            if next_text:
                                yield next_text
                        else:
                            for pic in pics:
                                if pic.url and pic.url not in seen_urls:
                                    seen_urls.add(pic.url)
                                    yield ImageNode(url=pic.url)

    def _extract_texts_from_nodes(self, nodes: list[dict[str, Any]]) -> list[tuple[str, str | None]]:
        texts: list[tuple[str, str | None]] = []
        for node in nodes:
            if not isinstance(node, dict):
                continue
            word = node.get("word")
            if node.get("type") in ("TEXT_NODE_TYPE_WORD", "TEXT_NODE_TYPE_RICH") and isinstance(word, dict):
                text = word.get("words") or ""
                color = word.get("color")
                if text:
                    texts.append((text, color))
            elif node.get("type") == "TEXT_NODE_TYPE_RICH" and isinstance(node.get("rich"), dict):
                rich_text = node["rich"].get("text") or ""
                if rich_text:
                    texts.append((rich_text, None))
        return texts
