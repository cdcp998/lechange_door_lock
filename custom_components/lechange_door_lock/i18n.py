"""属性展示文本的 i18n 加载器(词条统一放 translations/ 目录).

HA 前端不翻译属性(attribute)内容 —— more-info 显示的属性值由集成按
实例语言(hass.config.language)自行产出。词映射(字段名/枚举映射/兜底词)
统一维护在 translations/attributes.{lang}.json(HA 侧 translations 目录
仅供前端 UI 文案, 属性文本 JSON 是并行的展示层目录, 不被 HA 加载);
云端下发的数据文本(告警标题原文等)不属于 UI 文案, 不翻译。

新增语言: 复制 attributes.zh-Hans.json 为 attributes.{lang}.json 并翻译;
缺词条自动回退 zh-Hans; 缺整份语言文件也回退 zh-Hans。
"""

from __future__ import annotations

import json
import os
from functools import lru_cache

DEFAULT_LANG = "zh-Hans"

_TRANS_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "translations")
_ATTR_PREFIX = "attributes."


@lru_cache(maxsize=8)
def _load_catalog(lang: str) -> dict[str, str]:
    """加载 translations/attributes.{lang}.json; 缺文件返回 {}(调用方回退)."""
    path = os.path.join(_TRANS_DIR, f"{_ATTR_PREFIX}{lang}.json")
    try:
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
        return {str(k): str(v) for k, v in data.items()} if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def available_langs() -> list[str]:
    """translations/ 里实际存在的属性文本语言(扫描 attributes.*.json)。"""
    try:
        names = os.listdir(_TRANS_DIR)
    except OSError:
        return [DEFAULT_LANG]
    langs = [
        n[len(_ATTR_PREFIX):-5]
        for n in names
        if n.startswith(_ATTR_PREFIX) and n.endswith(".json")
    ]
    return sorted(set(langs) | {DEFAULT_LANG})


def normalize_lang(language: object) -> str | None:
    """语言码归一化: 'zh-CN'/'zh' → zh-Hans(前缀匹配); 未收录返回 None.

    返回 None 表示无该语言目录(调用方回退 DEFAULT_LANG) — 仅归一化,
    不再在此硬编码语言清单, 语言集合由 translations/ 文件决定。
    """
    lang = str(language or "").strip()
    if not lang:
        return None
    langs = available_langs()
    lowered = {k.lower(): k for k in langs}
    if lang in langs:
        return lang
    base = lang.split("-")[0].lower()
    for key in langs:
        if key.lower().startswith(base):
            return key
    return None


def tr(language: object, key: str) -> str | None:
    """词条翻译: 当前语言缺词条 → 回退 zh-Hans; 仍缺 → None(调用方兜底)."""
    lang = normalize_lang(language) or DEFAULT_LANG
    return _load_catalog(lang).get(key) or _load_catalog(DEFAULT_LANG).get(key)
