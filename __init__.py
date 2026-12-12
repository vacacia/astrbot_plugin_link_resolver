from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
from copy import deepcopy
import importlib
import logging
import re
from types import SimpleNamespace
from typing import Any

from acabot.agent import ToolSpec
from acabot.runtime.tool_broker import ToolExecutionContext, ToolResult
from acabot.runtime.plugin_inbound import InboundContext, InboundMiddleware, InboundNext
from acabot.runtime.plugin_protocol import (
    RuntimeHook,
    RuntimeHookPoint,
    RuntimePlugin,
    RuntimePluginContext,
    RuntimeToolRegistration,
)
from acabot.runtime.system_notify import is_system_notify_event
from acabot.types import EventSource, MsgSegment, StandardEvent

from .compat import (
    CompatEvent,
    DeliverySink,
    ensure_optional_dependency_stubs,
    install_astrbot_compat,
    set_runtime_state,
)
from .compat.astrbot.api.star import Context as CompatContext

logger = logging.getLogger("acabot.plugins.link_resolver")


class _AsyncRWLock:
    """轻量协程读写锁: 多条普通链接并发解析, 工具临时改配置时写独占."""

    def __init__(self) -> None:
        self._cond = asyncio.Condition()
        self._readers = 0
        self._writer_active = False
        self._writers_waiting = 0

    @asynccontextmanager
    async def read_lock(self):
        async with self._cond:
            while self._writer_active or self._writers_waiting > 0:
                await self._cond.wait()
            self._readers += 1
        try:
            yield
        finally:
            async with self._cond:
                self._readers -= 1
                if self._readers == 0:
                    self._cond.notify_all()

    @asynccontextmanager
    async def write_lock(self):
        async with self._cond:
            self._writers_waiting += 1
            try:
                while self._writer_active or self._readers > 0:
                    await self._cond.wait()
                self._writer_active = True
            except BaseException:
                self._writers_waiting -= 1
                if not self._writer_active and self._writers_waiting == 0:
                    self._cond.notify_all()
                raise
            else:
                self._writers_waiting -= 1
        try:
            yield
        finally:
            async with self._cond:
                self._writer_active = False
                self._cond.notify_all()


class Plugin(RuntimePlugin):
    name = "link_resolver"

    def __init__(self) -> None:
        self._runtime: RuntimePluginContext | None = None
        self._legacy_module: Any | None = None
        self._registry: Any | None = None
        self._resolver: Any | None = None
        self._rw_lock = _AsyncRWLock()
        self._allow_refresh_config = False
        self._active_tasks: set[asyncio.Task[Any]] = set()

    async def setup(self, runtime: RuntimePluginContext) -> None:
        self._runtime = runtime
        self._active_tasks = set()
        set_runtime_state(
            data_dir=runtime.data_dir,
            gateway=runtime.gateway,
            plugin_config=runtime.plugin_config,
        )
        ensure_optional_dependency_stubs()
        install_astrbot_compat()
        self._legacy_module = importlib.import_module("plugins.link_resolver.main")
        self._registry = importlib.import_module("plugins.link_resolver.core.registry")
        resolver_cls = getattr(self._legacy_module, "LinkResolver")
        compat_context = CompatContext(runtime.plugin_config)
        self._resolver = resolver_cls(compat_context, runtime.plugin_config)
        # 字体安装和通用站点提取器预加载放在 initialize 里, 失败只影响卡片字体和首次解析速度
        try:
            await self._resolver.initialize()
        except Exception:
            logger.exception("link_resolver initialize failed")

        # 常规并发解析 (读锁) 下屏蔽各平台 handler 内部重复调用 _refresh_config(),
        # 避免并发截断重写磁盘 Cookie 文件或重建共享提取器; 仅在写锁切换临时配置时放开刷新.
        orig_refresh = self._resolver._refresh_config
        self._allow_refresh_config = False

        def _guarded_refresh() -> None:
            if self._allow_refresh_config:
                orig_refresh()

        self._resolver._refresh_config = _guarded_refresh

        if runtime.scope is not None:
            runtime.scope.add_inbound_middleware(
                InboundMiddleware(
                    name="link_resolver.inbound",
                    handler=self._handle_inbound,
                    priority=20,
                    description="识别 B站/抖音/小红书/微博/X/YouTube 等链接, 即时贴表情并并行解析发送",
                )
            )
            runtime.scope.on_dispose(self._dispose)

    async def _dispose(self) -> None:
        """卸载或停机时取消仍在运行中的入站解析任务."""

        tasks = list(self._active_tasks)
        for task in tasks:
            if not task.done():
                task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)

    def hooks(self) -> list[tuple[RuntimeHookPoint, RuntimeHook]]:
        return []

    async def _handle_inbound(self, inbound: InboundContext, next_handler: InboundNext) -> None:
        """入站洋葱中间件: 命中受支持链接时立即独立解析并跳过防抖与接话判断.

        链接解析不受会话的 `record_only` 准入模式拦截; 只有非聊天消息和系统内部通知会直接放行,
        未配置会话的 `silent_drop` 在进入插件链之前已经退出.
        """

        if not self._resolver or not self._legacy_module or self._runtime is None:
            await next_handler(inbound.event, inbound.decision)
            return
        if not inbound.event.is_message or is_system_notify_event(inbound.event):
            await next_handler(inbound.event, inbound.decision)
            return

        probe_ctx = SimpleNamespace(
            run=SimpleNamespace(run_id="probe"),
            event=inbound.event,
            actions=[],
            metadata={},
        )
        probe_sink = DeliverySink(ctx=probe_ctx, gateway=self._runtime.gateway)
        probe_event = CompatEvent(ctx=probe_ctx, sink=probe_sink)
        # 在读锁内执行探针, 防止工具持有写锁临时篡改配置时产生误命中或漏判
        async with self._rw_lock.read_lock():
            matched = self._event_might_match(probe_event) and self._resolver._is_group_allowed(probe_event)
        if not matched:
            await next_handler(inbound.event, inbound.decision)
            return

        # 命中链接: 通过独立轻量 Run 立即入库、即时贴表情并下载发送, 不经过防抖/接话判断/主聊天串行锁
        await inbound.run_detached(self._run_detached_resolve)

    async def _run_detached_resolve(self, ctx: Any) -> None:
        """在独立轻量 Run 内执行链接解析并把产物挂到 ctx.actions 经 Outbox 发送."""

        if not self._resolver or not self._legacy_module or self._runtime is None:
            return
        sink = DeliverySink(ctx=ctx, gateway=self._runtime.gateway)
        event = CompatEvent(ctx=ctx, sink=sink)
        run_id = getattr(getattr(ctx, "run", None), "run_id", "")
        logger.info(
            "link_resolver inbound matched: run_id=%s conversation_id=%s",
            run_id,
            getattr(getattr(ctx, "event", None), "conversation_id", ""),
        )
        current_task = asyncio.current_task()
        if current_task is not None:
            self._active_tasks.add(current_task)
        try:
            await self._dispatch_event(event)
            await event.flush()
            logger.info(
                "link_resolver inbound completed: run_id=%s action_count=%s",
                run_id,
                len(getattr(ctx, "actions", []) or []),
            )
        except asyncio.CancelledError:
            logger.info("link_resolver inbound cancelled: run_id=%s", run_id)
            raise
        except Exception:
            logger.exception(
                "link_resolver inbound dispatch failed: run_id=%s",
                run_id,
            )
        finally:
            if current_task is not None:
                self._active_tasks.discard(current_task)

    def runtime_tools(self) -> list[RuntimeToolRegistration]:
        if self._resolver is None:
            return []
        return [
            RuntimeToolRegistration(
                spec=ToolSpec(
                    name="link_resolver",
                    description=(
                        "主动解析并发送 B站、抖音、小红书、微博、X、YouTube 链接, "
                        "也可以用 platform=generic 尝试下载其他视频站(yt-dlp 认识的站点)。"
                        "遇到这些平台的链接时优先使用本工具，不要用 web_fetch、浏览器或 shell 自己抓取页面。"
                        "当普通消息自动解析受到平台启用项、媒体数量、合并发送、摘要样式、B站时长等设置限制时，"
                        "使用这个工具并在参数里临时指定需要的解析配置。"
                        "工具会把解析出的文字、图片、视频或合并转发发送到当前会话。"
                        "如果返回 handled=true，表示解析和发送动作已经生成；同一个链接不要再重复调用其他抓取工具。"
                    ),
                    parameters={
                        "type": "object",
                        "properties": {
                            "text": {
                                "type": "string",
                                "description": "包含待解析链接的原文。可以只填 URL，也可以填用户整条消息。",
                            },
                            "platform": {
                                "type": "string",
                                "enum": [
                                    "auto",
                                    "bili",
                                    "bilibili",
                                    "douyin",
                                    "xhs",
                                    "xiaohongshu",
                                    "weibo",
                                    "x",
                                    "twitter",
                                    "youtube",
                                    "generic",
                                ],
                                "default": "auto",
                                "description": (
                                    "指定平台；auto 会临时启用除通用站点外的全部平台并按链接匹配。"
                                    "通用站点(generic)只在明确要下载其他视频站时指定。"
                                ),
                            },
                            "max_media": {
                                "type": "integer",
                                "minimum": 1,
                                "maximum": 99,
                                "description": "临时覆盖图片/视频数量上限，适用于抖音、小红书、微博、X。",
                            },
                            "merge_send": {
                                "type": "boolean",
                                "description": "临时覆盖合并发送开关，适用于支持合并发送的平台。",
                            },
                            "summary_mode": {
                                "type": "string",
                                "enum": ["文字摘要", "渲染卡片", "text", "card"],
                                "description": "临时覆盖摘要样式。",
                            },
                            "video_quality": {
                                "type": "string",
                                "description": "临时覆盖 B站画质，例如 4K、1080P高帧率、720P。",
                            },
                            "max_duration_seconds": {
                                "type": "integer",
                                "minimum": 0,
                                "description": "临时覆盖 B站、YouTube、通用站点的最大视频时长；0 表示不限制。",
                            },
                            "allow_quality_fallback": {
                                "type": "boolean",
                                "description": "临时覆盖 B站画质回退开关。",
                            },
                            "enable_multi_page": {
                                "type": "boolean",
                                "description": "临时覆盖 B站多P开关。",
                            },
                            "multi_page_max": {
                                "type": "integer",
                                "minimum": 1,
                                "maximum": 20,
                                "description": "临时覆盖 B站多P数量上限。",
                            },
                            "timeout_seconds": {
                                "type": "integer",
                                "minimum": 5,
                                "maximum": 300,
                                "default": 120,
                                "description": "本次解析总超时秒数。默认 120 秒。",
                            },
                            "config": {
                                "type": "object",
                                "description": (
                                    "高级配置覆盖，形状与插件配置一致，例如 "
                                    "{\"douyin_settings\":{\"max_media\":99},"
                                    "\"xhs_settings\":{\"auto_unmerge_threshold_mb\":150}}。"
                                ),
                            },
                        },
                        "required": ["text"],
                    },
                ),
                handler=self._handle_link_resolver_tool,
                metadata={"plugin": "link_resolver", "suppress_tool_notice": True},
            )
        ]

    def _matched_handlers(self, text: str) -> list[str]:
        """按平台注册表顺序, 返回这段文字命中的已启用平台的处理方法名.

        通用站点的正则能匹配任何链接, 所以还要让通用提取器确认确实有 yt-dlp 认识的链接,
        否则普通带链接的消息会被拦下, agent 就不回复了.
        """

        assert self._registry is not None
        assert self._resolver is not None
        handlers: list[str] = []
        for platform in self._registry.PLATFORMS:
            if not getattr(self._resolver, platform.enabled_attr, False):
                continue
            if not re.search(platform.pattern, text):
                continue
            if platform.key == "generic" and not self._resolver.generic_extractor.extract_links(text):
                continue
            handlers.append(platform.handle_name)
        return handlers

    def _event_might_match(self, event: CompatEvent) -> bool:
        if event.is_self_message():
            return False
        if event.has_json_component():
            return True
        text = event.plain_text()
        if not text:
            return False
        return bool(self._matched_handlers(text))

    async def _dispatch_event(self, event: CompatEvent) -> bool:
        async with self._rw_lock.read_lock():
            return await self._dispatch_event_unlocked(event)

    async def _dispatch_event_unlocked(self, event: CompatEvent) -> bool:
        assert self._runtime is not None
        assert self._legacy_module is not None
        assert self._resolver is not None

        if not self._event_might_match(event):
            return False

        if event.has_json_component():
            handled = await _consume_handler(self._resolver.handle_json_card(event), event)
            if handled or event.has_output():
                return True

        text = event.plain_text()
        if not text:
            return event.has_output()

        for method_name in self._matched_handlers(text):
            handled = await _consume_handler(getattr(self._resolver, method_name)(event), event)
            if handled or event.has_output():
                return True
        return event.has_output()

    async def _handle_link_resolver_tool(
        self,
        arguments: dict[str, Any],
        ctx: ToolExecutionContext,
    ) -> ToolResult:
        assert self._runtime is not None
        assert self._resolver is not None

        text = str(arguments.get("text", "") or "").strip()
        if not text:
            raise ValueError("text is required")

        adapter_ctx = self._build_tool_event_context(text=text, arguments=arguments, ctx=ctx)
        sink = DeliverySink(ctx=adapter_ctx, gateway=self._runtime.gateway)
        event = CompatEvent(ctx=adapter_ctx, sink=sink)
        timeout_seconds = self._optional_int(
            arguments.get("timeout_seconds"),
            minimum=5,
            maximum=300,
        ) or 120
        started_at = asyncio.get_running_loop().time()

        async with self._rw_lock.write_lock():
            previous_config = deepcopy(getattr(self._resolver, "config", {}) or {})
            try:
                self._resolver.config = self._build_tool_config(arguments)
                self._allow_refresh_config = True
                try:
                    self._resolver._refresh_config()
                finally:
                    self._allow_refresh_config = False
                try:
                    handled = await asyncio.wait_for(
                        self._dispatch_event_unlocked(event),
                        timeout=timeout_seconds,
                    )
                    await asyncio.wait_for(event.flush(), timeout=30)
                except asyncio.TimeoutError:
                    payload = {
                        "handled": False,
                        "action_count": 0,
                        "action_types": [],
                        "media_counts": {},
                        "text_preview": "",
                        "platform": str(arguments.get("platform", "auto") or "auto"),
                        "temporary_overrides": self._tool_override_summary(arguments),
                        "error": f"timeout after {timeout_seconds}s",
                    }
                    return ToolResult(
                        llm_content=(
                            f"link_resolver 解析超时，{timeout_seconds} 秒内没有完成。"
                            "同一链接不要改用 web_fetch、浏览器或 shell 重试；请告诉用户稍后重试或换链接。"
                        ),
                        metadata={"plugin": "link_resolver", **payload},
                        raw=payload,
                    )
            finally:
                self._resolver.config = previous_config
                self._allow_refresh_config = True
                try:
                    self._resolver._refresh_config()
                finally:
                    self._allow_refresh_config = False

        actions = list(adapter_ctx.actions)
        for plan in actions:
            plan.metadata.setdefault("origin", "link_resolver")
            plan.metadata["link_resolver_tool"] = True
            plan.metadata["suppresses_default_reply"] = True

        action_types = [str(plan.action.action_type.value) for plan in actions]
        action_summary = self._summarize_actions(actions)
        has_actions = bool(actions)
        payload = {
            "handled": has_actions,
            "action_count": len(actions),
            "action_types": action_types,
            "media_counts": action_summary["media_counts"],
            "text_preview": action_summary["text_preview"],
            "platform": str(arguments.get("platform", "auto") or "auto"),
            "temporary_overrides": self._tool_override_summary(arguments),
        }
        if not has_actions:
            elapsed = asyncio.get_running_loop().time() - started_at
            if elapsed >= max(float(timeout_seconds) - 0.5, 0.0):
                payload["error"] = f"timeout after {timeout_seconds}s"
            else:
                payload["error"] = "no output generated"
        return ToolResult(
            llm_content=self._format_tool_result(payload),
            user_actions=actions,
            metadata={"plugin": "link_resolver", **payload},
            raw=payload,
        )

    def _build_tool_event_context(
        self,
        *,
        text: str,
        arguments: dict[str, Any],
        ctx: ToolExecutionContext,
    ) -> Any:
        platform_message_id = str(arguments.get("message_id", "") or "").strip()
        event_id = str(ctx.metadata.get("event_id", "") or f"{ctx.run_id}:link_resolver_tool")
        event = StandardEvent(
            event_id=f"{event_id}:link_resolver_tool",
            event_type="message",
            platform=ctx.target.platform,
            timestamp=int(ctx.metadata.get("event_timestamp", 0) or 0),
            source=self._event_source_from_tool_context(ctx),
            segments=[MsgSegment(type="text", data={"text": text})],
            platform_message_id=platform_message_id,
            sender_nickname=str(ctx.metadata.get("sender_nickname", "") or "tool"),
            sender_role=str(ctx.metadata.get("sender_role", "") or "") or None,
            raw_event={
                "message_id": platform_message_id,
                "self_id": "",
                "message": [{"type": "text", "data": {"text": text}}],
            },
        )
        return SimpleNamespace(
            run=SimpleNamespace(run_id=ctx.run_id),
            event=event,
            actions=[],
            metadata={"tool_name": "link_resolver"},
        )

    @staticmethod
    def _event_source_from_tool_context(ctx: ToolExecutionContext) -> EventSource:
        target = ctx.target
        actor_id = str(getattr(ctx, "actor_id", "") or "").strip()
        if actor_id.startswith("qq:user:"):
            user_id = actor_id.rsplit(":", 1)[-1]
        else:
            user_id = actor_id or str(getattr(target, "user_id", "") or "")
        return EventSource(
            platform=str(getattr(target, "platform", "") or "qq"),
            message_type=str(getattr(target, "message_type", "") or "private"),
            user_id=user_id,
            group_id=getattr(target, "group_id", None),
        )

    def _build_tool_config(self, arguments: dict[str, Any]) -> dict[str, Any]:
        assert self._runtime is not None
        base = deepcopy(getattr(self._runtime, "plugin_config", {}) or {})
        advanced = arguments.get("config")
        if isinstance(advanced, dict):
            self._deep_merge(base, advanced)

        platform_names = self._platform_names(arguments.get("platform"))
        base["enable_platforms"] = platform_names

        max_media = self._optional_int(arguments.get("max_media"), minimum=1, maximum=99)
        if max_media is not None:
            for key in (
                "douyin_settings",
                "xhs_settings",
                "weibo_settings",
                "twitter_settings",
            ):
                base.setdefault(key, {})["max_media"] = max_media

        if "merge_send" in arguments:
            merge_send = bool(arguments.get("merge_send"))
            for key in (
                "bili_settings",
                "douyin_settings",
                "xhs_settings",
                "weibo_settings",
                "twitter_settings",
                "youtube_settings",
                "generic_settings",
            ):
                base.setdefault(key, {})["merge_send"] = merge_send

        summary_mode = self._normalize_summary_mode(arguments.get("summary_mode"))
        if summary_mode is not None:
            for key in ("bili_settings", "douyin_settings", "xhs_settings"):
                base.setdefault(key, {})["summary_mode"] = summary_mode

        if arguments.get("video_quality"):
            base.setdefault("bili_settings", {})["video_quality"] = str(arguments["video_quality"])
        if "allow_quality_fallback" in arguments:
            base.setdefault("bili_settings", {})["allow_quality_fallback"] = bool(arguments["allow_quality_fallback"])
        max_duration = self._optional_int(arguments.get("max_duration_seconds"), minimum=0)
        if max_duration is not None:
            for key in ("bili_settings", "youtube_settings", "generic_settings"):
                base.setdefault(key, {})["max_duration_seconds"] = max_duration
        if "enable_multi_page" in arguments:
            base.setdefault("bili_settings", {})["enable_multi_page"] = bool(arguments["enable_multi_page"])
        multi_page_max = self._optional_int(arguments.get("multi_page_max"), minimum=1, maximum=20)
        if multi_page_max is not None:
            base.setdefault("bili_settings", {})["multi_page_max"] = multi_page_max
        return base

    def _platform_names(self, value: Any) -> list[str]:
        """把工具参数里的平台名换成配置里 enable_platforms 用的名字.

        auto 只启用默认开启的平台, 不含通用站点: 通用站点会尝试下载任意 yt-dlp 认识的链接,
        只有明确指定 generic 时才启用.
        """

        assert self._registry is not None
        raw = str(value or "auto").strip().lower()
        aliases = {"bilibili": "bili", "xiaohongshu": "xhs", "x": "twitter"}
        platform = self._registry.PLATFORM_BY_KEY.get(aliases.get(raw, raw))
        if platform is not None:
            return [platform.label]
        return list(self._registry.PLATFORM_DEFAULT_LABELS)

    @staticmethod
    def _normalize_summary_mode(value: Any) -> str | None:
        raw = str(value or "").strip().lower()
        if not raw:
            return None
        if raw in {"text", "文字摘要"}:
            return "文字摘要"
        if raw in {"card", "render_card", "渲染卡片"}:
            return "渲染卡片"
        return str(value).strip()

    @staticmethod
    def _optional_int(value: Any, *, minimum: int, maximum: int | None = None) -> int | None:
        if value is None or value == "":
            return None
        parsed = int(value)
        parsed = max(minimum, parsed)
        if maximum is not None:
            parsed = min(maximum, parsed)
        return parsed

    @classmethod
    def _deep_merge(cls, target: dict[str, Any], patch: dict[str, Any]) -> None:
        for key, value in patch.items():
            if isinstance(value, dict) and isinstance(target.get(key), dict):
                cls._deep_merge(target[key], value)
            else:
                target[key] = deepcopy(value)

    @staticmethod
    def _tool_override_summary(arguments: dict[str, Any]) -> dict[str, Any]:
        keys = [
            "platform",
            "max_media",
            "merge_send",
            "summary_mode",
            "video_quality",
            "max_duration_seconds",
            "allow_quality_fallback",
            "enable_multi_page",
            "multi_page_max",
            "timeout_seconds",
        ]
        summary = {key: arguments[key] for key in keys if key in arguments}
        if isinstance(arguments.get("config"), dict):
            summary["config_keys"] = sorted(arguments["config"].keys())
        return summary

    @classmethod
    def _summarize_actions(cls, actions: list[Any]) -> dict[str, Any]:
        media_counts: dict[str, int] = {}
        text_parts: list[str] = []
        for plan in actions:
            payload = dict(getattr(plan.action, "payload", {}) or {})
            if "text" in payload:
                text = str(payload.get("text", "") or "").strip()
                if text:
                    text_parts.append(text)
            for part in payload.get("parts", []) or []:
                cls._summarize_outbound_part(part, media_counts, text_parts)
            for segment in payload.get("segments", []) or []:
                cls._summarize_segment(segment, media_counts, text_parts)
            for node in payload.get("messages", []) or []:
                data = dict(node.get("data", {}) or {}) if isinstance(node, dict) else {}
                for segment in data.get("content", []) or []:
                    cls._summarize_segment(segment, media_counts, text_parts)
            thread_content = str(getattr(plan, "thread_content", "") or "").strip()
            if thread_content:
                text_parts.append(thread_content)
        preview = cls._compact_preview("\n".join(text_parts))
        return {"media_counts": media_counts, "text_preview": preview}

    @staticmethod
    def _summarize_outbound_part(
        part: Any,
        media_counts: dict[str, int],
        text_parts: list[str],
    ) -> None:
        if not isinstance(part, dict):
            return
        kind = str(part.get("kind", "") or "").strip()
        if not kind:
            return
        if kind == "text":
            text = str(part.get("text", "") or "").strip()
            if text:
                text_parts.append(text)
            return
        if kind == "mention":
            user_id = str(part.get("user_id", "") or "").strip()
            if user_id:
                text_parts.append(f"@{user_id}")
            return
        media_counts[kind] = media_counts.get(kind, 0) + 1

    @staticmethod
    def _summarize_segment(
        segment: Any,
        media_counts: dict[str, int],
        text_parts: list[str],
    ) -> None:
        if not isinstance(segment, dict):
            return
        seg_type = str(segment.get("type", "") or "").strip()
        if not seg_type:
            return
        if seg_type == "text":
            text = str((segment.get("data") or {}).get("text", "") or "").strip()
            if text:
                text_parts.append(text)
            return
        media_counts[seg_type] = media_counts.get(seg_type, 0) + 1

    @staticmethod
    def _compact_preview(text: str, *, max_chars: int = 500) -> str:
        compact = re.sub(r"\s+", " ", text).strip()
        if len(compact) <= max_chars:
            return compact
        return compact[: max_chars - 1].rstrip() + "…"

    @staticmethod
    def _format_tool_result(payload: dict[str, Any]) -> str:
        media_counts = dict(payload.get("media_counts", {}) or {})
        media_text = ", ".join(
            f"{name}={count}" for name, count in sorted(media_counts.items())
        ) or "none"
        preview = str(payload.get("text_preview", "") or "")
        if not payload.get("handled") or int(payload.get("action_count") or 0) <= 0:
            error = str(payload.get("error", "") or "no output generated")
            return (
                "link_resolver 没有生成可发送内容。"
                f" handled={payload.get('handled')}, action_count={payload.get('action_count')},"
                f" media_counts={media_text}, error={error}."
                " 不要声称图片、视频或文本已经发送；请告诉用户解析失败、超时或稍后重试。"
                " 同一链接不要改用 web_fetch、浏览器或 shell。"
            )
        return (
            "link_resolver 已完成解析并生成发送动作。"
            f" handled={payload.get('handled')}, action_count={payload.get('action_count')},"
            f" action_types={','.join(payload.get('action_types', []) or []) or 'none'},"
            f" media_counts={media_text}."
            + (f" 内容预览: {preview}" if preview else "")
            + " 同一链接不需要再调用 web_fetch、浏览器或 shell。"
        )


async def _consume_handler(result: Any, event: CompatEvent) -> bool:
    handled = False
    if hasattr(result, "__aiter__"):
        async for item in result:
            handled = True
            await event.accept_result(item)
        return handled
    await result
    return True
