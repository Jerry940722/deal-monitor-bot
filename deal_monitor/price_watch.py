"""商品價格監控：盯指定商品頁，降到目標價或降價時通知。

config.json 的 price_watches 每一項：
{
  "name": "聲寶 IH 爐 KM-VB14Q（飛比最低價）",
  "url": "https://feebee.com.tw/s/KM-VB14Q/",
  "keyword": "KM-VB14Q",
  "target_price": 1100,        // 降到這個價格以下就通知（可省略）
  "extract": "lowest"          // product=商品頁單一價格（預設）；lowest=比價頁取最低價
}

平台實測（2026-12-19，從雲端機房 IP 抓取，GitHub Actions 類似環境）：
- 酷澎、momo 商品頁直接抓會回 403（擋機房 IP），不適合直接監控。
- 蝦皮頁面是 JS 殼，價格走內部 API 且有防爬，硬抓很脆弱、易被封。
- PChome 商品頁、飛比價格（彙整 momo/酷澎/蝦皮等通路）抓得到。
  想盯 momo/酷澎/蝦皮的商品，建議用飛比價格搜尋頁 + extract=lowest，
  但要注意最低價可能是福利品或不同規格，收到通知先點進去確認。
"""

from __future__ import annotations

import json
import math
import re
from datetime import datetime
from html import unescape
from html.parser import HTMLParser
from decimal import Decimal
from pathlib import Path
from typing import Any, Callable
from zoneinfo import ZoneInfo

from .http_client import fetch_text
from .models import Article

_TAIPEI = ZoneInfo("Asia/Taipei")

# 有標籤的價格優先（促銷價/折後價/售價…），避免抓到原價或運費
_LABELED_PRICE_RE = re.compile(
    r"(?:限時折後價|折後價|促銷價|特價|售價|優惠價)\s*[:：]?\s*(?:NT\$|\$)?\s*([0-9][0-9,.]*)(?![0-9,.])",
    re.IGNORECASE,
)
_LD_JSON_RE = re.compile(
    r'<script[^>]+type="application/ld\+json"[^>]*>(.*?)</script>',
    re.IGNORECASE | re.DOTALL,
)
_NT_PRICE_RE = re.compile(r"NT\$\s*([0-9][0-9,.]*)(?![0-9,.])", re.I)
_NONVISIBLE = re.compile(r"<!--.*?-->|<(script|style|template)\b[^>]*>.*?</\1\s*>", re.I | re.S)
_BLOCK = re.compile(r"</(?:div|p|li|td|tr|section|article)\s*>|<br\b[^>]*>", re.I)
_TAG = re.compile(r"<[^>]*>")
_FOREIGN = re.compile(r"\b(?:USD|JPY|CNY|HKD|EUR|GBP|KRW|AUD)\b|US\$|HK\$|[€£¥]", re.I)
_NON_OFFER = re.compile(r"運費|運送費|配送費|原價|定價|折價券|折抵|分期|每期|shipping|coupon", re.I)


def _visible_blocks(html_text: str):
    for block in _BLOCK.split(_NONVISIBLE.sub("", html_text)):
        text = unescape(_TAG.sub(" ", block)).strip()
        if text:
            yield text


class _OfferParser(HTMLParser):
    """只在獨立的可見區塊內配對標題與報價，不跨列猜測。"""

    blocks = {"div", "p", "li", "td", "tr", "section", "article"}

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.stack = []
        self.rows = []
        self.meta = {}

    def handle_starttag(self, tag, attrs):
        if tag in self.blocks:
            self.stack.append((tag, [], []))
        elif tag == "meta":
            attrs = dict(attrs)
            key = (attrs.get("property") or attrs.get("name") or "").lower()
            self.meta.setdefault(key, set()).add(attrs.get("content") or "")

    def handle_data(self, text):
        if self.stack:
            self.stack[-1][1].append(text)

    def handle_endtag(self, tag):
        if not self.stack or self.stack[-1][0] != tag:
            return
        _, parts, children = self.stack.pop()
        direct = " ".join(parts)
        # 父層只接受「一個文字標題 + 一個價格欄」，不合併多個商品卡。
        pieces = [text for text in [direct, *children] if text.strip()]
        if len(pieces) == 1:
            self.rows.append(pieces[0])
        elif len(pieces) == 2:
            title, amount = pieces
            if not _NT_PRICE_RE.search(title) and _NT_PRICE_RE.fullmatch(amount.strip()):
                self.rows.append(f"{title} {amount}")
        if self.stack:
            self.stack[-1][2].append(direct if not children else "\x00")


_AMOUNT = re.compile(r"(?:[0-9]+|[0-9]{1,3}(?:,[0-9]{3})+)(?:\.[0-9]{1,2})?")


def _to_price(text: str) -> Decimal | None:
    text = text.strip()
    if len(text) > 24 or not _AMOUNT.fullmatch(text):
        return None
    value = Decimal(text.replace(",", ""))
    return value if value > 0 else None


def _price_from_ld_json(html_text: str) -> Decimal | None:
    """從 JSON-LD 結構化資料抓 Product offers 的價格。"""
    prices: set[Decimal] = set()
    for block in _LD_JSON_RE.findall(html_text):
        try:
            data = json.loads(block)
        except json.JSONDecodeError:
            continue
        candidates = data if isinstance(data, list) else [data]
        for item in list(candidates):
            if isinstance(item, dict) and isinstance(item.get("@graph"), list):
                candidates.extend(item["@graph"])
        for item in candidates:
            if not isinstance(item, dict):
                continue
            if item.get("@type") != "Product":
                continue
            offers = item.get("offers")
            for offer in offers if isinstance(offers, list) else [offers]:
                if not isinstance(offer, dict):
                    continue
                if offer.get("priceCurrency", "TWD") != "TWD":
                    raise ValueError("非 TWD 商品")
                price = _to_price(str(offer.get("price") or offer.get("lowPrice") or ""))
                if price is not None:
                    prices.add(price)
    if len(prices) > 1:
        raise ValueError("商品結構化資料出現多個不同價格")
    return next(iter(prices), None)


# 比價頁最低價預設排除的商品狀態（福利品、二手、整新）；每個監控項可用 exclude_keywords 覆寫，設 [] 代表不排除。
DEFAULT_EXCLUDE_KEYWORDS = ("福利品", "二手", "整新")


def _excluded(text: str, exclude_keywords) -> bool:
    lowered = text.casefold()
    return any(word and word.casefold() in lowered for word in exclude_keywords)


def extract_price(html_text: str, mode: str = "product", keyword: str = "",
                  exclude_keywords=DEFAULT_EXCLUDE_KEYWORDS) -> Decimal | None:
    """有歧義時不猜價格；最低價模式要求相同報價區塊含指定型號。"""
    parser = _OfferParser()
    parser.feed(_NONVISIBLE.sub("", html_text))
    if mode == "lowest":
        if not keyword.strip():
            return None
        model = re.compile(r"(?<![A-Za-z0-9_])" + re.escape(keyword.strip())
                           + r"(?![A-Za-z0-9_-])", re.I)
        prices = []
        for row in parser.rows:
            if "\x00" in row or _NON_OFFER.search(row) or _excluded(row, exclude_keywords):
                continue
            amounts = list(_NT_PRICE_RE.finditer(row))
            if len(amounts) != 1 or not model.search(row[:amounts[0].start()]):
                continue
            price = _to_price(amounts[0][1])
            if price is not None:
                prices.append(price)
        if prices:
            return min(prices)
        # 飛比價格實頁：標題在 items_link 的 title 屬性、價格在
        # <span class="price" aria-label="NT$1,107">，不在同一可見區塊。
        # 以每個商品連結為界，配對標題含型號的下一筆價格。
        links = list(re.finditer(
            r'class="items_link"[^>]*?title="([^"]+)"', html_text))
        for index, link in enumerate(links):
            link_title = unescape(link.group(1))
            if not model.search(link_title) or _excluded(link_title, exclude_keywords):
                continue
            end = links[index + 1].start() if index + 1 < len(links) else len(html_text)
            segment = html_text[link.end():end]
            match = re.search(
                r'class="price[^"]*"[^>]*?aria-label="NT\$\s*([0-9][0-9,.]*)"',
                segment)
            if match:
                price = _to_price(match.group(1))
                if price is not None:
                    prices.append(price)
        return min(prices, default=None)
    meta = parser.meta
    currencies = set().union(*(meta.get(k, set()) for k in (
        "product:price:currency", "og:price:currency")))
    if currencies and {c.strip().upper() for c in currencies} != {"TWD"}:
        return None
    try:
        price = _price_from_ld_json(html_text)
    except ValueError:
        return None
    if price is not None:
        return price
    amounts = meta.get("product:price:amount", set()) | meta.get("og:price:amount", set())
    if amounts:
        return _to_price(next(iter(amounts))) if len(amounts) == 1 else None
    candidates = {
        price for block in _visible_blocks(html_text)
        if not _NON_OFFER.search(block) and not _FOREIGN.search(block)
        for amount in _LABELED_PRICE_RE.findall(block)
        if (price := _to_price(amount)) is not None
    }
    return next(iter(candidates)) if len(candidates) == 1 else None


def _state_price(value):
    if type(value) not in (int, float):
        return None
    return _to_price(str(value))


def _json_price(value):
    return int(value) if value == value.to_integral_value() else float(value)


class PriceState:
    """價格監控狀態（price_state.json）：每個商品的上次價格與上次通知價格。"""

    def __init__(self, path: str | Path = "price_state.json"):
        self.path = Path(path)
        self.data: dict[str, dict[str, Any]] = {}
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return
        except (OSError, ValueError):
            raise ValueError("price_state.json：無法讀取") from None
        if not isinstance(raw, dict):
            raise ValueError("price_state.json：根物件格式錯誤")
        if "version" in raw:
            if type(raw["version"]) is not int or raw["version"] != 1:
                raise ValueError("price_state.json：version 格式錯誤")
            raw = raw.get("items")
        if not isinstance(raw, dict):
            raise ValueError("price_state.json：items 格式錯誤")
        for url, item in raw.items():
            if not (url and isinstance(item, dict) and isinstance(item.get("name"), str)
                    and isinstance(item.get("checked_at"), str)
                    and _state_price(item.get("last_price")) is not None
                    and "last_alerted_price" in item
                    and (item["last_alerted_price"] is None
                         or _state_price(item["last_alerted_price"]) is not None)):
                raise ValueError("price_state.json：商品狀態欄位格式錯誤")
        self.data = raw

    def save(self) -> None:
        tmp_path = self.path.with_suffix(self.path.suffix + ".tmp")
        tmp_path.write_text(
            json.dumps({"version": 1, "items": self.data}, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )
        tmp_path.replace(self.path)


def _platform_name(url: str) -> str:
    lowered = url.lower()
    for domain, name in (
        ("feebee.com.tw", "飛比價格"),
        ("pchome.com.tw", "PChome"),
        ("momoshop.com.tw", "momo"),
        ("coupang.com", "酷澎"),
        ("shopee.tw", "蝦皮"),
    ):
        if domain in lowered:
            return name
    return "商品頁"


def check_price_watches(
    watches: list[dict[str, Any]],
    state: PriceState,
    fetch: Callable[..., str] = fetch_text,
    can_start: Callable[[], bool] = lambda: True,
    report: Callable[[str, str], None] = lambda url, status: None,
) -> list[Article]:
    """檢查所有價格監控項目，回傳需要通知的價格提醒（Article 格式）。

    通知規則：
    - 第一次看到價格：記錄基準；若已低於目標價，立刻通知。
    - 之後：降到目標價以下（且比上次通知價更低）通知；
      沒設目標價時，降價幅度達 min_drop_percent（預設 1%）通知。
    單一商品抓取失敗只印警告，不影響其他商品。
    """
    alerts: list[Article] = []
    now = datetime.now(_TAIPEI).strftime("%Y-%m-%d %H:%M")
    seen_urls: set[str] = set()
    for watch in watches:
        if not isinstance(watch, dict):
            continue
        name = str(watch.get("name") or watch.get("url") or "未命名商品")
        url = str(watch.get("url") or "").strip()
        if not url or url in seen_urls:
            continue
        seen_urls.add(url)
        if not can_start():
            report(url, "deferred")
            continue
        target = watch.get("target_price")
        if target is not None and (type(target) not in (int, float)
                                   or not 0 < target < math.inf):
            print("⚠️ target_price 無效，略過此商品。")
            continue
        target_price = Decimal(str(target)) if target is not None else None
        mode = str(watch.get("extract") or "product")
        try:
            min_drop = float(watch.get("min_drop_percent", 1))
            if not 0 <= min_drop <= 100 or mode not in {"product", "lowest"}:
                raise ValueError("無效的價格監控設定")
            html_text = fetch(url)
            price = extract_price(
                html_text, mode=mode, keyword=watch.get("keyword", ""),
                exclude_keywords=tuple(watch.get("exclude_keywords", DEFAULT_EXCLUDE_KEYWORDS)),
            )
        except Exception as exc:  # noqa: BLE001 - 單一商品失敗要隔離
            report(url, "failed")
            print(f"⚠️ 價格監控「{name}」抓取失敗：{type(exc).__name__}（已跳過）")
            continue
        if price is None:
            report(url, "failed")
            print(f"⚠️ 價格監控「{name}」抓不到價格（頁面可能改版或被擋），已跳過。")
            continue

        report(url, "ok")
        previous = state.data.get(url, {})
        previous_price = _state_price(previous.get("last_price"))
        last_alerted = _state_price(previous.get("last_alerted_price"))
        print(
            f"💰 {name}：NT${price:,}"
            + (f"（上次 NT${previous_price:,}）" if previous_price is not None else "（首次記錄）")
        )

        should_alert = False
        if target_price is not None:
            # 降到目標價以下，且比上次通知過的價格更低（避免每 15 分鐘重複吵）
            should_alert = price <= target_price and (
                last_alerted is None or price < last_alerted
            )
        elif previous_price is not None and 0 < price < previous_price:
            drop_percent = (previous_price - price) / previous_price * 100
            should_alert = drop_percent >= Decimal(str(min_drop))

        # 價格回到目標價以上就重置「上次通知價」，之後再降回同價才會再通知。
        reset_alerted = target_price is not None and price > target_price
        state.data[url] = {
            "name": name,
            "last_price": _json_price(price),
            "last_alerted_price": (
                _json_price(price) if should_alert
                else None if reset_alerted
                else previous.get("last_alerted_price")
            ),
            "checked_at": now,
        }
        if should_alert:
            alerts.append(
                Article(
                    title=f"{name} 現在 NT${price:,}",
                    url=url,
                    source=_platform_name(url),
                    published_at=now,
                    category="[價格提醒]",
                    require_info_or_hot=False,
                    tier="urgent",
                    price_info={
                        "price": price,
                        "target_price": target_price,
                        "previous_price": previous_price
                        if previous_price is not None
                        else None,
                    },
                )
            )
    return alerts
