"""從 PTT 內文抽出「優惠連結」（活動頁／領券頁／商品頁），放進通知裡直接點。

規則：
- 只收 http(s) 連結；圖片（imgur 等圖床、.jpg/.png…）、PTT 站內連結一律略過；
- 簽名檔與引言行由呼叫端先排除（見 ptt.parse_post_links_text）；
- 縮網址保留，但標示「縮網址」（看不出真正目的地）；
- 同一篇最多 3 個，優先順序：活動／領券頁 > 商品頁 > 其他（同級依出現順序）；
- 內文沒有可用連結就回傳空清單，絕不產生搜尋連結或假連結充數。
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from urllib.parse import parse_qsl, unquote, urlsplit

MAX_LINKS = 3
MAX_URL_LENGTH = 500  # 太長的網址放不進 Discord 欄位（1024 字），直接略過

# 網址只含 ASCII 可見字元；遇到中文標點或空白就結束
# 注意：不能對整個樣式開 IGNORECASE，否則字元範圍 \u0080 以上會把長 s（ſ）等折疊成 s，網址會在 s 處被截斷
_URL_RE = re.compile("(?i:https?)://[^\\s<>\"'\\u0080-\\U0010ffff]+")

_IMAGE_HOSTS = ("imgur.com", "imgur.io", "i.ibb.co", "postimg.cc", "pbs.twimg.com", "images.plurk.com",
                "pic.pimg.tw", "truth.bahamut.com.tw", "i.redd.it")
_IMAGE_EXTENSIONS = (".jpg", ".jpeg", ".png", ".gif", ".gifv", ".webp", ".bmp", ".svg", ".heic")

# 注意：ppt.cc 是常見的縮網址服務，不是 PTT 站內；PTT 站內只有 ptt.cc 與其子網域
_SHORTENER_HOSTS = ("bit.ly", "tinyurl.com", "reurl.cc", "pse.is", "lihi.cc", "lihi1.com", "lihi2.com",
                    "lihi3.com", "ppt.cc", "t.co", "is.gd", "cutt.ly", "rb.gy", "tiny.cc", "shorturl.at",
                    "shp.ee", "momo.dm", "s.pse.is", "lnkd.in", "ow.ly")

_ACTIVITY_TOKENS = {"coupon", "coupons", "promo", "promotion", "promotions", "campaign", "campaigns", "event",
                    "events", "activity", "activities", "voucher", "vouchers", "festival", "landing", "benefit",
                    "lottery", "sale", "deal", "deals", "gift", "edm"}
_ACTIVITY_PATH_WORDS = ("優惠", "活動", "領券", "折價", "抽獎", "檔期")
_PRODUCT_TOKENS = {"product", "products", "goods", "item", "items", "prod", "sku", "goodsdetail", "itemdetail"}
_PRODUCT_QUERY_KEYS = {"i_code", "goods_code", "item_id", "itemid", "product_id", "productid", "sku", "pid"}
# 平台商品頁的明確格式：momo、蝦皮、酷澎、PChome
_STRONG_PRODUCT = re.compile(
    r"(momoshop\.com\.tw/goods/goodsdetail|shopee\.tw/.*-i\.\d+\.\d+|shopee\.tw/product/\d+/\d+"
    r"|coupang\.com/vp/products/|24h\.pchome\.com\.tw/prod/)", re.IGNORECASE)
_ACTIVITY_CONTEXT = re.compile(r"領券|領取|優惠券|折價券|折扣碼|優惠碼|序號|活動|報名|登錄|抽獎|現折")
_PRODUCT_CONTEXT = re.compile(r"商品|購買|下單|賣場")

KIND_RANK = {"activity": 0, "product": 1, "other": 2}
KIND_LABEL = {"activity": "活動／領券", "product": "商品", "other": "其他"}
KIND_EMOJI = {"activity": "🎟️", "product": "🛒", "other": "🔗"}


@dataclass(frozen=True)
class DealLink:
    url: str
    kind: str  # activity／product／other
    host: str
    shortened: bool = False

    @property
    def label(self) -> str:
        """顯示用標籤；縮網址會明確標出。"""
        return KIND_LABEL[self.kind] + "（縮網址）" if self.shortened else KIND_LABEL[self.kind]


def _host_matches(host: str, domains: tuple[str, ...]) -> bool:
    return any(host == d or host.endswith("." + d) for d in domains)


def _clean(raw: str) -> str:
    """去掉網址尾端夾帶的標點與不成對的右括號。"""
    url = raw
    while True:
        trimmed = url.rstrip(".,;:!?'\"")
        if trimmed.endswith((")", "]", "}")):
            pair = {")": "(", "]": "[", "}": "{"}[trimmed[-1]]
            if trimmed.count(pair) < trimmed.count(trimmed[-1]):
                trimmed = trimmed[:-1]
        if trimmed == url:
            return url
        url = trimmed


def _tokens(text: str) -> set[str]:
    return {t for t in re.split(r"[^a-z0-9]+", text.lower()) if t}


def _classify(url: str, host: str, path: str, query: str, line: str, shortened: bool) -> str:
    path_text = path + " " + unquote(path)
    if not shortened:
        if _STRONG_PRODUCT.search((host + path).lower()):
            return "product"
        # 只看網域與路徑；utm_campaign 之類的追蹤參數不能拿來判斷
        if _tokens(host + path) & _ACTIVITY_TOKENS or any(w in path_text for w in _ACTIVITY_PATH_WORDS):
            return "activity"
        keys = {k.lower() for k, _ in parse_qsl(query)}
        if _tokens(host + path) & _PRODUCT_TOKENS or keys & _PRODUCT_QUERY_KEYS:
            return "product"
    context = line.replace(url, " ")
    if _ACTIVITY_CONTEXT.search(context):
        return "activity"
    if _PRODUCT_CONTEXT.search(context):
        return "product"
    return "other"


def extract_deal_links(text: str, limit: int = MAX_LINKS) -> list[DealLink]:
    """回傳依優先順序排好的優惠連結（最多 limit 個）；沒有可用連結回傳空清單。"""
    found: list[tuple[int, int, DealLink]] = []
    seen: set[str] = set()
    order = 0
    for line in (text or "").splitlines():
        for match in _URL_RE.finditer(line):
            url = _clean(match.group(0))
            if len(url) > MAX_URL_LENGTH:
                continue
            try:
                parts = urlsplit(url)
                host = (parts.hostname or "").lower().removeprefix("www.")
            except ValueError:
                continue
            if parts.scheme not in ("http", "https") or "." not in host:
                continue
            if host == "ptt.cc" or host.endswith(".ptt.cc"):  # PTT 站內（含貼文自己的連結）
                continue
            if _host_matches(host, _IMAGE_HOSTS) or parts.path.lower().endswith(_IMAGE_EXTENSIONS):
                continue
            key = host + parts.path.rstrip("/") + ("?" + parts.query if parts.query else "")
            if key in seen:
                continue
            seen.add(key)
            shortened = _host_matches(host, _SHORTENER_HOSTS)
            kind = _classify(url, host, parts.path, parts.query, line, shortened)
            found.append((KIND_RANK[kind], order, DealLink(url, kind, host, shortened)))
            order += 1
    found.sort(key=lambda item: (item[0], item[1]))
    return [link for _, _, link in found[:limit]]


def format_links_plain(links: list[DealLink]) -> list[str]:
    """純文字版：「🎁 優惠連結：」標題加每個連結一行（網址直接顯示）。"""
    if not links:
        return []
    return ["🎁 優惠連結："] + [f"• {link.label}：{link.url}" for link in links]


def format_links_markdown(links: list[DealLink], limit: int = 1024) -> str:
    """Discord embed 欄位用（遮罩連結，顯示類型與網域）；超過欄位長度時先捨棄優先序低的。"""
    lines: list[str] = []
    for link in links:
        safe = link.url.replace("(", "%28").replace(")", "%29")
        line = f"{KIND_EMOJI[link.kind]} [{link.label}｜{link.host}]({safe})"
        if len("\n".join(lines + [line])) > limit:
            break
        lines.append(line)
    return "\n".join(lines)
