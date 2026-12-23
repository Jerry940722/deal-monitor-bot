"""RSS / Atom 來源：任意優惠部落格的 feed 都可以加進 config.json。

支援 RSS 2.0（<item>）與 Atom（<entry>）兩種常見格式。
單一 feed 抓取或解析失敗只會跳過該 feed，不影響其他來源。
"""

from __future__ import annotations

import html
import re
import xml.etree.ElementTree as ET
from typing import Any, Callable
from urllib.parse import urljoin, urlsplit
from ..article_age import parse_article_time

from ..http_client import fetch_text
from ..models import Article, extract_category

_TAG_RE = re.compile(r"<[^>]+>")


def _local_name(tag: str) -> str:
    """去掉 XML namespace，例如 {http://www.w3.org/2005/Atom}entry → entry。"""
    return tag.rsplit("}", 1)[-1]


def _child_text(element: ET.Element, names: tuple[str, ...]) -> str:
    for child in element:
        if _local_name(child.tag) in names and child.text:
            return child.text.strip()
    return ""


def _strip_html(text: str) -> str:
    return " ".join(html.unescape(_TAG_RE.sub(" ", text or "")).split())


def format_feed_date(text: str) -> str:
    """把 RSS 的 pubDate（RFC 822）或 Atom 時間（ISO 8601）轉成台北時間。"""
    value = (text or "").strip()
    parsed = parse_article_time(value)
    return parsed.strftime("%Y-%m-%d %H:%M") if parsed is not None else value


def _strip_publisher_suffix(title: str, publisher: str, base_url: str) -> str:
    """Google News 標題尾端會附「 - 媒體名」，同一事件在不同媒體下標題才會不同；去掉後才好去重。"""
    text = " ".join(title.split())
    if publisher and text.endswith(f" - {publisher}"):
        return text[: -len(f" - {publisher}")].strip() or text
    # 沒有 <source> 時，只在 Google News 來源上拆最後一個「 - 」。
    if "news.google.com" in base_url and " - " in text:
        head = text.rsplit(" - ", 1)[0].strip()
        return head or text
    return text


def parse_feed_xml(
    xml_text: str,
    feed_name: str,
    require_info_or_hot: bool = False,
    base_url: str = "",
    route_keywords: tuple[str, ...] = (),
    promo_keywords: tuple[str, ...] = (),
    route_synonyms: tuple[str, ...] = (),
    synonym_context: tuple[str, ...] = (),
) -> list[Article]:
    """解析一份 RSS / Atom XML，回傳文章清單（由舊到新）。"""
    root = ET.fromstring(xml_text)
    if _local_name(root.tag) not in {"rss", "feed", "RDF"}:
        raise ValueError("回應不是 RSS 或 Atom")
    articles: list[Article] = []
    for element in root.iter():
        kind = _local_name(element.tag)
        if kind not in ("item", "entry"):
            continue
        title = _child_text(element, ("title",))
        publisher = _child_text(element, ("source",))
        title = _strip_publisher_suffix(title, publisher, base_url)
        link = _child_text(element, ("link",))
        if not link:
            # Atom 的連結放在 <link href="..."/> 屬性裡
            for child in element:
                if _local_name(child.tag) == "link" and child.get("href"):
                    if child.get("rel") in (None, "alternate"):
                        link = child.get("href", "").strip()
                        break
        if not title or not link:
            continue
        link = urljoin(base_url, link)
        parts = urlsplit(link)
        if parts.scheme not in {"http", "https"} or not parts.hostname or parts.username is not None:
            continue
        # 優先採原始發布時間；Atom 的 updated 不應覆蓋有效的 published。
        published = next((_child_text(element, (field,)) for field in
                          ("pubDate", "published", "date", "updated")
                          if _child_text(element, (field,))), "")
        published_time = parse_article_time(published)
        description = _strip_html(
            _child_text(element, ("description", "summary", "content"))
        )
        articles.append(
            Article(
                title=" ".join(title.split()),
                url=link,
                source=feed_name,
                published_at=published_time.strftime("%Y-%m-%d %H:%M") if published_time else published,
                published_time=published_time,
                category=extract_category(title),
                push_count=None,
                description=description,
                require_info_or_hot=require_info_or_hot,
                publisher=publisher,
                route_keywords=tuple(route_keywords),
                promo_keywords=tuple(promo_keywords),
                route_synonyms=tuple(route_synonyms),
                synonym_context=tuple(synonym_context),
            )
        )
    # feed 通常是新到舊，反轉成舊到新，通知順序比較自然
    articles.reverse()
    return articles


def fetch_rss_articles(
    feeds: list[dict[str, Any]],
    fetch: Callable[..., str] = fetch_text,
) -> tuple[list[Article], list[str]]:
    """抓取所有 RSS 來源；回傳（文章清單, 錯誤訊息清單）。

    單一 feed 失敗不會讓整個程式崩潰。
    """
    articles: list[Article] = []
    errors: list[str] = []
    for feed in feeds:
        name = str(feed.get("name") or feed.get("url"))
        url = str(feed.get("url") or "")
        try:
            xml_text = fetch(url)
            articles.extend(
                parse_feed_xml(
                    xml_text,
                    feed_name=name,
                    base_url=url,
                    require_info_or_hot=bool(feed.get("require_info_or_hot", False)),
                )
            )
        except Exception as exc:  # noqa: BLE001 - 單一來源失敗要隔離
            errors.append(f"RSS「{name}」抓取失敗：{type(exc).__name__}")
    return articles, errors
