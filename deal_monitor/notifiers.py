"""通知管道：Telegram / Discord / ntfy，可同時啟用多個。

設定方式（環境變數，GitHub Secrets 注入，設了哪個就啟用哪個）：
- Telegram：BOT_TOKEN + CHAT_ID
- Discord：DISCORD_WEBHOOK_URL（頻道設定 → 整合 → Webhook 複製網址）
- ntfy：NTFY_TOPIC（手機裝 ntfy App 訂閱同一個 topic；topic 要取難猜的名字，
  因為知道 topic 的人都能收到/發送，建議像密碼一樣隨機）

LINE 不在內建管道裡：LINE Notify 已於 2025-03-31 停止服務；
LINE Messaging API 要建官方帳號、免費額度每月 200 則，設定較繁瑣，
真的需要再另外串。
"""

from __future__ import annotations

import json
import math
import time
import urllib.error
import urllib.request
from dataclasses import dataclass
from contextvars import ContextVar
from typing import Any, Callable

from .filters import is_vip
from .models import Article
from .telegram import (
    format_message,
    format_plain_message,
    format_plain_test_message,
    format_test_message,
    send_telegram_message,
)


_deadline: ContextVar[float | None] = ContextVar("delivery_deadline", default=None)


def remaining_timeout(default: float) -> float:
    deadline = _deadline.get()
    if deadline is None:
        return default
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise DeliveryError("通知時間預算用盡")
    return min(default, remaining)


class DeliveryError(RuntimeError):
    """只使用本地建立的診斷，不包含網址或回應內容。"""

    status: int | None = None
    retry_after: str | None = None


def _post_json(url: str, payload: dict[str, Any], timeout: int = 20) -> None:
    """POST JSON；HTTP 錯誤時拋出 RuntimeError（不洩漏 webhook 網址）。"""
    request = urllib.request.Request(
        url,
        data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
        headers={
            "Content-Type": "application/json; charset=utf-8",
            # Discord 會擋預設的 Python-urllib User-Agent（回 HTTP 403），
            # 必須自訂；Telegram / ntfy 加上也無妨。
            "User-Agent": "DiscordBot (https://github.com, 1.0) deal-monitor-bot",
        },
        method="POST",
    )
    try:
        with urllib.request.urlopen(request, timeout=remaining_timeout(timeout)) as response:
            pass  # HTTP 成功不需要讀取回應內容。
    except urllib.error.HTTPError as exc:
        error = DeliveryError(f"HTTP {exc.code}")
        error.status = exc.code
        error.retry_after = exc.headers.get("Retry-After") if exc.headers else None
        exc.close()
        raise error from None
    except urllib.error.URLError as exc:
        raise DeliveryError("通知連線失敗") from None


def _discord_content(text: str) -> str:
    """先保留最後一行原文／商品網址，再縮短摘要與標題。"""
    def width(value):
        return len(value.encode("utf-16-le")) // 2

    def crop(value, limit):
        return value.encode("utf-16-le")[:2 * max(0, limit)].decode("utf-16-le", "ignore")

    if width(text) <= 2000:
        return text
    lines = text.splitlines()
    if not lines or not lines[-1].startswith(("🔗 原文：", "🔗 商品：")):
        return crop(text, 2000)
    if width(lines[-1]) >= 2000:
        raise DeliveryError("原文連結超過 Discord 單則上限")
    for prefix in ("📝 摘要：", "📌 標題：", "📌 商品："):
        for i, line in enumerate(lines[:-1]):
            if line.startswith(prefix):
                excess = width("\n".join(lines)) - 2000
                if excess > 0:
                    lines[i] = crop(line, width(line) - excess - 1) + "…"
    body, link = "\n".join(lines[:-1]), lines[-1]
    return crop(body, 1999 - width(link)) + "\n" + link


def send_discord_message(webhook_url: str, text: str) -> None:
    """透過 Discord Webhook 發送訊息（content 上限 2000 字，自動截斷）。"""
    payload = {"content": _discord_content(text), "allowed_mentions": {"parse": []}}
    for attempt in range(3):
        try:
            _post_json(webhook_url, payload, timeout=8)
            return
        except DeliveryError as exc:
            if exc.status != 429 or attempt == 2:
                raise
            try:
                delay = float(exc.retry_after)
            except (TypeError, ValueError):
                raise exc from None
            if not math.isfinite(delay) or not 0 <= delay <= 5:
                raise
            if remaining_timeout(delay + 0.001) <= delay:
                raise DeliveryError("通知時間預算不足以等待 Discord 重試") from None
            time.sleep(delay)


def send_ntfy_message(
    topic: str,
    title: str,
    message: str,
    click_url: str = "",
    server: str = "https://ntfy.sh",
) -> None:
    """透過 ntfy 發送手機推播（JSON 發布，支援中文標題）。"""
    payload: dict[str, Any] = {"topic": topic, "title": title, "message": message}
    if click_url:
        payload["click"] = click_url
    _post_json(server.rstrip("/") + "/", payload)


@dataclass
class Channel:
    """一個通知管道：能發優惠通知，也能發測試通知。"""

    name: str
    send_article: Callable[[Article, str], None]
    send_test: Callable[[], None]


def build_channels(
    config: dict[str, Any],
    bot_token: str = "",
    chat_id: str = "",
    discord_webhook_url: str = "",
    ntfy_topic: str = "",
    ntfy_server: str = "https://ntfy.sh",
) -> list[Channel]:
    """依有設定的環境變數組出通知管道清單（沒設定的自動略過）。"""
    channels: list[Channel] = []

    if bot_token and chat_id:
        channels.append(
            Channel(
                name="Telegram",
                send_article=lambda article, summary: send_telegram_message(
                    bot_token, chat_id, format_message(article, config, summary),
                    timeout=remaining_timeout(20)
                ),
                send_test=lambda: send_telegram_message(
                    bot_token, chat_id, format_test_message(), timeout=remaining_timeout(20)
                ),
            )
        )

    if discord_webhook_url:
        channels.append(
            Channel(
                name="Discord",
                send_article=lambda article, summary: send_discord_message(
                    discord_webhook_url,
                    format_plain_message(article, config, summary),
                ),
                send_test=lambda: send_discord_message(
                    discord_webhook_url, format_plain_test_message()
                ),
            )
        )

    if ntfy_topic:
        def send_ntfy_article(article: Article, summary: str) -> None:
            header = "🔥【重點優惠】" if is_vip(article, config) else "📢【新優惠】"
            send_ntfy_message(
                ntfy_topic,
                title=f"{header} {article.title}",
                message=format_plain_message(article, config, summary),
                click_url=article.url,
                server=ntfy_server,
            )

        channels.append(
            Channel(
                name="ntfy",
                send_article=send_ntfy_article,
                send_test=lambda: send_ntfy_message(
                    ntfy_topic,
                    title="✅【測試通知】全優惠即時監控機器人",
                    message=format_plain_test_message(),
                    server=ntfy_server,
                ),
            )
        )

    return channels
