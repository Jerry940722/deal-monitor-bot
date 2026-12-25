"""單元測試：過濾、去重、history 上限、PTT/RSS 解析、Telegram 格式、主流程。

執行方式（在專案根目錄）：
    python -m unittest discover -s tests -v
"""

from __future__ import annotations

import io
import json
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from datetime import date, datetime
from unittest.mock import patch
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import main as bot_main  # noqa: E402
from deal_monitor.ai_summary import summarize_with_ai  # noqa: E402
from deal_monitor import notifiers  # noqa: E402
from deal_monitor.config import (  # noqa: E402
    DEFAULT_CONFIG,
    normalize_ptt_boards,
    normalize_rss_feeds,
)
from deal_monitor.filters import is_vip, should_notify  # noqa: E402
from deal_monitor.history import SentHistory  # noqa: E402
from deal_monitor.models import Article  # noqa: E402
from deal_monitor.price_watch import (  # noqa: E402
    PriceState,
    check_price_watches,
    extract_price,
)
from deal_monitor.sources.ptt import (  # noqa: E402
    board_source_name,
    format_ptt_date,
    parse_ptt_html,
    parse_push_count,
)
from deal_monitor.sources.rss import fetch_rss_articles, parse_feed_xml  # noqa: E402
from deal_monitor.telegram import format_message, format_plain_message  # noqa: E402

# 這些舊測試用真實時鐘，文章日期寫死為 2026-12-19：
# - 預設安靜時段（00:00–07:00）會讓它們在夜間失敗；
# - 預設只收 7 天內的文章，日期一過就會被當成過期。
# 所以安排階段關閉安靜時段、放寬文章年齡上限（斷言不變），讓測試不隨真實時間腐壞。
CONFIG = dict(DEFAULT_CONFIG, quiet_hours={"enabled": False}, max_article_age_days=365)


def make_article(title: str, url: str = "https://example.com/1", **kwargs) -> Article:
    kwargs.setdefault("source", "PTT Lifeismoney 省錢板")
    kwargs.setdefault("published_at", "2026-12-19")
    return Article(title=title, url=url, **kwargs)


class FilterTests(unittest.TestCase):
    def test_info_tag_passes_even_with_few_pushes(self):
        article = make_article("[情報] 超商咖啡買一送一", push_count=3)
        self.assertTrue(should_notify(article, CONFIG))

    def test_hot_article_passes_without_info_tag(self):
        article = make_article("[心得] 這家店真的便宜", push_count=21)
        self.assertTrue(should_notify(article, CONFIG))

    def test_push_exactly_at_threshold_does_not_pass(self):
        # 規則是「大於 20」，剛好 20 不算熱門
        article = make_article("[心得] 普通文章", push_count=20)
        self.assertFalse(should_notify(article, CONFIG))

    def test_blacklist_blocks_even_info_and_vip(self):
        for title in (
            "[情報] 星巴克免費喝（地區限定）",
            "[情報] foodpanda 請益",
            "[情報] Bug價 討論串",
        ):
            with self.subTest(title=title):
                article = make_article(title, push_count=99)
                self.assertFalse(should_notify(article, CONFIG))

    def test_vip_keywords(self):
        for title in (
            "[情報] Foodpanda 五折碼",
            "[情報] 星巴克買一送一",
            "[情報] 官網 Bug價 快搶",
            "[情報] 免費兌換券",
            "[情報] 0元免運",
            "[情報] 0 元入手",
        ):
            with self.subTest(title=title):
                self.assertTrue(is_vip(make_article(title, push_count=1), CONFIG))

    def test_zero_yuan_does_not_match_100_yuan(self):
        article = make_article("[情報] 耳機只要100元", push_count=1)
        self.assertFalse(is_vip(article, CONFIG))

    def test_rss_article_passes_without_push_count(self):
        article = make_article(
            "本週優惠整理",
            source="某某優惠部落格",
            push_count=None,
            require_info_or_hot=False,
        )
        self.assertTrue(should_notify(article, CONFIG))

    def test_rss_blacklist_still_blocks(self):
        article = make_article(
            "優惠請益專區",
            source="某某優惠部落格",
            push_count=None,
            require_info_or_hot=False,
        )
        self.assertFalse(should_notify(article, CONFIG))


class HistoryTests(unittest.TestCase):
    def test_keep_only_latest_500(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "sent_history.json"
            history = SentHistory(path, limit=500)
            for i in range(600):
                history.add(f"https://example.com/{i}")
            self.assertEqual(len(history.urls), 500)
            self.assertNotIn("https://example.com/0", history)
            self.assertIn("https://example.com/599", history)
            history.mark_initialized()
            history.save()
            reloaded = SentHistory(path, limit=500)
            self.assertTrue(reloaded.initialized)
            self.assertEqual(len(reloaded.urls), 500)

    def test_add_duplicate_is_ignored(self):
        with tempfile.TemporaryDirectory() as tmp:
            history = SentHistory(Path(tmp) / "h.json", limit=500)
            self.assertTrue(history.add("https://example.com/a"))
            self.assertFalse(history.add("https://example.com/a"))
            self.assertEqual(len(history.urls), 1)

    def test_legacy_list_format_loads(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "h.json"
            path.write_text(json.dumps(["https://example.com/old"]), encoding="utf-8")
            history = SentHistory(path, limit=500)
            self.assertTrue(history.initialized)
            self.assertIn("https://example.com/old", history)


class PttParseTests(unittest.TestCase):
    SAMPLE_HTML = """
    <div class="btn-group btn-group-paging">
      <a class="btn wide" href="/bbs/Lifeismoney/index4000.html">上頁</a>
      <a class="btn wide" href="/bbs/Lifeismoney/index.html">最新</a>
    </div>
    <div class="r-ent">
      <div class="nrec"><span class="hl f3">爆</span></div>
      <div class="title"><a href="/bbs/Lifeismoney/M.1.A.111.html">[情報] 星巴克買一送一</a></div>
      <div class="meta"><div class="author">alice</div>
      <div class="date">12/19</div></div>
    </div>
    <div class="r-ent">
      <div class="nrec"><span class="hl f2">25</span></div>
      <div class="title"><a href="/bbs/Lifeismoney/M.2.A.222.html">[心得] 超商優惠</a></div>
      <div class="meta"><div class="author">bob</div>
      <div class="date">12/19</div></div>
    </div>
    <div class="r-ent">
      <div class="nrec"></div>
      <div class="title">(本文已被刪除) [carol]</div>
      <div class="meta"><div class="author">-</div>
      <div class="date">12/18</div></div>
    </div>
    """

    def test_parse_push_count(self):
        self.assertEqual(parse_push_count(""), 0)
        self.assertEqual(parse_push_count("7"), 7)
        self.assertEqual(parse_push_count("爆"), 100)
        self.assertEqual(parse_push_count("X2"), -2)
        self.assertEqual(parse_push_count("XX"), -10)

    def test_format_ptt_date(self):
        self.assertEqual(
            format_ptt_date("12/19", today=date(2026, 12, 19)), "2026-12-19"
        )
        # 跨年：1 月看到 12 月的文章要算去年
        self.assertEqual(
            format_ptt_date("12/31", today=date(2027, 1, 1)), "2026-12-31"
        )

    def test_parse_list_html(self):
        articles, prev_url = parse_ptt_html(
            self.SAMPLE_HTML, today=date(2026, 12, 19)
        )
        # 已刪除的文章被跳過，只剩 2 篇
        self.assertEqual(len(articles), 2)
        self.assertEqual(articles[0].title, "[情報] 星巴克買一送一")
        self.assertEqual(articles[0].push_count, 100)
        self.assertEqual(
            articles[0].url, "https://www.ptt.cc/bbs/Lifeismoney/M.1.A.111.html"
        )
        self.assertEqual(articles[0].published_at, "2026-12-19")
        self.assertEqual(articles[0].category, "[情報]")
        self.assertEqual(articles[1].push_count, 25)
        self.assertEqual(
            prev_url, "https://www.ptt.cc/bbs/Lifeismoney/index4000.html"
        )


class RssParseTests(unittest.TestCase):
    RSS_XML = """<?xml version="1.0" encoding="UTF-8"?>
    <rss version="2.0"><channel>
      <title>優惠部落格</title>
      <item>
        <title>最新優惠：免費兌換</title>
        <link>https://blog.example.com/new</link>
        <pubDate>Sat, 19 Dec 2026 12:00:00 +0800</pubDate>
        <description>&lt;p&gt;限時&lt;b&gt;免費&lt;/b&gt;活動&lt;/p&gt;</description>
      </item>
      <item>
        <title>較舊的優惠</title>
        <link>https://blog.example.com/old</link>
        <pubDate>Fri, 18 Dec 2026 09:30:00 +0800</pubDate>
      </item>
    </channel></rss>
    """

    ATOM_XML = """<?xml version="1.0" encoding="UTF-8"?>
    <feed xmlns="http://www.w3.org/2005/Atom">
      <entry>
        <title>Atom 優惠文章</title>
        <link rel="alternate" href="https://atom.example.com/post1"/>
        <published>2026-12-19T04:00:00Z</published>
        <summary>摘要內容</summary>
      </entry>
    </feed>
    """

    def test_parse_rss(self):
        articles = parse_feed_xml(self.RSS_XML, feed_name="優惠部落格")
        self.assertEqual(len(articles), 2)
        # 回傳順序由舊到新
        self.assertEqual(articles[0].url, "https://blog.example.com/old")
        self.assertEqual(articles[1].url, "https://blog.example.com/new")
        self.assertEqual(articles[1].published_at, "2026-12-19 12:00")
        self.assertEqual(articles[1].description, "限時 免費 活動")
        self.assertIsNone(articles[1].push_count)

    def test_parse_atom(self):
        articles = parse_feed_xml(self.ATOM_XML, feed_name="Atom 部落格")
        self.assertEqual(len(articles), 1)
        self.assertEqual(articles[0].url, "https://atom.example.com/post1")
        # UTC 04:00 = 台北時間 12:00
        self.assertEqual(articles[0].published_at, "2026-12-19 12:00")

    def test_one_bad_feed_does_not_break_others(self):
        feeds = normalize_rss_feeds(
            [
                {"name": "壞掉的 feed", "url": "https://bad.example.com/feed"},
                {"name": "好的 feed", "url": "https://good.example.com/feed"},
            ]
        )

        def fake_fetch(url, headers=None, timeout=20):
            if "bad" in url:
                raise OSError("連線失敗")
            return self.RSS_XML

        articles, errors = fetch_rss_articles(feeds, fetch=fake_fetch)
        self.assertEqual(len(articles), 2)
        self.assertEqual(len(errors), 1)


class TelegramFormatTests(unittest.TestCase):
    def test_vip_message_format(self):
        article = make_article(
            "[情報] 星巴克買一送一 <限時>",
            url="https://www.ptt.cc/bbs/Lifeismoney/M.1.html",
            push_count=100,
        )
        message = format_message(article, CONFIG)
        self.assertIn("🔥【重點優惠】", message)
        self.assertIn("🏷️ 分類：[情報]", message)
        self.assertIn("📌 標題：[情報] 星巴克買一送一 &lt;限時&gt;", message)
        self.assertIn("🌐 來源：PTT Lifeismoney 省錢板", message)
        self.assertIn("🕒 發布時間：2026-12-19", message)
        self.assertIn("👍 推文數：爆（100+）", message)
        self.assertIn(
            '<a href="https://www.ptt.cc/bbs/Lifeismoney/M.1.html">查看原文</a>',
            message,
        )

    def test_normal_message_has_no_vip_header(self):
        article = make_article("[情報] 超商咖啡特價", push_count=5)
        message = format_message(article, CONFIG)
        self.assertIn("📢【新優惠】", message)
        self.assertNotIn("🔥【重點優惠】", message)

    def test_ai_summary_stub_returns_empty(self):
        self.assertEqual(summarize_with_ai("任意文章內容"), "")


class MainFlowTests(unittest.TestCase):
    def setUp(self):
        clock = patch.object(bot_main, "datetime")
        clock.start().now.return_value = datetime(2026, 12, 19, 16, tzinfo=bot_main.TAIPEI)
        self.addCleanup(clock.stop)
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        tmp_path = Path(self.tmp.name)
        self.config_path = str(tmp_path / "config.json")
        self.history_path = str(tmp_path / "sent_history.json")
        Path(self.config_path).write_text(
            json.dumps(CONFIG, ensure_ascii=False), encoding="utf-8"
        )
        self.sent: list[str] = []

    def run_bot(self, articles, **kwargs) -> int:
        kwargs.setdefault("config_path", self.config_path)
        kwargs.setdefault("history_path", self.history_path)
        kwargs.setdefault("bot_token", "fake-token")
        kwargs.setdefault("chat_id", "12345")
        kwargs.setdefault("sources", [("假來源", lambda: articles)])
        kwargs.setdefault("sender", self.sent.append)
        with redirect_stdout(io.StringIO()):
            return bot_main.run(**kwargs)

    def test_first_run_only_builds_baseline_then_new_article_notifies_once(self):
        old = make_article("[情報] 舊優惠", url="https://example.com/old", push_count=1)
        # 第一次執行：只建立基準，不推播
        self.assertEqual(self.run_bot([old]), 0)
        self.assertEqual(self.sent, [])
        history = SentHistory(self.history_path, limit=500)
        self.assertTrue(history.initialized)
        self.assertIn("https://example.com/old", history.baseline_urls[old.source])

        # 第二次執行：新文章推播一次，舊文章不重複
        new = make_article("[情報] 新優惠", url="https://example.com/new", push_count=1)
        self.assertEqual(self.run_bot([old, new]), 0)
        self.assertEqual(len(self.sent), 1)
        self.assertIn("新優惠", self.sent[0])

        # 第三次執行：都推過了，不再推播
        self.assertEqual(self.run_bot([old, new]), 0)
        self.assertEqual(len(self.sent), 1)

    def test_dry_run_without_secrets_does_not_send_or_write_history(self):
        article = make_article("[情報] 測試優惠", push_count=1)
        with redirect_stdout(io.StringIO()) as output:
            code = bot_main.run(
                config_path=self.config_path,
                history_path=self.history_path,
                bot_token="",
                chat_id="",
                sources=[("假來源", lambda: [article])],
            )
        self.assertEqual(code, 0)
        self.assertIn("dry-run", output.getvalue())
        # 沒有 Secrets 的 dry-run 不能把基準寫掉，之後設好 Secrets 還能正常建立
        self.assertFalse(Path(self.history_path).exists())

    def test_failed_source_does_not_break_other_sources(self):
        article = make_article("[情報] 來自正常來源", push_count=1)
        # 先用同來源的舊文章建立基準
        self.run_bot([make_article("[情報] 舊文章", url="https://example.com/before", push_count=1)])
        self.sent.clear()

        def broken_source():
            raise OSError("來源掛了")

        with redirect_stdout(io.StringIO()):
            code = bot_main.run(
                config_path=self.config_path,
                history_path=self.history_path,
                bot_token="fake-token",
                chat_id="12345",
                sources=[("壞來源", broken_source), ("好來源", lambda: [article])],
                sender=self.sent.append,
            )
        self.assertEqual(code, 2)
        self.assertEqual(len(self.sent), 1)

    def test_new_source_first_round_only_builds_baseline(self):
        # 先用 PTT 來源建立基準
        ptt_old = make_article("[情報] PTT 舊優惠", url="https://example.com/ptt-old", push_count=1)
        self.run_bot([ptt_old])
        self.assertEqual(self.sent, [])

        # 之後新增 RSS 來源：它現有的文章第一輪只建基準、不洗版；
        # 同一輪 PTT 的新文章照常推播
        rss_old = make_article(
            "RSS 現有優惠",
            url="https://example.com/rss-old",
            source="某某優惠部落格",
            push_count=None,
            require_info_or_hot=False,
        )
        ptt_new = make_article("[情報] PTT 新優惠", url="https://example.com/ptt-new", push_count=1)
        self.run_bot([ptt_old, rss_old, ptt_new])
        self.assertEqual(len(self.sent), 1)
        self.assertIn("PTT 新優惠", self.sent[0])

        # 下一輪 RSS 有新文章就正常推播
        rss_new = make_article(
            "RSS 新優惠",
            url="https://example.com/rss-new",
            source="某某優惠部落格",
            push_count=None,
            require_info_or_hot=False,
        )
        self.run_bot([rss_old, rss_new])
        self.assertEqual(len(self.sent), 2)
        self.assertIn("RSS 新優惠", self.sent[1])

    def test_send_failure_is_not_marked_as_sent(self):
        article = make_article("[情報] 會失敗的優惠", push_count=1)
        # 先用同來源的舊文章建立基準
        self.run_bot([make_article("[情報] 舊文章", url="https://example.com/before", push_count=1)])

        def failing_sender(text):
            raise RuntimeError("Telegram 掛了")

        code = self.run_bot([article], sender=failing_sender)
        self.assertEqual(code, 1)
        history = SentHistory(self.history_path, limit=500)
        self.assertNotIn(article.url, history)


class MultiBoardAndChannelTests(unittest.TestCase):
    def test_normalize_ptt_boards(self):
        self.assertEqual(
            normalize_ptt_boards({"ptt_boards": ["Lifeismoney", "creditcard", "Lifeismoney", ""]}),
            ["Lifeismoney", "creditcard"],
        )
        # 沒設 ptt_boards 時退回舊版單一看板
        self.assertEqual(normalize_ptt_boards({"ptt_board": "CVS"}), ["CVS"])
        self.assertEqual(normalize_ptt_boards({}), [])

    def test_board_source_name(self):
        self.assertEqual(board_source_name("Lifeismoney"), "PTT Lifeismoney 省錢板")
        self.assertEqual(board_source_name("creditcard"), "PTT creditcard 信用卡板")
        self.assertEqual(board_source_name("UnknownBoard"), "PTT UnknownBoard")

    def test_plain_message_format(self):
        article = make_article(
            "[情報] 星巴克買一送一",
            url="https://www.ptt.cc/bbs/Starbucks/M.1.html",
            source="PTT Starbucks 星巴克板",
            push_count=30,
        )
        message = format_plain_message(article, CONFIG)
        self.assertIn("🔥【重點優惠】", message)
        self.assertIn("🌐 來源：PTT Starbucks 星巴克板", message)
        self.assertIn("🔗 原文：https://www.ptt.cc/bbs/Starbucks/M.1.html", message)
        self.assertNotIn("<a href", message)

    def test_build_channels_only_includes_configured(self):
        channels = notifiers.build_channels(
            CONFIG, discord_webhook_url="https://discord.example/webhook"
        )
        self.assertEqual([c.name for c in channels], ["Discord"])
        channels = notifiers.build_channels(
            CONFIG, bot_token="t", chat_id="1", ntfy_topic="my-secret-topic"
        )
        self.assertEqual([c.name for c in channels], ["Telegram", "ntfy"])
        self.assertEqual(notifiers.build_channels(CONFIG), [])

    def test_discord_and_ntfy_payloads(self):
        sent = []
        original = notifiers._post_json
        notifiers._post_json = lambda url, payload, timeout=20: sent.append((url, payload))
        try:
            notifiers.send_discord_message("https://discord.example/hook", "hello")
            notifiers.send_ntfy_message(
                "my-topic", "標題", "內容", click_url="https://example.com/a"
            )
        finally:
            notifiers._post_json = original
        self.assertEqual(sent[0], ("https://discord.example/hook", {"content": "hello", "allowed_mentions": {"parse": []}}))
        self.assertEqual(sent[1][0], "https://ntfy.sh/")
        self.assertEqual(sent[1][1]["topic"], "my-topic")
        self.assertEqual(sent[1][1]["click"], "https://example.com/a")

    def test_partial_channel_failure_still_marks_sent(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            config_path = str(tmp_path / "config.json")
            history_path = str(tmp_path / "sent_history.json")
            Path(config_path).write_text(
                json.dumps(CONFIG, ensure_ascii=False), encoding="utf-8"
            )
            old = make_article("[情報] 舊優惠", url="https://example.com/old", push_count=1)
            new = make_article("[情報] 新優惠", url="https://example.com/new", push_count=1)
            received = []

            def broken(article, summary):
                raise RuntimeError("管道掛了")

            channels = [
                notifiers.Channel("壞管道", broken, lambda: None),
                notifiers.Channel(
                    "好管道",
                    lambda article, summary: received.append(article.title),
                    lambda: None,
                ),
            ]
            with redirect_stdout(io.StringIO()):
                bot_main.run(
                    config_path=config_path,
                    history_path=history_path,
                    sources=[("假來源", lambda: [old])],
                    channels=channels,
                )
                code = bot_main.run(
                    config_path=config_path,
                    history_path=history_path,
                    sources=[("假來源", lambda: [old, new])],
                    channels=channels,
                )
            self.assertEqual(code, 0)
            self.assertEqual(received, ["[情報] 新優惠"])
            self.assertIn("https://example.com/new", SentHistory(history_path, limit=500))


class PriceWatchTests(unittest.TestCase):
    def test_extract_price_from_ld_json(self):
        html = (
            '<script type="application/ld+json">'
            '{"@type":"Product","offers":{"@type":"Offer","price":"1207"}}'
            "</script>"
        )
        self.assertEqual(extract_price(html), 1207)

    def test_extract_price_from_meta_and_label(self):
        self.assertEqual(
            extract_price('<meta property="product:price:amount" content="1,388">'),
            1388,
        )
        self.assertEqual(extract_price("<div>促銷價 1,207 元</div>"), 1207)
        self.assertIsNone(extract_price("<div>沒有價格</div>"))

    def test_extract_lowest_price(self):
        html = "<div>KM-VB14Q NT$1,550</div><div>KM-VB14Q NT$1,207</div><div>運費 NT$60</div>"
        self.assertEqual(extract_price(html, mode="lowest", keyword="KM-VB14Q"), 1207)

    def test_target_price_alert_and_no_repeat(self):
        with tempfile.TemporaryDirectory() as tmp:
            state = PriceState(Path(tmp) / "price_state.json")
            watch = [{
                "name": "測試商品",
                "url": "https://example.com/item",
                "target_price": 1100,
            }]
            pages = iter(["<div>售價 1,207 元</div>", "<div>售價 1,099 元</div>",
                          "<div>售價 1,099 元</div>", "<div>售價 999 元</div>"])
            fetch = lambda url, headers=None, timeout=20: next(pages)  # noqa: E731
            with redirect_stdout(io.StringIO()):
                self.assertEqual(check_price_watches(watch, state, fetch=fetch), [])
                alerts = check_price_watches(watch, state, fetch=fetch)
                self.assertEqual(len(alerts), 1)
                self.assertEqual(alerts[0].price_info["price"], 1099)
                # 同價格不重複通知；再降價才再通知
                self.assertEqual(check_price_watches(watch, state, fetch=fetch), [])
                alerts = check_price_watches(watch, state, fetch=fetch)
                self.assertEqual(len(alerts), 1)
                self.assertEqual(alerts[0].price_info["previous_price"], 1099)

    def test_price_alert_message_format(self):
        article = make_article(
            "聲寶 IH 爐 現在 NT$1,099",
            url="https://feebee.com.tw/s/KM-VB14Q/",
            source="飛比價格",
            category="[價格提醒]",
            price_info={"price": 1099, "target_price": 1100, "previous_price": 1207},
        )
        message = format_plain_message(article, CONFIG)
        self.assertIn("💰【價格提醒】", message)
        self.assertIn("🏷️ 現價：NT$1,099", message)
        self.assertIn("🎯 目標價：NT$1,100", message)
        self.assertIn("降了 NT$108", message)




class ReviewRegressionTests(unittest.TestCase):
    setUp = MainFlowTests.setUp
    run_bot = MainFlowTests.run_bot
    def test_large_baseline_does_not_evict_or_replay(self):
        old = [make_article("[情報] 舊", url=f"https://example.com/{i}") for i in range(510)]
        self.assertEqual(self.run_bot(old), 0)
        self.assertEqual(self.run_bot(old), 0)
        self.assertEqual(self.sent, [])

    def test_empty_configured_feed_baseline(self):
        from unittest.mock import patch
        Path(self.config_path).write_text(json.dumps({
            "ptt_boards": [], "rss_feeds": ["https://example.com/feed"]
        }))
        with patch.object(bot_main, "fetch_text", side_effect=["<rss><channel/></rss>", RssParseTests.RSS_XML]):
            for _ in range(2):
                self.assertEqual(bot_main.run(config_path=self.config_path,
                                              history_path=self.history_path, sender=self.sent.append), 0)
        self.assertEqual(len(self.sent), 2)

    def test_prices_run_even_if_articles_fail_and_retry_at_same_price(self):
        from unittest.mock import patch
        from deal_monitor import price_watch
        path = str(Path(self.history_path).with_name("prices.json"))
        url = "https://example.com/product"
        Path(self.config_path).write_text(json.dumps({"price_watches": [{"url": url, "keyword": "商品型號", "target_price": 500}]}))
        def fail(*args):
            raise OSError("offline")
        def prices(watches, state, **kwargs):
            return price_watch.check_price_watches(watches, state, fetch=lambda _: '<meta property="product:price:amount" content="499">')
        with patch.object(bot_main, "check_price_watches", side_effect=prices):
            self.assertEqual(self.run_bot([], sources=[("offline", fail)], sender=fail, price_state_path=path), 1)
            self.assertNotIn(url, PriceState(path).data)
            self.assertEqual(self.run_bot([], sources=[("offline", fail)], price_state_path=path), 1)
            self.assertEqual(PriceState(path).data[url]["last_alerted_price"], 499)
        self.assertEqual(len(self.sent), 1)

    def test_discord_only_retries_bounded_rate_limit(self):
        from unittest.mock import patch
        for status, expected in ((429, 2), (503, 1)):
            with self.subTest(status=status):
                error = notifiers.DeliveryError(f"HTTP {status}")
                error.status, error.retry_after = status, "0.25"
                with patch.object(notifiers, "_post_json", side_effect=[error, None]) as post, patch.object(notifiers.time, "sleep"):
                    if status == 429:
                        notifiers.send_discord_message("https://discord.example/webhook", "hello")
                    else:
                        with self.assertRaises(notifiers.DeliveryError):
                            notifiers.send_discord_message("https://discord.example/webhook", "hello")
                    self.assertEqual(post.call_count, expected)

    def test_price_ignores_shipping_and_hidden_script(self):
        page = '<div>KM-VB14Q NT$1,207</div><div>KM-VB14Q 運費 NT$150</div><script>"NT$100"</script>'
        self.assertEqual(extract_price(page, "lowest", "KM-VB14Q"), 1207)
        self.assertIsNone(extract_price('<div>售價 1200</div><div>促銷價 900</div>'))

    def test_invalid_fetch_scheme_rejected_before_connection(self):
        from unittest.mock import patch
        from deal_monitor import http_client
        with patch.object(http_client._OPENER, "open") as opener:
            with self.assertRaises(ValueError):
                http_client.fetch_text("ftp://example.com/feed")
            opener.assert_not_called()


if __name__ == "__main__":
    unittest.main()
