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
- DISCORD_WEBHOOK_URL_URGENT（選配）：即時（urgent）通知改送這個 webhook；沒設定就全部走原頻道。
- HEARTBEAT_URL（選配）：每輪成功（退出碼 0/2）後 GET 一次，供免費 heartbeat 服務偵測機器人是否停擺；沒設定就略過。
- STATE_DIR（選配）：狀態檔目錄（Actions 會指向 state 分支的 worktree）；找不到狀態檔時，會從專案根目錄的舊位置遷移。

單一來源抓取失敗只會印警告並跳過，不會讓整個程式崩潰。
"""

from __future__ import annotations

import argparse
import re
from collections import Counter
from datetime import date, datetime, timedelta
from pathlib import Path
from urllib.parse import quote, unquote_plus, urlsplit, urlunsplit

from deal_monitor.article_age import TAIPEI, article_age_status, parse_article_time, title_fingerprint
from deal_monitor.classify import classify_topic
from deal_monitor.deadline import extract_deadline
from hashlib import sha256
import os
import sys
from time import monotonic
from typing import Any, Callable

from deal_monitor.ai_summary import summarize_with_ai
from deal_monitor.activity import ActivityLog, read_recent, summarize_week
from deal_monitor.config import (
    DEFAULT_CONFIG, load_config, load_last_good_config, normalize_ptt_boards, normalize_rss_feeds,
    save_last_good_config,
)
from deal_monitor.filters import evaluate
from deal_monitor.history import SentHistory
from deal_monitor.links import extract_deal_links
from deal_monitor.models import Article
from deal_monitor.quiet_hours import in_quiet_hours
from deal_monitor.notifiers import (
    Channel, DeliveryError, _deadline, build_channels, send_discord_message,
)
from deal_monitor.price_watch import PriceState, check_price_watches
from deal_monitor.sources.ptt import (
    PTT_BASE, PartialPttSnapshot, board_source_name, fetch_ptt_articles, make_excerpt, parse_post_body,
    parse_post_links_text,
)
from deal_monitor.sources.rss import parse_feed_xml
from deal_monitor.http_client import fetch_text
from deal_monitor.telegram import format_message, format_test_message

# 來源函式型別：回傳文章清單（RSS 來源會另外回報錯誤，見 build_sources）
SourceFn = Callable[[], list[Article]]
SenderFn = Callable[[str], None]


class FetchDeferred(TimeoutError):
    """抓取尚未開始就已用盡本輪抓取預算。"""


def format_digest_text(items: list[dict[str, Any]]) -> str:
    """每日彙總的純文字版（測試注入的 sender 用）。"""
    lines = [f"🗞️【每日彙總】{len(items)} 篇接近門檻的文章"]
    lines += [f"• {item['title']}（推 {item.get('push')}）\n  {item['url']}" for item in items]
    return "\n".join(lines)


def open_state(factory, path, legacy):
    """開啟狀態檔；新位置還沒有、舊位置有時，從舊位置完整載入，之後存到新位置（不會洗版）。"""
    if legacy and not Path(path).exists() and Path(legacy).exists():
        state = factory(legacy)
        state.path = Path(path)
        print("♻️ 狀態檔從舊位置遷移到新位置（已推播紀錄完整保留）。")
        return state
    return factory(path)


def write_step_summary(lines: list[str]) -> None:
    """寫入 GitHub Actions 的執行摘要；不在 Actions 或寫入失敗時直接略過。"""
    target = os.environ.get("GITHUB_STEP_SUMMARY", "").strip()
    if not target:
        return
    try:
        with open(target, "a", encoding="utf-8") as handle:
            handle.write("\n".join(lines) + "\n")
    except OSError:
        pass


def delivery_error(exc: Exception) -> str:
    return str(exc) if isinstance(exc, DeliveryError) else type(exc).__name__


def env_bool(name: str, default: bool = False) -> bool:
    value = os.environ.get(name, "").strip().lower()
    if value in ("1", "true", "yes", "y", "on"):
        return True
    if value in ("0", "false", "no", "n", "off", ""):
        return default if value == "" else False
    return default


def add_when_operator(url: str, when: str | None) -> str:
    """替 Google News 搜尋 RSS 的查詢字串補上 when:7d；只改實際請求的網址，來源識別仍用設定檔的原網址。

    when: 非官方文件的參數，不一定生效，所以文章年齡過濾仍然保留。
    """
    parts = urlsplit(url)
    if (not when or not parts.hostname or not parts.hostname.lower().endswith("news.google.com")
            or not parts.path.startswith("/rss/search")):
        return url
    pieces = parts.query.split("&")
    for index, piece in enumerate(pieces):
        if piece.startswith("q="):
            query = unquote_plus(piece[2:])
            if re.search(r"\bwhen:", query):
                return url
            pieces[index] = "q=" + quote(f"{query} when:{when}", safe="")
            return urlunsplit(parts._replace(query="&".join(pieces)))
    return url


def build_sources(config: dict[str, Any], fetch=None) -> list[tuple[str, SourceFn]]:
    """依設定組出要抓的來源清單；新增來源時在這裡加一項即可。"""
    sources: list[tuple[str, SourceFn]] = []

    fetch = fetch or fetch_text
    default_pages = int(config.get("ptt_pages") or 1)
    pages_by_board = config.get("ptt_pages_by_board") or {}
    for board in normalize_ptt_boards(config):
        pages = int(pages_by_board.get(board, default_pages))
        # 每個看板是獨立來源：單一看板失敗不影響其他看板，基準也各自建立
        sources.append(
            (
                board_source_name(board),
                lambda board=board, pages=pages: fetch_ptt_articles(board=board, pages=pages, fetch=fetch),
            )
        )

    feeds = normalize_rss_feeds(config.get("rss_feeds", []))
    for feed in feeds:
        noise = bool(feed.get("noise_filter", False))
        route = tuple(feed.get("route_keywords", ()))
        synonyms = tuple(feed.get("route_synonyms", ()))
        synonym_context = tuple(feed.get("synonym_context") or config.get("rss_synonym_context", ())) if synonyms else ()
        promo = tuple(feed.get("promo_keywords") or config.get("rss_promo_keywords", ())) if noise else ()

        # 預設參數綁定本輪迴圈的值；不綁定的話，所有 feed 會共用最後一個 feed 的同義詞（晚綁定 bug）
        def fetch_one(feed=feed, route=route, promo=promo, synonyms=synonyms,
                      synonym_context=synonym_context) -> list[Article]:
            request_url = add_when_operator(feed["url"], feed.get("when"))
            return parse_feed_xml(fetch(request_url), feed["name"], feed["require_info_or_hot"],
                                  base_url=feed["url"], route_keywords=route, promo_keywords=promo,
                                  route_synonyms=synonyms, synonym_context=synonym_context)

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
    discord_urgent_webhook_url: str = "",
    heartbeat_url: str = "",
    legacy_history_path: str | None = None,
    legacy_price_state_path: str | None = None,
    fetch_detail: Callable[..., str] | None = None,
    last_good_config_path: str | None = None,
    activity_dir: str | None = None,
) -> int:
    """執行一次監控；回傳退出碼（0 成功、1 失敗、2 降級）。"""
    started = monotonic()
    # 設定檔壞掉不能讓整輪停擺：沿用上一份有效設定（沒有就用內建預設），並在後面告警。
    config_problem = ""
    config_fallback = ""
    try:
        config = load_config(config_path)
    except ValueError as exc:
        config_problem = str(exc)  # 只含欄位路徑，不含網址等設定值
        print(f"設定錯誤：{config_problem}")
        config = load_last_good_config(last_good_config_path)
        if config is not None:
            config_fallback = "沿用上一份有效設定"
        else:
            config = dict(DEFAULT_CONFIG)
            config_fallback = "沒有上一份有效設定，改用程式內建預設"
        print(f"⚠️ {config_fallback}，本輪照常執行。")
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
                    send_digest=lambda items: sender(format_digest_text(items)),
                    send_text=lambda text: sender(text),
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
                discord_urgent_webhook_url=discord_urgent_webhook_url,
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
        history = open_state(lambda p: SentHistory(p, limit=config["history_limit"]),
                             history_path, legacy_history_path)
        price_state = open_state(PriceState, price_state_path, legacy_price_state_path)
    except ValueError as exc:
        print(f"狀態錯誤：{exc}")
        return 1
    if not config_problem and not dry_run:
        save_last_good_config(last_good_config_path, config)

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

    activity = ActivityLog(activity_dir if not dry_run else None, now, config["activity_retention_days"])
    body_attempts = body_ok = 0

    def notice_targets():
        """一般文字通知（健康告警、設定錯誤、每週摘要）送往所有已設定的管道。

        Discord 沿用原本的 send_discord_message(webhook) 呼叫；其他管道用各自的 send_text。
        """
        targets = []
        if discord_webhook_url:
            targets.append(("Discord", lambda text: bounded_send(send_discord_message, discord_webhook_url, text)))
        for channel in channels:
            if channel.send_text is None or (channel.name == "Discord" and discord_webhook_url):
                continue
            targets.append((channel.name, lambda text, channel=channel: bounded_send(channel.send_text, text)))
        return targets

    def send_notice(text):
        """送出一般通知；至少一個管道成功回傳 True，沒有管道回傳 None，全失敗回傳 False。"""
        nonlocal attempts, send_errors
        targets = notice_targets()
        if not targets:
            return None
        attempts += 1
        delivered = False
        for name, deliver in targets:
            try:
                deliver(text)
                delivered = True
            except Exception as exc:  # noqa: BLE001
                print(f"{name} 通知失敗：{delivery_error(exc)}")
        if not delivered:
            send_errors += 1
        return delivered

    # 設定錯誤告警：同一個錯誤只告警一次；修好後通知一次。
    if not dry_run and config_problem and history.config_alert != config_problem:
        if can_send() and send_notice(f"⚠️【設定檔錯誤】{config_problem}\n本輪{config_fallback}；請修正 config.json。"):
            history.config_alert = config_problem
            history.save()
    elif not dry_run and not config_problem and history.config_alert:
        if can_send() and send_notice("✅ 設定檔已恢復正常。"):
            history.config_alert = ""
            history.save()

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
        oldest = getattr(fetched, "first_page_oldest", None)
        if getattr(fetched, "first_page_count", 0):
            page_info = f"第一頁 {fetched.first_page_count} 篇"
            if oldest is not None:
                page_info += f"，最舊 {(now - oldest).total_seconds() / 3600:.1f} 小時前"
            print(f"📏 {name}：{page_info}")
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

    # 健康告警送到所有已設定的管道；告警也佔用發送額度，任一管道送達後才標記，以便下一輪補試。
    if not dry_run:
        for key, item in metrics.items():
            if item["status"] == "deferred":
                continue
            health = history.source_health.setdefault(key, {"failures": 0, "alerted": False})
            bad = item["status"] != "ok"
            health["failures"] = health["failures"] + 1 if bad else 0
            alert = bad and health["failures"] >= 3 and not health["alerted"]
            recovery = not bad and health["alerted"]
            if not (alert or recovery) or not notice_targets():
                continue
            if not can_send():
                health_deferred += 1
                continue
            label = "連續失敗至少 3 輪" if alert else "已恢復"
            if send_notice(f"來源 {key}：{label}"):
                health["alerted"] = alert
                history.save()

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
            counted_day = now.date().isoformat()
            history.daily_counts[counted_day] = history.daily_counts.get(counted_day, 0) + 1
            activity.add("sent", article, reasons=article.reasons, topic=article.topic,
                         rule="價格提醒" if article.price_info else "")
        else:
            send_errors += 1
            metrics[name]["retry"] += 1
        return delivered

    # 固定本輪開始時的已送達集合，避免發送中淘汰 URL 又重推。
    delivered_at_start = set(history.urls)
    today = now.date()
    title_days = config["title_dedupe_days"]
    digest_on = config["daily_digest_enabled"] and not dry_run
    quiet_now = in_quiet_hours(now, config["quiet_hours"])
    daily_limit = config["daily_notification_limit"]
    deferred_counts: Counter = Counter()
    reminders_sent = 0
    history.prune(now, title_days)
    detail = fetch_detail if fetch_detail is not None else (budgeted_fetch if configured else None)
    blocked: Counter = Counter()
    near_miss: list[tuple[int, str, str]] = []
    sent_fingerprints: set[str] = set()
    duplicate_cross = deadline_expired = digest_queued = digest_sent = 0
    for url, entries in observed.items():
        if url in delivered_at_start or any(url in history.window_processed[key] for key, _, _ in entries):
            for key, _, _ in entries:
                history.window_processed[key].add(url)
            continue
        live = [(key, name, article) for key, name, article in entries if url not in suppressed[key]]
        if not live:
            continue
        decisions = [(key, name, article, evaluate(article, config)) for key, name, article in live]
        passing = [item for item in decisions if item[3].notify]
        if not passing:
            first_article, first = decisions[0][2], decisions[0][3]
            blocked[first.blocked] += 1
            activity.add("near_miss" if first.near_miss else "blocked", first_article, rule=first.blocked)
            if first.near_miss:
                near_miss.append((first_article.push_count or 0, first_article.title, first_article.source))
                queued = {item["url"] for item in history.digest_pending}
                if digest_on and url not in queued and url not in history.digest_seen:
                    history.digest_pending.append({
                        "url": url, "title": first_article.title, "source": first_article.source,
                        "topic": classify_topic(first_article, config), "push": first_article.push_count,
                        "added_at": now.isoformat(),
                    })
                    history.digest_seen[url] = now.isoformat()
                    digest_queued += 1
            continue
        _, name, article, decision = passing[0]
        article.reasons, article.tier = decision.reasons, decision.tier
        article.topic = classify_topic(article, config)
        fingerprint = title_fingerprint(article.title)
        if fingerprint and fingerprint in sent_fingerprints:
            duplicate_titles += 1  # 同輪重複：不標記已處理，首則失敗時其他網址還能遞補
            activity.add("skipped", article, rule="重複標題（同輪）")
            continue
        if title_days and fingerprint and history.title_recent(fingerprint):
            duplicate_cross += 1
            activity.add("skipped", article, rule="重複標題（跨輪）")
            for key, _, _ in entries:
                history.window_processed[key].add(url)
            continue
        # 安靜時段與每日上限：非即時通知改進每日彙總（需開啟彙總；即時通知不受影響）。
        # 進彙總的文章視為「已處理」，不會之後又被當成新文章單獨推播一次。
        defer_reason = ""
        if digest_on and article.tier != "urgent":
            if quiet_now:
                defer_reason = "安靜時段"
            elif daily_limit and history.daily_counts.get(today.isoformat(), 0) >= daily_limit:
                defer_reason = "已達每日上限"
        if defer_reason:
            if url not in {item["url"] for item in history.digest_pending}:
                history.digest_pending.append({
                    "url": url, "title": article.title, "source": article.source,
                    "topic": article.topic, "push": article.push_count,
                    "added_at": now.isoformat(), "why": defer_reason,
                })
                digest_queued += 1
            deferred_counts[defer_reason] += 1
            if fingerprint:
                sent_fingerprints.add(fingerprint)
            activity.add("deferred", article, rule=defer_reason, reasons=article.reasons)
            for key, _, _ in entries:
                history.window_processed[key].add(url)
            continue
        # 內文摘要與明確截止日；抓不到或解析不確定一律保留推播。
        deadline_text = article.title + "\n" + (article.description if not article.publisher else "")
        if (config["fetch_post_body"] and detail is not None and can_send()
                and article.url.startswith(PTT_BASE)):
            body_attempts += 1
            links_text = ""
            try:
                page = detail(article.url, headers={"Cookie": "over18=1"})
                body = parse_post_body(page)
                if config["deal_links_enabled"]:
                    links_text = parse_post_links_text(page)
            except Exception:  # noqa: BLE001 - 內文抓不到不影響通知
                body = ""
            if links_text:
                # 優惠連結：只取內文裡真的有的連結（圖片、PTT 站內、簽名檔已排除）；沒有就不顯示
                article.deal_links = extract_deal_links(links_text)
            if body:
                body_ok += 1
                article.excerpt = make_excerpt(body)
                deadline_text += "\n" + body
        article.deadline = extract_deadline(deadline_text, today)
        if article.deadline is not None and article.deadline < today:
            deadline_expired += 1
            activity.add("skipped", article, rule="截止日已過", reasons=[f"截止日 {article.deadline.isoformat()}"])
            for key, _, _ in entries:
                history.window_processed[key].add(url)
            continue
        try:
            summary = summarize_with_ai(article.description or article.title) if can_send() else ""
        except Exception:
            summary = ""
        if send(article, summary, name):
            if fingerprint:
                sent_fingerprints.add(fingerprint)
            if not dry_run:
                history.add(url)
                # 到期提醒：只登記「即時級」且有明確截止日、而且截止前一天還在未來的優惠
                if (config["deadline_reminder_enabled"] and article.tier == "urgent" and article.deadline
                        and article.deadline - timedelta(days=1) > today):
                    history.add_reminder(url, article.title, article.deadline.isoformat(),
                                         article.deal_links[0].url if article.deal_links else "")
                history.remember_title(fingerprint, now)
                history.digest_pending = [i for i in history.digest_pending if i["url"] != url]
                for key, _, _ in entries:
                    history.window_processed[key].add(url)
                history.save()

    # 到期提醒：即時級優惠截止前一天（或截止當天，若前一天漏掉）合併成一則文字提醒；送出後才標記。
    if (config["deadline_reminder_enabled"] and not dry_run and not quiet_now
            and now.hour >= config["deadline_reminder_hour"]):
        due = [r for r in history.reminders if not r.get("reminded")
               and date.fromisoformat(r["deadline"]) - timedelta(days=1) <= today <= date.fromisoformat(r["deadline"])]
        if due and notice_targets() and can_send():
            shown = due[:5]
            lines = [f"⏰【優惠即將截止】{len(due)} 則"]
            for item in shown:
                days_left = (date.fromisoformat(item["deadline"]) - today).days
                lines.append(f"• {'明天' if days_left == 1 else '今天'}截止（{item['deadline']}）｜{item['title'][:60]}")
                if item.get("link"):
                    lines.append(f"  🎁 {item['link']}")
                lines.append(f"  🔗 {item['url']}")
            if len(due) > len(shown):
                lines.append(f"另有 {len(due) - len(shown)} 則，下一輪補提醒。")
            if send_notice("\n".join(lines)):
                for item in shown:
                    item["reminded"] = True
                reminders_sent = len(shown)
                history.save()

    # 每日彙總：每天一次，晚於 digest_hour（台北時間）才送；送失敗下一輪再試，24 小時後過期。
    if (digest_on and not quiet_now and now.hour >= config["digest_hour"]
            and history.last_digest_date != today.isoformat()):
        waiting = [i for i in history.digest_pending if i["url"] not in history]
        waiting.sort(key=lambda i: i.get("push") or 0, reverse=True)
        items = waiting[: config["digest_max_items"]]
        targets = [c for c in channels if c.send_digest is not None]
        if not items:
            history.last_digest_date = today.isoformat()
        elif targets and can_send():
            attempts += 1
            delivered_digest = False
            for channel in targets:
                try:
                    bounded_send(channel.send_digest, items)
                    delivered_digest = True
                except Exception as exc:  # noqa: BLE001
                    print(f"{channel.name} 彙總失敗：{delivery_error(exc)}")
            if delivered_digest:
                digest_sent = len(items)
                history.digest_pending = []
                history.last_digest_date = today.isoformat()
                if len(waiting) > len(items):
                    print(f"🗞️ 彙總另有 {len(waiting) - len(items)} 篇未列出（超過 digest_max_items）。")
            else:
                send_errors += 1
        elif targets:
            skipped += 1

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
          f"日期無法解析（保留） {age_counts['unknown']}，重複標題 {duplicate_titles}（跨輪 {duplicate_cross}），"
          f"截止日已過 {deadline_expired}")
    if blocked:
        print("規則擋下：" + "，".join(f"{rule} {count}" for rule, count in blocked.most_common()))
    if near_miss:
        near_miss.sort(reverse=True)
        print(f"🔍 近失（推文 {config['digest_min_push']}–{config['push_threshold']}，未即時推播）{len(near_miss)} 篇：")
        for pushes, title, source in near_miss[:10]:
            print(f"  - 推 {pushes}｜{title[:60]}（{source}）")
    print(f"彙總：新增待彙總 {digest_queued}，本輪送出 {digest_sent}，待彙總 {len(history.digest_pending)}")
    if reminders_sent:
        print(f"⏰ 到期提醒已送出 {reminders_sent} 則")
    if deferred_counts:
        print("⏳ 延後到每日彙總：" + "，".join(f"{k} {v}" for k, v in deferred_counts.items()))
    if body_attempts:
        rate = body_ok * 100 // body_attempts
        body_line = f"PTT 內文抓取：嘗試 {body_attempts}，成功 {body_ok}（{rate}%），失敗 {body_attempts - body_ok}"
        print("📄 " + body_line)
        if body_attempts >= 3 and rate < 50:
            print("⚠️ 內文抓取成功率偏低：PTT 頁面結構可能改版，或被限流；通知會照常發送，只是缺少摘要與期限判斷。")
    else:
        body_line = "PTT 內文抓取：本輪沒有需要抓取的文章"
        print("📄 " + body_line)
    # 活動紀錄整輪只寫一次；寫入失敗只警告。之後才送每週摘要，讓摘要包含本輪紀錄。
    activity.flush()
    iso_week = now.isocalendar()
    week_key = f"{iso_week[0]}-W{iso_week[1]:02d}"
    if (not dry_run and activity_dir and config["weekly_summary_enabled"]
            and now.weekday() == config["weekly_summary_weekday"]
            and now.hour >= config["weekly_summary_hour"] and history.last_weekly != week_key):
        week_records = read_recent(activity_dir, now, 7)
        if not week_records:
            history.last_weekly = week_key  # 還沒有任何紀錄（剛部署）：略過本週，不每輪重試
        elif can_send():
            if send_notice(summarize_week(week_records, now)):
                history.last_weekly = week_key
                print("📊 每週摘要已送出")
        else:
            skipped += 1
    if not dry_run:
        history.save()
    write_step_summary([
        "### 全優惠監控執行摘要",
        *[f"- {name}：{item['status']}，抓到 {item['fetched']}，送達 {item['sent']}，待重試 {item['retry']}"
          for name, item in metrics.items()],
        f"- 發送嘗試 {attempts}，通知失敗 {send_errors}，待重試 {retry_total}",
        f"- {body_line}",
        "- 延後到彙總：" + ("，".join(f"{k} {v}" for k, v in deferred_counts.items()) or "無"),
        f"- 過期 {age_counts['expired']}，重複標題 {duplicate_titles + duplicate_cross}，截止日已過 {deadline_expired}",
        "- 規則擋下：" + ("，".join(f"{k} {v}" for k, v in blocked.most_common()) or "無"),
    ])
    # 1：通知出錯或所有來源都不可用；2：部分降級或達到預算；0：成功。
    article_unavailable = bool(sources) and all(metrics[name]["status"] == "failed" for name, _ in sources)
    code = 1 if send_errors or article_unavailable or (metrics and all(
        item["status"] == "failed" for item in metrics.values())) else 2 if degraded or skipped or health_deferred else 0
    # 設定檔有錯時，本輪雖然用備援設定跑完，仍回傳 1 讓 Actions 亮紅燈提醒你修正。
    if config_problem:
        code = 1
    # 選配 heartbeat：只有正常完成（0／2）才通報；失敗不影響退出碼。
    if heartbeat_url and not dry_run and code in (0, 2):
        try:
            fetch_text(heartbeat_url, timeout=10)
            print("💓 heartbeat 已送出")
        except Exception as exc:  # noqa: BLE001
            print(f"💓 heartbeat 失敗：{type(exc).__name__}（不影響本輪結果）")
    return code


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="全優惠即時監控與通知機器人")
    parser.add_argument("--config", default="config.json", help="設定檔路徑")
    parser.add_argument("--history", default=None, help="已推播紀錄路徑（預設 STATE_DIR 或目前目錄下的 sent_history.json）")
    parser.add_argument("--state-dir", default=None, help="狀態檔目錄（也可用環境變數 STATE_DIR）")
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

    state_dir = (args.state_dir or os.environ.get("STATE_DIR", "")).strip()
    history_path = args.history or (str(Path(state_dir) / "sent_history.json") if state_dir else "sent_history.json")
    price_path = str(Path(state_dir) / "price_state.json") if state_dir else "price_state.json"
    return run(
        config_path=args.config,
        history_path=history_path,
        price_state_path=price_path,
        # 切換到狀態目錄時，新位置沒有檔案就從舊位置（專案根目錄）遷移
        legacy_history_path="sent_history.json" if state_dir else None,
        legacy_price_state_path="price_state.json" if state_dir else None,
        # 上一份有效設定與活動紀錄只在有狀態目錄（STATE_DIR）時啟用；沒設定時行為與舊版相同。
        last_good_config_path=str(Path(state_dir) / "last_good_config.json") if state_dir else None,
        activity_dir=str(Path(state_dir) / "activity") if state_dir else None,
        discord_urgent_webhook_url=os.environ.get("DISCORD_WEBHOOK_URL_URGENT", "").strip(),
        heartbeat_url=os.environ.get("HEARTBEAT_URL", "").strip(),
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
