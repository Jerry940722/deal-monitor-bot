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

import html
import json
import math
import time
import urllib.error
import urllib.request
from dataclasses import dataclass
from contextvars import ContextVar
from typing import Any, Callable

from .filters import is_vip
from .links import format_links_markdown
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


def _u16_width(value: str) -> int:
    """Discord 以 UTF-16 單位計長度；emoji 算 2。"""
    return len(value.encode("utf-16-le")) // 2


def _u16_crop(value: str, limit: int) -> str:
    return value.encode("utf-16-le")[:2 * max(0, limit)].decode("utf-16-le", "ignore")


def _crop(value: str, limit: int) -> str:
    """超過上限時截短並加「…」。"""
    if _u16_width(value) <= limit:
        return value
    return _u16_crop(value, limit - 1) + "…"


def _discord_content(text: str) -> str:
    """先保留最後一行原文／商品網址，再縮短摘要與標題。"""
    width, crop = _u16_width, _u16_crop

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


def _post_discord(webhook_url: str, payload: dict[str, Any]) -> None:
    """送出 Discord payload；429 只在 Retry-After 合理時有限度重試。"""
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


def send_discord_message(webhook_url: str, text: str) -> None:
    """透過 Discord Webhook 發送純文字訊息（content 上限 2000 字，自動截斷）。"""
    _post_discord(webhook_url, {"content": _discord_content(text), "allowed_mentions": {"parse": []}})


_TIER_COLORS = {"urgent": 0xE74C3C, "normal": 0xF1C40F, "digest": 0x95A5A6, "price": 0x2ECC71}
_TIER_LABELS = {"urgent": "即時", "normal": "一般", "digest": "彙總"}


def build_discord_embed_payload(article: Article, config: dict[str, Any], summary: str = "") -> dict[str, Any]:
    """組 Discord embed 通知：標題可點擊、保留原文連結與推播理由。"""
    info = article.price_info
    vip = is_vip(article, config)
    if info:
        header, color = "💰【價格提醒】", _TIER_COLORS["price"]
    else:
        header = "🔥【重點優惠】" if (article.tier == "urgent" or vip) else "📢【新優惠】"
        color = _TIER_COLORS.get(article.tier, _TIER_COLORS["normal"])
    fields: list[dict[str, Any]] = []

    def add(name: str, value: str, inline: bool = True) -> None:
        if value:
            fields.append({"name": name, "value": _crop(value, 1024), "inline": inline})

    if info:
        price, target, previous = info.get("price"), info.get("target_price"), info.get("previous_price")
        add("🏷️ 現價", f"NT${price:,}" if price is not None else "")
        add("🎯 目標價", f"NT${target:,}" if target is not None else "")
        if previous is not None and price is not None and previous > price:
            add("📉 上次價格", f"NT${previous:,}")
        add("🌐 來源", article.source)
        add("🕒 檢查時間", article.published_at or "未提供")
    else:
        add("🧭 主題", article.topic)
        add("🏷️ 分類", article.tag)
        add("🌐 來源", article.source + (f"／{article.publisher}" if article.publisher else ""))
        add("🕒 發布時間", article.published_at or "未提供")
        if article.push_count is not None:
            add("👍 推文數", "爆（100+）" if article.push_count >= 100 else str(article.push_count))
        if article.deadline:
            add("⏳ 期限", article.deadline.isoformat())
        add("🎯 推播理由", "；".join(article.reasons), inline=False)
        # 內文抽到的活動／領券／商品連結；沒有就不顯示欄位（不放搜尋連結充數）
        add("🎁 優惠連結", format_links_markdown(article.deal_links), inline=False)
    add("🔗 原文" if not info else "🔗 商品", article.url, inline=False)
    embed: dict[str, Any] = {
        "title": _crop(article.title, 256),
        "url": article.url,
        "color": color,
        "fields": fields,
        "footer": {"text": "全優惠監控｜" + _TIER_LABELS.get(article.tier, "一般")},
    }
    text = summary or article.excerpt
    if text and not info:
        embed["description"] = _crop(text, 600)
    # 手機鎖屏／通知列預覽只看得到 content：帶上標題前 80 字，不必點開就知道是什麼
    content = header + (f" {article.topic}" if article.topic else "") + " " + _crop(article.title, 80)
    return {"content": content, "embeds": [embed], "allowed_mentions": {"parse": []}}


# 這些狀態碼代表 webhook 本身無效或被擋，純文字備援也不會成功。
_NO_FALLBACK_STATUS = {401, 403, 404, 429}


def send_discord_article(webhook_url: str, article: Article, config: dict[str, Any], summary: str = "") -> None:
    """先送 embed；失敗時改送純文字，避免整則通知消失。"""
    try:
        payload = build_discord_embed_payload(article, config, summary)
        _post_discord(webhook_url, payload)
        return
    except DeliveryError as exc:
        if exc.status in _NO_FALLBACK_STATUS:
            raise
    except Exception:  # noqa: BLE001 - 組 embed 失敗也要走純文字備援
        pass
    send_discord_message(webhook_url, format_plain_message(article, config, summary))


def send_discord_digest(webhook_url: str, items: list[dict[str, Any]]) -> None:
    """每日彙總：一則 embed 列出多篇；失敗時改送純文字清單。"""
    header = f"🗞️【每日彙總】{len(items)} 篇接近門檻的文章"
    lines = []
    for item in items:
        push = f"｜推 {item['push']}" if item.get("push") is not None else ""
        topic = f"｜{item['topic']}" if item.get("topic") else ""
        lines.append(f"• [{_crop(item['title'], 120).replace(']', '）').replace('[', '（')}]({item['url']}){topic}{push}")
    description = "\n".join(lines)
    while _u16_width(description) > 4000 and lines:
        lines.pop()
        description = "\n".join(lines)
    try:
        _post_discord(webhook_url, {
            "content": header,
            "embeds": [{"title": "近失文章彙總", "description": description, "color": _TIER_COLORS["digest"]}],
            "allowed_mentions": {"parse": []},
        })
        return
    except DeliveryError as exc:
        if exc.status in _NO_FALLBACK_STATUS:
            raise
    plain = [header]
    for item in items:
        candidate = plain + [f"• {item['title']}\n  {item['url']}"]
        if _u16_width("\n".join(candidate)) > 1990:
            break
        plain = candidate
    send_discord_message(webhook_url, "\n".join(plain))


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
    # 每日彙總（選配；沒有就略過這個管道）
    send_digest: Callable[[list[dict[str, Any]]], None] | None = None
    # 一般文字通知（健康告警、設定錯誤、每週摘要用）；沒有就不會收到這些通知
    send_text: Callable[[str], None] | None = None


def build_channels(
    config: dict[str, Any],
    bot_token: str = "",
    chat_id: str = "",
    discord_webhook_url: str = "",
    ntfy_topic: str = "",
    ntfy_server: str = "https://ntfy.sh",
    discord_urgent_webhook_url: str = "",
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
                send_text=lambda text: send_telegram_message(
                    bot_token, chat_id, html.escape(text), timeout=remaining_timeout(20)
                ),
            )
        )

    if discord_webhook_url:
        channels.append(
            Channel(
                name="Discord",
                # 有設定第二個 webhook 時，即時（urgent）通知走第二個；沒設定就全部走原頻道。
                send_article=lambda article, summary: send_discord_article(
                    discord_urgent_webhook_url
                    if (article.tier == "urgent" and discord_urgent_webhook_url)
                    else discord_webhook_url,
                    article, config, summary,
                ),
                send_digest=lambda items: send_discord_digest(discord_webhook_url, items),
                send_text=lambda text: send_discord_message(discord_webhook_url, text),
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
                send_text=lambda text: send_ntfy_message(
                    ntfy_topic, title=text.splitlines()[0][:80], message=text, server=ntfy_server,
                ),
            )
        )

    return channels
