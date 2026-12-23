"""主題分類（超商、信用卡、行動支付、網購、機票…）：純關鍵字規則，不用 AI。"""

from __future__ import annotations

from typing import Any

from .models import Article

DEFAULT_TOPIC_KEYWORDS: dict[str, list[str]] = {
    "機票": ["機票", "航空", "航班", "廉航", "虎航", "樂桃", "酷航", "真航空", "札幌", "首爾", "星宇", "華航", "長榮"],
    "超商": ["7-11", "7-ELEVEN", "全家", "萊爾富", "OK超商", "超商", "統一超商"],
    "行動支付": ["LINE Pay", "街口", "悠遊付", "全支付", "Pi拍錢包", "icash Pay", "Apple Pay", "行動支付", "台灣Pay"],
    "信用卡": ["信用卡", "刷卡", "現金回饋", "聯名卡", "紅利"],
    "網購": ["蝦皮", "momo", "PChome", "酷澎", "Coupang", "網購", "折扣碼", "優惠碼"],
    "餐飲": ["foodpanda", "Uber Eats", "麥當勞", "肯德基", "星巴克", "咖啡", "飲料"],
}

# 沒有關鍵字命中時，用看板當備援（看板名取自來源名稱，例如「PTT CVS 超商板」）。
BOARD_TOPICS = {
    "CVS": "超商", "creditcard": "信用卡", "MobilePay": "行動支付",
    "e-shopping": "網購", "hypermall": "量販",
}


def classify_topic(article: Article, config: dict[str, Any]) -> str:
    title = article.title.casefold()
    mapping = config.get("topic_keywords") or DEFAULT_TOPIC_KEYWORDS
    for topic, keywords in mapping.items():
        if any(keyword.casefold() in title for keyword in keywords):
            return topic
    for board, topic in BOARD_TOPICS.items():
        if f"PTT {board} " in f"{article.source} " or article.source == f"PTT {board}":
            return topic
    return ""
