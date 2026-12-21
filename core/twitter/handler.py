"""X/Twitter 消息处理器.

流程:
1. 从消息中提取 X / Twitter 链接并调用 extractor 解析.
2. 下载推文图片、视频或 GIF (X 的 GIF 底层为 MP4, 按质量优先四档阶梯转码为 <= 1MB 的真 GIF, 超限自动回退原 MP4); 纯文字推文无需下载.
3. 发送策略上将 GIF 视同视频: 纯文字、纯图片、多视频/多 GIF、图文混合推文始终合并转发; 单视频/单 GIF 推文按配置决定.
4. 合并转发的节点顺序: 信息节点(作者/时间/链接) -> 正文节点(完整正文按字数上限分段) -> 媒体节点.
5. 非合并模式下只发单独视频或 GIF, 不发送信息和正文节点.
"""

from __future__ import annotations

import asyncio
import base64
from dataclasses import dataclass
import json
import shutil
import time
import uuid
from pathlib import Path

from astrbot.api import logger
from astrbot.api.event import AstrMessageEvent, MessageChain
from astrbot.api.message_components import (
    BaseMessageComponent,
    ComponentType,
    File,
    Image,
    Node,
    Nodes,
    Plain,
    Video,
)

from ..common import SizeLimitExceeded, get_twitter_image_path, get_twitter_video_path
from . import (
    TWITTER_DOWNLOAD_HEADERS,
    TwitterParseError,
    TwitterResult,
    extract_twitter_links,
)


# region 正文分段
TWITTER_TEXT_CHUNK_SIZE = 1000


def split_twitter_text(text: str, limit: int = TWITTER_TEXT_CHUNK_SIZE) -> list[str]:
    """把正文切成不超过 limit 字的片段，优先在空行、换行、空格处断开，不丢任何字符。"""
    text = (text or "").strip()
    chunks: list[str] = []
    while len(text) > limit:
        window = text[:limit]
        cut = 0
        for sep in ("\n\n", "\n", " "):
            idx = window.rfind(sep)
            if idx > limit // 2:
                cut = idx + len(sep)
                break
        cut = cut or limit
        chunk = text[:cut].strip()
        if chunk:
            chunks.append(chunk)
        text = text[cut:].lstrip("\n")
    if text.strip():
        chunks.append(text.strip())
    return chunks


# endregion


# region OneBot 动画表情与文件组件
class _OneBotGifImage(BaseMessageComponent):
    """透传 OneBot image 的 sub_type=1(动画表情) 与 summary, 避免 AstrBot 默认 Image 丢弃扩展字段."""

    type: ComponentType = ComponentType.Image
    file: str
    sub_type: int = 1
    summary: str = "[动画表情]"


class _OneBotGifFile(BaseMessageComponent):
    """透传 OneBot file 段(base64://), 跨容器/跨主机发送大 GIF 文件不依赖共享路径."""

    type: ComponentType = ComponentType.File
    file: str
    name: str


def _is_onebot_event(event: AstrMessageEvent) -> bool:
    """判断当前事件是否走 OneBot(aiocqhttp) 协议端."""
    bot = getattr(event, "bot", None)
    if bot is not None and hasattr(bot, "call_action"):
        return True
    get_platform = getattr(event, "get_platform_name", None)
    if callable(get_platform):
        try:
            return str(get_platform() or "").lower() == "aiocqhttp"
        except Exception:
            return False
    return False


async def _build_twitter_gif_component(
    event: AstrMessageEvent, gif_path: Path
) -> BaseMessageComponent:
    """构造 X GIF 动画表情组件: OneBot 平台带 sub_type=1, 其他平台使用标准 Image."""
    if _is_onebot_event(event):
        raw_bytes = await asyncio.to_thread(gif_path.read_bytes)
        b64 = base64.b64encode(raw_bytes).decode("ascii")
        logger.debug(
            "🎞️ X GIF 使用 OneBot 动画表情组件发送: sub_type=1, size=%.2fMB",
            len(raw_bytes) / (1024 * 1024),
        )
        return _OneBotGifImage(
            file=f"base64://{b64}", sub_type=1, summary="[动画表情]"
        )
    return Image.fromFileSystem(str(gif_path.resolve()))


async def _build_twitter_gif_file_component(
    event: AstrMessageEvent, gif_path: Path, filename: str
) -> BaseMessageComponent:
    """构造 X 大 GIF 文件组件: OneBot 平台走 base64://, 其他平台使用标准 File."""
    if _is_onebot_event(event):
        raw_bytes = await asyncio.to_thread(gif_path.read_bytes)
        b64 = base64.b64encode(raw_bytes).decode("ascii")
        logger.debug(
            "📎 X GIF 使用 OneBot 文件组件发送: name=%s, size=%.2fMB",
            filename,
            len(raw_bytes) / (1024 * 1024),
        )
        return _OneBotGifFile(file=f"base64://{b64}", name=filename)
    return File(name=filename, file=str(gif_path.resolve()))


# endregion


# region X GIF 转码配置与辅助
TWITTER_GIF_MAX_BYTES = 1_000_000  # 1,000,000 字节(约 976.6KB), 稳低于 QQ 移动端 1MB 动图硬红线
TWITTER_GIF_FILE_MAX_BYTES = 10_000_000  # 10MB 文件模式上限(经 base64 约 13.3MB, 稳低于 16MiB WS 单帧限制)
TWITTER_GIF_MAX_DURATION_SEC = 15.0  # 超过 15 秒的伪 GIF 直接回退原 MP4
TWITTER_GIF_FFMPEG_TIMEOUT_SEC = 30.0  # 单档 ffmpeg 转码超时保护
TWITTER_GIF_PROBE_TIMEOUT_SEC = 10.0  # ffprobe 探针超时保护


@dataclass(frozen=True, slots=True)
class _GifPreset:
    name: str
    max_width: int
    max_fps: int
    max_colors: int
    dither: str = "bayer"
    bayer_scale: int = 3


# 面向 QQ 1MB 动图红线的质量优先四档阶梯:
# 1. 原画优先   (<=480px, <=15fps, 256色, bayer3) -> 适合 1~2s 短表情包
# 2. 轻度压缩   (<=360px, <=12fps, 128色, bayer4) -> 适合 2~4s 中等动图
# 3. 表情包实用 (<=280px, <=10fps,  96色, bayer5) -> 适合 3~6s 常见动图
# 4. 画质底线   (<=240px,  <=8fps,  64色, 无抖动) -> 手机表情包最低可用线; 仍超 1MB 则回退原 MP4
TWITTER_GIF_PRESETS: tuple[_GifPreset, ...] = (
    _GifPreset(
        name="tier1_480p_15fps_256c",
        max_width=480,
        max_fps=15,
        max_colors=256,
        dither="bayer",
        bayer_scale=3,
    ),
    _GifPreset(
        name="tier2_360p_12fps_128c",
        max_width=360,
        max_fps=12,
        max_colors=128,
        dither="bayer",
        bayer_scale=4,
    ),
    _GifPreset(
        name="tier3_280p_10fps_96c",
        max_width=280,
        max_fps=10,
        max_colors=96,
        dither="bayer",
        bayer_scale=5,
    ),
    _GifPreset(
        name="tier4_240p_8fps_64c",
        max_width=240,
        max_fps=8,
        max_colors=64,
        dither="none",
    ),
)


def _parse_frame_rate(raw: str | None) -> float | None:
    """解析 ffprobe 返回的帧率字符串(如 '15/1' 或 '10900/727')."""
    text = str(raw or "").strip()
    if not text or text in {"0/0", "N/A"}:
        return None
    if "/" in text:
        num_str, den_str = text.split("/", 1)
        try:
            num = float(num_str)
            den = float(den_str)
        except ValueError:
            return None
        if den <= 0 or num <= 0:
            return None
        return num / den
    try:
        value = float(text)
    except ValueError:
        return None
    return value if value > 0 else None


def _build_gif_filter_graph(preset: _GifPreset, src_fps: float | None) -> str:
    """构造保留低帧率不插帧、只缩不放大的 ffmpeg GIF 调色板滤镜链."""
    filters: list[str] = []
    if src_fps is None or src_fps > preset.max_fps:
        filters.append(f"fps={preset.max_fps}")
    filters.append(f"scale='min({preset.max_width},iw)':-1:flags=lanczos")
    prefix = ",".join(filters)
    if preset.dither == "bayer":
        paletteuse = (
            f"paletteuse=dither=bayer:bayer_scale={preset.bayer_scale}"
            ":diff_mode=rectangle"
        )
    else:
        paletteuse = f"paletteuse=dither={preset.dither}:diff_mode=rectangle"
    return (
        f"{prefix},split[s0][s1];"
        f"[s0]palettegen=max_colors={preset.max_colors}:stats_mode=diff[p];"
        f"[s1][p]{paletteuse}"
    )


# endregion


class TwitterMixin:
    def _build_twitter_path(self, url: str, is_video: bool, request_id: str) -> Path:
        base_dir = get_twitter_video_path() if is_video else get_twitter_image_path()
        default_suffix = ".mp4" if is_video else ".jpg"
        suffix = default_suffix if is_video else self._guess_media_suffix(url, ".jpg")
        return base_dir / f"{self._hash_url(url)}_{request_id}{suffix}"

    async def _download_twitter_video(self, url: str, request_id: str) -> Path:
        max_bytes = (
            self.max_video_size_mb * 1024 * 1024 if self.max_video_size_mb > 0 else None
        )
        size_mb = await self._estimate_total_size_mb(
            url,
            None,
            headers=TWITTER_DOWNLOAD_HEADERS,
        )
        logger.debug(
            "𝕏 估算视频大小: %s MB",
            f"{size_mb:.2f}" if size_mb is not None else "未知",
        )
        if size_mb is not None and max_bytes and size_mb * 1024 * 1024 > max_bytes:
            raise SizeLimitExceeded("超过大小限制")

        output_path = self._build_twitter_path(
            url, is_video=True, request_id=request_id
        )
        await self._download_stream(
            url,
            output_path,
            cookies=None,
            max_bytes=max_bytes,
            headers=TWITTER_DOWNLOAD_HEADERS,
        )
        return output_path

    async def _download_twitter_image(self, url: str, request_id: str) -> Path:
        output_path = self._build_twitter_path(
            url, is_video=False, request_id=request_id
        )
        await self._download_stream(
            url,
            output_path,
            cookies=None,
            max_bytes=None,
            headers=TWITTER_DOWNLOAD_HEADERS,
        )
        return output_path

    # region X GIF 转码
    async def _probe_twitter_video_meta(
        self, video_path: Path
    ) -> tuple[float | None, float | None]:
        """用 ffprobe 读取原 MP4 的时长和帧率, 不可用或失败时返回 (None, None)."""
        if not shutil.which("ffprobe"):
            return None, None

        cmd = [
            "ffprobe",
            "-v",
            "error",
            "-select_streams",
            "v:0",
            "-show_entries",
            "stream=avg_frame_rate,r_frame_rate,duration:format=duration",
            "-of",
            "json",
            str(video_path),
        ]
        process = await asyncio.create_subprocess_exec(
            *cmd,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        try:
            stdout, _ = await asyncio.wait_for(
                process.communicate(),
                timeout=TWITTER_GIF_PROBE_TIMEOUT_SEC,
            )
        except asyncio.CancelledError:
            process.kill()
            await process.wait()
            raise
        except Exception as exc:
            if process.returncode is None:
                process.kill()
                await process.wait()
            logger.debug("⚠️ X GIF ffprobe 读取失败(忽略并继续): %s", str(exc))
            return None, None

        if process.returncode != 0:
            return None, None

        try:
            data = json.loads(stdout.decode("utf-8", errors="ignore"))
        except Exception:
            return None, None

        streams = data.get("streams") or []
        stream = streams[0] if streams and isinstance(streams[0], dict) else {}
        fmt = data.get("format") if isinstance(data.get("format"), dict) else {}

        duration: float | None = None
        for raw_dur in (stream.get("duration"), fmt.get("duration")):
            if raw_dur is None:
                continue
            try:
                val = float(raw_dur)
            except (TypeError, ValueError):
                continue
            if val > 0:
                duration = val
                break

        src_fps = _parse_frame_rate(stream.get("avg_frame_rate")) or _parse_frame_rate(
            stream.get("r_frame_rate")
        )
        return duration, src_fps

    async def _convert_twitter_gif(self, video_path: Path) -> Path | None:
        """按质量优先四档阶梯将 X GIF (MP4) 转码为真 GIF.

        优先压入 1MB 以内用于动画表情发送; 若开启了大 GIF 文件回退,
        沿途暂存第一份画质最高且 <= 10MB 的产物, 全部档位均超 1MB 时直接返回该高清文件,
        无需重复转码; 失败或连 10MB 也超限时返回 None 回退原 MP4.
        """
        if not shutil.which("ffmpeg"):
            logger.debug("⏭️ 未检测到 ffmpeg, X GIF 回退原 MP4 发送")
            return None

        allow_file_fallback = bool(getattr(self, "twitter_gif_file_fallback", True))
        src_size = await asyncio.to_thread(
            lambda: video_path.stat().st_size if video_path.exists() else 0
        )
        duration, src_fps = await self._probe_twitter_video_meta(video_path)
        logger.debug(
            "🎞️ X GIF 准备转码: src=%.2fKB, duration=%s, fps=%s, limit=%.1fKB, file_fallback=%s",
            src_size / 1024,
            f"{duration:.2f}s" if duration is not None else "未知",
            f"{src_fps:.2f}" if src_fps is not None else "未知",
            TWITTER_GIF_MAX_BYTES / 1024,
            "开" if allow_file_fallback else "关",
        )
        if duration is not None and duration > TWITTER_GIF_MAX_DURATION_SEC:
            logger.debug(
                "⏭️ X GIF 时长 %.2fs 超过 %.1fs 上限, 回退原 MP4 发送",
                duration,
                TWITTER_GIF_MAX_DURATION_SEC,
            )
            return None

        gif_path = video_path.with_name(f"{video_path.stem}.gif")
        if gif_path == video_path:
            gif_path = video_path.with_name(f"{video_path.stem}_converted.gif")
        best_file_candidate: Path | None = None
        best_file_size = 0
        best_file_preset = ""

        try:
            for preset in TWITTER_GIF_PRESETS:
                vf = _build_gif_filter_graph(preset, src_fps)
                cmd = [
                    "ffmpeg",
                    "-y",
                    "-v",
                    "error",
                    "-i",
                    str(video_path),
                    "-vf",
                    vf,
                    "-loop",
                    "0",
                    str(gif_path),
                ]
                tier_start = time.perf_counter()
                process = await asyncio.create_subprocess_exec(
                    *cmd,
                    stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.PIPE,
                )
                try:
                    _, stderr = await asyncio.wait_for(
                        process.communicate(),
                        timeout=TWITTER_GIF_FFMPEG_TIMEOUT_SEC,
                    )
                except asyncio.CancelledError:
                    process.kill()
                    await process.wait()
                    await asyncio.to_thread(gif_path.unlink, missing_ok=True)
                    raise
                except asyncio.TimeoutError:
                    process.kill()
                    await process.wait()
                    await asyncio.to_thread(gif_path.unlink, missing_ok=True)
                    logger.warning(
                        "⚠️ X GIF 转码超时(档位=%s, >%.0fs), 回退原 MP4 发送",
                        preset.name,
                        TWITTER_GIF_FFMPEG_TIMEOUT_SEC,
                    )
                    return None

                tier_elapsed = time.perf_counter() - tier_start
                if process.returncode != 0:
                    err_msg = stderr.decode("utf-8", errors="ignore").strip()
                    await asyncio.to_thread(gif_path.unlink, missing_ok=True)
                    logger.warning(
                        "⚠️ X GIF 转码失败(档位=%s, 耗时=%.2fs): %s, 回退原 MP4 发送",
                        preset.name,
                        tier_elapsed,
                        err_msg[:200],
                    )
                    return None

                gif_size = await asyncio.to_thread(
                    lambda: gif_path.stat().st_size if gif_path.exists() else 0
                )
                if gif_size <= 0:
                    await asyncio.to_thread(gif_path.unlink, missing_ok=True)
                    logger.warning(
                        "⚠️ X GIF 转码输出为空(档位=%s, 耗时=%.2fs), 回退原 MP4 发送",
                        preset.name,
                        tier_elapsed,
                    )
                    return None

                logger.debug(
                    "🎞️ X GIF 档位完成: preset=%s, size=%.1fKB/%.1fKB, 耗时=%.2fs",
                    preset.name,
                    gif_size / 1024,
                    TWITTER_GIF_MAX_BYTES / 1024,
                    tier_elapsed,
                )
                if gif_size <= TWITTER_GIF_MAX_BYTES:
                    if best_file_candidate is not None:
                        await asyncio.to_thread(
                            best_file_candidate.unlink, missing_ok=True
                        )
                        best_file_candidate = None
                    return gif_path

                # 开启文件回退时, 保留沿途第一份画质最高且 <= 10MB 的产物, 避免重复转码
                if (
                    allow_file_fallback
                    and best_file_candidate is None
                    and gif_size <= TWITTER_GIF_FILE_MAX_BYTES
                ):
                    candidate_path = video_path.with_name(f"{video_path.stem}_hq.gif")
                    await asyncio.to_thread(gif_path.replace, candidate_path)
                    best_file_candidate = candidate_path
                    best_file_size = gif_size
                    best_file_preset = preset.name
                    logger.debug(
                        "📎 X GIF 暂存高清文件候选: preset=%s, size=%.2fMB/%.1fMB",
                        preset.name,
                        gif_size / (1024 * 1024),
                        TWITTER_GIF_FILE_MAX_BYTES / (1024 * 1024),
                    )
                    continue

                # 超出上限, 删除当前产物继续尝试下一档
                await asyncio.to_thread(gif_path.unlink, missing_ok=True)

            if best_file_candidate is not None:
                logger.info(
                    "📎 X GIF 全部 %d 档均超过 %.1fKB, 改用已转码的高清 GIF 文件发送: preset=%s, size=%.2fMB",
                    len(TWITTER_GIF_PRESETS),
                    TWITTER_GIF_MAX_BYTES / 1024,
                    best_file_preset,
                    best_file_size / (1024 * 1024),
                )
                result_path = best_file_candidate
                best_file_candidate = None
                return result_path

            logger.info(
                "⏭️ X GIF 全部 %d 档均超过 %s 上限, 回退原 MP4 发送",
                len(TWITTER_GIF_PRESETS),
                (
                    f"1MB/文件 {TWITTER_GIF_FILE_MAX_BYTES / 1_000_000:.0f}MB"
                    if allow_file_fallback
                    else f"{TWITTER_GIF_MAX_BYTES / 1024:.1f}KB"
                ),
            )
            return None
        finally:
            if best_file_candidate is not None:
                await asyncio.to_thread(best_file_candidate.unlink, missing_ok=True)

    # endregion

    def _build_twitter_info(self, result: TwitterResult) -> str:
        header = [f"X @{result.author}" if result.author else "X"]
        if result.created_at:
            header.append(result.created_at)
        lines = [" | ".join(header)]
        if result.source_url:
            lines.append(f"链接: {result.source_url}")
        return "\n".join(lines)

    async def _process_twitter(
        self, event: AstrMessageEvent, target_link: str, is_from_card: bool = False
    ) -> None:
        process_start = time.perf_counter()
        timing: dict[str, float] = {}

        self._refresh_config()
        if not self.twitter_enabled:
            return

        source_tag = "(来自卡片)" if is_from_card else ""
        request_id = uuid.uuid4().hex[:8]
        await self._send_reaction_emoji(event, source_tag)

        target_link = (target_link or "").strip()
        if not target_link:
            logger.warning("⚠️ X 链接为空%s", source_tag)
            return
        logger.info("𝕏 解析%s: %s", source_tag, target_link)

        parse_start = time.perf_counter()
        retry_count = getattr(self, "retry_count", 3)
        result: TwitterResult | None = None
        last_error = None

        for attempt in range(retry_count + 1):
            try:
                result = await asyncio.wait_for(
                    self.twitter_extractor.parse(target_link),
                    timeout=30.0,
                )
                break
            except asyncio.CancelledError:
                logger.info("♻️ X 解析任务已中断%s", source_tag)
                return
            except TwitterParseError as exc:
                last_error = str(exc)
                if attempt < retry_count:
                    logger.warning(
                        "⚠️ X 解析失败%s: %s，重试 %d/%d",
                        source_tag,
                        str(exc),
                        attempt + 1,
                        retry_count,
                    )
                    await asyncio.sleep(1.0)
                else:
                    logger.error(
                        "❌ X 解析失败%s: %s (已重试%d次)",
                        source_tag,
                        str(exc),
                        retry_count,
                    )
            except Exception as exc:
                last_error = str(exc)
                if attempt < retry_count:
                    logger.warning(
                        "⚠️ X 解析异常%s: %s，重试 %d/%d",
                        source_tag,
                        str(exc),
                        attempt + 1,
                        retry_count,
                    )
                    await asyncio.sleep(1.0)
                else:
                    logger.error(
                        "❌ X 解析异常%s: %s (已重试%d次)",
                        source_tag,
                        str(exc),
                        retry_count,
                    )

        timing["parse"] = time.perf_counter() - parse_start
        if result is None:
            logger.error(
                "❌ X 解析最终失败%s: %s, 解析耗时=%.2fs",
                source_tag,
                last_error,
                timing["parse"],
            )
            return

        text_chunks = split_twitter_text(result.text or "")
        if not result.has_media and not text_chunks:
            logger.warning("⚠️ X 推文既无正文也无媒体%s", source_tag)
            return
        logger.debug(
            "𝕏 解析结果%s: 正文=%d字/%d段, 图片=%d, 视频=%d, GIF=%d",
            source_tag,
            len(result.text or ""),
            len(text_chunks),
            len(result.image_urls),
            len(result.video_urls),
            len(result.gif_urls),
        )

        info_text = self._build_twitter_info(result)
        media_components: list[object] = []
        standalone_file_components: list[BaseMessageComponent] = []
        media_paths: list[Path] = []
        failed_media = 0
        allow_gif_file_fallback = bool(
            getattr(self, "twitter_gif_file_fallback", True)
        )

        # GIF 在配额与发送模式上视同视频, 保持和现有视频一致的发送行为
        all_video_items: list[tuple[str, bool]] = [
            (url, False) for url in result.video_urls
        ] + [(url, True) for url in result.gif_urls]
        video_items = all_video_items[: self.twitter_max_media]
        remaining = max(self.twitter_max_media - len(video_items), 0)
        image_urls = result.image_urls[:remaining]

        gif_convert_elapsed = 0.0
        gif_file_index = 0
        try:
            download_start = time.perf_counter()
            for url, is_gif in video_items:
                try:
                    video_path = await self._download_twitter_video(url, request_id)
                    media_paths.append(video_path)
                    if is_gif:
                        convert_start = time.perf_counter()
                        gif_path = await self._convert_twitter_gif(video_path)
                        gif_convert_elapsed += time.perf_counter() - convert_start
                        if gif_path is not None:
                            media_paths.append(gif_path)
                            gif_size = await asyncio.to_thread(
                                lambda p=gif_path: p.stat().st_size if p.exists() else 0
                            )
                            if (
                                allow_gif_file_fallback
                                and gif_size > TWITTER_GIF_MAX_BYTES
                            ):
                                gif_file_index += 1
                                base_id = result.tweet_id or request_id
                                suffix = (
                                    f"_{gif_file_index}"
                                    if len(result.gif_urls) > 1
                                    else ""
                                )
                                gif_filename = f"x_{base_id}{suffix}.gif"
                                standalone_file_components.append(
                                    await _build_twitter_gif_file_component(
                                        event, gif_path, gif_filename
                                    )
                                )
                            else:
                                media_components.append(
                                    await _build_twitter_gif_component(event, gif_path)
                                )
                        else:
                            media_components.append(
                                Video.fromFileSystem(str(video_path.resolve()))
                            )
                    else:
                        media_components.append(
                            Video.fromFileSystem(str(video_path.resolve()))
                        )
                except asyncio.CancelledError:
                    raise
                except SizeLimitExceeded:
                    logger.warning(
                        "⚠️ X %s超过大小限制%s (%dMB)",
                        "GIF" if is_gif else "视频",
                        source_tag,
                        self.max_video_size_mb,
                    )
                    failed_media += 1
                except Exception as exc:
                    failed_media += 1
                    logger.warning(
                        "⚠️ X %s下载失败%s: %s",
                        "GIF" if is_gif else "视频",
                        source_tag,
                        str(exc),
                    )

            for url in image_urls:
                try:
                    image_path = await self._download_twitter_image(url, request_id)
                    media_paths.append(image_path)
                    media_components.append(
                        Image.fromFileSystem(str(image_path.resolve()))
                    )
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    failed_media += 1
                    logger.warning("⚠️ X 图片下载失败%s: %s", source_tag, str(exc))

            timing["download"] = max(
                (time.perf_counter() - download_start) - gif_convert_elapsed, 0.0
            )
            if gif_convert_elapsed > 0:
                timing["gif_convert"] = gif_convert_elapsed
            if (
                result.has_media
                and not media_components
                and not standalone_file_components
            ):
                logger.warning(
                    "⚠️ X 媒体下载全部失败%s, 下载耗时=%.2fs",
                    source_tag,
                    timing["download"],
                )
                return

            is_image_post = bool(image_urls and not video_items)
            is_single_video = len(video_items) == 1 and not image_urls
            has_multi_video = len(video_items) > 1
            has_mixed_media = bool(video_items and image_urls)
            enable_merge_send = (
                not result.has_media
                or is_image_post
                or has_multi_video
                or has_mixed_media
                or (is_single_video and self.twitter_merge_send)
            )

            send_start = time.perf_counter()
            if enable_merge_send:
                nodes = Nodes([])
                sender_uin = self._get_merge_sender_uin(event)
                for text in [info_text, *text_chunks]:
                    nodes.nodes.append(Node(uin=sender_uin, content=[Plain(text)]))
                for component in media_components:
                    merge_component = await self._prepare_component_for_merge_send(
                        component
                    )
                    nodes.nodes.append(Node(uin=sender_uin, content=[merge_component]))
                await event.send(MessageChain([nodes]))
                for file_comp in standalone_file_components:
                    await event.send(MessageChain([file_comp]))
            elif media_components:
                await event.send(MessageChain([media_components[0]]))
            else:
                await event.send(MessageChain([standalone_file_components[0]]))

            timing["send"] = time.perf_counter() - send_start
            total_elapsed = time.perf_counter() - process_start
            gif_timing_suffix = (
                f", GIF转码={timing['gif_convert']:.2f}s"
                if "gif_convert" in timing
                else ""
            )
            logger.info(
                "𝕏 处理完成%s: tweet=%s, 媒体=%d, 失败=%d | 耗时: 解析=%.2fs, 下载=%.2fs%s, 发送=%.2fs, 总计=%.2fs",
                source_tag,
                result.tweet_id or "未知",
                len(media_components) + len(standalone_file_components),
                failed_media,
                timing.get("parse", 0),
                timing.get("download", 0),
                gif_timing_suffix,
                timing.get("send", 0),
                total_elapsed,
            )
        finally:
            if media_paths:
                await self.cleanup_files(media_paths, [])

    async def handle_twitter(self, event: AstrMessageEvent) -> None:
        if not self.twitter_enabled:
            return
        if self._is_self_message(event):
            return
        if await self._is_bot_muted(event):
            return
        event.should_call_llm(True)
        links = extract_twitter_links(event.message_str)
        logger.info("𝕏 匹配链接: %s", links)
        if not links:
            return
        try:
            await self._process_twitter(event, links[0], is_from_card=False)
        except asyncio.CancelledError:
            logger.info("♻️ X 解析任务已中断")
            return
