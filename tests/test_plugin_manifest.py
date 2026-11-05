"""检查 plugin.yaml 的默认配置和表单定义跟插件代码读取的配置一致.

AcaBot 用 plugin.yaml 代替上游的 _conf_schema.json, 上游新增配置项时靠这里发现遗漏.
"""

from __future__ import annotations

import re
from pathlib import Path

import yaml

from plugins.link_resolver.core.registry import PLATFORM_DEFAULT_LABELS, PLATFORM_LABELS

PLUGIN_ROOT = Path(__file__).resolve().parents[1]


def _manifest() -> dict:
    return yaml.safe_load((PLUGIN_ROOT / "plugin.yaml").read_text(encoding="utf-8"))["plugin"]


def _config_keys_read_by_code() -> set[str]:
    """收集 main.py 里通过 _get_config_value / _read_summary_mode 读取的 "分组.键"."""

    source = (PLUGIN_ROOT / "main.py").read_text(encoding="utf-8")
    pattern = r'(?:_get_config_value|_read_summary_mode)\(\s*"([a-z_]+\.[a-z_]+)"'
    return set(re.findall(pattern, source))


def test_default_config_and_schema_cover_every_key_read_by_code() -> None:
    manifest = _manifest()
    defaults = manifest["default_config"]
    schema = manifest["config_schema"]["properties"]

    keys = _config_keys_read_by_code()
    assert keys, "没有从 main.py 收集到配置键"
    for dotted in sorted(keys):
        group, key = dotted.split(".")
        assert key in defaults.get(group, {}), f"default_config 缺少 {dotted}"
        assert key in schema.get(group, {}).get("properties", {}), f"config_schema 缺少 {dotted}"


def test_enable_platforms_matches_registry() -> None:
    manifest = _manifest()
    schema = manifest["config_schema"]["properties"]["enable_platforms"]

    assert schema["items"]["enum"] == list(PLATFORM_LABELS)
    assert manifest["default_config"]["enable_platforms"] == list(PLATFORM_DEFAULT_LABELS)


def test_error_notify_mode_options_match_code() -> None:
    schema = _manifest()["config_schema"]["properties"]["general_settings"]["properties"]

    assert schema["error_notify_mode"]["enum"] == ["静默", "脱敏", "报错"]
