"""過濾規則：黑名單、VIP、[情報] / 熱門推文。"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any, Iterable
from unicodedata import normalize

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
    """這篇文章要不要推播（細節與理由見 evaluate）。"""
    return evaluate(article, config).notify


@dataclass
class Decision:
    """篩選結果：要不要推、為什麼、哪一級；擋下時 blocked 是統計用的規則代碼。"""

    notify: bool
    reasons: list[str] = field(default_factory=list)
    tier: str = "normal"
    blocked: str = ""
    near_miss: bool = False  # PTT 推文數接近但未達門檻（A13 觀測、每日彙總用）


def _leading_tag(title: str) -> str:
    """標題開頭的分類標籤（全半形括號、大小寫一律正規化）。"""
    match = re.match(r"\s*(\[[^\]]+\])", normalize("NFKC", title or ""))
    return match.group(1).replace(" ", "").casefold() if match else ""


def _denied_tag(article: Article, config: dict[str, Any]) -> bool:
    deny = {normalize("NFKC", str(t)).replace(" ", "").casefold()
            for t in config.get("hot_tag_denylist", [])}
    return bool(deny) and _leading_tag(article.title) in deny


def evaluate(article: Article, config: dict[str, Any]) -> Decision:
    """完整篩選：黑名單 → RSS 雜訊 → [情報]／熱門／關注關鍵字，並決定分級。"""
    if is_blacklisted(article, config):
        return Decision(False, blocked="黑名單")
    publisher = article.publisher.casefold()
    if publisher and any(m.casefold() in publisher for m in config.get("media_blacklist", []) if m):
        return Decision(False, blocked="媒體黑名單")
    synonym_hit: list[str] = []
    if article.route_keywords or article.route_synonyms:
        direct = matched_keywords(article.title, article.route_keywords) if article.route_keywords else []
        # 同義詞（北海道、仁川…）比較泛，必須同時出現情境詞（機票、航班…）才算命中，避免旅遊新聞混進來
        if article.route_synonyms and not direct and matched_keywords(article.title, article.synonym_context):
            synonym_hit = matched_keywords(article.title, article.route_synonyms)
        if not direct and not synonym_hit:
            return Decision(False, blocked="RSS 無路線詞")
    if article.promo_keywords and not matched_keywords(article.title, article.promo_keywords):
        return Decision(False, blocked="RSS 無促銷詞")

    reasons: list[str] = []
    if synonym_hit:
        reasons.append("路線同義詞：" + "、".join(synonym_hit))
    vip = matched_keywords(article.title, config.get("vip_keywords", []))
    watch = matched_keywords(article.title, config.get("watch_keywords", []))
    if vip:
        reasons.append("VIP 關鍵字：" + "、".join(vip))
    if watch:
        reasons.append("關注關鍵字：" + "、".join(watch))
    urgent_push = int(config.get("urgent_push_threshold", 50))
    pushes = article.push_count if article.push_count is not None else 0

    if not article.require_info_or_hot:
        reasons.append("RSS 新文章")
        return Decision(True, reasons, "urgent" if vip or watch else "normal")

    info_tags = config.get("info_tags", ["[情報]"])
    info = any(tag and tag in article.title for tag in info_tags)
    threshold = int(config.get("push_threshold", 20))
    hot = article.push_count is not None and article.push_count > threshold
    denied = _denied_tag(article, config)
    if info:
        reasons.append("標題含 [情報]")
    if hot and denied:
        # 閒聊、問答類標籤不因推文數高而推播
        if not (info or watch):
            return Decision(False, blocked="熱門標籤排除")
    elif hot:
        reasons.append(f"推文 {article.push_count} > {threshold}")
    if watch and denied and not info:
        return Decision(False, blocked="熱門標籤排除")
    if info or (hot and not denied) or watch:
        urgent = bool(vip or watch or (pushes >= urgent_push and (info or hot)))
        return Decision(True, reasons, "urgent" if urgent else "normal")
    near = (not denied and article.push_count is not None
            and int(config.get("digest_min_push", 10)) <= article.push_count <= threshold)
    return Decision(False, blocked="未達門檻", near_miss=near)
