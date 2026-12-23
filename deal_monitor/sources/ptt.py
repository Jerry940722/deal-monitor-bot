"""PTT 網頁版來源（預設 Lifeismoney 省錢板）。

PTT 網頁版有年齡確認頁，帶上 Cookie「over18=1」即可直接看列表。
列表頁每篇文章是一個 <div class="r-ent">，裡面有推文數（nrec）、
標題連結（title）、日期（date）。已刪除的文章沒有連結，會自動跳過。
"""

from __future__ import annotations

import re
from datetime import date, datetime
from zoneinfo import ZoneInfo
from html.parser import HTMLParser
from urllib.error import HTTPError
from typing import Callable
from urllib.parse import urljoin

from ..article_age import TAIPEI, parse_article_time
from ..http_client import fetch_text
from ..models import Article, extract_category

PTT_BASE = "https://www.ptt.cc"

# 常見優惠相關看板的中文名稱（通知訊息顯示用；沒列到的看板就顯示英文名）
BOARD_NAMES = {
    "Lifeismoney": "省錢板",
    "creditcard": "信用卡板",
    "e-shopping": "網購板",
    "CVS": "超商板",
    "hypermall": "量販板",
    "MobilePay": "行動支付板",
    "e-coupon": "優惠券板",
    "Starbucks": "星巴克板",
    "fastfood": "速食板",
    "Food": "美食板",
    "PC_Shopping": "電蝦板",
    "MobileComm": "通訊板",
    "Bank_Service": "銀行服務板",
}


def board_source_name(board: str) -> str:
    """看板代號轉通知顯示名稱，例如 Lifeismoney →「PTT Lifeismoney 省錢板」。"""
    chinese = BOARD_NAMES.get(board, "")
    return f"PTT {board} {chinese}".strip()


def parse_push_count(text: str) -> int:
    """解析 PTT 推文數顯示：

    - 空白 → 0
    - 數字 → 該數字
    - 「爆」→ 推文超過 99，以 100 計（一定大於熱門門檻）
    - 「X1」~「X9」「XX」→ 噓文多於推文，以負數計
    """
    value = (text or "").strip()
    if not value:
        return 0
    if value == "爆":
        return 100
    if value[0] in ("X", "x"):
        rest = value[1:]
        if rest in tuple("123456789"):
            return -int(rest)
        return -10 if value.upper() == "XX" else 0
    try:
        return int(value)
    except ValueError:
        return 0


def format_ptt_date(text: str, today: date | None = None) -> str:
    """PTT 列表只有「MM/DD」，補上年份轉成 YYYY-MM-DD。

    跨年時（例如 1 月看到 12 月的文章）自動算成去年。
    """
    value = (text or "").strip()
    today = today or datetime.now(ZoneInfo("Asia/Taipei")).date()
    try:
        month, day = map(int, value.split("/"))
        date(2000, month, day)
    except ValueError:
        return value
    for year in range(today.year, max(0, today.year - 8), -1):
        try:
            candidate = date(year, month, day)
        except ValueError:
            continue
        if candidate <= today:
            return candidate.isoformat()
    return value


class _PttListParser(HTMLParser):
    """解析 PTT 看板列表頁，抓每篇文章的標題、連結、推文數、日期。"""

    _TRACKED_TAGS = {"div", "a", "span"}

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.entries: list[dict[str, str]] = []
        self.prev_page_href: str = ""
        self._stack: list[tuple[str, set[str]]] = []
        self._entry: dict[str, str] | None = None
        self._entry_depth = 0
        self._link: dict[str, object] | None = None

    def _inside(self, class_name: str) -> bool:
        return any(class_name in classes for _, classes in self._stack)

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag not in self._TRACKED_TAGS:
            return
        attr = dict(attrs)
        classes = set((attr.get("class") or "").split())
        self._stack.append((tag, classes))
        if tag == "div" and "r-ent" in classes and self._entry is None:
            self._entry = {"title": "", "href": "", "nrec": "", "date": ""}
            self._entry_depth = len(self._stack)
        elif tag == "a":
            self._link = {
                "href": attr.get("href") or "",
                "text": "",
                "in_title": self._entry is not None and self._inside("title"),
            }

    def handle_data(self, data: str) -> None:
        if self._link is not None:
            self._link["text"] = str(self._link["text"]) + data
        if self._entry is None:
            return
        if self._inside("nrec"):
            self._entry["nrec"] += data
        elif self._inside("title"):
            self._entry["title"] += data
        elif self._inside("date"):
            self._entry["date"] += data

    def handle_endtag(self, tag: str) -> None:
        if tag not in self._TRACKED_TAGS:
            return
        if tag == "a" and self._link is not None:
            link_text = str(self._link["text"]).strip()
            if self._link["in_title"] and self._entry is not None:
                self._entry["href"] = str(self._link["href"])
            elif link_text.endswith("上頁") and self._link["href"]:  # 實頁文字為「‹ 上頁」
                self.prev_page_href = str(self._link["href"])
            self._link = None
        # 離開 r-ent 區塊時收尾一篇文章
        if (
            tag == "div"
            and self._entry is not None
            and len(self._stack) == self._entry_depth
        ):
            self.entries.append(self._entry)
            self._entry = None
        # 從堆疊移除對應的標籤（容忍 HTML 不完全對稱）
        for index in range(len(self._stack) - 1, -1, -1):
            if self._stack[index][0] == tag:
                del self._stack[index:]
                break


def parse_ptt_html(
    html_text: str,
    board: str = "Lifeismoney",
    base_url: str = PTT_BASE,
    today: date | None = None,
) -> tuple[list[Article], str]:
    """解析一頁 PTT 列表，回傳（文章清單, 上一頁網址或空字串）。"""
    parser = _PttListParser()
    parser.feed(html_text)
    if not parser.entries and not parser.prev_page_href:
        raise ValueError("回應不是可辨認的 PTT 看板列表")
    source_name = board_source_name(board)
    articles: list[Article] = []
    for entry in parser.entries:
        title = " ".join(entry["title"].split())
        href = entry["href"].strip()
        if not title or not href:
            continue  # 已刪除的文章沒有連結，跳過
        published = format_ptt_date(entry["date"], today=today)
        published_time = parse_article_time(published)
        # 文章檔名提供秒級時間與年份，列表月日可用來交叉確認。
        stamp = re.search(r"/M\.([0-9]{1,12})\.A\.", href)
        if stamp:
            try:
                timestamp = datetime.fromtimestamp(int(stamp[1]), TAIPEI)
                month, day = map(int, entry["date"].split("/"))
                if (timestamp.month, timestamp.day) == (month, day):
                    published_time = timestamp
                    published = timestamp.date().isoformat()
            except (ValueError, OverflowError, OSError):
                pass
        articles.append(
            Article(
                title=title,
                url=urljoin(base_url, href),
                source=source_name,
                published_at=published,
                published_time=published_time,
                category=extract_category(title),
                push_count=parse_push_count(entry["nrec"]),
                require_info_or_hot=True,
            )
        )
    prev_url = urljoin(base_url, parser.prev_page_href) if parser.prev_page_href else ""
    if prev_url and not prev_url.startswith(f"{PTT_BASE}/bbs/{board}/"):
        raise ValueError("PTT 分頁連結超出看板範圍")
    return articles, prev_url


class PttResult(list):
    """文章清單；附帶第一頁最舊文章的時間，供 log 評估該不該多抓幾頁。"""

    first_page_oldest: datetime | None = None
    first_page_count: int = 0


def _oldest_of_first_page(page_articles: list[Article]) -> datetime | None:
    """第一頁最舊的一般文章時間（置底公告不算；PTT 列表由舊到新，取最小值）。"""
    times = [a.published_time for a in page_articles
             if a.published_time is not None and a.category != "[公告]"]
    return min(times) if times else None


class PartialPttSnapshot(RuntimeError):
    """首頁成功，但後續頁面未能完整取得。"""

    def __init__(self, articles):
        super().__init__("PTT 翻頁失敗")
        self.articles = articles


def fetch_ptt_articles(
    board: str = "Lifeismoney",
    pages: int = 1,
    fetch: Callable[..., str] = fetch_text,
) -> PttResult:
    """抓取 PTT 看板最新文章（可抓多頁，自動去重）。"""
    url = f"{PTT_BASE}/bbs/{board}/index.html"
    headers = {"Cookie": "over18=1"}  # 跳過年齡確認頁
    articles = PttResult()
    seen_urls: set[str] = set()
    today = datetime.now(ZoneInfo("Asia/Taipei")).date()
    first_page = []
    seen_pages = set()
    for page in range(max(1, int(pages))):
        try:
            if url in seen_pages:
                raise ValueError("重複的 PTT 分頁")
            seen_pages.add(url)
            html_text = fetch(url, headers=headers)
            page_articles, prev_url = parse_ptt_html(html_text, board=board, today=today)
        except Exception as exc:
            if page:
                raise PartialPttSnapshot(first_page) from exc
            if isinstance(exc, HTTPError) and exc.code == 403:
                raise RuntimeError("PTT 拒絕連線（HTTP 403）") from exc
            raise
        if not page:
            first_page = page_articles
            articles.first_page_oldest = _oldest_of_first_page(page_articles)
            articles.first_page_count = len(page_articles)
        for article in page_articles:
            if article.url not in seen_urls:
                seen_urls.add(article.url)
                articles.append(article)
        if not prev_url:
            break
        url = prev_url
    return articles


class _PostBodyParser(HTMLParser):
    """取出 PTT 文章頁的內文：略過標題列、推文與發信站資訊。"""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.parts: list[str] = []
        self._depth = 0  # 目前在 main-content 內的 div 深度（0 = 不在內文）
        self._skip: list[int] = []  # 要略過的區塊（metaline、push）的起始深度
        self._done = False

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        classes = set((dict(attrs).get("class") or "").split())
        element_id = dict(attrs).get("id")
        if tag == "div":
            if element_id == "main-content" and not self._depth:
                self._depth = 1
                return
            if self._depth:
                self._depth += 1
                if classes & {"push", "article-metaline", "article-metaline-right", "richcontent"}:
                    self._skip.append(self._depth)
        elif tag == "span" and self._depth and "f2" in classes:
            self._skip.append(-1)  # 發信站／文章網址那行
        elif tag == "br" and self._depth and not self._skip and not self._done:
            self.parts.append("\n")

    def handle_endtag(self, tag: str) -> None:
        if tag == "div" and self._depth:
            if self._skip and self._skip[-1] == self._depth:
                self._skip.pop()
            self._depth -= 1
        elif tag == "span" and self._skip and self._skip[-1] == -1:
            self._skip.pop()

    def handle_data(self, data: str) -> None:
        if not self._depth or self._done:
            return
        if "※ 發信站" in data:
            self._done = True
            return
        if self._skip:
            return
        self.parts.append(data)


def _post_lines(html_text: str) -> list[str]:
    parser = _PostBodyParser()
    parser.feed(html_text)
    text = "".join(parser.parts).replace("\r", "")
    return [" ".join(line.split()) for line in text.split("\n")]


def parse_post_body(html_text: str, max_chars: int = 3000) -> str:
    """回傳 PTT 文章內文純文字（最多 max_chars）；解析不到就回傳空字串。"""
    lines = _post_lines(html_text)
    # 簽名檔分隔線「--」不是內容
    return "\n".join(line for line in lines if line and line != "--")[:max_chars]


def parse_post_links_text(html_text: str, max_chars: int = 8000) -> str:
    """供抽優惠連結用的內文：只取第一條「--」（簽名檔分隔線）之前，並略過「: 」開頭的引言行。"""
    kept: list[str] = []
    for line in _post_lines(html_text):
        if line == "--":
            break
        if line and not line.startswith((": ", "※ 引述")):
            kept.append(line)
    return "\n".join(kept)[:max_chars]


def make_excerpt(body: str, max_chars: int = 200) -> str:
    """內文前幾行當摘要；網址一律不放進摘要（優惠連結另外顯示，避免圖片與簽名檔連結混進來）。"""
    kept: list[str] = []
    for line in body.splitlines():
        line = " ".join(re.sub(r"https?://[^\s\u0080-\U0010ffff]+", "", line).split())
        if not line:
            continue
        kept.append(line)
        if len(" ".join(kept)) >= max_chars:
            break
    text = " ".join(kept)
    return text if len(text) <= max_chars else text[: max_chars - 1] + "…"
