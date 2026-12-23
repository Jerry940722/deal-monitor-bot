"""所有資料來源共用的文章資料結構。"""

from __future__ import annotations

import re
from datetime import date, datetime
from dataclasses import dataclass, field
from typing import Any

_CATEGORY_RE = re.compile(r"^\s*\[([^\]]+)\]")


def extract_category(title: str) -> str:
    """從標題開頭抓分類標籤，例如「[情報] 星巴克買一送一」→「[情報]」。"""
    match = _CATEGORY_RE.match(title or "")
    if match:
        return f"[{match.group(1).strip()}]"
    return ""


@dataclass
class Article:
    """一篇文章（不管來自 PTT 還是 RSS，都統一成這個格式）。"""

    title: str
    url: str
    source: str  # 來源平台名稱，例如「PTT Lifeismoney 省錢板」
    published_at: str = ""  # 已格式化好的發布時間字串，抓不到就留空
    category: str = ""  # 分類標籤，例如 [情報]；留空時自動從標題抓
    push_count: int | None = None  # PTT 推文數；RSS 沒有推文數，用 None
    description: str = ""  # 內文摘要（RSS 有提供時），供未來 AI 摘要使用
    # True：必須符合「[情報] 或推文數超過門檻」才通知（PTT 預設）。
    # False：只要沒命中黑名單就通知（RSS 預設，因為部落格文章沒有推文數）。
    require_info_or_hot: bool = True
    # 價格提醒專用：{"price": 現價, "target_price": 目標價, "previous_price": 上次價格}
    price_info: dict[str, Any] | None = field(default=None)

    published_time: datetime | None = None  # 含時區的原始發布時間，與通知顯示字串分開。
    # 以下欄位由來源或篩選流程填入，預設值讓舊程式與測試不受影響。
    publisher: str = ""  # RSS 的媒體名稱（Google News 的 <source>）
    route_keywords: tuple[str, ...] = ()  # RSS 雜訊過濾：標題需含其中任一個
    promo_keywords: tuple[str, ...] = ()  # RSS 雜訊過濾：標題需含其中任一個
    reasons: list[str] = field(default_factory=list)  # 推播理由
    tier: str = "normal"  # urgent / normal / digest
    topic: str = ""  # 超商、信用卡、行動支付、網購、機票…
    deadline: date | None = None  # 內文或標題明確寫出的截止日
    excerpt: str = ""  # PTT 內文前幾行
    deal_links: list[Any] = field(default_factory=list)  # 內文抽出的優惠連結（links.DealLink，最多 3 個）
    # RSS 路線同義詞（例如札幌 → 北海道）：標題需同時含「同義詞」與「情境詞」（機票、航班…）才算命中
    route_synonyms: tuple[str, ...] = ()
    synonym_context: tuple[str, ...] = ()

    @property
    def tag(self) -> str:
        """通知訊息裡顯示的分類標籤。"""
        return self.category or extract_category(self.title) or "[優惠情報]"
