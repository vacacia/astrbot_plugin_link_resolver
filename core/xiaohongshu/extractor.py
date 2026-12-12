"""小红书内容提取器 - 支持双路页面策略, TLS 指纹模拟与可选 Cookie 注入."""

from __future__ import annotations

import asyncio
import json
import re
import time
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import parse_qs, urljoin, urlparse

import aiohttp

from astrbot.api import logger

try:
    from curl_cffi.requests import AsyncSession as CurlAsyncSession
    from curl_cffi.requests.exceptions import (
        RequestException as CurlRequestException,
        Timeout as CurlTimeoutError,
    )

    _CURL_CFFI_AVAILABLE = True
except ImportError:  # pragma: no cover - 宿主机未安装时自动回退 aiohttp
    CurlAsyncSession = None
    CurlRequestException = Exception
    CurlTimeoutError = asyncio.TimeoutError
    _CURL_CFFI_AVAILABLE = False

# region 常量与请求头
XHS_REQUEST_TIMEOUT_SEC = 10.0
XHS_SHORT_LINK_PATTERN = (
    r"(?:https?://)?(?:www\.)?xhslink\.(?:com|cn)/[A-Za-z0-9._?%&+=/#@-]+"
)
_XHS_NOTE_PATH = r"/(?:explore|discovery/item|user/profile/[0-9a-zA-Z]+)/"
XHS_MESSAGE_PATTERN = (
    r"(?s).*(?:"
    + XHS_SHORT_LINK_PATTERN
    + rf"|(?:https?://)?(?:www\.)?xiaohongshu\.com{_XHS_NOTE_PATH}[0-9a-zA-Z]+)"
)

# 现代浏览器 User-Agent (用于 aiohttp 回退及媒体下载)
_XHS_DESKTOP_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/136.0.0.0 Safari/537.36"
)
_XHS_MOBILE_UA = (
    "Mozilla/5.0 (iPhone; CPU iPhone OS 18_3_1 like Mac OS X) "
    "AppleWebKit/605.1.15 (KHTML, like Gecko) "
    "Version/18.3 Mobile/15E148 Safari/604.1"
)
_XHS_DOWNLOAD_UA = _XHS_DESKTOP_UA

# 1. 短链重定向请求头 (标准移动端文档跳转头, 不含任何 XHR/CORS 伪造头)
XHS_SHORT_LINK_HEADERS = {
    "User-Agent": _XHS_MOBILE_UA,
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "zh-CN,zh-Hans;q=0.9",
    "Sec-Fetch-Dest": "document",
    "Sec-Fetch-Mode": "navigate",
    "Sec-Fetch-Site": "none",
}

# 2. 移动端发现页 (/discovery/item/) 顶层文档导航头
XHS_MOBILE_NAV_HEADERS = {
    "User-Agent": _XHS_MOBILE_UA,
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "zh-CN,zh-Hans;q=0.9",
    "Sec-Fetch-Dest": "document",
    "Sec-Fetch-Mode": "navigate",
    "Sec-Fetch-Site": "none",
}

# 3. 桌面端探索页 (/explore/) 顶层文档导航头
XHS_DESKTOP_NAV_HEADERS = {
    "User-Agent": _XHS_DESKTOP_UA,
    "Accept": (
        "text/html,application/xhtml+xml,application/xml;q=0.9,image/avif,"
        "image/webp,image/apng,*/*;q=0.8,application/signed-exchange;v=b3;q=0.7"
    ),
    "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
    "Sec-Fetch-Dest": "document",
    "Sec-Fetch-Mode": "navigate",
    "Sec-Fetch-Site": "none",
    "Upgrade-Insecure-Requests": "1",
}

# 4. 媒体下载请求头 (用于图片/视频流拉取, 独立于页面导航头)
XHS_DOWNLOAD_HEADERS = {
    "User-Agent": _XHS_DOWNLOAD_UA,
    "Referer": "https://www.xiaohongshu.com/",
    "Accept": "image/avif,image/webp,image/apng,image/*,*/*;q=0.8",
    "Accept-Language": "zh-CN,zh;q=0.9",
}

# 向后兼容旧导出名, 指向干净的媒体下载头(彻底移除旧版 XMLHttpRequest/cors 污染)
XHS_HEADERS = dict(XHS_DOWNLOAD_HEADERS)

_COOKIE_IGNORED_KEYS = {
    "path",
    "domain",
    "expires",
    "max-age",
    "samesite",
    "secure",
    "httponly",
}

_SHORT_RE = re.compile(XHS_SHORT_LINK_PATTERN, re.IGNORECASE)
_NOTE_ID_RE = re.compile(rf"{_XHS_NOTE_PATH}(?P<id>[0-9a-zA-Z]+)", re.IGNORECASE)
_LONG_RE = re.compile(
    rf"(?:https?://)?(?:www\.)?xiaohongshu\.com{_XHS_NOTE_PATH}[0-9a-zA-Z]+[A-Za-z0-9._%?&+=/#@-]*",
    re.IGNORECASE,
)
_SIGNED_XHSCDN_RE = re.compile(
    r"xhscdn\.com/\d{10,14}/[0-9a-fA-F]{32}/",
    re.IGNORECASE,
)
_JS_UNDEFINED_RE = re.compile(r"(?<=[:\[,])\s*undefined\b")
_JS_EMPTY_COLLECTION_RE = re.compile(
    r"(?<=[:\[,])\s*new\s+(?:Map|Set)\(\s*(?:\[\s*\])?\s*\)"
)
# endregion


# region 链接提取
def extract_xhs_links(text: str) -> list[str]:
    """从文本中提取所有小红书链接."""
    links: list[str] = []
    if not text:
        return links
    for match in _SHORT_RE.finditer(text):
        url = match.group(0)
        if not url.startswith("http"):
            url = "https://" + url
        links.append(url)
    for match in _LONG_RE.finditer(text):
        url = match.group(0)
        if not url.startswith("http"):
            url = "https://" + url
        if url not in links:
            links.append(url)
    return links


# endregion


# region 数据模型与异常
@dataclass(slots=True)
class XiaohongshuResult:
    title: str | None
    author: str | None
    text: str | None
    image_urls: list[str]
    file_ids: list[str | None]  # 用于尝试下载原图
    video_url: str | None
    cover_url: str | None
    source_url: str
    note_id: str | None = None
    live_photo_urls: list[str] = field(default_factory=list)
    image_url_candidates: list[list[str]] = field(default_factory=list)
    video_urls: list[str] = field(default_factory=list)
    live_photo_url_candidates: list[list[str]] = field(default_factory=list)


class XiaohongshuParseError(RuntimeError):
    """不可重试的小红书解析异常(风控拦截, 权限受限, 笔记不存在等)."""

    def __init__(
        self,
        message: str,
        *,
        category: str = "parse_error",
    ):
        super().__init__(message)
        self.category = category


class XiaohongshuRetryableError(XiaohongshuParseError):
    """可重试的解析异常(网络抖动, 请求超时, 429 或 5xx 临时服务异常)."""

    def __init__(self, message: str):
        super().__init__(message, category="retryable")


# 错误优先级: 当双路均未拿到结果时, 优先报告更具诊断价值的网关具体原因
_ERROR_CATEGORY_PRIORITY = {
    "captcha": 50,
    "sec_risk": 45,
    "login_required": 40,
    "restricted_510001": 35,
    "http_forbidden": 30,
    "parse_error": 20,
    "deleted_510000": 15,
    "not_found": 10,
}
# endregion


# region 核心提取器
class XiaohongshuExtractor:
    """小红书内容提取器."""

    def __init__(
        self,
        timeout: float = XHS_REQUEST_TIMEOUT_SEC,
        *,
        cookie: str | None = None,
        use_curl_cffi: bool | None = None,
    ):
        self.timeout_sec = float(timeout)
        self.timeout = aiohttp.ClientTimeout(total=self.timeout_sec)
        self.cookie = ""
        self.set_cookie(cookie)
        if use_curl_cffi is None:
            self._use_curl_cffi = _CURL_CFFI_AVAILABLE
        else:
            self._use_curl_cffi = bool(use_curl_cffi) and _CURL_CFFI_AVAILABLE

    # region Cookie 管理
    def set_cookie(self, cookie: str | None) -> None:
        """设置可选的小红书网页端 Cookie 字符串."""
        self.cookie = (cookie or "").strip()

    def has_user_cookie(self) -> bool:
        """判断是否已配置有效的用户 Cookie."""
        return bool(self._parse_cookie_header(self.cookie))

    @staticmethod
    def _parse_cookie_header(raw: str | None) -> dict[str, str]:
        """将浏览器导出的 k=v;... 字符串或 Cookie 插件 JSON 数组解析为字典."""
        cookies: dict[str, str] = {}
        if not raw:
            return cookies
        cleaned = raw.strip()
        if cleaned.startswith("["):
            try:
                items = json.loads(cleaned)
                if isinstance(items, list):
                    for entry in items:
                        if not isinstance(entry, dict):
                            continue
                        key = str(entry.get("name") or "").strip()
                        val = entry.get("value")
                        if key and val is not None and key.lower() not in _COOKIE_IGNORED_KEYS:
                            cookies[key] = str(val).strip()
            except Exception:
                pass
            return cookies
        if cleaned.lower().startswith("cookie:"):
            cleaned = cleaned.split(":", 1)[1].strip()
        cleaned = cleaned.replace("\r", ";").replace("\n", ";")
        for part in cleaned.split(";"):
            item = part.strip()
            if not item or "=" not in item:
                continue
            key, value = item.split("=", 1)
            key = key.strip()
            value = value.strip()
            if not key or key.lower() in _COOKIE_IGNORED_KEYS:
                continue
            cookies[key] = value
        return cookies

    def _get_request_cookies(self) -> dict[str, str] | None:
        parsed = self._parse_cookie_header(self.cookie)
        return parsed if parsed else None

    # endregion

    # region 主解析流程
    async def parse(self, text_or_url: str) -> XiaohongshuResult:
        """解析小红书短链或长链, 按原始路由语义执行双路尝试与智能回退."""
        parse_start = time.perf_counter()
        url = (text_or_url or "").strip()
        if not url:
            raise XiaohongshuParseError("小红书链接为空")
        if not url.startswith("http"):
            url = "https://" + url

        # 1. 展开 xhslink 短链
        if _SHORT_RE.search(url):
            url = await self._get_redirect_url(url)

        # 若短链直接跳到了验证码/风控/404 页面且不含笔记 ID, 直接给出精准分类错误
        redirect_err = self._classify_redirect_error(url)
        match = _NOTE_ID_RE.search(url)
        if not match:
            if redirect_err is not None:
                raise redirect_err
            raise XiaohongshuParseError(f"无法从URL提取笔记ID: {url}")

        note_id = match.group("id")
        query_string = ""
        if "?" in url:
            query_string = "?" + url.split("?", 1)[1]

        routes = self._build_route_plan(url, note_id, query_string)
        logger.debug(
            "XHS parse start: note_id=%s, engine=%s, cookie=%s, plan=%s",
            note_id,
            "curl_cffi" if self._use_curl_cffi else "aiohttp",
            "on" if self.has_user_cookie() else "off",
            "->".join(name for name, _ in routes),
        )

        errors: list[XiaohongshuParseError] = []
        for index, (route_name, target_url) in enumerate(routes):
            try:
                if route_name == "discovery":
                    result = await self._parse_discovery(target_url, note_id=note_id)
                else:
                    result = await self._parse_explore(target_url, note_id=note_id)
                logger.debug(
                    "XHS parse succeeded via %s: note_id=%s, total_elapsed=%.2fs",
                    route_name,
                    note_id,
                    time.perf_counter() - parse_start,
                )
                return result
            except XiaohongshuParseError as exc:
                errors.append(exc)
                if index < len(routes) - 1:
                    logger.debug(
                        "XHS route %s failed (%s: %s), falling back to %s",
                        route_name,
                        exc.category,
                        exc,
                        routes[index + 1][0],
                    )

        chosen_error = self._select_final_error(errors)
        logger.debug(
            "XHS parse all routes failed: note_id=%s, final_error=%s (%s), total_elapsed=%.2fs",
            note_id,
            chosen_error,
            chosen_error.category,
            time.perf_counter() - parse_start,
        )
        raise chosen_error

    def _build_route_plan(
        self, resolved_url: str, note_id: str, query_string: str
    ) -> list[tuple[str, str]]:
        """根据是否配置网页端 Cookie 及展开后的链接路径决定主备请求策略.

        实测结论:
        - 已配置网页端 Cookie 时, 优先走桌面端 /explore/ 保持桌面会话与浏览器指纹一致, 失败再回退移动端.
        - 无 Cookie 时, App/卡片分享落地页(/discovery/item/)优先走移动端发现页通过率最高,
          原始 /explore/ 链接优先走桌面端并在遇 -510001 时回退移动端发现页.
        """
        discovery_url = (
            f"https://www.xiaohongshu.com/discovery/item/{note_id}{query_string}"
        )
        explore_url = f"https://www.xiaohongshu.com/explore/{note_id}{query_string}"
        if self.has_user_cookie():
            return [("explore", explore_url), ("discovery", discovery_url)]
        if "/discovery/item/" in resolved_url.lower():
            return [("discovery", discovery_url), ("explore", explore_url)]
        return [("explore", explore_url), ("discovery", discovery_url)]

    @staticmethod
    def _select_final_error(
        errors: list[XiaohongshuParseError],
    ) -> XiaohongshuParseError:
        if not errors:
            return XiaohongshuParseError("无法解析小红书内容")
        # 若所有尝试都是网络/超时类可重试错误, 保留可重试异常交由上层重试
        if all(isinstance(err, XiaohongshuRetryableError) for err in errors):
            return errors[-1]
        non_retryable = [
            err for err in errors if not isinstance(err, XiaohongshuRetryableError)
        ]
        # 实测移动端发现页对"真删帖"与"强登录受限"均返回空 errorNoteData,
        # 而桌面探索页会精确区分 errorCode=-510000(真删帖 -> not_found) 与 -510001(策略受限 -> restricted_510001),
        # 因此直接按拦截诊断优先级选取最高优分类即可准确区分二者.
        return max(
            non_retryable,
            key=lambda err: _ERROR_CATEGORY_PRIORITY.get(err.category, 0),
        )

    # endregion

    # region 传输层请求
    async def _get_redirect_url(self, url: str) -> str:
        """展开 xhslink 短链接(支持 http->https 多跳, 在进入 xiaohongshu.com 落地页前停止)."""
        start_time = time.perf_counter()
        current_url = url
        engine = "curl_cffi" if self._use_curl_cffi else "aiohttp"

        for _hop in range(5):
            status, location = await self._request_single_redirect(current_url)
            if status in (429,) or status >= 500:
                raise XiaohongshuRetryableError(f"短链接请求临时失败: HTTP {status}")
            if status >= 400:
                raise XiaohongshuParseError(f"短链接请求失败: HTTP {status}")
            if not location:
                break
            next_url = urljoin(current_url, location)
            current_url = next_url
            if not _SHORT_RE.search(current_url):
                break

        logger.debug(
            "XHS short url resolved: %s -> %s (engine=%s, elapsed=%.2fs)",
            url,
            current_url,
            engine,
            time.perf_counter() - start_time,
        )
        return current_url

    async def _request_single_redirect(self, url: str) -> tuple[int, str | None]:
        """执行单次不跟随跳转的短链请求(短链域不携带用户 Cookie)."""
        if self._use_curl_cffi and CurlAsyncSession is not None:
            try:
                async with CurlAsyncSession(
                    impersonate="safari_ios",
                    timeout=self.timeout_sec,
                ) as session:
                    resp = await session.get(
                        url,
                        headers={"Accept-Language": "zh-CN,zh-Hans;q=0.9"},
                        allow_redirects=False,
                    )
                    return resp.status_code, resp.headers.get("location")
            except CurlTimeoutError as exc:
                raise XiaohongshuRetryableError(
                    f"短链接跳转超时 ({self._format_timeout_label()})"
                ) from exc
            except CurlRequestException as exc:
                raise XiaohongshuRetryableError(f"短链接请求网络异常: {exc}") from exc

        try:
            async with aiohttp.ClientSession(
                timeout=self.timeout, cookies=None
            ) as session:
                async with session.get(
                    url, headers=XHS_SHORT_LINK_HEADERS, allow_redirects=False
                ) as resp:
                    return resp.status, resp.headers.get("Location")
        except asyncio.TimeoutError as exc:
            raise XiaohongshuRetryableError(
                f"短链接跳转超时 ({self._format_timeout_label()})"
            ) from exc
        except aiohttp.ClientError as exc:
            raise XiaohongshuRetryableError(f"短链接请求网络异常: {exc}") from exc

    async def _fetch_page(
        self,
        url: str,
        *,
        profile: str,
        stage: str,
    ) -> tuple[int, str, str]:
        """请求小红书 HTML 页面并返回 (status_code, final_url, html)."""
        start_time = time.perf_counter()
        cookies = self._get_request_cookies()
        engine = "curl_cffi" if self._use_curl_cffi else "aiohttp"

        if self._use_curl_cffi and CurlAsyncSession is not None:
            impersonate = "safari_ios" if profile == "mobile" else "chrome"
            accept_lang = (
                "zh-CN,zh-Hans;q=0.9"
                if profile == "mobile"
                else "zh-CN,zh;q=0.9,en;q=0.8"
            )
            try:
                async with CurlAsyncSession(
                    impersonate=impersonate,
                    timeout=self.timeout_sec,
                ) as session:
                    resp = await session.get(
                        url,
                        headers={"Accept-Language": accept_lang},
                        cookies=cookies,
                        allow_redirects=True,
                    )
                    final_url = str(resp.url)
                    status = int(resp.status_code)
                    html = resp.text
            except CurlTimeoutError as exc:
                raise XiaohongshuRetryableError(
                    f"{stage} 页面请求超时 ({self._format_timeout_label()})"
                ) from exc
            except CurlRequestException as exc:
                raise XiaohongshuRetryableError(f"{stage} 页面网络异常: {exc}") from exc
        else:
            nav_headers = (
                XHS_MOBILE_NAV_HEADERS
                if profile == "mobile"
                else XHS_DESKTOP_NAV_HEADERS
            )
            try:
                async with aiohttp.ClientSession(
                    timeout=self.timeout,
                    cookies=cookies,
                ) as session:
                    async with session.get(
                        url,
                        headers=nav_headers,
                        allow_redirects=True,
                    ) as resp:
                        final_url = str(resp.url)
                        status = int(resp.status)
                        html = await resp.text()
            except asyncio.TimeoutError as exc:
                raise XiaohongshuRetryableError(
                    f"{stage} 页面请求超时 ({self._format_timeout_label()})"
                ) from exc
            except aiohttp.ClientError as exc:
                raise XiaohongshuRetryableError(f"{stage} 页面网络异常: {exc}") from exc

        logger.debug(
            "XHS %s response: status=%d, engine=%s, elapsed=%.2fs, final_url=%s",
            stage,
            status,
            engine,
            time.perf_counter() - start_time,
            final_url,
        )
        return status, final_url, html

    def _format_timeout_label(self) -> str:
        timeout_sec = getattr(self.timeout, "total", self.timeout_sec)
        if isinstance(timeout_sec, (int, float)):
            return f"{timeout_sec:.0f}s"
        return "unknown"

    # endregion

    # region 页面解析与错误分类
    async def _parse_explore(self, url: str, note_id: str) -> XiaohongshuResult:
        """通过桌面端探索页 (/explore/) 解析笔记."""
        status, final_url, html = await self._fetch_page(
            url, profile="desktop", stage="explore"
        )
        self._check_response_status_and_url(status, final_url, stage="explore")
        json_obj = self._extract_initial_state(html, final_url=final_url)
        note_data, preload_data = self._extract_note_payload(
            json_obj, note_id=note_id
        )
        if not note_data:
            raise XiaohongshuParseError(
                "小红书分享链接失效或内容已删除",
                category="not_found",
            )
        return self._build_result_from_note(note_data, url, preload_data)

    async def _parse_discovery(
        self, url: str, note_id: str | None = None
    ) -> XiaohongshuResult:
        """通过移动端发现页 (/discovery/item/) 解析笔记."""
        if note_id is None:
            match = _NOTE_ID_RE.search(url)
            note_id = match.group("id") if match else ""
        status, final_url, html = await self._fetch_page(
            url, profile="mobile", stage="discovery"
        )
        self._check_response_status_and_url(status, final_url, stage="discovery")
        json_obj = self._extract_initial_state(html, final_url=final_url)
        note_data, preload_data = self._extract_note_payload(
            json_obj, note_id=note_id
        )
        if not note_data:
            raise XiaohongshuParseError(
                "小红书分享链接失效或内容已删除",
                category="not_found",
            )
        return self._build_result_from_note(note_data, url, preload_data)

    def _check_response_status_and_url(
        self, status: int, final_url: str, *, stage: str
    ) -> None:
        redirect_err = self._classify_redirect_error(final_url)
        if redirect_err is not None:
            raise redirect_err
        if status in (429,) or status >= 500:
            raise XiaohongshuRetryableError(f"{stage} 页面临时失败: HTTP {status}")
        if status == 404:
            raise XiaohongshuParseError(
                "小红书分享链接失效或内容已删除",
                category="not_found",
            )
        if status in (401, 403):
            raise XiaohongshuParseError(
                f"小红书页面访问被拒绝 (HTTP {status}), 可能触发风控或需配置 Cookie",
                category="http_forbidden",
            )
        if status != 200:
            raise XiaohongshuParseError(f"{stage} 页面请求失败: HTTP {status}")

    @staticmethod
    def _classify_redirect_error(final_url: str) -> XiaohongshuParseError | None:
        """识别小红书网关重定向目标并分类具体失败原因."""
        if not final_url:
            return None
        try:
            parsed = urlparse(final_url)
        except Exception:
            return None

        path_lower = (parsed.path or "").lower()
        query_params = parse_qs(parsed.query or "")
        error_codes = {
            *(query_params.get("errorCode") or []),
            *(query_params.get("error_code") or []),
        }

        if "/website-login/captcha" in path_lower or "verifytype" in (
            parsed.query or ""
        ).lower():
            return XiaohongshuParseError(
                "小红书触发人机验证拦截 (captcha)",
                category="captcha",
            )

        if "/404/sec_" in path_lower or "300031" in error_codes:
            return XiaohongshuParseError(
                "小红书触发安全风控拦截 (300031)",
                category="sec_risk",
            )

        if "-510000" in error_codes:
            return XiaohongshuParseError(
                "小红书分享链接失效或内容已删除 (-510000)",
                category="deleted_510000",
            )

        if "-510001" in error_codes:
            return XiaohongshuParseError(
                "小红书笔记受访问策略限制 (-510001), 可尝试配置网页端 Cookie",
                category="restricted_510001",
            )

        if path_lower.startswith("/website-login") or path_lower == "/login":
            return XiaohongshuParseError(
                "小红书要求登录访问, 可配置网页端 Cookie",
                category="login_required",
            )

        if path_lower == "/404" or path_lower.startswith("/404/"):
            return XiaohongshuParseError(
                "小红书分享链接失效或内容已删除",
                category="not_found",
            )

        return None

    def _extract_initial_state(
        self, html: str, final_url: str = ""
    ) -> dict[str, Any]:
        """从 HTML 中提取 window.__INITIAL_STATE__ JSON."""
        redirect_err = self._classify_redirect_error(final_url)
        if redirect_err is not None:
            raise redirect_err

        pattern = r"window\.__INITIAL_STATE__=(.*?)</script>"
        match = re.search(pattern, html, re.DOTALL)
        if not match:
            html_lower = (html or "").lower()
            if "/website-login/captcha" in html_lower:
                raise XiaohongshuParseError(
                    "小红书触发人机验证拦截 (captcha)",
                    category="captcha",
                )
            if "error_code=300031" in html_lower or "/404/sec_" in html_lower:
                raise XiaohongshuParseError(
                    "小红书触发安全风控拦截 (300031)",
                    category="sec_risk",
                )
            raise XiaohongshuParseError(
                "小红书分享链接失效或内容已删除",
                category="not_found",
            )

        raw_state = match.group(1).strip().rstrip(";")
        sanitized = _JS_UNDEFINED_RE.sub("null", raw_state)
        sanitized = _JS_EMPTY_COLLECTION_RE.sub("{}", sanitized)
        try:
            parsed = json.loads(sanitized)
        except json.JSONDecodeError:
            # 兜底兼容极端格式下的裸 undefined 与非空 new Map(...)/new Set(...)
            fallback = _JS_EMPTY_COLLECTION_RE.sub(
                "{}", raw_state.replace("undefined", "null")
            )
            fallback = re.sub(
                r"(?<=[:\[,])\s*new\s+(?:Map|Set)\([^)]*\)", "{}", fallback
            )
            try:
                parsed = json.loads(fallback)
            except json.JSONDecodeError as exc:
                raise XiaohongshuParseError(f"JSON解析失败: {exc}") from exc

        if not isinstance(parsed, dict):
            raise XiaohongshuParseError("小红书页面状态结构异常")
        return parsed

    @staticmethod
    def _extract_note_payload(
        json_obj: dict[str, Any],
        *,
        note_id: str,
    ) -> tuple[dict[str, Any] | None, dict[str, Any] | None]:
        """从 __INITIAL_STATE__ 提取 (note_data, preload_data)."""
        # 1. 兼容移动端发现页结构: noteData.data.noteData
        note_data_wrapper = json_obj.get("noteData")
        if isinstance(note_data_wrapper, dict):
            preload_raw = note_data_wrapper.get("normalNotePreloadData")
            preload_data = preload_raw if isinstance(preload_raw, dict) else None
            inner_data = note_data_wrapper.get("data")
            if isinstance(inner_data, dict):
                note_data = inner_data.get("noteData")
                if isinstance(note_data, dict) and note_data:
                    return note_data, preload_data

        # 2. 兼容桌面端探索页结构: note.noteDetailMap[note_id].note
        note_root = json_obj.get("note")
        if isinstance(note_root, dict):
            detail_map = note_root.get("noteDetailMap")
            if isinstance(detail_map, dict) and detail_map:
                entry = detail_map.get(note_id)
                if not isinstance(entry, dict) and len(detail_map) == 1:
                    entry = next(iter(detail_map.values()))
                if isinstance(entry, dict):
                    note_data = entry.get("note")
                    if isinstance(note_data, dict) and note_data:
                        return note_data, None

        return None, None

    # endregion

    # region 媒体字段提取
    def _build_result_from_note(
        self,
        note: dict[str, Any],
        source_url: str,
        preload: dict[str, Any] | None = None,
    ) -> XiaohongshuResult:
        """从笔记详情字典构建统一的 XiaohongshuResult."""
        title = note.get("title") or note.get("shareTitle") or ""
        desc = note.get("desc") or note.get("shareDesc") or ""

        user = note.get("user") or note.get("author") or {}
        author = (
            (user.get("nickname") or user.get("nickName") or user.get("name"))
            if isinstance(user, dict)
            else None
        )

        image_list = note.get("imageList") or []
        image_urls: list[str] = []
        image_url_candidates: list[list[str]] = []
        file_ids: list[str] = []
        live_photo_urls: list[str] = []
        live_photo_url_candidates: list[list[str]] = []

        for i, img in enumerate(image_list):
            if not isinstance(img, dict):
                continue
            logger.debug("XHS Image[%d] full data: %s", i, img)
            candidates = self._extract_image_urls(img)
            if candidates:
                image_urls.append(candidates[0])
                image_url_candidates.append(candidates)
                file_ids.append(self._get_file_id_from_image(img))
            live_photo_candidates = self._extract_stream_urls(img.get("stream"))
            if live_photo_candidates:
                live_photo_urls.append(live_photo_candidates[0])
                live_photo_url_candidates.append(live_photo_candidates)

        logger.debug("XHS Extracted file_ids: %s", file_ids)

        video_urls = self._extract_video_urls(note)
        video_url = video_urls[0] if video_urls else None

        cover_url = None
        if isinstance(preload, dict):
            preload_images = preload.get("imagesList") or []
            if preload_images and isinstance(preload_images[0], dict):
                cover_url = preload_images[0].get("urlSizeLarge") or preload_images[
                    0
                ].get("url")
        if not cover_url and image_urls:
            cover_url = image_urls[0]

        note_type = note.get("type", "")
        note_id = note.get("noteId") or note.get("id")

        logger.debug(
            "XHS 解析完成: type=%s, images=%d, live_photos=%d, video=%s",
            note_type,
            len(image_urls),
            len(live_photo_urls),
            "有" if video_url else "无",
        )

        return XiaohongshuResult(
            title=title if title else None,
            author=author,
            text=desc if desc else None,
            image_urls=image_urls,
            file_ids=file_ids,
            video_url=video_url,
            cover_url=cover_url,
            source_url=source_url,
            note_id=note_id,
            live_photo_urls=live_photo_urls,
            image_url_candidates=image_url_candidates,
            video_urls=video_urls,
            live_photo_url_candidates=live_photo_url_candidates,
        )

    def _extract_image_urls(self, img: dict[str, Any]) -> list[str]:
        """提取单张图片的候选地址列表.

        注意: xhscdn 带时间戳与 32 位 MD5 路径签名的链接签名绑定了 `!` 样式后缀,
        若强行剥离 `!` 后缀会导致回退直连 CDN 时触发 403, 因此对带签名链接保留完整地址.
        """
        raw_urls: list[str] = []
        for key in ("urlDefault", "url"):
            val = img.get(key)
            if isinstance(val, str) and val:
                raw_urls.append(val)

        info_list = img.get("infoList")
        if isinstance(info_list, list):
            # 优先加入高清详情场景 (WB_DFT / H5_DTL)
            for info in info_list:
                if not isinstance(info, dict):
                    continue
                scene = str(info.get("imageScene") or "").upper()
                val = info.get("url")
                if scene in ("WB_DFT", "H5_DTL") and isinstance(val, str) and val:
                    raw_urls.append(val)

        url_pre = img.get("urlPre")
        if isinstance(url_pre, str) and url_pre:
            raw_urls.append(url_pre)

        if isinstance(info_list, list):
            for info in info_list:
                if not isinstance(info, dict):
                    continue
                val = info.get("url")
                if isinstance(val, str) and val:
                    raw_urls.append(val)

        candidates: list[str] = []
        for url in raw_urls:
            normalized = (
                url if _SIGNED_XHSCDN_RE.search(url) else url.split("!", 1)[0]
            )
            if normalized and normalized not in candidates:
                candidates.append(normalized)
        return candidates

    def _get_original_image_url(self, img: dict[str, Any]) -> str | None:
        """从图片对象获取最佳图片 URL."""
        candidates = self._extract_image_urls(img)
        return candidates[0] if candidates else None

    def _get_file_id_from_image(self, img: dict[str, Any]) -> str | None:
        """从图片对象提取 fileId, 用于构建无水印原图 URL."""
        file_id = img.get("fileId") or img.get("file_id") or img.get("traceId")

        if not file_id:
            for key in ("urlDefault", "url", "urlPre"):
                url = img.get(key)
                if isinstance(url, str) and url:
                    extracted = self._extract_file_id_from_url(url)
                    if extracted:
                        file_id = extracted
                        break

        if not file_id:
            info_list = img.get("infoList")
            if isinstance(info_list, list):
                for info in info_list:
                    if isinstance(info, dict) and isinstance(info.get("url"), str):
                        extracted = self._extract_file_id_from_url(info["url"])
                        if extracted:
                            file_id = extracted
                            break

        if isinstance(file_id, str) and "!" in file_id:
            file_id = file_id.split("!", 1)[0]

        return file_id or None

    @staticmethod
    def _extract_file_id_from_url(url: str) -> str | None:
        """从图片 CDN URL 中提取 fileId."""
        if not url:
            return None
        if "spectrum/" in url:
            match = re.search(r"spectrum/([a-zA-Z0-9]+)", url)
            if match:
                return match.group(1)

        if "notes_pre_post/" in url:
            match = re.search(r"(notes_pre_post/[a-zA-Z0-9]+)", url)
            if match:
                return match.group(1)

        base_name = url.split("?")[0].split("!")[0].split("/")[-1]
        if len(base_name) > 20 and re.match(r"^[a-zA-Z0-9]+$", base_name):
            return base_name
        return None

    def _extract_video_url(self, note: dict[str, Any]) -> str | None:
        """提取主视频 URL."""
        urls = self._extract_video_urls(note)
        return urls[0] if urls else None

    def _extract_video_urls(self, note: dict[str, Any]) -> list[str]:
        """按编码优先级提取视频及其备用 URL."""
        if note.get("type") != "video":
            return []

        video = note.get("video")
        if not isinstance(video, dict):
            return []

        media = video.get("media")
        if not isinstance(media, dict):
            return []

        return self._extract_stream_urls(media.get("stream"), prefer_h265=True)

    @staticmethod
    def _extract_stream_url(stream: Any, *, prefer_h265: bool = False) -> str | None:
        urls = XiaohongshuExtractor._extract_stream_urls(
            stream, prefer_h265=prefer_h265
        )
        return urls[0] if urls else None

    @staticmethod
    def _extract_stream_urls(stream: Any, *, prefer_h265: bool = False) -> list[str]:
        if not isinstance(stream, dict):
            return []
        codecs = (
            ("h265", "h264", "av1", "h266")
            if prefer_h265
            else ("h264", "h265", "av1", "h266")
        )
        candidates: list[str] = []
        for codec in codecs:
            codec_streams = stream.get(codec)
            if not isinstance(codec_streams, list):
                continue
            for codec_stream in codec_streams:
                if not isinstance(codec_stream, dict):
                    continue
                urls = [codec_stream.get("masterUrl")]
                backup_urls = codec_stream.get("backupUrls") or codec_stream.get(
                    "backupUrl"
                )
                if isinstance(backup_urls, str):
                    urls.append(backup_urls)
                elif isinstance(backup_urls, list):
                    urls.extend(backup_urls)
                for url in urls:
                    if isinstance(url, str) and url and url not in candidates:
                        candidates.append(url)
                        logger.debug("XHS video codec: %s", codec)

        return candidates

    # endregion


# endregion

__all__ = [
    "XHS_DESKTOP_NAV_HEADERS",
    "XHS_DOWNLOAD_HEADERS",
    "XHS_HEADERS",
    "XHS_MESSAGE_PATTERN",
    "XHS_MOBILE_NAV_HEADERS",
    "XHS_REQUEST_TIMEOUT_SEC",
    "XHS_SHORT_LINK_HEADERS",
    "XHS_SHORT_LINK_PATTERN",
    "XiaohongshuExtractor",
    "XiaohongshuParseError",
    "XiaohongshuResult",
    "XiaohongshuRetryableError",
    "extract_xhs_links",
]
