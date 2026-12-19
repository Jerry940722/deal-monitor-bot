"""過濾規則：黑名單、VIP、[情報] / 熱門推文。"""

from __future__ import annotations

import re
from typing import Any, Iterable

from .models import Article

# 「0元」要避免誤判「100元」「1000元」：前面不能是數字
_ZERO_YUAN_RE = re.compile(r"(?<!\d)0\s*元")


def contains_keyword(title: str, keyword: str) -> bool:
    """標題是否含關鍵字（英文不分大小寫）。"""
    if not keyword:
        return False
    if keyword == "0元":
        return bool(_ZERO_YUAN_RE.search(title))
    return keyword.casefold() in title.casefold()


def matched_keywords(title: str, keywords: Iterable[str]) -> list[str]:
    """回傳標題命中的關鍵字清單。"""
    return [kw for kw in keywords if contains_keyword(title, kw)]


def is_blacklisted(article: Article, config: dict[str, Any]) -> bool:
    """命中黑名單（地區限定 / 請益 / 討論…）一律略過，優先權最高。"""
    return bool(matched_keywords(article.title, config.get("blacklist_keywords", [])))


def is_vip(article: Article, config: dict[str, Any]) -> bool:
    """命中 VIP 關鍵字（foodpanda / 星巴克 / Bug價 / 免費 / 0元…）。"""
    return bool(matched_keywords(article.title, config.get("vip_keywords", [])))


def should_notify(article: Article, config: dict[str, Any]) -> bool:
    """這篇文章要不要推播。

    規則：
    1. 黑名單命中 → 不推播。
    2. 來源要求熱門過濾（PTT）：標題含 [情報]，或推文數大於門檻，才推播。
    3. 來源不要求熱門過濾（RSS 預設）：沒命中黑名單就推播。
    """
    if is_blacklisted(article, config):
        return False
    if not article.require_info_or_hot:
        return True
    info_tags = config.get("info_tags", ["[情報]"])
    if any(tag and tag in article.title for tag in info_tags):
        return True
    threshold = int(config.get("push_threshold", 20))
    return article.push_count is not None and article.push_count > threshold
