# region 导入
import asyncio
import hashlib
import json
import re
import time
import traceback
from pathlib import Path
from random import choice
from urllib.parse import urlparse

import httpx

import astrbot.api.message_components as Comp
from astrbot.api import AstrBotConfig, logger
from astrbot.api.event import AstrMessageEvent, filter
from astrbot.api.star import Context, Star, register

from .core.bilibili import BILI_MESSAGE_PATTERN, BilibiliMixin
from .core.common import (
    SizeLimitExceeded,
    get_bili_cookies_file,
    get_generic_cookies_file,
    get_youtube_cookies_file,
)
from .core.common.card_renderer import find_default_font, find_emoji_font
from .core.common.font_manager import (
    get_managed_font_paths,
    get_user_font_paths,
    install_managed_fonts,
    set_managed_fonts_enabled,
    set_user_font_paths,
)
from .core.common.reply_templates import (
    DEFAULT_DURATION_LIMIT_REPLY,
    DEFAULT_SIZE_LIMIT_REPLY,
)
from .core.douyin import DOUYIN_MESSAGE_PATTERN, DouyinExtractor
from .core.douyin.handler import DouyinMixin
from .core.generic import GENERIC_URL_PATTERN, GenericExtractor
from .core.generic.handler import GenericMixin
from .core.registry import (
    PLATFORM_BY_KEY,
    PLATFORM_DEFAULT_LABELS,
    PLATFORM_LABELS,
    PLATFORMS,
    TASK_QUALNAME_TOKENS,
    classify_links,
)
from .core.twitter import TWITTER_MESSAGE_PATTERN, TwitterExtractor
from .core.twitter.handler import TwitterMixin
from .core.weibo import WEIBO_MESSAGE_PATTERN, WeiboExtractor
from .core.weibo.handler import WeiboMixin
from .core.xiaohongshu import (
    XHS_MESSAGE_PATTERN,
    XiaohongshuCardRenderer,
    XiaohongshuExtractor,
)
from .core.xiaohongshu.handler import XiaohongshuMixin
from .core.youtube import YOUTUBE_MESSAGE_PATTERN, YoutubeExtractor
from .core.youtube.handler import YoutubeMixin

# endregion

# region 运行时常量
TASK_NAME_PREFIX = "link-resolver-parse"
# JSON 卡片分发时, 平台处理完毕的标记(由 _card_* 异步生成器在最后产出, 不会转发给框架)
CARD_HANDLED = object()
SUMMARY_MODE_TEXT = "文字摘要"
SUMMARY_MODE_CARD = "渲染卡片"
# endregion


# region LinkResolver 类
@register(
    "astrbot_plugin_link_resolver",
    "acacia",
    "解析 & 下载 Bilibili/抖音/小红书/微博/X/YouTube/通用站点(yt-dlp)",
    "1.0.16",
)
class LinkResolverPlugin(
    BilibiliMixin,
    DouyinMixin,
    XiaohongshuMixin,
    WeiboMixin,
    TwitterMixin,
    YoutubeMixin,
    GenericMixin,
    Star,
):
    def __init__(self, context: Context, config: AstrBotConfig | dict | None = None):
        super().__init__(context)
        self.context = context
        self.config = config or context.get_config()
        # 注意：必须在 _active_parse_tasks 初始化之前调用；
        # 该方法通过 asyncio.all_tasks() 扫描清理旧任务，不依赖实例任务池。
        self._cancel_previous_parse_tasks()
        self._active_parse_tasks: set[asyncio.Task] = set()
        self.douyin_extractor = DouyinExtractor()
        self.weibo_extractor = WeiboExtractor()
        self.xhs_extractor = XiaohongshuExtractor()
        self.twitter_extractor = TwitterExtractor()
        self.font_auto_install_enabled = False
        self.youtube_extractor = YoutubeExtractor()
        self.generic_extractor = GenericExtractor()
        self.custom_primary_font_path: str | None = None
        self.custom_emoji_font_path: str | None = None
        self.user_primary_font_ready = False
        self.user_emoji_font_ready = False
        self.managed_primary_font_ready = False
        self.managed_emoji_font_ready = False
        self.xhs_renderer: XiaohongshuCardRenderer | None = None
        self._refresh_config()

    async def initialize(self) -> None:
        """在后台线程做耗时初始化(预加载提取器, 安装可选字体), 避免阻塞事件循环."""
        if self.generic_enabled:
            await asyncio.to_thread(self.generic_extractor.warm_up)
        if not self.font_auto_install_enabled:
            return

        managed_paths = await asyncio.to_thread(install_managed_fonts)
        self.managed_primary_font_ready = managed_paths.primary is not None
        self.managed_emoji_font_ready = managed_paths.emoji is not None
        self._refresh_config()

    # region 配置
    def _get_config_value(self, key: str, default):
        keys = key.split(".")
        val = self.config
        for k in keys:
            if isinstance(val, dict):
                val = val.get(k)
            else:
                return default
            if val is None:
                return default
        return val

    def _read_summary_mode(self, key: str) -> str:
        mode = str(self._get_config_value(key, SUMMARY_MODE_TEXT)).strip()
        if mode not in (SUMMARY_MODE_TEXT, SUMMARY_MODE_CARD):
            return SUMMARY_MODE_TEXT
        return mode

    def _refresh_config(self) -> None:
        self._configure_managed_fonts()
        user_font_paths = get_user_font_paths()
        managed_font_paths = get_managed_font_paths()
        self.managed_primary_font_ready = managed_font_paths.primary is not None
        self.managed_emoji_font_ready = managed_font_paths.emoji is not None
        self.default_primary_font = find_default_font()
        self.default_emoji_font = find_emoji_font()
        self.user_primary_font_ready = bool(
            user_font_paths.primary
            and self.default_primary_font == user_font_paths.primary
        )
        self.user_emoji_font_ready = bool(
            user_font_paths.emoji and self.default_emoji_font == user_font_paths.emoji
        )
        if self.custom_primary_font_path and not self.user_primary_font_ready:
            logger.warning(
                "⚠️ 自定义主字体路径不可用或无法加载: %s",
                self.custom_primary_font_path,
            )
        if self.custom_emoji_font_path and not self.user_emoji_font_ready:
            logger.warning(
                "⚠️ 自定义 Emoji 字体路径不可用或无法加载: %s",
                self.custom_emoji_font_path,
            )

        # 平台启用列表
        enable_platforms = self._get_config_value(
            "enable_platforms", list(PLATFORM_DEFAULT_LABELS)
        )
        if not isinstance(enable_platforms, list):
            enable_platforms = list(PLATFORM_DEFAULT_LABELS)
        # 生成 bili_enabled / douyin_enabled / ... (属性名由注册表决定)
        for platform in PLATFORMS:
            setattr(self, platform.enabled_attr, platform.label in enable_platforms)

        # B站配置
        self.quality_label = str(
            self._get_config_value("bili_settings.video_quality", "1080P高帧率")
        )
        self.codecs_label = str(
            self._get_config_value("bili_settings.video_codecs", "AVC")
        )
        self.allow_hdr = bool(self._get_config_value("bili_settings.allow_hdr", False))
        self.allow_dolby = bool(
            self._get_config_value("bili_settings.allow_dolby", False)
        )
        self.bili_merge_send = bool(
            self._get_config_value("bili_settings.merge_send", False)
        )
        self.bili_summary_mode = self._read_summary_mode("bili_settings.summary_mode")
        self.bili_render_card = self.bili_summary_mode == SUMMARY_MODE_CARD
        self.enable_multi_page = bool(
            self._get_config_value("bili_settings.enable_multi_page", True)
        )
        self.multi_page_max = max(
            1, int(self._get_config_value("bili_settings.multi_page_max", 3))
        )
        self.bili_max_duration_seconds = max(
            0, int(self._get_config_value("bili_settings.max_duration_seconds", 300))
        )
        self.allow_quality_fallback = bool(
            self._get_config_value("bili_settings.allow_quality_fallback", True)
        )
        # 从配置读取 Cookie 并写入文件
        bili_cookies_str = str(
            self._get_config_value("bili_settings.cookies", "")
        ).strip()
        if bili_cookies_str:
            try:
                cookies_file = get_bili_cookies_file()
                cookies_file.parent.mkdir(parents=True, exist_ok=True)
                # 恢复 Netscape 格式的换行符（网页配置粘贴时可能丢失）
                if "\n" not in bili_cookies_str and ".bilibili.com" in bili_cookies_str:
                    bili_cookies_str = re.sub(
                        r"\s+(\.(?:www\.)?bilibili\.com\s)",
                        r"\n\1",
                        bili_cookies_str,
                    )
                    bili_cookies_str = bili_cookies_str.replace("# ", "\n# ").strip()
                cookies_file.write_text(bili_cookies_str, encoding="utf-8")
                logger.info("🍪 B站 Cookie 已从配置写入文件")
            except Exception as exc:
                logger.warning("⚠️ 写入 B站 Cookie 文件失败: %s", str(exc))

        # 抖音配置
        self.douyin_max_media = max(
            1, int(self._get_config_value("douyin_settings.max_media", 99))
        )
        self.douyin_merge_send = bool(
            self._get_config_value("douyin_settings.merge_send", False)
        )
        self.douyin_summary_mode = self._read_summary_mode(
            "douyin_settings.summary_mode"
        )
        self.douyin_render_card = self.douyin_summary_mode == SUMMARY_MODE_CARD

        # 微博配置
        self.weibo_max_media = max(
            1, int(self._get_config_value("weibo_settings.max_media", 99))
        )
        self.weibo_merge_send = bool(
            self._get_config_value("weibo_settings.merge_send", False)
        )
        self.weibo_download_original = bool(
            self._get_config_value("weibo_settings.download_original", True)
        )
        weibo_cookies_str = str(
            self._get_config_value("weibo_settings.cookies", "")
        ).strip()
        self.weibo_extractor.set_cookie(weibo_cookies_str)
        self.weibo_extractor.download_original = self.weibo_download_original
        self.weibo_cookie_enabled = self.weibo_extractor.has_user_cookie()

        # X 配置
        self.twitter_max_media = max(
            1, int(self._get_config_value("twitter_settings.max_media", 99))
        )
        self.twitter_merge_send = bool(
            self._get_config_value("twitter_settings.merge_send", False)
        )
        gif_over_limit_action = str(
            self._get_config_value(
                "twitter_settings.gif_over_limit_action", "改发高清 GIF 文件"
            )
        ).strip()
        self.twitter_gif_file_fallback = gif_over_limit_action == "改发高清 GIF 文件"

        # 通用站点(yt-dlp 兜底)配置
        generic_height_options = {
            "原画 (最高画质)": 0,
            "1080P": 1080,
            "720P": 720,
            "480P": 480,
        }
        self.generic_max_height = generic_height_options.get(
            str(self._get_config_value("generic_settings.max_height", "720P"))
            .strip()
            .upper(),
            720,
        )
        try:
            self.generic_max_duration_seconds = max(
                0,
                int(
                    self._get_config_value("generic_settings.max_duration_seconds", 300)
                ),
            )
        except (TypeError, ValueError):
            self.generic_max_duration_seconds = 300
        self.generic_merge_send = bool(
            self._get_config_value("generic_settings.merge_send", False)
        )
        self.generic_cookies_file = None
        generic_cookies_text = str(
            self._get_config_value("generic_settings.cookies", "")
        ).strip()
        if generic_cookies_text:
            try:
                cookies_file = get_generic_cookies_file()
                cookies_file.write_text(generic_cookies_text, encoding="utf-8")
                self.generic_cookies_file = str(cookies_file)
            except Exception as exc:
                logger.warning("⚠️ 写入通用站点 Cookie 文件失败: %s", str(exc))
        _blocked_domains = self._get_config_value(
            "generic_settings.blocked_domains", []
        )
        self.generic_extractor.set_blocked_domains(
            _blocked_domains if isinstance(_blocked_domains, list) else []
        )

        # YouTube 配置
        _youtube_height = (
            str(self._get_config_value("youtube_settings.max_height", "1080P"))
            .strip()
            .upper()
        )
        youtube_height_options = {
            "原画 (最高画质)": 0,
            "8K": 4320,
            "4K": 2160,
            "1080P": 1080,
            "720P": 720,
            "480P": 480,
            "360P": 360,
            "240P": 240,
            "144P": 144,
        }
        # 兼容早期配置中的数字分辨率值.
        legacy_youtube_height_options = {
            "0": 0,
            "144": 144,
            "240": 240,
            "360": 360,
            "480": 480,
            "720": 720,
            "1080": 1080,
            "2160": 2160,
            "4320": 4320,
        }
        self.youtube_max_height = youtube_height_options.get(
            _youtube_height,
            legacy_youtube_height_options.get(_youtube_height, 720),
        )
        self.youtube_max_duration_seconds = max(
            0, int(self._get_config_value("youtube_settings.max_duration_seconds", 300))
        )
        _youtube_codec = (
            str(self._get_config_value("youtube_settings.video_codec", "H.264"))
            .strip()
            .upper()
        )
        self.youtube_video_codec = "av1" if _youtube_codec == "AV1" else "h264"
        self.youtube_merge_send = bool(
            self._get_config_value("youtube_settings.merge_send", False)
        )
        self.youtube_cookies_file = None
        youtube_cookies_text = str(
            self._get_config_value("youtube_settings.cookies", "")
        ).strip()
        if youtube_cookies_text:
            try:
                cookies_file = get_youtube_cookies_file()
                cookies_file.write_text(youtube_cookies_text, encoding="utf-8")
                self.youtube_cookies_file = str(cookies_file)
                logger.info("🍪 YouTube Cookie 已从配置写入文件")
            except Exception as exc:
                logger.warning("⚠️ 写入 YouTube Cookie 文件失败: %s", str(exc))
        _youtube_client = str(
            self._get_config_value("youtube_settings.player_client", "default")
        ).strip()
        self.youtube_player_client = (
            _youtube_client
            if _youtube_client in {"default", "web_embedded"}
            else "default"
        )

        # 小红书配置
        self.xhs_max_media = max(
            1, int(self._get_config_value("xhs_settings.max_media", 99))
        )
        self.xhs_merge_send = bool(
            self._get_config_value("xhs_settings.merge_send", False)
        )
        self.xhs_summary_mode = self._read_summary_mode("xhs_settings.summary_mode")
        self.xhs_render_card = self.xhs_summary_mode == SUMMARY_MODE_CARD
        self.xhs_download_original = bool(
            self._get_config_value("xhs_settings.download_original", True)
        )
        self.xhs_prefer_ci_png = bool(
            self._get_config_value("xhs_settings.prefer_ci_png", True)
        )
        self.xhs_auto_unmerge_threshold_mb = int(
            self._get_config_value("xhs_settings.auto_unmerge_threshold_mb", 50)
        )
        self.xhs_qq_image_size_limit_mb = max(
            0, int(self._get_config_value("xhs_settings.qq_image_size_limit_mb", 30))
        )
        self.xhs_concurrent_download = bool(
            self._get_config_value("xhs_settings.concurrent_download", True)
        )
        xhs_cookies_str = str(
            self._get_config_value("xhs_settings.cookies", "")
        ).strip()
        xhs_extractor = getattr(self, "xhs_extractor", None)
        if xhs_extractor is not None:
            xhs_extractor.set_cookie(xhs_cookies_str)
            self.xhs_cookie_enabled = xhs_extractor.has_user_cookie()
        else:
            self.xhs_cookie_enabled = bool(
                XiaohongshuExtractor._parse_cookie_header(xhs_cookies_str)
            )

        # 通用配置
        self.retry_count = max(
            0, int(self._get_config_value("general_settings.retry_count", 3))
        )
        self.reaction_emoji_enabled = bool(
            self._get_config_value("general_settings.reaction_emoji_enabled", True)
        )
        _raw_list = self._get_config_value(
            "general_settings.reaction_emoji_list", [127827]
        )
        _emoji_list: list[int] = []
        if isinstance(_raw_list, list):
            for item in _raw_list[:5]:
                coerced = self._coerce_positive_int(item, 0)
                if coerced > 0:
                    _emoji_list.append(coerced)
        self.reaction_emoji_list = _emoji_list
        _strategy = str(
            self._get_config_value("general_settings.reaction_emoji_strategy", "随机")
        ).strip()
        self.reaction_emoji_strategy = (
            _strategy if _strategy in ("随机", "顺序循环") else "随机"
        )
        self.reaction_emoji_type = "1"  # 固定值，无需配置
        self.max_video_size_mb = int(
            self._get_config_value("general_settings.max_video_size_mb", 200)
        )
        self.merge_send_as_sender = bool(
            self._get_config_value("general_settings.merge_send_as_sender", False)
        )
        _mode = str(
            self._get_config_value("general_settings.error_notify_mode", "静默")
        ).strip()
        self.error_notify_mode = _mode if _mode in ("静默", "脱敏", "报错") else "静默"
        self.duration_limit_reply = str(
            self._get_config_value(
                "reply_templates.duration_exceeded",
                DEFAULT_DURATION_LIMIT_REPLY,
            )
        )
        self.size_limit_reply = str(
            self._get_config_value(
                "reply_templates.size_exceeded",
                DEFAULT_SIZE_LIMIT_REPLY,
            )
        )

        # 群过滤配置(黑/白名单)
        _gf_mode = str(self._get_config_value("group_filter.mode", "黑名单")).strip()
        self.group_filter_mode = (
            _gf_mode if _gf_mode in ("黑名单", "白名单") else "黑名单"
        )
        _gf_list = self._get_config_value("group_filter.group_list", [])
        if isinstance(_gf_list, list):
            self.group_filter_list = [
                str(item).strip() for item in _gf_list if str(item).strip()
            ]
        else:
            self.group_filter_list = []

        alias = self._normalize_quality_alias(self.quality_label)
        if alias == "HDR":
            self.allow_hdr = True
        if alias == "DOLBY":
            self.allow_dolby = True

        self.quality_enum_name, self.video_quality = self._resolve_quality(alias)
        self.codecs_enum_name, self.video_codecs = self._resolve_codecs(
            self.codecs_label
        )

        # 构建启用平台列表
        enabled_list = [p for p in PLATFORM_LABELS if p in enable_platforms]
        duration_label = (
            f"{self.bili_max_duration_seconds}s"
            if self.bili_max_duration_seconds > 0
            else "无限制"
        )
        xhs_image_limit_label = (
            f"{self.xhs_qq_image_size_limit_mb}MB"
            if self.xhs_qq_image_size_limit_mb > 0
            else "关闭"
        )
        logger.info(
            "📹 LinkResolver 配置: 平台=%s, B站(画质=%s,合并=%s,摘要=%s,时长<=%s), 抖音(合并=%s,摘要=%s), 小红书(原图=%s,摘要=%s,大图转文件=%s,Cookie=%s), 微博(原图=%s,合并=%s,Cookie=%s), X(合并=%s,最多=%d), YouTube(最高=%sp,编码=%s,时长<=%ss,合并=%s), 字体(自动安装=%s,主字体=%s,Emoji=%s), 重试=%d",
            "/".join(enabled_list) if enabled_list else "无",
            self.video_quality.name,
            "开" if self.bili_merge_send else "关",
            "卡片" if self.bili_render_card else "文字",
            duration_label,
            "开" if self.douyin_merge_send else "关",
            "卡片" if self.douyin_render_card else "文字",
            "开" if self.xhs_download_original else "关",
            "卡片" if self.xhs_render_card else "文字",
            xhs_image_limit_label,
            "开" if self.xhs_cookie_enabled else "关",
            "开" if self.weibo_download_original else "关",
            "开" if self.weibo_merge_send else "关",
            "开" if self.weibo_cookie_enabled else "关",
            "开" if self.twitter_merge_send else "关",
            self.twitter_max_media,
            self.youtube_max_height or "不限",
            "AV1" if self.youtube_video_codec == "av1" else "H.264",
            self.youtube_max_duration_seconds or "不限",
            "开" if self.youtube_merge_send else "关",
            "开" if self.font_auto_install_enabled else "关",
            "用户配置"
            if self.user_primary_font_ready
            else (
                "插件"
                if self.managed_primary_font_ready
                else ("系统/现有" if self.default_primary_font else "无")
            ),
            "用户配置"
            if self.user_emoji_font_ready
            else (
                "插件"
                if self.managed_emoji_font_ready
                else ("系统" if self.default_emoji_font else "无")
            ),
            self.retry_count,
        )
        logger.info(
            "🚦 群过滤: 模式=%s, 数量=%d",
            self.group_filter_mode,
            len(self.group_filter_list),
        )
        self.xhs_renderer = XiaohongshuCardRenderer(self.default_primary_font)

    # endregion

    def _configure_managed_fonts(self) -> None:
        """根据配置决定是否启用用户字体和自动安装插件字体。"""
        custom_primary_font = str(
            self._get_config_value("general_settings.custom_font_path", "")
        ).strip()
        custom_emoji_font = str(
            self._get_config_value("general_settings.custom_emoji_font_path", "")
        ).strip()
        self.custom_primary_font_path = custom_primary_font or None
        self.custom_emoji_font_path = custom_emoji_font or None
        set_user_font_paths(custom_primary_font, custom_emoji_font)

        self.font_auto_install_enabled = bool(
            self._get_config_value("general_settings.auto_install_fonts", False)
        )
        set_managed_fonts_enabled(self.font_auto_install_enabled)
        if not self.font_auto_install_enabled:
            self.managed_primary_font_ready = False
            self.managed_emoji_font_ready = False

    # region 解析任务管理
    def _register_parse_task(
        self, kind: str, event: AstrMessageEvent | None = None
    ) -> None:
        task = asyncio.current_task()
        if task is None:
            return
        message_id = None
        if event is not None:
            message_id = self._extract_reaction_message_id(event)
        tag = f"{kind}:{message_id or 'unknown'}"
        try:
            task.set_name(f"{TASK_NAME_PREFIX}:{tag}:{int(time.time() * 1000)}")
        except Exception:
            pass
        self._active_parse_tasks.add(task)
        task.add_done_callback(lambda t: self._active_parse_tasks.discard(t))

    def _cancel_previous_parse_tasks(self) -> None:
        """通过 asyncio.all_tasks() 按任务名/协程名扫描并取消旧解析任务。

        不依赖 self._active_parse_tasks（调用时该属性尚未初始化）。
        """
        cancelled: list[str] = []
        candidates: set[asyncio.Task] = set()

        loop = None
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            try:
                loop = asyncio.get_event_loop()
            except RuntimeError:
                loop = None

        if loop:
            try:
                current_task = asyncio.current_task(loop=loop)
            except Exception:
                current_task = None
            try:
                tasks = asyncio.all_tasks(loop)
            except Exception:
                tasks = set()
            for task in tasks:
                if task is current_task:
                    continue
                name = task.get_name() if hasattr(task, "get_name") else ""
                if isinstance(name, str) and name.startswith(TASK_NAME_PREFIX):
                    candidates.add(task)
                    continue
                try:
                    qualname = getattr(task.get_coro(), "__qualname__", "")
                except Exception:
                    qualname = ""
                if any(token in qualname for token in TASK_QUALNAME_TOKENS):
                    candidates.add(task)

        for task in candidates:
            if task.done():
                continue
            try:
                task.cancel()
                name = task.get_name() if hasattr(task, "get_name") else ""
                if name:
                    cancelled.append(name)
            except Exception:
                continue

        if cancelled:
            sample = ", ".join(cancelled[:5])
            suffix = "..." if len(cancelled) > 5 else ""
            logger.info(
                "♻️ 插件重载，已中断旧解析任务 %d 个（已进入发送阶段的任务无法终止）: %s%s",
                len(cancelled),
                sample,
                suffix,
            )
        else:
            logger.info("♻️ 插件重载，未发现可中断的旧解析任务")

    # endregion

    # region 通用工具
    def _has_json_component(self, event: AstrMessageEvent) -> bool:
        if not hasattr(event, "message_obj") or not hasattr(
            event.message_obj, "message"
        ):
            return False
        for component in event.message_obj.message:
            if isinstance(component, dict):
                comp_type = component.get("type")
                if comp_type == "reply":
                    continue
                if comp_type and "json" in str(comp_type).lower():
                    return True
                continue
            if isinstance(component, Comp.Json):
                return True
            comp_type = getattr(component, "type", None)
            if comp_type and "json" in str(comp_type).lower():
                return True
        return False

    @staticmethod
    def _coerce_positive_int(value: object, default: int) -> int:
        if value is None:
            return default
        if isinstance(value, bool):
            return default
        try:
            if isinstance(value, (int, float)):
                parsed = int(value)
                return parsed if parsed > 0 else default
            text = str(value).strip()
            if text.isdigit():
                parsed = int(text)
                return parsed if parsed > 0 else default
        except Exception:
            return default
        return default

    @staticmethod
    def _format_duration(duration_seconds: int | None) -> str | None:
        if not duration_seconds:
            return None
        minutes = int(duration_seconds) // 60
        seconds = int(duration_seconds) % 60
        return f"{minutes}:{seconds:02d}"

    @staticmethod
    def _hash_url(url: str) -> str:
        return hashlib.md5(url.encode()).hexdigest()[:16]

    @staticmethod
    def _guess_media_suffix(url: str, default: str) -> str:
        try:
            suffix = Path(urlparse(url).path).suffix
        except Exception:
            suffix = ""
        if suffix and len(suffix) <= 5:
            return suffix
        return default

    # endregion

    # region 链接提取
    @staticmethod
    def _extract_urls_from_text(text: str) -> list[str]:
        if not text:
            return []
        return re.findall(r"https?://[^\s'\"<>]+", text)

    def _coerce_json_payload(self, json_component) -> dict | None:
        def unwrap(value, depth: int = 0) -> dict | None:
            if depth > 4 or value is None:
                return None
            if isinstance(value, str):
                value = value.strip()
                if not value:
                    return None
                try:
                    return unwrap(json.loads(value), depth + 1)
                except Exception:
                    return None
            if isinstance(value, dict):
                if any(
                    key in value
                    for key in ("meta", "prompt", "ver", "app", "view", "config")
                ):
                    return value
                if "data" in value:
                    return unwrap(value["data"], depth + 1)
                return value
            if isinstance(value, list):
                for item in value:
                    payload = unwrap(item, depth + 1)
                    if payload:
                        return payload
            return None

        if hasattr(json_component, "data"):
            return unwrap(json_component.data)
        return unwrap(json_component)

    def extract_links_from_json(self, json_component) -> list[str]:
        links: list[str] = []
        try:
            json_data = self._coerce_json_payload(json_component)
            if not json_data:
                return links

            def search_json_for_links(obj):
                found: list[str] = []
                if isinstance(obj, dict):
                    for value in obj.values():
                        if isinstance(value, str):
                            found.extend(self._extract_urls_from_text(value))
                        elif isinstance(value, (dict, list)):
                            found.extend(search_json_for_links(value))
                elif isinstance(obj, list):
                    for item in obj:
                        if isinstance(item, str):
                            found.extend(self._extract_urls_from_text(item))
                        elif isinstance(item, (dict, list)):
                            found.extend(search_json_for_links(item))
                return found

            links.extend(search_json_for_links(json_data))

            if isinstance(json_data, dict):
                meta = json_data.get("meta", {})
                detail = meta.get("detail_1", {}) if meta else {}
                if detail:
                    for key in ("qqdocurl", "url"):
                        value = detail.get(key, "")
                        if value:
                            links.extend(self._extract_urls_from_text(value))
        except Exception as exc:
            logger.warning("⚠️ 解析 JSON 消息组件失败: %s", str(exc))
        return links

    # endregion

    # region 消息基础判断
    @staticmethod
    def _is_self_message(event: AstrMessageEvent) -> bool:
        try:
            return str(event.get_sender_id()) == str(event.get_self_id())
        except Exception:
            return False

    async def _is_bot_muted(self, event: AstrMessageEvent) -> bool:
        """检测 Bot 是否在群中被禁言。

        通过 OneBot V11 的 get_group_member_info API 获取 Bot 在群中的信息，
        检查 shut_up_timestamp 字段判断是否被禁言。

        Returns:
            True 如果 Bot 被禁言，False 如果未被禁言或无法检测。
        """
        group_id = event.get_group_id()
        if not group_id:
            return False

        bot = getattr(event, "bot", None)
        if bot is None or not hasattr(bot, "call_action"):
            return False

        self_id = event.get_self_id()
        if not self_id:
            return False

        try:
            member_info = await bot.call_action(
                "get_group_member_info",
                group_id=int(group_id),
                user_id=int(self_id),
                no_cache=True,
            )
            shut_up_timestamp = member_info.get("shut_up_timestamp", 0)
            if shut_up_timestamp and shut_up_timestamp > time.time():
                logger.info("🔇 Bot 在群 %s 中被禁言，跳过处理", group_id)
                return True
        except Exception as exc:
            logger.debug("检测禁言状态失败: %s", str(exc))

        return False

    def _is_group_allowed(self, event: AstrMessageEvent) -> bool:
        """根据群过滤(黑/白名单)判断当前群是否允许解析。

        私聊不受过滤限制,始终返回 True。
        """
        group_id = event.get_group_id()
        if not group_id:
            return True
        gid = str(group_id)
        if self.group_filter_mode == "白名单":
            allowed = gid in self.group_filter_list
        else:
            allowed = gid not in self.group_filter_list
        if not allowed:
            logger.debug("🚫 群 %s 被%s拦截,跳过解析", gid, self.group_filter_mode)
        return allowed

    # endregion

    # region 表情回应
    def _extract_reaction_message_id(self, event: AstrMessageEvent) -> int | None:
        raw = getattr(event.message_obj, "raw_message", None)
        candidates: list[object] = []
        if isinstance(raw, dict):
            candidates.append(raw.get("message_id"))
        elif raw is not None and hasattr(raw, "message_id"):
            candidates.append(getattr(raw, "message_id", None))
        candidates.append(getattr(event.message_obj, "message_id", None))
        for value in candidates:
            if value is None:
                continue
            try:
                mid = int(value)
            except Exception:
                continue
            if mid > 0:
                return mid
        return None

    async def _send_reaction_emoji(
        self, event: AstrMessageEvent, source_tag: str
    ) -> None:
        if not self.reaction_emoji_enabled:
            return
        if not self.reaction_emoji_list:
            logger.debug("表情回应跳过%s: 列表为空", source_tag)
            return
        if not event.get_group_id():
            logger.debug("表情回应跳过%s: 非群消息", source_tag)
            return
        bot = getattr(event, "bot", None)
        if bot is None or not hasattr(bot, "set_msg_emoji_like"):
            logger.debug("表情回应跳过%s: 平台不支持", source_tag)
            return
        message_id = self._extract_reaction_message_id(event)
        if message_id is None:
            logger.debug("表情回应跳过%s: 无法获取 message_id", source_tag)
            return
        if self.reaction_emoji_strategy == "顺序循环":
            emoji_ids = list(self.reaction_emoji_list)
        else:
            emoji_ids = [choice(self.reaction_emoji_list)]
        for emoji_id in emoji_ids:
            try:
                await bot.set_msg_emoji_like(
                    message_id=message_id,
                    emoji_id=emoji_id,
                    emoji_type=self.reaction_emoji_type,
                    set=True,
                )
            except Exception as exc:
                logger.warning(
                    "⚠️ 表情回应失败%s: emoji_id=%s, %s", source_tag, emoji_id, str(exc)
                )
            if len(emoji_ids) > 1:
                await asyncio.sleep(0.5)

    # endregion

    # region 下载工具
    async def _probe_stream_size(
        self,
        url: str,
        cookies: dict[str, str] | None = None,
        headers: dict[str, str] | None = None,
    ) -> int | None:
        try:
            headers = headers or {}
            cookies = cookies or {}
            async with httpx.AsyncClient(
                timeout=10.0, headers=headers, cookies=cookies
            ) as client:
                response = await client.head(url, follow_redirects=True)
                if response.status_code >= 400:
                    return None
                length = response.headers.get("Content-Length")
                if length:
                    return int(length)
                range_headers = {**headers, "Range": "bytes=0-0"}
                response = await client.get(url, headers=range_headers)
                content_range = response.headers.get("Content-Range", "")
                if "/" in content_range:
                    return int(content_range.split("/")[-1])
        except asyncio.CancelledError:
            raise
        except Exception:
            return None
        return None

    async def _estimate_total_size_mb(
        self,
        video_url: str,
        audio_url: str | None,
        cookies: dict[str, str] | None = None,
        headers: dict[str, str] | None = None,
    ) -> float | None:
        total = 0
        unknown = False
        for url in (video_url, audio_url):
            if not url:
                continue
            size = await self._probe_stream_size(url, cookies=cookies, headers=headers)
            if size is None:
                unknown = True
                continue
            total += size
        if total == 0 and unknown:
            return None
        return total / 1024 / 1024

    async def _download_stream(
        self,
        url: str,
        output_path: Path,
        cookies: dict[str, str] | None,
        max_bytes: int | None,
        headers: dict[str, str] | None = None,
        retries: int = 3,
        use_range_chunks: bool = False,
        range_chunk_size: int = 4 * 1024 * 1024,
    ) -> int:
        temp_path = output_path.with_suffix(output_path.suffix + ".part")
        last_error: Exception | None = None
        if use_range_chunks:
            # B站 CDN 对裸全量 GET 会中途掐断(567/403), 对有界 Range 则正常放行,
            # 因此按固定大小的有界 Range 分块拉取, 直到 Content-Range 总长拉满。
            hdrs_base = dict(headers or {})
            cks = cookies or {}
            offset = 0
            total_size: int | None = None
            chunk_failures = 0
            try:
                while True:
                    end = offset + range_chunk_size - 1
                    if total_size is not None:
                        end = min(end, total_size - 1)
                    chunk_hdrs = {**hdrs_base, "Range": f"bytes={offset}-{end}"}
                    try:
                        chunk_written = 0
                        async with httpx.AsyncClient(
                            timeout=None, headers=chunk_hdrs, cookies=cks
                        ) as client:
                            async with client.stream(
                                "GET", url, follow_redirects=True
                            ) as response:
                                if response.status_code == 416:
                                    break  # 已到 EOF
                                if response.status_code == 200 and offset > 0:
                                    raise RuntimeError(
                                        "服务器忽略 Range 头, 无法分块下载"
                                    )
                                response.raise_for_status()
                                if response.status_code == 200:
                                    # 不支持 Range 的服务器: 只允许从 0 整包拉取
                                    with open(temp_path, "wb") as file:
                                        async for chunk in response.aiter_bytes(
                                            1024 * 1024
                                        ):
                                            if not chunk:
                                                continue
                                            chunk_written += len(chunk)
                                            if max_bytes and chunk_written > max_bytes:
                                                raise SizeLimitExceeded("超过大小限制")
                                            await asyncio.to_thread(file.write, chunk)
                                    offset += chunk_written
                                    break
                                content_range = response.headers.get(
                                    "Content-Range", ""
                                )
                                m_total = re.search(r"/(\d+)\s*$", content_range)
                                if m_total:
                                    total_size = int(m_total.group(1))
                                    if (
                                        max_bytes
                                        and total_size > max_bytes
                                        and offset == 0
                                    ):
                                        raise SizeLimitExceeded("超过大小限制")
                                mode = "ab" if offset else "wb"
                                with open(temp_path, mode) as file:
                                    async for chunk in response.aiter_bytes(
                                        1024 * 1024
                                    ):
                                        if not chunk:
                                            continue
                                        chunk_written += len(chunk)
                                        if (
                                            max_bytes
                                            and offset + chunk_written > max_bytes
                                        ):
                                            raise SizeLimitExceeded("超过大小限制")
                                        await asyncio.to_thread(file.write, chunk)
                        offset += chunk_written
                        if chunk_written == 0:
                            break  # 防御: 空块, 避免死循环
                        if total_size is not None and offset >= total_size:
                            break
                        if total_size is None and chunk_written < range_chunk_size:
                            break  # 块长小于请求区间且无总长信息, 视为 EOF
                        chunk_failures = 0
                    except asyncio.CancelledError:
                        raise
                    except SizeLimitExceeded:
                        raise
                    except Exception as exc:
                        last_error = exc
                        if (
                            isinstance(exc, httpx.HTTPStatusError)
                            and 400 <= exc.response.status_code < 500
                            and exc.response.status_code not in (408, 429)
                        ):
                            logger.debug(
                                "⏭️ 下载返回 %s, 不重试同一地址: %s",
                                exc.response.status_code,
                                url[:120],
                            )
                            raise
                        chunk_failures += 1
                        if chunk_failures >= retries:
                            raise last_error
                        wait_time = 2**chunk_failures
                        logger.warning(
                            "⚠️ 分块下载失败, %d秒后重试 (%d/%d): %s",
                            wait_time,
                            chunk_failures,
                            retries,
                            str(exc),
                        )
                        await asyncio.sleep(wait_time)
                await asyncio.to_thread(temp_path.replace, output_path)
                return offset
            except asyncio.CancelledError:
                if temp_path.exists():
                    await asyncio.to_thread(temp_path.unlink, missing_ok=True)
                raise
            except SizeLimitExceeded:
                if temp_path.exists():
                    await asyncio.to_thread(temp_path.unlink, missing_ok=True)
                raise
            except Exception:
                if temp_path.exists():
                    await asyncio.to_thread(temp_path.unlink, missing_ok=True)
                raise
        for attempt in range(retries):
            try:
                hdrs = headers or {}
                cks = cookies or {}
                async with httpx.AsyncClient(
                    timeout=None, headers=hdrs, cookies=cks
                ) as client:
                    async with client.stream(
                        "GET", url, follow_redirects=True
                    ) as response:
                        response.raise_for_status()
                        content_length = response.headers.get("Content-Length")
                        if (
                            content_length
                            and max_bytes
                            and int(content_length) > max_bytes
                        ):
                            raise SizeLimitExceeded("超过大小限制")
                        bytes_written = 0

                        # Actually, wrapping each write is fine if chunks are large
                        with open(temp_path, "wb") as file:
                            async for chunk in response.aiter_bytes(1024 * 1024):
                                if not chunk:
                                    continue
                                bytes_written += len(chunk)
                                if max_bytes and bytes_written > max_bytes:
                                    raise SizeLimitExceeded("超过大小限制")
                                await asyncio.to_thread(file.write, chunk)
                await asyncio.to_thread(temp_path.replace, output_path)
                return bytes_written
            except asyncio.CancelledError:
                if temp_path.exists():
                    await asyncio.to_thread(temp_path.unlink, missing_ok=True)
                raise
            except SizeLimitExceeded:
                if temp_path.exists():
                    await asyncio.to_thread(temp_path.unlink, missing_ok=True)
                raise
            except Exception as exc:
                last_error = exc
                if temp_path.exists():
                    await asyncio.to_thread(temp_path.unlink, missing_ok=True)
                # 4xx(除 408/429)多为地址过期/签名或 Referer 不被接受, 重试同一地址无意义,
                # 直接抛出, 让调用方切换候选地址
                if (
                    isinstance(exc, httpx.HTTPStatusError)
                    and 400 <= exc.response.status_code < 500
                    and exc.response.status_code not in (408, 429)
                ):
                    logger.debug(
                        "⏭️ 下载返回 %s, 不重试同一地址: %s",
                        exc.response.status_code,
                        url[:120],
                    )
                    raise
                if attempt < retries - 1:
                    wait_time = 2**attempt
                    logger.warning(
                        "⚠️ 下载失败, %d秒后重试 (%d/%d): %s",
                        wait_time,
                        attempt + 1,
                        retries,
                        str(exc),
                    )
                    await asyncio.sleep(wait_time)
        if last_error:
            raise last_error
        raise RuntimeError("下载失败")

    async def _merge_av(self, v_path: Path, a_path: Path, output_path: Path) -> None:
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
            process = await asyncio.create_subprocess_exec(
                *cmd, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE
            )
            _, stderr = await process.communicate()
            if process.returncode != 0:
                raise RuntimeError(stderr.decode().strip())
        finally:
            await asyncio.to_thread(v_path.unlink, missing_ok=True)
            await asyncio.to_thread(a_path.unlink, missing_ok=True)

    async def download_thumbnail(self, url: str, save_path: Path) -> bool:
        try:
            async with httpx.AsyncClient(timeout=10.0) as client:
                response = await client.get(url)
                if response.status_code == 200:
                    await asyncio.to_thread(save_path.write_bytes, response.content)
                    return True
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.warning("⚠️ 下载封面失败: %s", str(exc))
        return False

    async def calculate_md5(self, file_path: Path) -> str:
        def _sync_md5():
            hasher = hashlib.md5()
            with open(file_path, "rb") as file:
                while chunk := file.read(8192):
                    hasher.update(chunk)
            return hasher.hexdigest()

        return await asyncio.to_thread(_sync_md5)

    async def cleanup_files(
        self, video_paths: list[Path], thumbnail_paths: list[Path]
    ) -> None:
        # Direct Send Pattern: 调用此方法时，文件已通过 await event.send() 被读取完毕
        # 无需延迟，立即清理以避免与后续相同 URL 请求产生竞态条件
        for video_path in video_paths:
            existed = await asyncio.to_thread(video_path.exists)
            await asyncio.to_thread(video_path.unlink, missing_ok=True)
            logger.debug("🧹 清理视频文件: path=%s, existed=%s", video_path, existed)
        for thumb_path in thumbnail_paths:
            existed = await asyncio.to_thread(thumb_path.exists)
            await asyncio.to_thread(thumb_path.unlink, missing_ok=True)
            logger.debug("🧹 清理缩略图文件: path=%s, existed=%s", thumb_path, existed)

    # endregion

    # region 合并转发发送人获取
    def _get_merge_sender_uin(self, event: AstrMessageEvent) -> str:
        """获取合并转发使用的 uin

        根据 merge_send_as_sender 配置决定使用发送者的 uin 还是 Bot 的 uin
        """
        if self.merge_send_as_sender:
            sender_id = event.get_sender_id()
            if sender_id:
                return str(sender_id)
        return str(event.get_self_id())

    async def _prepare_component_for_merge_send(
        self, component: Comp.BaseMessageComponent
    ) -> Comp.BaseMessageComponent:
        """规避 AstrBot 合并转发视频节点未走异步 to_dict 的兼容问题。"""

        if not isinstance(component, Comp.Video):
            return component

        file_ref = str(getattr(component, "file", "") or "").strip()
        if not file_ref or file_ref.startswith(("http://", "https://", "base64://")):
            return component

        try:
            callback_url = await component.register_to_file_service()
        except Exception as exc:
            logger.debug("⏭️ 合并转发视频保留本地路径: %s", str(exc))
            return component

        logger.debug("🔗 合并转发视频改用回调地址: %s", callback_url)
        return Comp.Video.fromURL(
            callback_url,
            cover=getattr(component, "cover", ""),
            c=getattr(component, "c", 2),
        )

    # endregion

    # region 事件处理器
    # 每个平台的 @filter.regex 处理器必须静态声明(框架限制), 但都只做三件事:
    # 过滤 -> 登记任务 -> 交给 _guarded / _guarded_stream 执行(统一兜底).
    @filter.regex(BILI_MESSAGE_PATTERN, priority=10)
    async def handle_bili_video(self, event: AstrMessageEvent):
        if self._has_json_component(event) or not self._is_group_allowed(event):
            return
        self._register_parse_task("bili", event)
        await self._guarded("bili", event, BilibiliMixin.handle_bili_video(self, event))

    @filter.regex(DOUYIN_MESSAGE_PATTERN, priority=10)
    async def handle_douyin(self, event: AstrMessageEvent):
        if self._has_json_component(event) or not self._is_group_allowed(event):
            return
        self._register_parse_task("douyin", event)
        await self._guarded("douyin", event, DouyinMixin.handle_douyin(self, event))

    @filter.regex(XHS_MESSAGE_PATTERN, priority=10)
    async def handle_xhs(self, event: AstrMessageEvent):
        if self._has_json_component(event) or not self._is_group_allowed(event):
            return
        self._register_parse_task("xhs", event)
        async for result in self._guarded_stream(
            "xhs", event, XiaohongshuMixin.handle_xhs(self, event)
        ):
            yield result

    @filter.regex(WEIBO_MESSAGE_PATTERN, priority=10)
    async def handle_weibo(self, event: AstrMessageEvent):
        if self._has_json_component(event) or not self._is_group_allowed(event):
            return
        self._register_parse_task("weibo", event)
        await self._guarded("weibo", event, WeiboMixin.handle_weibo(self, event))

    @filter.regex(TWITTER_MESSAGE_PATTERN, priority=10)
    async def handle_twitter(self, event: AstrMessageEvent):
        if self._has_json_component(event) or not self._is_group_allowed(event):
            return
        self._register_parse_task("twitter", event)
        await self._guarded("twitter", event, TwitterMixin.handle_twitter(self, event))

    @filter.regex(YOUTUBE_MESSAGE_PATTERN, priority=10)
    async def handle_youtube(self, event: AstrMessageEvent):
        if self._has_json_component(event) or not self._is_group_allowed(event):
            return
        self._register_parse_task("youtube", event)
        await self._guarded("youtube", event, YoutubeMixin.handle_youtube(self, event))

    @filter.regex(GENERIC_URL_PATTERN, priority=10)
    async def handle_generic(self, event: AstrMessageEvent):
        if self._has_json_component(event) or not self._is_group_allowed(event):
            return
        # 正则对任意链接都会触发; 未启用或不在白名单时 GenericMixin 内部会立即返回,
        # 所以这里放在域名预检之后再登记任务, 避免给无关消息登记解析任务.
        if not self.generic_enabled or not self.generic_extractor.extract_links(
            event.message_str
        ):
            return
        self._register_parse_task("generic", event)
        await self._guarded("generic", event, GenericMixin.handle_generic(self, event))

    # endregion

    # region 统一兜底
    def _report_unhandled_error(
        self, key: str, event: AstrMessageEvent, exc: Exception
    ) -> None:
        """记录未被平台流程处理的异常, 并按 error_notify_mode 决定是否通知群聊.

        典型来源: napcat 发送大文件超时(ActionFailed retcode=1200)、
        解析库抛出的非预期异常. 这些异常若冒到框架会表现为 Star handle error.
        """
        label = PLATFORM_BY_KEY[key].label if key in PLATFORM_BY_KEY else key
        logger.error(
            "❌ %s 处理出现未捕获异常(已兜底): %s: %s",
            label,
            type(exc).__name__,
            str(exc)[:300],
        )
        logger.debug("🔍 %s 异常堆栈:\n%s", label, traceback.format_exc())
        try:
            if self.error_notify_mode == "报错":
                event.set_result(event.plain_result(f"❌ {label} 处理失败: {exc}"))
            elif self.error_notify_mode == "脱敏":
                event.set_result(event.plain_result(f"❌ {label} 处理失败"))
        except Exception as notify_exc:
            logger.warning("⚠️ 发送失败通知时出错: %s", str(notify_exc))

    async def _guarded(self, key: str, event: AstrMessageEvent, awaitable) -> None:
        """执行平台协程, 吞掉非取消类异常(取消异常照常向上传播)."""
        try:
            await awaitable
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            self._report_unhandled_error(key, event, exc)

    async def _guarded_stream(
        self, key: str, event: AstrMessageEvent, agen, error_result=None
    ):
        """_guarded 的异步生成器版本(用于 yield 结果的平台, 如小红书).

        error_result 非 None 时, 兜底异常后会额外产出它(卡片分发用它标记"已处理").
        """
        try:
            async for item in agen:
                yield item
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            self._report_unhandled_error(key, event, exc)
            if error_result is not None:
                yield error_result

    # endregion

    # region JSON 卡片分发
    # 每个 _card_* 都是异步生成器: 产出的结果转发给框架, 处理完毕后产出 CARD_HANDLED.
    # 没产出 CARD_HANDLED 表示"链接找到但无法解析", 分发循环会继续尝试下一个平台.
    async def _card_bili(self, event: AstrMessageEvent, links: list[str]):
        ref = await self._resolve_video_ref_from_links(links)
        if not ref:
            logger.warning("⚠️ 从卡片中找到 B 站链接但无法解析: %s", links)
            return
        await self._process_bili_video(event, ref=ref, is_from_card=True)
        yield CARD_HANDLED

    async def _card_stream(self, process, event: AstrMessageEvent, links: list[str]):
        async for result in process(event, links[0], is_from_card=True):
            yield result
        yield CARD_HANDLED

    async def _card_call(self, process, event: AstrMessageEvent, links: list[str]):
        await process(event, links[0], is_from_card=True)
        yield CARD_HANDLED

    def _card_runner(self, key: str):
        """按平台返回卡片处理器; 新平台默认走 _card_call(调用 _process_<key>)."""
        platform = PLATFORM_BY_KEY[key]
        if key == "bili":
            return self._card_bili
        process = getattr(self, platform.process_name)
        if key == "xhs":
            return lambda event, links: self._card_stream(process, event, links)
        return lambda event, links: self._card_call(process, event, links)

    @filter.regex(r".*")
    async def handle_json_card(self, event: AstrMessageEvent):
        if self._is_self_message(event):
            return
        if not self._is_group_allowed(event):
            return

        links: list[str] = []
        has_json_component = False
        if hasattr(event, "message_obj") and hasattr(event.message_obj, "message"):
            for component in event.message_obj.message:
                is_json_component = False
                comp_payload = component
                if isinstance(component, dict):
                    comp_type = component.get("type")
                    if (
                        comp_type == "reply"
                    ):  # 忽略引用回复组件，防止回复时递归解析原消息
                        continue
                    comp_payload = component.get("data") or component
                    is_json_component = (
                        bool(comp_type) and "json" in str(comp_type).lower()
                    )
                else:
                    if isinstance(component, Comp.Json):
                        is_json_component = True
                    comp_type = getattr(component, "type", None)
                    if not is_json_component and comp_type:
                        is_json_component = "json" in str(comp_type).lower()
                    if is_json_component and hasattr(component, "data"):
                        comp_payload = component.data
                if is_json_component:
                    has_json_component = True
                    logger.info("🔗 检测到 JSON 卡片消息: %s", component)
                    links.extend(self.extract_links_from_json(comp_payload))
        if not has_json_component:
            return

        if await self._is_bot_muted(event):
            return

        if not links:
            return
        unique_links = list(dict.fromkeys(links))
        # 通用解析关闭时不做 accepts() 预检, 避免无谓地扫描 yt-dlp 提取器
        grouped = classify_links(
            unique_links,
            link_filters={"generic": self.generic_extractor.accepts}
            if self.generic_enabled
            else None,
        )

        for platform in PLATFORMS:
            platform_links = grouped.get(platform.key)
            if not platform_links or not getattr(self, platform.enabled_attr):
                continue
            self._register_parse_task(f"json-{platform.key}", event)
            event.should_call_llm(True)
            handled = False
            try:
                async for result in self._guarded_stream(
                    platform.key,
                    event,
                    self._card_runner(platform.key)(event, platform_links),
                    error_result=CARD_HANDLED,
                ):
                    if result is CARD_HANDLED:
                        handled = True
                        continue
                    yield result
            except asyncio.CancelledError:
                logger.info("♻️ JSON卡片解析任务已中断")
                return
            if handled:
                return

        logger.warning("⚠️ 从卡片中找到链接但无法解析: %s", unique_links)

    # endregion


LinkResolver = LinkResolverPlugin
Main = LinkResolverPlugin


# endregion
