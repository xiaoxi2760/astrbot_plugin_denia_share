"""B站备用取流实现。

**这是备用，不是主力。** 主力是 ``bilibili-api-python``（上游仍在维护，
能跟住 B站接口变化）。本包存在的唯一理由是那个依赖不可用时，B站仍能解析 ——
而不是像修复前那样让整个插件（11 个平台）一起加载失败。

分层刻意拆开，方便离线测试：

- :mod:`.wbi` —— WBI 签名纯函数 + 带正/负缓存的取 key。取 key 会发网络请求。
- :mod:`.streams` —— 从已有 DASH 数据里挑流。**纯函数，零网络。**
- :mod:`.fetch` —— 网络层，把上面两者串起来。

本包由项目作者维护，沿用 Apache-2.0 许可，网络请求使用 httpx。
"""

from .buvid import BUVID_TTL, SPI_API, BuvidProvider, merge_cookie_header
from .fetch import (
    PLAYURL_FALLBACK_API,
    BiliApiError,
    build_playurl_params,
    fetch_single_file,
    fetch_streams,
    fetch_web_playinfo,
    request_bili_json,
)
from .streams import (
    CODEC_ORDER,
    PCDN_DOMAINS,
    PLAYURL_API,
    StreamPair,
    codec_rank,
    is_pcdn_url,
    order_cdn_urls,
    pick_single_file,
    pick_streams,
    quality_label,
    single_file_size_bytes,
    stream_meta,
)
from .wbi import (
    NAV_API,
    WBI_KEY_FAIL_TTL,
    WBI_KEY_TTL,
    WbiKeyProvider,
    av2bv,
    extract_key,
    mixin_key,
    sign_params,
)

__all__ = [
    "BUVID_TTL",
    "BuvidProvider",
    "SPI_API",
    "merge_cookie_header",
    "build_playurl_params",
    "fetch_streams",
    "fetch_single_file",
    "fetch_web_playinfo",
    "request_bili_json",
    "PLAYURL_FALLBACK_API",
    "BiliApiError",
    "CODEC_ORDER",
    "PCDN_DOMAINS",
    "PLAYURL_API",
    "StreamPair",
    "codec_rank",
    "is_pcdn_url",
    "order_cdn_urls",
    "pick_single_file",
    "pick_streams",
    "quality_label",
    "single_file_size_bytes",
    "stream_meta",
    "NAV_API",
    "WBI_KEY_FAIL_TTL",
    "WBI_KEY_TTL",
    "WbiKeyProvider",
    "av2bv",
    "extract_key",
    "mixin_key",
    "sign_params",
]
