"""Telegram Bot 通知：訊息格式與發送。

BOT_TOKEN 與 CHAT_ID 一律從環境變數讀取（GitHub Secrets 注入），
絕對不要把 token 寫進程式碼或 commit 到儲存庫。
"""

from __future__ import annotations

from decimal import Decimal
import html
import json
import urllib.error
import urllib.request
from typing import Any

from .filters import is_vip
from .links import format_links_plain
from .models import Article


def format_message(
    article: Article,
    config: dict[str, Any],
    summary: str = "",
) -> str:
    """組出 Telegram 訊息（HTML 格式）。

    VIP 關鍵字命中時標題加 🔥【重點優惠】；
    內容包含分類標籤、文章標題、來源平台、發布時間與超連結。
    """
    if article.price_info:
        return _format_price_message(article, html_escape=True)
    if is_vip(article, config):
        header = "🔥【重點優惠】"
    else:
        header = "📢【新優惠】"
    lines = [
        header,
        f"🏷️ 分類：{html.escape(article.tag)}",
        f"📌 標題：{html.escape(article.title)}",
        f"🌐 來源：{html.escape(article.source)}",
        f"🕒 發布時間：{html.escape(article.published_at or '未提供')}",
    ]
    if article.push_count is not None:
        push_text = "爆（100+）" if article.push_count >= 100 else str(article.push_count)
        lines.append(f"👍 推文數：{push_text}")
    if article.topic:
        lines.append(f"🧭 主題：{html.escape(article.topic)}")
    if article.deadline:
        lines.append(f"⏳ 期限：{article.deadline.isoformat()}")
    if article.reasons:
        lines.append(f"🎯 推播理由：{html.escape('；'.join(article.reasons))}")
    summary = summary or article.excerpt
    if summary:
        lines.append(f"📝 摘要：{html.escape(summary)}")
    if article.deal_links:
        lines.append("🎁 優惠連結：")
        lines.extend(
            f'• <a href="{html.escape(link.url, quote=True)}">{html.escape(link.label)}｜{html.escape(link.host)}</a>'
            for link in article.deal_links
        )
    lines.append(f'🔗 <a href="{html.escape(article.url, quote=True)}">查看原文</a>')
    return "\n".join(lines)


def format_test_message() -> str:
    """手動測試通知用的訊息（驗證 BOT_TOKEN / CHAT_ID 設定是否正確）。"""
    return (
        "✅【測試通知】\n"
        "全優惠即時監控機器人設定成功！\n"
        "之後有新優惠時，會推播到這裡。"
    )


def send_telegram_message(
    bot_token: str,
    chat_id: str,
    text: str,
    timeout: int = 20,
) -> None:
    """透過 Telegram Bot API 發送一則訊息；失敗時拋出 RuntimeError。

    錯誤訊息只包含 Telegram 回傳的說明，不會洩漏 token。
    """
    api_url = f"https://api.telegram.org/bot{bot_token}/sendMessage"
    payload = json.dumps(
        {
            "chat_id": chat_id,
            "text": text,
            "parse_mode": "HTML",
            "disable_web_page_preview": False,
        }
    ).encode("utf-8")
    request = urllib.request.Request(
        api_url,
        data=payload,
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            result = json.loads(response.read().decode("utf-8", errors="replace"))
    except urllib.error.HTTPError as exc:
        detail = ""
        try:
            error_body = json.loads(exc.read().decode("utf-8", errors="replace"))
            detail = str(error_body.get("description", ""))
        except Exception:  # noqa: BLE001 - 解析失敗就用 HTTP 狀態碼說明
            detail = f"HTTP {exc.code}"
        raise RuntimeError(f"Telegram 發送失敗：{detail}") from exc
    except urllib.error.URLError as exc:
        raise RuntimeError(f"Telegram 連線失敗：{exc.reason}") from exc
    if not result.get("ok"):
        raise RuntimeError(f"Telegram 發送失敗：{result.get('description', '未知錯誤')}")


def format_plain_message(
    article: Article,
    config: dict[str, Any],
    summary: str = "",
) -> str:
    """純文字版通知（Discord / ntfy 用，連結直接附網址）。"""
    if article.price_info:
        return _format_price_message(article, html_escape=False)
    header = "🔥【重點優惠】" if is_vip(article, config) else "📢【新優惠】"
    lines = [
        header,
        f"🏷️ 分類：{article.tag}",
        f"📌 標題：{article.title}",
        f"🌐 來源：{article.source}",
        f"🕒 發布時間：{article.published_at or '未提供'}",
    ]
    if article.push_count is not None:
        push_text = "爆（100+）" if article.push_count >= 100 else str(article.push_count)
        lines.append(f"👍 推文數：{push_text}")
    if article.topic:
        lines.append(f"🧭 主題：{article.topic}")
    if article.deadline:
        lines.append(f"⏳ 期限：{article.deadline.isoformat()}")
    if article.reasons:
        lines.append(f"🎯 推播理由：{'；'.join(article.reasons)}")
    summary = summary or article.excerpt
    if summary:
        lines.append(f"📝 摘要：{summary}")
    lines.extend(format_links_plain(article.deal_links))
    lines.append(f"🔗 原文：{article.url}")
    return "\n".join(lines)


def format_plain_test_message() -> str:
    """純文字版測試通知（Discord / ntfy 用）。"""
    return (
        "✅【測試通知】\n"
        "全優惠即時監控機器人設定成功！\n"
        "之後有新優惠時，會推播到這裡。"
    )


def _format_price_message(article: Article, html_escape: bool) -> str:
    """價格提醒訊息（HTML 與純文字共用）。"""
    info = article.price_info or {}
    price = info.get("price")
    target = info.get("target_price")
    previous = info.get("previous_price")
    esc = html.escape if html_escape else (lambda text: text)
    lines = [
        "💰【價格提醒】",
        f"📌 商品：{esc(article.title)}",
    ]
    if isinstance(price, (int, float, Decimal)):
        lines.append(f"🏷️ 現價：NT${price:,}")
    if isinstance(target, (int, float, Decimal)):
        lines.append(f"🎯 目標價：NT${target:,}")
    if isinstance(previous, (int, float, Decimal)) and isinstance(price, (int, float, Decimal)) and previous > price:
        diff = Decimal(str(previous)) - Decimal(str(price))
        percent = diff / Decimal(str(previous)) * 100 if previous else 0
        lines.append(f"📉 上次價格：NT${previous:,}（降了 NT${diff:,}，約 {percent:.1f}%）")
    lines.append(f"🌐 來源：{esc(article.source)}")
    lines.append(f"🕒 檢查時間：{esc(article.published_at or '未提供')}")
    if html_escape:
        lines.append(f'🔗 <a href="{html.escape(article.url, quote=True)}">查看商品</a>')
    else:
        lines.append(f"🔗 商品：{article.url}")
    return "\n".join(lines)
