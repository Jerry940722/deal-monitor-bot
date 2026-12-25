"""第二輪複審的離線回歸測試。"""

import contextlib
from decimal import Decimal
import io
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import main
from deal_monitor.config import load_config
from deal_monitor.history import SentHistory
from deal_monitor.models import Article
from deal_monitor.notifiers import _discord_content
from deal_monitor.price_watch import PriceState, check_price_watches, extract_price
from deal_monitor.sources.ptt import fetch_ptt_articles
from test_deal_monitor import PttParseTests


class SecondReviewTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.config = self.root / "config.json"
        self.history = self.root / "sent_history.json"
        self.prices = self.root / "price_state.json"
        self.sent = []
        self.write_config(max_notifications=600)

    def write_config(self, **items):
        # 這組測試用真實時鐘；預設安靜時段（00:00–07:00）會讓夜間執行失敗，所以安排階段關閉（斷言不變）
        self.config.write_text(json.dumps({"ptt_boards": [], "quiet_hours": {"enabled": False}, **items}))

    def run_bot(self, sources=(), **kwargs):
        kwargs.setdefault("sender", self.sent.append)
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = main.run(config_path=str(self.config), history_path=str(self.history),
                            price_state_path=str(self.prices), sources=list(sources), **kwargs)
        return code, out.getvalue()

    def seed(self, source):
        state = SentHistory(self.history)
        state.mark_initialized()
        state.mark_source_baselined(source)
        state.save()

    def test_510_notifications_do_not_replay(self):
        # 這個測試驗證 500 筆歷史不重推；一次 510 則遠超過每日上限，所以在安排階段關閉每日上限
        self.write_config(max_notifications=600, daily_notification_limit=0)
        self.seed("板")
        articles = [Article(f"[情報] 商品 {i}", f"https://example.com/{i}", "板") for i in range(510)]
        sizes = []
        for _ in range(3):
            before = len(self.sent)
            self.assertEqual(self.run_bot([("板", lambda: articles)])[0], 0)
            sizes.append(len(self.sent) - before)
        self.assertEqual(sizes, [510, 0, 0])
        h = SentHistory(self.history)
        self.assertEqual(len(h.urls), 500)
        self.assertEqual(len(h.window_processed["板"]), 510)
        self.run_bot([("板", lambda: articles[10:])])
        self.assertEqual(len(SentHistory(self.history).window_processed["板"]), 500)

    def test_unsent_and_not_yet_hot_are_not_processed(self):
        self.seed("板")
        fail = Article("[情報] 失敗", "https://example.com/f", "板")
        hot = Article("普通", "https://example.com/h", "板", push_count=20)
        def offline(_):
            raise OSError()
        self.assertEqual(self.run_bot([("板", lambda: [fail, hot])], sender=offline)[0], 1)
        self.assertFalse(SentHistory(self.history).window_processed.get("板"))
        hot.push_count = 21
        self.run_bot([("板", lambda: [fail, hot])])
        self.assertEqual(len(self.sent), 2)

    def test_price_fixtures(self):
        page = "<div><h2>KM-VB14Q</h2><span>NT$1,290</span></div><div>推薦商品 NT$399</div>"
        self.assertEqual(extract_price(page, "lowest", "KM-VB14Q"), 1290)
        self.assertIsNone(extract_price(page, "lowest", "OTHER"))
        self.assertIsNone(extract_price("<div>KM-VB14Q<div>推薦商品 NT$399</div></div>",
                                        "lowest", "KM-VB14Q"))
        self.assertIsNone(extract_price('<div>KM-VB14Q NT$1,29</div>', "lowest", "KM-VB14Q"))
        self.assertIsNone(extract_price('<meta content="12" property="product:price:amount">'
                                        '<meta content="USD" property="product:price:currency">'))
        self.assertEqual(extract_price('<div>售價 1099.99 元</div>'), Decimal("1099.99"))
        watch = {"url": "https://example.com/a", "keyword": "KM-VB14Q", "target_price": 1099}
        state = PriceState(self.prices)
        self.assertEqual(check_price_watches([watch], state, fetch=lambda _: '<div>售價 1099.99 元</div>'), [])
        self.assertIsNone(state.data[watch["url"]]["last_alerted_price"])
        previous = state.data.copy()
        self.assertEqual(check_price_watches([{**watch, "extract": "lowest"}], state,
                                             fetch=lambda _: '<div>其他型號 NT$399</div>'), [])
        self.assertEqual(state.data, previous)

    def test_cli_test_message_requires_channel_unless_explicit_preview(self):
        with patch.dict(main.os.environ, {}, clear=True), contextlib.redirect_stdout(io.StringIO()) as out:
            self.assertEqual(main.main(["--config", str(self.config), "--test-message"]), 1)
            self.assertIn("DISCORD_WEBHOOK_URL", out.getvalue())
            self.assertNotIn("[dry-run]", out.getvalue())
            self.assertEqual(main.main(["--config", str(self.config), "--test-message", "--dry-run"]), 0)

    def test_config_error_before_network_and_no_url_in_error(self):
        self.write_config(price_watches=[{"url": "https://example.com/secret", "keyword": "型號", "target_price": "bad"}])
        with patch.object(main, "check_price_watches") as fetch:
            code, log = self.run_bot()
            fetch.assert_not_called()
        self.assertEqual(code, 1)
        self.assertIn("price_watches[0].target_price", log)
        self.assertNotIn("secret", log)
        self.config.write_text("{")
        with self.assertRaises(ValueError):
            load_config(self.config)
        self.config.unlink()
        self.assertIn("ptt_pages", load_config(self.config))

    def test_bad_state_preserved_before_network(self):
        for path, invalid in ((self.history, '{"initialized":true,"urls":"bad"}'),
                              (self.prices, '{"version":1,"items":{"x":{}}}')):
            with self.subTest(path=path.name):
                path.write_text(invalid)
                called = []
                code, log = self.run_bot([("板", lambda: called.append(True))])
                self.assertEqual(code, 1)
                self.assertIn(path.name, log)
                self.assertEqual(path.read_text(), invalid)
                self.assertFalse(called)
                path.unlink()
        SentHistory(self.history).save()
        PriceState(self.prices).save()
        for path in (self.history, self.prices):
            self.assertEqual(json.loads(path.read_text())["version"], 1)

    def test_partial_ptt_uses_homepage_only_for_existing_baseline(self):
        from datetime import datetime
        from deal_monitor.sources import ptt

        for module in (main, ptt):
            clock = patch.object(module, "datetime")
            clock.start().now.return_value = datetime(2026, 12, 19, 16, tzinfo=main.TAIPEI)
            self.addCleanup(clock.stop)
        name = main.board_source_name("Lifeismoney")
        def source():
            def fetch(url, **kwargs):
                if url.endswith("/index.html"):
                    return PttParseTests.SAMPLE_HTML
                raise OSError()
            return fetch_ptt_articles(pages=2, fetch=fetch)
        code, log = self.run_bot([(name, source)])
        self.assertEqual(code, 2)
        self.assertIn("degraded", log)
        self.assertFalse(self.sent)
        self.assertNotIn(name, SentHistory(self.history).baselined_sources)
        self.seed(name)
        self.assertEqual(self.run_bot([(name, source)])[0], 2)
        self.assertEqual(len(self.sent), 2)

    def test_discord_preserves_link_and_counts_utf16(self):
        link = "🔗 原文：https://example.com/a?x=1"
        result = _discord_content("📌 標題：" + "🎁" * 2000 + "\n📝 摘要：" + "字" * 2000 + "\n" + link)
        self.assertLessEqual(len(result.encode("utf-16-le")) // 2, 2000)
        self.assertTrue(result.endswith(link))

    def test_budget_and_notification_cap_report_deferred_work(self):
        self.seed("板")
        self.write_config(run_budget_seconds=5, max_notifications=1)
        articles = [Article(f"[情報] 商品 {i}", f"https://example.com/{i}", "板") for i in range(3)]
        code, log = self.run_bot([("板", lambda: articles)])
        self.assertEqual(code, 2)
        self.assertIn("延後通知 2", log)
        self.assertEqual(len(self.sent), 1)
        self.assertEqual(len(SentHistory(self.history).window_processed["板"]), 1)
        with patch.object(main, "monotonic", side_effect=[0, 6]):
            code, log = self.run_bot([("板", lambda: self.fail("不應抓取"))])
        self.assertEqual(code, 2)
        self.assertIn("預算延後來源 1", log)

    def test_health_alert_once_at_three_and_once_on_recovery(self):
        def fail():
            raise OSError()
        with patch.object(main, "send_discord_message") as alert:
            for i in range(4):
                code, log = self.run_bot([("故障", fail), ("正常", lambda: [])], discord_webhook_url="mock")
                self.assertEqual(code, 2)
                self.assertIn("故障：failed", log)
                self.assertEqual(alert.call_count, int(i >= 2))
            for _ in range(2):
                self.assertEqual(self.run_bot([("故障", lambda: [])], discord_webhook_url="mock")[0], 0)
            self.assertEqual(alert.call_count, 2)
            self.assertIn("已恢復", alert.call_args.args[1])

    def test_pr_workflow_matrix_and_read_only(self):
        workflow = (Path(__file__).resolve().parents[1] / ".github/workflows/pr-tests.yml").read_text()
        for token in ("pull_request:", "contents: read", "'3.10'", "'3.11'", "persist-credentials: false"):
            self.assertIn(token, workflow)
        self.assertNotIn("secrets.", workflow)
        self.assertNotIn("pull_request_target", workflow)


    def test_fetch_budget_reserves_time_and_does_not_count_deferred(self):
        self.seed("首頁")
        state = SentHistory(self.history)
        state.source_health["未開始"] = {"failures": 2, "alerted": False}
        state.save()
        now = [0]
        offer = Article("[情報] 商品", "https://example.com/new", "首頁")

        def slow():
            now[0] = 120
            return []

        with patch.object(main, "monotonic", side_effect=lambda: now[0]), \
             patch.object(main, "send_discord_message") as alert:
            code, log = self.run_bot([
                ("首頁", lambda: [offer]), ("慢來源", slow),
                ("未開始", lambda: self.fail("不應開始抓取")),
            ], discord_webhook_url="mock")
        self.assertEqual(code, 2)
        self.assertEqual(len(self.sent), 1)
        self.assertIn("未開始：deferred", log)
        self.assertEqual(SentHistory(self.history).source_health["未開始"]["failures"], 2)
        alert.assert_not_called()

    def test_duplicate_rss_url_stops_before_network(self):
        self.write_config(rss_feeds=["https://Example.com/feed/", {"url": "https://example.COM/feed"}])
        self.assert_duplicate_stops("rss_feeds[1].url")

    def test_duplicate_price_url_stops_before_network(self):
        self.write_config(price_watches=[{"url": "https://Example.com/product/", "keyword": "A"},
                                         {"url": "https://example.com/product", "keyword": "B"}])
        self.assert_duplicate_stops("price_watches[1].url")

    def assert_duplicate_stops(self, field):
        with patch.object(main, "fetch_text") as fetch, patch.object(main, "build_sources") as build:
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                result = main.run(config_path=str(self.config), history_path=str(self.history),
                                  price_state_path=str(self.prices), sender=self.sent.append)
            self.assertEqual(result, 1)  # 設定有錯：本輪用備援設定跑完，但退出碼仍為 1
            fetch.assert_not_called()  # 壞設定裡的網址一個都不會被請求
            # P6：不再整輪停擺。改以沒有壞項目的備援設定建立來源（這裡是內建預設，沒有 RSS／價格項目）
            build.assert_called_once()
            self.assertEqual(build.call_args.args[0]["rss_feeds"], [])
            self.assertEqual(build.call_args.args[0]["price_watches"], [])
        self.assertIn(field, out.getvalue())
        self.assertNotIn("example.com", out.getvalue().lower())


class FeebeeRealPageStructureTests(unittest.TestCase):
    """飛比實頁結構：標題在 title 屬性、價格在 span.price 的 aria-label。"""

    def test_lowest_matches_title_attribute_and_price_span(self):
        from decimal import Decimal

        from deal_monitor.price_watch import extract_price

        html = (
            '<a class="items_link" href="https://feebee.com.tw/rd/x" '
            'title="推薦商品 KM-OTHER 電磁爐"></a>'
            '<span class="price ellipsis xlarge" aria-label="NT$399">399</span>'
            '<a class="items_link" href="https://feebee.com.tw/rd/y" '
            'title="SAMPO 聲寶 微電腦變頻IH電磁爐 KM-VB14Q 普通型"></a>'
            '<span class="price ellipsis xlarge" aria-label="NT$1,107">1,107</span>'
            '<a class="items_link" href="https://feebee.com.tw/rd/z" '
            'title="SAMPO 聲寶 KM-VB14Q 微電腦變頻IH電磁爐"></a>'
            '<span class="price ellipsis xlarge" aria-label="NT$1,550">1,550</span>'
        )
        self.assertEqual(
            extract_price(html, mode="lowest", keyword="KM-VB14Q"),
            Decimal("1107"),
        )


class DiscordUserAgentTests(unittest.TestCase):
    """Discord 會擋 Python-urllib 預設 User-Agent（HTTP 403），必須自訂。"""

    def test_post_json_sets_user_agent(self):
        from unittest import mock

        from deal_monitor import notifiers

        captured = {}

        def fake_urlopen(request, timeout=None):
            captured["ua"] = request.get_header("User-agent")
            return mock.MagicMock(__enter__=lambda s: s, __exit__=lambda *a: False)

        with mock.patch.object(notifiers.urllib.request, "urlopen", fake_urlopen):
            notifiers._post_json("https://discord.com/api/webhooks/1/x", {"content": "hi"})
        self.assertTrue(captured["ua"])
        self.assertNotIn("Python-urllib", captured["ua"])
