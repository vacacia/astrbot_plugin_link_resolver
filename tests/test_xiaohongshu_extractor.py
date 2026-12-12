# ruff: noqa: E402
"""小红书提取器与配置离线单元测试."""

from __future__ import annotations

import json
import sys
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

for candidate in Path(__file__).resolve().parents:
    if (candidate / "data" / "plugins").exists():
        root_path = str(candidate)
        if root_path not in sys.path:
            sys.path.insert(0, root_path)
        break

from data.plugins.astrbot_plugin_link_resolver.core.common.font_manager import (
    ManagedFontPaths,
)
from data.plugins.astrbot_plugin_link_resolver.core.generic import GenericExtractor
from data.plugins.astrbot_plugin_link_resolver.core.xiaohongshu import (
    XHS_DESKTOP_NAV_HEADERS,
    XHS_DOWNLOAD_HEADERS,
    XHS_HEADERS,
    XHS_MOBILE_NAV_HEADERS,
    XHS_REQUEST_TIMEOUT_SEC,
    XHS_SHORT_LINK_HEADERS,
    XiaohongshuExtractor,
    XiaohongshuParseError,
    XiaohongshuRetryableError,
)
from data.plugins.astrbot_plugin_link_resolver.core.xiaohongshu.handler import (
    XiaohongshuMixin,
)
from data.plugins.astrbot_plugin_link_resolver.main import LinkResolver


def _make_html_with_state(state_expr: str) -> str:
    return f"<html><head><script>window.__INITIAL_STATE__={state_expr}</script></head><body></body></html>"


class TestXiaohongshuHeadersAndCookies(unittest.TestCase):
    def test_headers_are_clean_and_modern(self):
        for header_map in (
            XHS_SHORT_LINK_HEADERS,
            XHS_MOBILE_NAV_HEADERS,
            XHS_DESKTOP_NAV_HEADERS,
            XHS_DOWNLOAD_HEADERS,
            XHS_HEADERS,
        ):
            lowered = {k.lower(): v.lower() for k, v in header_map.items()}
            self.assertNotIn("x-requested-with", lowered)
            self.assertNotEqual(lowered.get("sec-fetch-mode"), "cors")
            self.assertNotEqual(lowered.get("sec-fetch-dest"), "empty")
            self.assertNotIn("ubrowser", lowered.get("user-agent", ""))
            self.assertNotIn("chrome/55.", lowered.get("user-agent", ""))

    def test_cookie_parsing_and_clean_default(self):
        extractor = XiaohongshuExtractor(use_curl_cffi=False)
        self.assertFalse(extractor.has_user_cookie())
        self.assertIsNone(extractor._get_request_cookies())

        extractor.set_cookie(
            "Cookie: a1=abc123; webId=wid456; web_session=sess789; Path=/; HttpOnly; Domain=.xiaohongshu.com"
        )
        self.assertTrue(extractor.has_user_cookie())
        self.assertEqual(
            extractor._get_request_cookies(),
            {
                "a1": "abc123",
                "webId": "wid456",
                "web_session": "sess789",
            },
        )

        extractor.set_cookie(
            json.dumps(
                [
                    {"name": "a1", "value": "json_a1"},
                    {"name": "web_session", "value": "json_sess"},
                ]
            )
        )
        self.assertTrue(extractor.has_user_cookie())
        self.assertEqual(
            extractor._get_request_cookies(),
            {"a1": "json_a1", "web_session": "json_sess"},
        )

        extractor.set_cookie("[broken json; bad=1")
        self.assertFalse(extractor.has_user_cookie())
        self.assertIsNone(extractor._get_request_cookies())

        extractor.set_cookie("   ")
        self.assertFalse(extractor.has_user_cookie())
        self.assertIsNone(extractor._get_request_cookies())

    def test_timeout_budget_and_non_retryable_short_circuit(self):
        self.assertLessEqual(XHS_REQUEST_TIMEOUT_SEC, 12.0)
        self.assertFalse(
            XiaohongshuMixin._is_retryable_xhs_exception(
                XiaohongshuParseError(
                    "无法从URL提取笔记ID: https://www.xiaohongshu.com/explore?id=6b1503abc429"
                )
            )
        )
        self.assertTrue(
            XiaohongshuMixin._is_retryable_xhs_exception(
                XiaohongshuRetryableError("discovery 页面请求超时 (10s)")
            )
        )

    def test_conf_schema_and_refresh_config_wire_xhs_cookies(self):
        schema_path = Path(__file__).resolve().parents[1] / "_conf_schema.json"
        schema = json.loads(schema_path.read_text(encoding="utf-8"))
        cookies_item = schema["xhs_settings"]["items"].get("cookies")
        self.assertIsNotNone(cookies_item)
        self.assertEqual(cookies_item["type"], "string")
        self.assertEqual(cookies_item["default"], "")

        plugin = LinkResolver.__new__(LinkResolver)
        plugin.generic_extractor = GenericExtractor()
        plugin.generic_enabled = True
        plugin.xhs_extractor = XiaohongshuExtractor(use_curl_cffi=False)
        plugin.config = {
            "xhs_settings": {
                "cookies": "a1=test_a1; web_session=test_session",
            }
        }
        plugin.font_auto_install_enabled = False
        plugin.custom_primary_font_path = None
        plugin.custom_emoji_font_path = None
        plugin.xhs_renderer = object()
        plugin.weibo_extractor = type(
            "WeiboExtractorStub",
            (),
            {
                "set_cookie": lambda self, cookie: None,
                "has_user_cookie": lambda self: False,
            },
        )()
        plugin._get_config_value = LinkResolver._get_config_value.__get__(
            plugin, LinkResolver
        )

        with (
            patch.object(plugin, "_configure_managed_fonts", lambda: None),
            patch(
                "data.plugins.astrbot_plugin_link_resolver.main.get_user_font_paths",
                return_value=ManagedFontPaths(primary=None, emoji=None),
            ),
            patch(
                "data.plugins.astrbot_plugin_link_resolver.main.get_managed_font_paths",
                return_value=ManagedFontPaths(primary=None, emoji=None),
            ),
            patch(
                "data.plugins.astrbot_plugin_link_resolver.main.find_default_font",
                return_value=None,
            ),
            patch(
                "data.plugins.astrbot_plugin_link_resolver.main.find_emoji_font",
                return_value=None,
            ),
            patch(
                "data.plugins.astrbot_plugin_link_resolver.main.XiaohongshuCardRenderer"
            ),
        ):
            LinkResolver._refresh_config(plugin)

        self.assertTrue(plugin.xhs_cookie_enabled)
        self.assertTrue(plugin.xhs_extractor.has_user_cookie())


class TestXiaohongshuRoutingAndClassification(unittest.IsolatedAsyncioTestCase):
    async def test_short_link_multi_hop_and_discovery_first_for_share_url(self):
        extractor = XiaohongshuExtractor(use_curl_cffi=False)
        note_id = "6b1bc015000000000e003d7e"
        signed_url = (
            "http://sns-webpic-qc.xhscdn.com/202612121120/"
            "cdcc424bfac428c5b2e774653b675e81/"
            "1040g2sg328kpammm32k05on6c3enqijhgurmpsg!h5_1080jpg"
        )
        discovery_html = _make_html_with_state(
            '{"AiNoteDetailStore":{"noteDetailMap":new Map([])},'
            '"noteData":{"normalNotePreloadData":undefined,"data":{"noteData":{'
            f'"noteId":"{note_id}","type":"normal","title":"测试 is undefined 标题",'
            '"desc":"正文保留 undefined 单词","user":{"nickname":"水空气"},'
            f'"imageList":[{{"url":"{signed_url}","fileId":"1040g2sg328kpammm32k05on6c3enqijhgurmpsg"}}]'
            "}}}}"
        )

        extractor._request_single_redirect = AsyncMock(
            side_effect=[
                (301, "https://xhslink.com/m/AlMH278YZRP"),
                (
                    302,
                    f"https://www.xiaohongshu.com/discovery/item/{note_id}?xsec_token=tok1&xsec_source=app_share",
                ),
            ]
        )
        extractor._fetch_page = AsyncMock(
            return_value=(
                200,
                f"https://www.xiaohongshu.com/discovery/item/{note_id}?xsec_token=tok1&xsec_source=app_share",
                discovery_html,
            )
        )

        result = await extractor.parse("http://xhslink.com/m/AlMH278YZRP")

        self.assertEqual(extractor._request_single_redirect.await_count, 2)
        self.assertEqual(extractor._fetch_page.await_count, 1)
        call_args = extractor._fetch_page.await_args
        self.assertIn("/discovery/item/", call_args.args[0])
        self.assertEqual(call_args.kwargs["profile"], "mobile")
        self.assertEqual(result.title, "测试 is undefined 标题")
        self.assertEqual(result.text, "正文保留 undefined 单词")
        # 带时间戳和 32 位 MD5 路径签名的链接保留 !h5_1080jpg 后缀避免 403, 且准确提取原图 file_id
        self.assertEqual(result.image_urls, [signed_url])
        self.assertEqual(
            result.file_ids, ["1040g2sg328kpammm32k05on6c3enqijhgurmpsg"]
        )

    async def test_explore_url_falls_back_to_discovery_on_510001(self):
        extractor = XiaohongshuExtractor(use_curl_cffi=False)
        note_id = "6b1adb61000000002503b8fb"
        discovery_html = _make_html_with_state(
            json.dumps(
                {
                    "noteData": {
                        "data": {
                            "noteData": {
                                "noteId": note_id,
                                "type": "normal",
                                "title": "回退成功笔记",
                                "user": {"nickname": "测试作者"},
                                "imageList": [
                                    {
                                        "url": "https://sns-img-bd.xhscdn.com/notes_pre_post/1040g3k0328kplpkq2i005oo9l3c3oobie27dnu0"
                                    }
                                ],
                            }
                        }
                    }
                }
            )
        )

        extractor._fetch_page = AsyncMock(
            side_effect=[
                (
                    200,
                    f"https://www.xiaohongshu.com/404?source=note&noteId={note_id}&errorCode=-510001",
                    _make_html_with_state('{"note":{"noteDetailMap":{}}}'),
                ),
                (
                    200,
                    f"https://www.xiaohongshu.com/discovery/item/{note_id}?xsec_token=abc",
                    discovery_html,
                ),
            ]
        )

        result = await extractor.parse(
            f"https://www.xiaohongshu.com/explore/{note_id}?xsec_token=abc"
        )

        self.assertEqual(extractor._fetch_page.await_count, 2)
        self.assertEqual(result.title, "回退成功笔记")
        self.assertEqual(
            result.file_ids,
            ["notes_pre_post/1040g3k0328kplpkq2i005oo9l3c3oobie27dnu0"],
        )

    async def test_error_classification_distinguishes_captcha_sec_and_deleted(self):
        extractor = XiaohongshuExtractor(use_curl_cffi=False)
        note_id = "6b18c1eb000000000a03ce50"

        # 1. 双路分别命中 -510001 与 captcha 时, 明确报告 captcha 而非误报已删除
        extractor._fetch_page = AsyncMock(
            side_effect=[
                (
                    200,
                    "https://www.xiaohongshu.com/website-login/captcha?verifyType=217&verifyBiz=461",
                    "<html></html>",
                ),
                (
                    200,
                    f"https://www.xiaohongshu.com/404?source=note&noteId={note_id}&errorCode=-510001",
                    "<html></html>",
                ),
            ]
        )
        with self.assertRaises(XiaohongshuParseError) as ctx:
            await extractor.parse(
                f"https://www.xiaohongshu.com/discovery/item/{note_id}?xsec_token=t"
            )
        self.assertEqual(ctx.exception.category, "captcha")
        self.assertIn("captcha", str(ctx.exception))

        # 2. 命中 /404/sec_ 或 300031 时明确报告安全风控拦截
        extractor._fetch_page = AsyncMock(
            side_effect=[
                (
                    200,
                    "https://www.xiaohongshu.com/404/sec_risk?error_code=300031",
                    "<html></html>",
                ),
                (
                    200,
                    f"https://www.xiaohongshu.com/404?source=note&noteId={note_id}&errorCode=-510001",
                    "<html></html>",
                ),
            ]
        )
        with self.assertRaises(XiaohongshuParseError) as ctx:
            await extractor.parse(
                f"https://www.xiaohongshu.com/discovery/item/{note_id}?xsec_token=t"
            )
        self.assertEqual(ctx.exception.category, "sec_risk")
        self.assertIn("300031", str(ctx.exception))

        # 3. 发现页返回空 errorNoteData 且探索页返回 -510001 时, 准确识别为双端访问受限(-510001)
        extractor._fetch_page = AsyncMock(
            side_effect=[
                (
                    200,
                    f"https://www.xiaohongshu.com/discovery/item/{note_id}?xsec_token=t",
                    _make_html_with_state(
                        '{"noteData":{"data":{},"errorNoteData":{"noteData":{}}}}'
                    ),
                ),
                (
                    200,
                    f"https://www.xiaohongshu.com/404?source=note&noteId={note_id}&errorCode=-510001",
                    _make_html_with_state('{"note":{"noteDetailMap":{}}}'),
                ),
            ]
        )
        with self.assertRaises(XiaohongshuParseError) as ctx:
            await extractor.parse(
                f"https://www.xiaohongshu.com/discovery/item/{note_id}?xsec_token=t"
            )
        self.assertEqual(ctx.exception.category, "restricted_510001")
        self.assertIn("-510001", str(ctx.exception))

        # 4. 发现页返回空 errorNoteData 且探索页返回 -510000 时, 准确保留 (-510000) 真删帖标记
        extractor._fetch_page = AsyncMock(
            side_effect=[
                (
                    200,
                    f"https://www.xiaohongshu.com/discovery/item/{note_id}?xsec_token=t",
                    _make_html_with_state(
                        '{"noteData":{"data":{},"errorNoteData":{"noteData":{}}}}'
                    ),
                ),
                (
                    200,
                    f"https://www.xiaohongshu.com/404?source=note&noteId={note_id}&errorCode=-510000",
                    _make_html_with_state('{"note":{"noteDetailMap":{}}}'),
                ),
            ]
        )
        with self.assertRaises(XiaohongshuParseError) as ctx:
            await extractor.parse(
                f"https://www.xiaohongshu.com/discovery/item/{note_id}?xsec_token=t"
            )
        self.assertEqual(ctx.exception.category, "deleted_510000")
        self.assertIn("-510000", str(ctx.exception))

    async def test_configured_cookie_prefers_desktop_explore_even_for_discovery_link(self):
        extractor = XiaohongshuExtractor(
            cookie="a1=abc; web_session=sess123",
            use_curl_cffi=False,
        )
        note_id = "6b1bc015000000000e003d7e"
        explore_html = _make_html_with_state(
            json.dumps(
                {
                    "note": {
                        "noteDetailMap": {
                            note_id: {
                                "note": {
                                    "noteId": note_id,
                                    "type": "normal",
                                    "title": "登录桌面优先成功",
                                    "user": {"nickname": "作者"},
                                    "imageList": [
                                        {"urlDefault": "https://example.com/1.jpg"}
                                    ],
                                }
                            }
                        }
                    }
                }
            )
        )
        extractor._fetch_page = AsyncMock(
            return_value=(
                200,
                f"https://www.xiaohongshu.com/explore/{note_id}?xsec_token=tok",
                explore_html,
            )
        )
        result = await extractor.parse(
            f"https://www.xiaohongshu.com/discovery/item/{note_id}?xsec_token=tok"
        )
        self.assertEqual(extractor._fetch_page.await_count, 1)
        call_args = extractor._fetch_page.await_args
        self.assertIn("/explore/", call_args.args[0])
        self.assertEqual(call_args.kwargs["profile"], "desktop")
        self.assertEqual(result.title, "登录桌面优先成功")


if __name__ == "__main__":
    unittest.main(verbosity=2)
