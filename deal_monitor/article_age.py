"""文章時效與同輪標題比對；不改通知顯示文字。"""

from datetime import datetime, timedelta
from email.utils import parsedate_to_datetime
from unicodedata import normalize
from zoneinfo import ZoneInfo

TAIPEI = ZoneInfo("Asia/Taipei")


def parse_article_time(text: str) -> datetime | None:
    """接受 ISO 8601、RFC 822；缺時區時採台北時間。"""
    value = text.strip()
    if not value:
        return None
    try:
        try:
            parsed = datetime.fromisoformat(value[:-1] + "+00:00" if value.endswith("Z") else value)
        except ValueError:
            parsed = parsedate_to_datetime(value)
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=TAIPEI)
        return parsed.astimezone(TAIPEI)
    except (TypeError, ValueError, OverflowError):
        return None


def article_age_status(published: datetime | None, now: datetime, days: int) -> str:
    if published is None:
        return "unknown"
    if published.tzinfo is None:
        published = published.replace(tzinfo=TAIPEI)
    if published - now > timedelta(days=1):
        return "future"
    # 先算間隔，避免設定極大天數時溢位。
    delta = now - published
    return "expired" if delta.days > days or (delta.days == days and delta.seconds + delta.microseconds > 0) else "ok"


def title_identity(title: str) -> str:
    return "".join(normalize("NFKC", title).casefold().split())
