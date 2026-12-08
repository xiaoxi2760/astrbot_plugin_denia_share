"""媒体与文件工具函数

涵盖缓存清理、ffmpeg 处理（音视频合并 / 转码 / 抽帧 / 转 GIF）、
文件名生成，以及时长格式化。
"""

import os
import re
import asyncio
import hashlib
import shutil
import time
from pathlib import Path
from urllib.parse import urljoin, urlparse
from uuid import uuid4

from astrbot.api import logger

from .budget import check_download_deadline
from .exception import MediaProcessException

# 防解压炸弹：PIL 的默认上限约 89M 像素，且只在超过**两倍**时才抛错，
# 1~2 倍之间仅发一条 warning。本仓的图全部来自远端，一张 30000×30000 的 PNG
# 解压后能吃掉几 GB 内存 —— 显式压到 64M 像素：超过 128M 像素直接抛
# DecompressionBombError，而不是把进程拖死。
try:
    from PIL import Image as _PILImage

    _PILImage.MAX_IMAGE_PIXELS = 64 * 1024 * 1024
except Exception:  # PIL 缺失时本模块的其他功能仍要可用
    _PILImage = None


def fmt_duration(duration: float) -> str:
    """格式化媒体时长，超过 1 小时后显示为 h:mm:ss。"""
    total_seconds = max(int(duration), 0)
    hours, remainder = divmod(total_seconds, 3600)
    minutes, seconds = divmod(remainder, 60)
    if hours:
        return f"{hours}:{minutes:02d}:{seconds:02d}"
    return f"{minutes}:{seconds:02d}"


async def safe_unlink(path: Path):
    """安全删除文件（失败只记日志，不向上抛）"""
    try:
        if path.exists():
            path.unlink()
    except Exception:
        logger.warning(f"删除文件失败: {path}", exc_info=True)


# 缓存目录哨兵文件名。
#
# 为什么需要它：清理是**递归删除**，而「共享缓存目录」是个自由文本配置项，
# 填错了就会把无关目录清空。哨兵的作用是把「这是个缓存目录」变成可验证的事实，
# 而不是靠配置项里填了什么来推断。目录里已经有别的东西、又没有这个文件时，
# 清理函数一律拒绝执行。
CACHE_MARKER_NAME = ".denia_share_cache"


def is_cache_dir_trusted(cache_dir: Path) -> bool:
    """目录里是否有缓存哨兵（没有就说明不该对它做递归清理）。"""
    try:
        return (cache_dir / CACHE_MARKER_NAME).is_file()
    except OSError:
        return False


def ensure_cache_marker(cache_dir: Path, *, allow_nonempty: bool = False) -> bool:
    """确保缓存目录带哨兵文件。

    Args:
        cache_dir: 目标目录（应已存在）。
        allow_nonempty: 目录非空时是否仍然补写哨兵。插件自己管的目录
            （默认数据目录下的 cache/）传 True；用户填的共享目录传 False，
            这样「指向一个已有内容的目录」会被拒绝而不是被清空。

    Returns:
        是否可安全用作缓存目录。
    """
    marker = cache_dir / CACHE_MARKER_NAME
    try:
        if marker.is_file():
            return True
        if not allow_nonempty and any(cache_dir.iterdir()):
            return False
        marker.touch()
        return True
    except OSError as exc:
        logger.warning(f"写入缓存哨兵失败: {cache_dir} ({exc})")
        return False


async def cleanup_cache_dir(cache_dir: Path, ttl_hours: int) -> int:
    """清理缓存目录中超过 TTL 的过期文件（**递归**，含子目录）。

    目录没有缓存哨兵时直接返回 0 —— 说明它不是插件认领的缓存目录，
    宁可不清也不能清错。

    Args:
        cache_dir: 缓存目录路径。
        ttl_hours: 文件存活阈值（小时）。文件最后修改时间早于
                   (now - ttl_hours) 则视为过期。

    Returns:
        清理的文件数量。
    """
    if not cache_dir.exists():
        return 0

    if not is_cache_dir_trusted(cache_dir):
        logger.warning(
            f"缓存目录 {cache_dir} 缺少 {CACHE_MARKER_NAME} 哨兵，已跳过清理"
        )
        return 0

    cutoff = time.time() - ttl_hours * 3600
    cleaned = 0
    # 哨兵必须豁免。它是个空文件、mtime 就是创建时间，TTL 一到就会被当过期文件删掉，
    # 后果是连锁的：
    #   1. 下一轮 is_cache_dir_trusted 变 False → 清理**永久停摆**，
    #      「清除缓存」按钮也一起失效；
    #   2. 共享缓存目录更糟 —— 哨兵没了、目录里又有内容，重启时
    #      ensure_cache_marker(allow_nonempty=False) 会拒绝补写 → 永久回退到插件数据
    #      目录，媒体共享/中转静默失效（默认目录能自愈，因为它传的是 allow_nonempty=True）。
    # clear_cache_dir 一直是豁免的，只有这里漏了。
    marker = cache_dir / CACHE_MARKER_NAME

    # **递归遍历**：截图落在 cache_dir/screenshot/ 这类子目录里，只看顶层的话
    # 它们永远不会过期 —— 缓存页的体积一直涨，而「清理过期文件」清不动它。
    # clear_cache_dir 一直用的是 rglob，两者语义本来就该一致。
    for f in cache_dir.rglob("*"):
        if not f.is_file() or f == marker:
            continue
        try:
            if f.stat().st_mtime < cutoff:
                await safe_unlink(f)
                cleaned += 1
        except Exception:
            continue

    # 双保险：上面的 trusted 检查已通过（说明这确实是插件认领的目录），
    # 所以补写哨兵是安全的。万一它被外部删掉，至少能自愈而不是永久停摆。
    if not ensure_cache_marker(cache_dir, allow_nonempty=True):
        logger.warning(f"缓存哨兵补写失败，下轮清理可能被跳过: {cache_dir}")

    if cleaned > 0:
        logger.info(f"缓存清理完成: 已清理 {cleaned} 个过期文件 ({cache_dir})")
    return cleaned


async def clear_cache_dir(cache_dir: Path) -> int:
    """清空缓存目录中的所有文件，并删除其中的空目录。

    只保留目录本身与哨兵文件。**目录没有缓存哨兵时直接返回 0**：
    清理是递归删除，而缓存目录可被配置项指向任意路径，所以必须先确认
    「这确实是插件认领的缓存目录」再动手，而不是反过来事后补救。
    """
    if not cache_dir.exists():
        return 0

    if not is_cache_dir_trusted(cache_dir):
        logger.warning(
            f"缓存目录 {cache_dir} 缺少 {CACHE_MARKER_NAME} 哨兵，已跳过清理。"
            f"如果确实要把它当缓存目录，请先在该目录下建一个空的 {CACHE_MARKER_NAME} 文件"
        )
        return 0

    cleaned = 0
    # 深路径优先，保证子目录先被清空才能 rmdir
    entries = sorted(cache_dir.rglob("*"), key=lambda p: len(p.parts), reverse=True)
    # 只跳过**缓存目录根下**的那个哨兵：按文件名比较会把子目录里恰好同名的文件
    # 一起放过（无害，但会让「哨兵」的语义变得含糊）
    marker = cache_dir / CACHE_MARKER_NAME

    for entry in entries:
        if entry == marker:
            continue
        try:
            # 先判断符号链接，避免误将链接目标当作缓存目录递归处理
            if entry.is_symlink() or entry.is_file():
                entry.unlink()
                cleaned += 1
            elif entry.is_dir():
                entry.rmdir()
        except FileNotFoundError:
            # 清理过程中可能已被下载任务或其他清理任务先行删除
            continue
        except OSError as exc:
            logger.warning(f"清理缓存失败: {entry} ({exc})")

    logger.info(f"缓存清空完成: 已清理 {cleaned} 个文件 ({cache_dir})")
    return cleaned


async def _terminate_process(process: asyncio.subprocess.Process) -> None:
    """尽力杀掉子进程并回收。

    清理路径里**不能再抛新异常**（会盖掉调用方要向上抛的那个），所以这里连
    ``BaseException`` 一起吞：取消中的第二次 await 可能再抛一次 CancelledError。
    """
    try:
        process.kill()
    except (ProcessLookupError, OSError):
        pass
    try:
        await process.wait()
    except BaseException:
        logger.debug("回收 ffmpeg 子进程失败", exc_info=True)


def ffmpeg_available() -> bool:
    """本机是否可用 ffmpeg（只看能不能在 PATH 里找到可执行文件）。

    **刻意不做缓存**，包括「缺失」这一侧。缺失结果一旦缓存住，用户中途装好
    ffmpeg 之后插件仍然会一直判定不可用 —— 而它没有任何「需要重启」的提示，
    表现为「装完还是不行」，比不检查更难查。

    代价是一次 ``shutil.which`` 的 PATH 扫描，只在**确实要合并音视频**（B站
    DASH 分离流）时才会走到，非 B站平台与纯图片链路一次都不调用，所以按需
    实时查询完全负担得起。

    不提供「ffmpeg 路径」配置项：这一项解决不了「PATH 里没有」以外的问题，
    而绝大多数用户遇到的就是 PATH 里没有。
    """
    return shutil.which("ffmpeg") is not None


def ffprobe_available() -> bool:
    """本机是否可用 ffprobe（不做缓存，语义与 :func:`ffmpeg_available` 一致）。"""
    return shutil.which("ffprobe") is not None


async def probe_audio_stream(video_path: Path) -> tuple[str, str] | None:
    """使用 ffprobe 探测首条音频流 ``(codec_name, profile)``；不可用或无音轨返回 None。"""
    if not ffprobe_available():
        return None
    cmd = [
        "ffprobe",
        "-v", "error",
        "-select_streams", "a:0",
        "-show_entries", "stream=codec_name,profile",
        "-of", "default=noprint_wrappers=1:nokey=1",
        str(video_path),
    ]
    try:
        process = await asyncio.create_subprocess_exec(
            *cmd, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE
        )
    except OSError:
        return None
    try:
        stdout, _ = await process.communicate()
    except BaseException:
        await _terminate_process(process)
        raise
    if process.returncode != 0:
        return None
    lines = [line.strip().lower() for line in stdout.decode(errors="replace").splitlines() if line.strip()]
    if not lines:
        return None
    codec = lines[0]
    profile = lines[1] if len(lines) > 1 else ""
    return codec, profile


async def ensure_aac_lc_audio(video_path: Path) -> Path:
    """将非 AAC-LC 音轨（如抖音 HE-AACv2）就地无损视频流重编码为 AAC-LC。

    QQ 客户端对 HE-AAC / HE-AACv2 等扩展档位常出现有画无声；仅重编码音轨
    （``-c:v copy``）且保留原文件路径。任何探测/转码环境缺失或失败均原样返回。
    """
    if not (ffmpeg_available() and ffprobe_available()):
        return video_path
    probed = await probe_audio_stream(video_path)
    if probed is None:
        return video_path
    codec, profile = probed
    if codec == "aac" and profile in ("", "lc", "aac_low", "unknown", "n/a"):
        return video_path

    tmp_path = video_path.with_name(f"{video_path.stem}.{uuid4().hex[:8]}.aaclc{video_path.suffix}")
    cmd = [
        "ffmpeg",
        "-y",
        "-i", str(video_path),
        "-map", "0:v:0",
        "-map", "0:a:0",
        "-c:v", "copy",
        "-c:a", "aac",
        "-profile:a", "aac_low",
        "-b:a", "128k",
        "-movflags", "+faststart",
        str(tmp_path),
    ]
    try:
        await exec_ffmpeg_cmd(cmd)
        check_download_deadline()
        os.replace(tmp_path, video_path)
        logger.info(f"已将音轨 ({codec}/{profile or 'default'}) 转换为 AAC-LC: {video_path.name}")
        return video_path
    except (RuntimeError, MediaProcessException, OSError) as exc:
        logger.warning(f"AAC-LC 音轨兼容处理失败，沿用原文件: {video_path.name} ({exc})")
        await safe_unlink(tmp_path)
        return video_path
    except BaseException:
        await safe_unlink(tmp_path)
        raise


async def transcode_audio_for_voice(src: Path, dst: Path, *, bitrate_k: int = 96) -> Path:
    """将音频压缩转码为语音可用格式，显式剥离无损容器中的内嵌封面轨。"""
    cmd = [
        "ffmpeg",
        "-y",
        "-i", str(src),
        "-vn",
        "-map", "a:0",
        "-b:a", f"{max(16, int(bitrate_k))}k",
        str(dst),
    ]
    try:
        await exec_ffmpeg_cmd(cmd)
        return dst
    except BaseException:
        await safe_unlink(dst)
        raise


async def exec_ffmpeg_cmd(cmd: list[str]) -> None:
    """执行 ffmpeg 命令。

    取消/退出时**先收掉子进程再向上抛**：ffmpeg 被留在后台会继续写目标文件，
    而调用方紧接着要 unlink 它 —— Windows 上文件被占用会 PermissionError，
    被 ``safe_unlink`` 吞成一条日志，于是「删掉残缺输出」这层保护静默失效。
    """
    logger.debug(f"Executing ffmpeg command: {' '.join(cmd)}")
    try:
        process = await asyncio.create_subprocess_exec(
            *cmd, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE
        )
    except FileNotFoundError:
        # 本机没装 ffmpeg（或它不在 PATH 里）。抛专门的类型而不是 RuntimeError：
        # B站的 CDN 重试循环要能认出「换地址也没用」，从而直接打断、不再重下整段视频。
        raise MediaProcessException("ffmpeg 未安装或无法找到可执行文件")

    try:
        _, stderr = await process.communicate()
    except BaseException:
        # 必须写 BaseException：CancelledError 不是 Exception 的子类
        await _terminate_process(process)
        raise
    return_code = process.returncode

    if return_code != 0:
        error_msg = stderr.decode().strip()
        raise RuntimeError(f"ffmpeg 执行失败: {error_msg}")


async def merge_av(
    *,
    v_path: Path,
    a_path: Path,
    output_path: Path,
) -> None:
    """合并视频和音频"""
    logger.info(f"Merging {v_path.name} and {a_path.name} to {output_path.name}")

    cmd = [
        "ffmpeg",
        "-y",
        "-i",
        str(v_path),
        "-i",
        str(a_path),
        "-c",
        "copy",
        "-map",
        "0:v:0",
        "-map",
        "1:a:0",
        str(output_path),
    ]

    try:
        await exec_ffmpeg_cmd(cmd)
    except BaseException:
        # 失败时删掉可能残留的 0 字节/残缺输出，避免被 encode_video_to_h264
        # 等下游的 exists() 缓存命中当成成品。
        # 捕 BaseException 而不是 RuntimeError：CancelledError 不是 Exception 的子类，
        # 取消时同样会留下残缺输出（与 download.py 的 .part 是同一形状）。
        await safe_unlink(output_path)
        raise
    await asyncio.gather(safe_unlink(v_path), safe_unlink(a_path))
    logger.info(f"Merged {output_path.name}, {fmt_size(output_path)}")


# ==================== m3u8 ====================

# 正常情况下清单最多两层（主列表 → 媒体列表）。给递归解析留三层余量，
# 同时防住「子清单指回自己」造成的死循环。
MAX_M3U8_PLAYLIST_DEPTH = 3

_M3U8_URI_RE = re.compile(r'URI=(?:"([^"]+)"|([^,\s]+))', re.IGNORECASE)
_M3U8_RESOLUTION_RE = re.compile(r"RESOLUTION=(\d+)x(\d+)", re.IGNORECASE)
_M3U8_BANDWIDTH_RE = re.compile(r"(?:AVERAGE-)?BANDWIDTH=(\d+)", re.IGNORECASE)


def parse_m3u8_playlist(
    text: str, base_url: str
) -> tuple[str | None, list[str], list[str]]:
    """解析一份 m3u8 清单。

    Returns:
        ``(init segment URL, 分片 URL 列表, 子清单 URL 列表)``，三者都可能为空。

    三种清单形态都要认得：

    - **媒体列表**：非 ``#`` 开头的行就是分片；
    - **主列表**：``#EXT-X-STREAM-INF`` 后面跟的那一行是**子清单地址**，
      不是分片——当成分片下载会得到一堆「把播放列表当视频内容」的垃圾文件；
    - **fMP4**：``#EXT-X-MAP`` 给出 init segment（moov 头），它必须拼在所有
      分片之前，缺了它整段流是没有 moov 的空壳，播放器只能卡住。
    """
    init_seg: str | None = None
    segments: list[str] = []
    variants: list[tuple[int, int, str]] = []
    pending_stream_inf: str | None = None

    for raw in text.splitlines():
        line = raw.strip()
        if not line:
            continue
        if line.startswith("#"):
            upper = line.upper()
            if upper.startswith("#EXT-X-MAP"):
                match = _M3U8_URI_RE.search(line)
                if match:
                    init_seg = urljoin(base_url, match.group(1) or match.group(2))
            elif upper.startswith("#EXT-X-STREAM-INF"):
                pending_stream_inf = line
            continue

        if pending_stream_inf is not None:
            # 主列表：这一行是子清单地址，按 分辨率 → 带宽 取最高的
            resolution = _M3U8_RESOLUTION_RE.search(pending_stream_inf)
            bandwidth = _M3U8_BANDWIDTH_RE.search(pending_stream_inf)
            pixels = (
                int(resolution.group(1)) * int(resolution.group(2))
                if resolution
                else 0
            )
            variants.append(
                (
                    pixels,
                    int(bandwidth.group(1)) if bandwidth else 0,
                    urljoin(base_url, line),
                )
            )
            pending_stream_inf = None
            continue

        segments.append(urljoin(base_url, line))

    ordered_variants = [url for _, _, url in sorted(variants, reverse=True)]
    return init_seg, segments, ordered_variants


async def remux_to_mp4(src: Path, dst: Path) -> bool:
    """把 m3u8 分片直接拼出来的 TS/fMP4 重新封装成规范 MP4（**零转码**）。

    为什么要做：m3u8 分片按顺序拼起来得到的只是个**字节流**，扩展名写成 ``.mp4``
    并不会让它变成 MP4。播放器只能靠猜——宽松的还能播，严格的（尤其电脑版 QQ）
    会直接拒绝，于是「下载成功」却发不出能看的视频。

    ``-c copy`` 只重写容器不重新编码，代价接近于零；``+faststart`` 把 moov 挪到
    文件头，边下边播才能立刻起播。

    失败一律返回 ``False`` 而不抛：调用方拿裸拼接的结果兜底即可，
    总比整个下载判定失败强。没装 ffmpeg 属于常态，不能因此把视频判死。
    """
    logger.info(f"重封装 m3u8 产物: {src.name} -> {dst.name}")
    try:
        await exec_ffmpeg_cmd(
            [
                "ffmpeg", "-y", "-i", str(src),
                "-c", "copy",
                "-movflags", "+faststart",
                str(dst),
            ]
        )
        return True
    except MediaProcessException:
        # 没装 ffmpeg：换环境重试也一样，直接放弃重封装
        logger.debug("未安装 ffmpeg，跳过 m3u8 重封装，使用裸拼接结果")
        await safe_unlink(dst)
        return False
    except RuntimeError as exc:
        logger.warning(f"m3u8 重封装失败，改用裸拼接结果: {exc}")
        await safe_unlink(dst)
        return False
    except BaseException:
        # 取消/退出：把残缺输出清掉再原样抛，取消语义不能被吞
        await safe_unlink(dst)
        raise


async def encode_video_to_h264(video_path: Path) -> Path:
    """将视频重新编码到 h264"""
    output_path = video_path.with_name(f"{video_path.stem}_h264{video_path.suffix}")
    if output_path.exists():
        return output_path
    cmd = [
        "ffmpeg",
        "-y",
        "-i",
        str(video_path),
        "-c:v",
        "libx264",
        "-preset",
        "medium",
        "-crf",
        "23",
        str(output_path),
    ]
    try:
        await exec_ffmpeg_cmd(cmd)
    except BaseException:
        # 同 merge_av：捕 BaseException，取消时也要清掉残缺输出
        await safe_unlink(output_path)
        raise
    logger.info(f"视频重新编码为 H.264 成功: {output_path}, {fmt_size(output_path)}")
    await safe_unlink(video_path)
    return output_path


def _cached_frame_decodes(path: Path) -> bool:
    if _PILImage is None:
        return False
    try:
        with _PILImage.open(path, formats=["JPEG"]) as frame:
            # 旧版可能写完 JPEG 头后就被取消。仅能打开不代表像素数据完整。
            frame.load()
    except (OSError, _PILImage.DecompressionBombError):
        return False
    return True


async def extract_video_first_frame(video_path: Path) -> Path:
    """从视频中提取第一帧"""
    first_frame_path = video_path.with_suffix(".jpg")
    if first_frame_path.exists() and await asyncio.to_thread(_cached_frame_decodes, first_frame_path):
        return first_frame_path

    # ffmpeg 根据后缀选择 JPEG 格式。每次抽帧单独写入，成功后才提交。
    temporary_frame = first_frame_path.with_name(f"{first_frame_path.stem}.{uuid4().hex}.part.jpg")
    cmd = [
        "ffmpeg",
        "-y",
        "-i",
        str(video_path),
        "-ss",
        "00:00:01",
        "-vframes",
        "1",
        str(temporary_frame),
    ]

    try:
        await exec_ffmpeg_cmd(cmd)
        check_download_deadline()
        os.replace(temporary_frame, first_frame_path)
        return first_frame_path
    finally:
        await safe_unlink(temporary_frame)


def fmt_size(file_path: Path) -> str:
    """格式化文件大小"""
    return f"大小: {file_path.stat().st_size / 1024 / 1024:.2f} MB"


def generate_file_name(url: str, default_suffix: str = "") -> str:
    """根据 url 生成文件名"""
    path = Path(urlparse(url).path)
    suffix = path.suffix if path.suffix else default_suffix
    url_hash = hashlib.md5(url.encode()).hexdigest()[:16]
    file_name = f"{url_hash}{suffix}"
    return file_name


def is_module_available(module_name: str) -> bool:
    """检查模块是否可用"""
    import importlib.util
    return importlib.util.find_spec(module_name) is not None


def is_docker_environment() -> bool:
    """当前是否跑在 Docker 容器里（供 WebUI 与缓存目录提示使用）。"""
    return os.path.exists("/.dockerenv") or os.path.exists("/run/.containerenv")
