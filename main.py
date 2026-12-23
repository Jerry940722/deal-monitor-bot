"""全平台優惠資訊即時監控與通知機器人 — 主程式。

流程：
1. 從各來源抓最新文章（PTT 多個看板 + config.json 裡的 RSS）。
2. 套用過濾規則（黑名單 / [情報] / 推文數門檻）。
3. 跟 sent_history.json 比對去重，只推播沒推過的。
4. 透過通知管道發送（Telegram / Discord / ntfy，可同時多個），
   並把已推播網址寫回紀錄（只留最近 500 筆）。

環境變數（GitHub Secrets 注入，不要寫死在程式裡；設了哪個就啟用哪個管道）：
- BOT_TOKEN、CHAT_ID：Telegram。
- DISCORD_WEBHOOK_URL：Discord 頻道 Webhook。
- NTFY_TOPIC：ntfy 推播 topic（手機裝 ntfy App 訂閱同一個）。
- DRY_RUN=true：只印出訊息不發送、不更新紀錄（本機測試用）。
  完全沒設定通知管道時也會自動進入 dry-run，不會崩潰。
- SEND_EXISTING_ON_FIRST_RUN=true：第一次執行就推播目前符合條件的文章。
  預設 false：第一次執行只建立基準紀錄，避免舊文章一次全推播洗版。
- SEND_TEST_MESSAGE=true：只發一則測試通知就結束（驗證 Secrets 設定用）。

單一來源抓取失敗只會印警告並跳過，不會讓整個程式崩潰。
"""

from __future__ import annotations

import argparse
from datetime import datetime

from deal_monitor.article_age import TAIPEI, article_age_status, parse_article_time, title_identity
from hashlib import sha256
import os
import sys
from time import monotonic
from typing import Any, Callable

from deal_monitor.ai_summary import summarize_with_ai
from deal_monitor.config import load_config, normalize_ptt_boards, normalize_rss_feeds
from deal_monitor.filters import should_notify
from deal_monitor.history import SentHistory
from deal_monitor.models import Article
from deal_monitor.notifiers import Channel, DeliveryError, build_channels, send_discord_message, _deadline
from deal_monitor.price_watch import PriceState, check_price_watches
from deal_monitor.sources.ptt import PartialPttSnapshot, board_source_name, fetch_ptt_articles
from deal_monitor.sources.rss import parse_feed_xml
from deal_monitor.http_client import fetch_text
from deal_monitor.telegram import format_message, format_test_message

# 來源函式型別：回傳文章清單（RSS 來源會另外回報錯誤，見 build_sources）
SourceFn = Callable[[], list[Article]]
SenderFn = Callable[[str], None]


class FetchDeferred(TimeoutError):
    """抓取尚未開始就已用盡本輪抓取預算。"""


def delivery_error(exc: Exception) -> str:
    return str(exc) if isinstance(exc, DeliveryError) else type(exc).__name__


def env_bool(name: str, default: bool = False) -> bool:
    value = os.environ.get(name, "").strip().lower()
    if value in ("1", "true", "yes", "y", "on"):
        return True
    if value in ("0", "false", "no", "n", "off", ""):
        return default if value == "" else False
    return default


def build_sources(config: dict[str, Any], fetch=None) -> list[tuple[str, SourceFn]]:
    """依設定組出要抓的來源清單；新增來源時在這裡加一項即可。"""
    sources: list[tuple[str, SourceFn]] = []

    fetch = fetch or fetch_text
    pages = int(config.get("ptt_pages") or 1)
    for board in normalize_ptt_boards(config):
        # 每個看板是獨立來源：單一看板失敗不影響其他看板，基準也各自建立
        sources.append(
            (
                board_source_name(board),
                lambda board=board: fetch_ptt_articles(board=board, pages=pages, fetch=fetch),
            )
        )

    feeds = normalize_rss_feeds(config.get("rss_feeds", []))
    for feed in feeds:
        def fetch_one(feed=feed) -> list[Article]:
            return parse_feed_xml(fetch(feed["url"]), feed["name"],
                                  feed["require_info_or_hot"], base_url=feed["url"])

        feed_id = sha256(feed["url"].encode()).hexdigest()
        sources.append((f"RSS:{feed_id}", fetch_one))
    return sources


def run(
    config_path: str = "config.json",
    history_path: str = "sent_history.json",
    price_state_path: str = "price_state.json",
    dry_run: bool = False,
    send_existing_on_first_run: bool = False,
    send_test_message: bool = False,
    bot_token: str = "",
    chat_id: str = "",
    discord_webhook_url: str = "",
    ntfy_topic: str = "",
    ntfy_server: str = "https://ntfy.sh",
    sources: list[tuple[str, SourceFn]] | None = None,
    sender: SenderFn | None = None,
    channels: list[Channel] | None = None,
) -> int:
    """執行一次監控；回傳退出碼（0 成功、1 失敗、2 降級）。"""
    started = monotonic()
    try:
        config = load_config(config_path)
    except ValueError as exc:
        print(f"設定錯誤：{exc}")
        return 1
    run_budget = config["run_budget_seconds"]
    deadline = started + run_budget
    # 舊設定可能把總預算設得很短；仍至少保留半秒且最多採用指定抓取預算。
    fetch_deadline = started + min(config["fetch_budget_seconds"],
                                   run_budget - min(1, run_budget / 2))

    def fetch_time_left():
        return fetch_deadline - monotonic()

    def bounded_send(fn, *args):
        token = _deadline.set(deadline)
        try:
            return fn(*args)
        finally:
            _deadline.reset(token)

    def time_left():
        return deadline - monotonic()

    def budgeted_fetch(url, **kwargs):
        remaining = fetch_time_left()
        if remaining <= 0:
            raise FetchDeferred("抓取時間預算用盡")
        if remaining < 20:
            kwargs["timeout"] = remaining
        return fetch_text(url, **kwargs)

    # 組通知管道；sender 是測試用的簡化注入（收到 Telegram 格式文字）
    if channels is None:
        if sender is not None:
            channels = [
                Channel(
                    name="測試管道",
                    send_article=lambda article, summary: sender(
                        format_message(article, config, summary)
                    ),
                    send_test=lambda: sender(format_test_message()),
                )
            ]
        else:
            channels = build_channels(
                config,
                bot_token=bot_token,
                chat_id=chat_id,
                discord_webhook_url=discord_webhook_url,
                ntfy_topic=ntfy_topic,
                ntfy_server=ntfy_server,
            )

    # 完全沒設定通知管道時自動 dry-run：印出訊息就好，不崩潰、不寫紀錄
    if not channels:
        if send_test_message and not dry_run:
            missing = [key for key, value in (
                ("DISCORD_WEBHOOK_URL", discord_webhook_url), ("BOT_TOKEN", bot_token),
                ("CHAT_ID", chat_id), ("NTFY_TOPIC", ntfy_topic)) if not value]
            print("缺少可用通知管道；請設定：" + " / ".join(missing))
            return 1
        if not dry_run:
            print(
                "⚠️ 尚未設定任何通知管道（BOT_TOKEN+CHAT_ID / "
                "DISCORD_WEBHOOK_URL / NTFY_TOPIC），改以 dry-run 模式執行"
                "（只印訊息、不發送、不更新紀錄）。"
            )
        dry_run = True
    elif not dry_run:
        print(f"📣 通知管道：{'、'.join(channel.name for channel in channels)}")

    # 測試通知模式：只驗證通知管道設定，不抓文章、不動紀錄
    if send_test_message:
        if dry_run:
            print("[dry-run] 測試通知內容如下（未實際發送）：")
            print(format_test_message())
            return 0
        failures = 0
        for channel in channels:
            try:
                bounded_send(channel.send_test)
                print(f"✅ 測試通知已發送到 {channel.name}，請確認有沒有收到。")
            except Exception as exc:  # noqa: BLE001
                failures += 1
                print(f"❌ 測試通知發送到 {channel.name} 失敗：{delivery_error(exc)}")
        return 1 if failures else 0

    try:
        history = SentHistory(history_path, limit=config["history_limit"])
        price_state = PriceState(price_state_path)
    except ValueError as exc:
        print(f"狀態錯誤：{exc}")
        return 1

    configured = sources is None
    if sources is None:
        sources = build_sources(config, budgeted_fetch)
    now = datetime.now(TAIPEI)
    default_age = config["max_article_age_days"]
    feed_ages = {
        f'RSS:{sha256(feed["url"].encode()).hexdigest()}': feed.get("max_article_age_days", default_age)
        for feed in normalize_rss_feeds(config["rss_feeds"])
    }
    age_counts = {"expired": 0, "future": 0, "unknown": 0}
    duplicate_titles = 0
    observed = {}
    snapshots = {}
    incomplete = set()
    metrics = {}
    attempts = 0
    send_errors = 0
    skipped = 0
    health_deferred = 0

    def metric(key, status, count):
        metrics[key] = {"status": status, "fetched": count, "sent": 0, "retry": 0}

    def can_send():
        return time_left() > 0 and attempts < config["max_notifications"]

    for name, fetch_source in sources:
        if fetch_time_left() <= 0:
            metric(name, "deferred", 0)
            continue
        status = "ok"
        try:
            fetched = fetch_source()
        except PartialPttSnapshot as exc:
            status = "deferred" if (isinstance(exc.__cause__, FetchDeferred)
                                    or fetch_time_left() <= 0) else "degraded"
            fetched = exc.articles if name in history.baselined_sources else []
        except FetchDeferred:
            metric(name, "deferred", 0)
            continue
        except Exception as exc:
            metric(name, "failed", 0)
            print(f"來源 {name} 失敗：{type(exc).__name__}")
            continue
        metric(name, status, len(fetched))
        if status != "ok" and name not in history.baselined_sources:
            continue
        keys = {name} if configured or not fetched else {a.source for a in fetched}
        for key in keys:
            snapshots.setdefault(key, set())
        for article in fetched:
            key = name if configured else article.source
            published = article.published_time or parse_article_time(article.published_at)
            status_age = article_age_status(published, now, feed_ages.get(name, default_age))
            if status_age != "ok":
                age_counts[status_age] += 1
            if status_age in ("expired", "future"):
                continue
            snapshots[key].add(article.url)
            observed.setdefault(article.url, []).append((key, name, article))
        if status != "ok":
            incomplete.update(keys)

    # 只有完整快照可以淘汰離開視窗的項目；失敗或部分成功時保留舊紀錄。
    suppressed = {}
    for key, urls in snapshots.items():
        baseline = history.baseline_urls.get(key, set())
        processed = history.window_processed.setdefault(key, set())
        if key not in incomplete:
            baseline = baseline & urls
            processed.intersection_update(urls)
        if not send_existing_on_first_run and key not in history.baselined_sources:
            baseline = set(urls)
        suppressed[key] = baseline
        history.baseline_urls[key] = baseline
        history.mark_source_baselined(key)
    if snapshots or not sources:
        history.mark_initialized()
    if not dry_run and (snapshots or not sources):
        history.save()

    def price_key(url):
        return "PRICE:" + sha256(url.encode()).hexdigest()

    def report_price(url, status):
        if status == "failed" and fetch_time_left() <= 0:
            status = "deferred"
        metric(price_key(url), status, int(status == "ok"))

    watches = config["price_watches"]
    previous_states = price_state.data.copy()
    price_alerts = check_price_watches(watches, price_state, fetch=budgeted_fetch,
                                       can_start=lambda: fetch_time_left() > 0, report=report_price) if watches else []

    # 告警也佔用發送額度；送達後才標記，以便下一輪補試告警。
    if not dry_run:
        for key, item in metrics.items():
            if item["status"] == "deferred":
                continue
            health = history.source_health.setdefault(key, {"failures": 0, "alerted": False})
            bad = item["status"] != "ok"
            health["failures"] = health["failures"] + 1 if bad else 0
            alert = bad and health["failures"] >= 3 and not health["alerted"]
            recovery = not bad and health["alerted"]
            if not (alert or recovery) or not discord_webhook_url:
                continue
            if not can_send():
                health_deferred += 1
                continue
            try:
                attempts += 1
                label = "連續失敗至少 3 輪" if alert else "已恢復"
                bounded_send(send_discord_message, discord_webhook_url, f"來源 {key}：{label}")
                health["alerted"] = alert
                history.save()
            except Exception as exc:
                send_errors += 1
                print(f"健康通知失敗：{delivery_error(exc)}")

    def send(article, summary, name):
        nonlocal attempts, skipped, send_errors
        if not can_send():
            skipped += 1
            metrics[name]["retry"] += 1
            return False
        attempts += 1
        if dry_run:
            print("[dry-run] " + format_message(article, config, summary))
            return True
        delivered = False
        for channel in channels:
            if time_left() <= 0:
                break
            try:
                bounded_send(channel.send_article, article, summary)
                delivered = True
            except Exception as exc:
                print(f"{channel.name} 通知失敗：{delivery_error(exc)}")
        if delivered:
            metrics[name]["sent"] += 1
        else:
            send_errors += 1
            metrics[name]["retry"] += 1
        return delivered

    # 固定本輪開始時的已送達集合，避免發送中淘汰 URL 又重推。
    delivered_at_start = set(history.urls)
    sent_titles = set()
    for url, entries in observed.items():
        if url in delivered_at_start or any(url in history.window_processed[key] for key, _, _ in entries):
            for key, _, _ in entries:
                history.window_processed[key].add(url)
            continue
        eligible = [(key, name, article) for key, name, article in entries
                    if url not in suppressed[key] and should_notify(article, config)]
        if not eligible:
            continue
        _, name, article = eligible[0]
        title_key = title_identity(article.title)
        if title_key and title_key in sent_titles:
            duplicate_titles += 1
            continue
        try:
            summary = summarize_with_ai(article.description or article.title) if can_send() else ""
        except Exception:
            summary = ""
        if send(article, summary, name):
            if title_key:
                sent_titles.add(title_key)
            if not dry_run:
                history.add(url)
                for key, _, _ in entries:
                    history.window_processed[key].add(url)
                history.save()

    for alert in price_alerts:
        key = price_key(alert.url)
        if key not in metrics:
            metric(key, "ok", 1)
        if not send(alert, "", key):
            if alert.url in previous_states:
                price_state.data[alert.url] = previous_states[alert.url]
            else:
                price_state.data.pop(alert.url, None)
    if not dry_run:
        if watches and price_state.data != previous_states:
            price_state.save()
        if snapshots or metrics:
            history.save()
    for name, item in metrics.items():
        print(f"來源 {name}：{item['status']}，抓到 {item['fetched']}，"
              f"送達 {item['sent']}，待重試 {item['retry']}")
    deferred_sources = sum(item["status"] == "deferred" for item in metrics.values())
    retry_total = sum(item["retry"] for item in metrics.values())
    degraded = any(item["status"] != "ok" for item in metrics.values())
    print(f"摘要：發送嘗試 {attempts}，通知失敗 {send_errors}，待重試 {retry_total}，"
          f"預算延後來源 {deferred_sources}，延後通知 {skipped}，延後健康通知 {health_deferred}")
    print(f"文章篩選：過期 {age_counts['expired']}，日期異常（未來） {age_counts['future']}，"
          f"日期無法解析（保留） {age_counts['unknown']}，重複標題 {duplicate_titles}")
    # 1：通知出錯或所有來源都不可用；2：部分降級或達到預算；0：成功。
    article_unavailable = bool(sources) and all(metrics[name]["status"] == "failed" for name, _ in sources)
    return 1 if send_errors or article_unavailable or (metrics and all(
        item["status"] == "failed" for item in metrics.values())) else 2 if degraded or skipped or health_deferred else 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="全優惠即時監控與通知機器人")
    parser.add_argument("--config", default="config.json", help="設定檔路徑")
    parser.add_argument("--history", default="sent_history.json", help="已推播紀錄路徑")
    parser.add_argument("--dry-run", action="store_true", help="只印訊息不發送")
    parser.add_argument(
        "--send-existing",
        action="store_true",
        help="第一次執行就推播目前符合條件的文章（預設只建立基準）",
    )
    parser.add_argument(
        "--test-message",
        action="store_true",
        help="只發測試通知，驗證已設定的通知管道",
    )
    args = parser.parse_args(argv)

    return run(
        config_path=args.config,
        history_path=args.history,
        dry_run=args.dry_run or env_bool("DRY_RUN"),
        send_existing_on_first_run=args.send_existing
        or env_bool("SEND_EXISTING_ON_FIRST_RUN"),
        send_test_message=args.test_message or env_bool("SEND_TEST_MESSAGE"),
        bot_token=os.environ.get("BOT_TOKEN", "").strip(),
        chat_id=os.environ.get("CHAT_ID", "").strip(),
        discord_webhook_url=os.environ.get("DISCORD_WEBHOOK_URL", "").strip(),
        ntfy_topic=os.environ.get("NTFY_TOPIC", "").strip(),
        ntfy_server=os.environ.get("NTFY_SERVER", "").strip() or "https://ntfy.sh",
    )


if __name__ == "__main__":
    sys.exit(main())
