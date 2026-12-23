"""讀取 config.json 設定檔。

所有「之後想自己調整」的東西都放在 config.json：
黑名單關鍵字、VIP 關鍵字、RSS 清單、推文數門檻等，不用改程式碼。
"""

from __future__ import annotations

import json
import re
from urllib.parse import urlsplit
from pathlib import Path
from typing import Any

DEFAULT_CONFIG: dict[str, Any] = {
    # PTT 要監控的看板清單（每個看板各自抓、各自建立基準）
    "ptt_boards": [
        "Lifeismoney",
        "creditcard",
        "e-shopping",
        "CVS",
        "hypermall",
        "MobilePay",
    ],
    # 舊版單一看板設定（ptt_boards 沒設時才用這個）
    "ptt_board": "Lifeismoney",
    # 每個看板抓幾頁（1 頁約 20 篇，每 15 分鐘跑一次通常夠用）
    "ptt_pages": 1,
    # 推文數「大於」這個數字才算熱門（預設 >20）
    "push_threshold": 20,
    # 標題含這些標籤就通知（不管推文數多少）
    "info_tags": ["[情報]"],
    # 標題含這些關鍵字一律略過（優先權最高，連 VIP 也擋）
    "blacklist_keywords": ["地區限定", "請益", "討論"],
    # 標題含這些關鍵字，通知標題會加重點優惠標記
    "vip_keywords": ["foodpanda", "星巴克", "Bug價", "免費", "0元"],
    # 已推播紀錄只保留最近幾筆
    "history_limit": 500,
    "max_article_age_days": 7,
    # RSS 來源清單，格式見 README；預設不預塞未驗證的 feed
    "rss_feeds": [],
    # 商品價格監控清單，格式見 README（price_watch.py）
    "price_watches": [],
    "run_budget_seconds": 180,
    "fetch_budget_seconds": 120,
    "max_notifications": 50,
    # 逐板設定抓取頁數（沒列到的看板用 ptt_pages）；先看 log 的「第一頁最舊文章年齡」再調整
    "ptt_pages_by_board": {},
    # 熱門（推文數）路徑不推的標籤；閒聊、問答類即使很多推也不推
    "hot_tag_denylist": ["[閒聊]", "[問題]", "[請益]", "[討論]"],
    # 命中就放寬推文數門檻、並升為即時（urgent）通知
    "watch_keywords": ["札幌", "首爾", "虎航", "樂桃", "真航空", "酷航"],
    # Google News 等 RSS 的媒體黑名單（比對 <source> 名稱，子字串、不分大小寫）；預設空
    "media_blacklist": [],
    # 有設 noise_filter 的 RSS 來源，標題需含任一促銷詞（每個 feed 可用 promo_keywords 覆寫）
    "rss_promo_keywords": ["促銷", "優惠", "特價", "折扣", "買一送一", "限時", "開賣", "元起", "0元", "免費", "早鳥", "快閃"],
    # 即時分級：推文數達此值的 [情報]／熱門文升為 urgent
    "urgent_push_threshold": 50,
    # 每日彙總：把「接近門檻」的 PTT 文章存起來，每天固定時間彙整一則
    "daily_digest_enabled": True,
    "digest_hour": 21,
    "digest_min_push": 10,
    "digest_max_items": 15,
    # 同標題（去 [標籤]、Fw:/Re:、全半形）在這幾天內只推一次；0 = 關閉跨輪標題去重
    "title_dedupe_days": 3,
    # 通過篩選後抓 PTT 內文，取摘要並解析明確的截止日（只擋明確已過期者）
    "fetch_post_body": True,
    # 主題分類關鍵字；空 = 使用內建預設
    "topic_keywords": {},
}


def load_config(path: str | Path = "config.json") -> dict[str, Any]:
    """不存在時用預設值；存在但無法讀取時停止。"""
    config = dict(DEFAULT_CONFIG)
    try:
        raw = json.loads(Path(path).read_text(encoding="utf-8"))
    except FileNotFoundError:
        print("找不到設定檔，使用預設設定。")
        return config
    except (OSError, ValueError):
        raise ValueError("config.json：無法讀取或不是合法 JSON") from None
    if not isinstance(raw, dict):
        raise ValueError("config.json：預期物件")
    if "ptt_board" in raw and "ptt_boards" not in raw:
        config.pop("ptt_boards", None)
    config.update({k: v for k, v in raw.items() if k in DEFAULT_CONFIG})
    validate_config(config)
    return config


def validate_config(config):
    def require(ok, field):
        if not ok:
            raise ValueError(field)

    def url_ok(value):
        if not isinstance(value, str):
            return False
        try:
            parts = urlsplit(value.strip())
            return (parts.scheme in {"http", "https"} and bool(parts.hostname)
                    and parts.username is None and parts.port in {None, 80, 443})
        except ValueError:
            return False

    for key, lo, hi in [("ptt_pages", 1, None), ("push_threshold", None, None),
                        ("history_limit", 1, 500), ("max_article_age_days", 0, None), ("run_budget_seconds", 1, 210),
                        ("fetch_budget_seconds", 1, 209),
                        ("max_notifications", 1, None), ("urgent_push_threshold", 1, None),
                        ("digest_hour", 0, 23), ("digest_min_push", 0, None),
                        ("digest_max_items", 1, 50), ("title_dedupe_days", 0, 30)]:
        value = config[key]
        require(type(value) is int and (lo is None or value >= lo)
                and (hi is None or value <= hi), key)
    require(isinstance(config["ptt_board"], str) and
            bool(re.fullmatch(r"[A-Za-z0-9_-]+", config["ptt_board"])), "ptt_board")
    for key in ("daily_digest_enabled", "fetch_post_body"):
        require(type(config[key]) is bool, key)
    pages_by_board = config["ptt_pages_by_board"]
    require(isinstance(pages_by_board, dict), "ptt_pages_by_board")
    for board, pages in pages_by_board.items():
        require(bool(re.fullmatch(r"[A-Za-z0-9_-]+", str(board))), f"ptt_pages_by_board.{board}")
        require(type(pages) is int and 1 <= pages <= 5, f"ptt_pages_by_board.{board}")
    topics = config["topic_keywords"]
    require(isinstance(topics, dict), "topic_keywords")
    for topic, words in topics.items():
        require(isinstance(topic, str) and topic.strip() and isinstance(words, list)
                and all(isinstance(w, str) and w.strip() for w in words), f"topic_keywords.{topic}")
    for key in ("ptt_boards", "info_tags", "blacklist_keywords", "vip_keywords",
                "hot_tag_denylist", "watch_keywords", "media_blacklist", "rss_promo_keywords"):
        if key not in config:
            continue
        require(isinstance(config[key], list), key)
        for i, value in enumerate(config[key]):
            require(isinstance(value, str) and bool(value.strip()) and
                    (key != "ptt_boards" or bool(re.fullmatch(r"[A-Za-z0-9_-]+", value))),
                    f"{key}[{i}]")
    def url_identity(value):
        parts = urlsplit(value.strip())
        default_port = 80 if parts.scheme == "http" else 443
        port = parts.port if parts.port != default_port else None
        return (parts.scheme, parts.hostname.lower(), port,
                parts.path.rstrip("/"), parts.query)

    for key in ("rss_feeds", "price_watches"):
        require(isinstance(config[key], list), key)
        seen_urls = set()
        for i, item in enumerate(config[key]):
            field = f"{key}[{i}]"
            shorthand = key == "rss_feeds" and isinstance(item, str)
            require(shorthand or isinstance(item, dict), field)
            url = item if shorthand else item.get("url")
            require(url_ok(url), field + ".url")
            identity = url_identity(url)
            require(identity not in seen_urls, field + ".url")
            seen_urls.add(identity)
            if shorthand:
                continue
            require("name" not in item or isinstance(item["name"], str), field + ".name")
            if key == "rss_feeds":
                require(type(item.get("require_info_or_hot", False)) is bool,
                        field + ".require_info_or_hot")
                for list_key in ("route_keywords", "promo_keywords"):
                    if list_key in item:
                        values = item[list_key]
                        require(isinstance(values, list) and all(
                            isinstance(v, str) and v.strip() for v in values), f"{field}.{list_key}")
                if "when" in item:
                    require(isinstance(item["when"], str) and
                            bool(re.fullmatch(r"[1-9][0-9]{0,2}[hdmy]", item["when"])), field + ".when")
                require(type(item.get("noise_filter", False)) is bool, field + ".noise_filter")
                if "max_article_age_days" in item:
                    days = item["max_article_age_days"]
                    require(type(days) is int and days >= 0, field + ".max_article_age_days")
                continue
            if "exclude_keywords" in item:
                values = item["exclude_keywords"]
                require(isinstance(values, list) and all(
                    isinstance(v, str) and v.strip() for v in values), field + ".exclude_keywords")
            keyword = item.get("keyword")
            require(isinstance(keyword, str) and bool(keyword.strip()), field + ".keyword")
            require(item.get("extract", "product") in ("product", "lowest"), field + ".extract")
            for k, low, high in [("target_price", 0, float("inf")), ("min_drop_percent", 0, 100)]:
                if k in item:
                    v = item[k]
                    require(type(v) in (int, float) and low <= v <= high and
                            (k != "target_price" or 0 < v < high), field + "." + k)


def normalize_rss_feeds(raw_feeds: Any) -> list[dict[str, Any]]:
    """把 config 裡的 RSS 清單統一成 dict 格式。

    支援兩種寫法：
    1. 簡寫字串："https://example.com/feed.xml"
    2. 完整物件：{"name": "某某優惠部落格", "url": "https://...",
                  "require_info_or_hot": false}
    """
    feeds: list[dict[str, Any]] = []
    if not isinstance(raw_feeds, list):
        return feeds
    for item in raw_feeds:
        if isinstance(item, str) and item.strip():
            feeds.append(
                {"name": item.strip(), "url": item.strip(), "require_info_or_hot": False}
            )
        elif isinstance(item, dict) and str(item.get("url", "")).strip():
            url = str(item["url"]).strip()
            feeds.append(
                {
                    "name": str(item.get("name") or url),
                    "url": url,
                    "require_info_or_hot": bool(item.get("require_info_or_hot", False)),
                    **{k: item[k] for k in ("max_article_age_days", "route_keywords",
                                            "promo_keywords", "when", "noise_filter")
                       if k in item},
                }
            )
    return feeds


def normalize_ptt_boards(config: dict[str, Any]) -> list[str]:
    """取得要監控的 PTT 看板清單（去重、保留順序）。

    優先用 ptt_boards（清單）；沒設或空清單時退回舊版 ptt_board（單一字串）。
    """
    boards: list[str] = []
    raw = config.get("ptt_boards")
    if isinstance(raw, list):
        boards = [str(b).strip() for b in raw if str(b).strip()]
    if not isinstance(raw, list):
        single = str(config.get("ptt_board") or "").strip()
        if single:
            boards = [single]
    seen: set[str] = set()
    unique: list[str] = []
    for board in boards:
        if board not in seen:
            seen.add(board)
            unique.append(board)
    return unique
