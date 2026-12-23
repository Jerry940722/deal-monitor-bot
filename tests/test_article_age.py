"""文章時效與同輪標題去重的離線回歸測試。"""

import io
import json
import tempfile
import unittest
from contextlib import redirect_stdout
from datetime import datetime, timedelta
from pathlib import Path
from unittest.mock import patch

import main
from deal_monitor.article_age import TAIPEI, parse_article_time
from deal_monitor.history import SentHistory
from deal_monitor.models import Article
from deal_monitor.sources.ptt import parse_ptt_html
from deal_monitor.sources.rss import parse_feed_xml


class ArticleAgeTests(unittest.TestCase):
    now = datetime(2026, 12, 23, 12, tzinfo=TAIPEI)

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        clock = patch.object(main, "datetime")
        clock.start().now.return_value = self.now
        self.addCleanup(clock.stop)
        self.sent = []
        self.url = "https://example.com/feed"
        self.feed = {"url": self.url, "name": "測試來源"}
        self.config = self.root / "config.json"
        self.history = self.root / "sent_history.json"
        self.set_config()

    def set_config(self, **overrides):
        self.config.write_text(json.dumps({"ptt_boards": [], "rss_feeds": [self.feed], **overrides}))

    def run_bot(self, *, xml=None, articles=None, existing=True, sender=None):
        sources = None if articles is None else [("PTT", lambda: articles)]
        log = io.StringIO()
        with patch.object(main, "fetch_text", return_value=xml), redirect_stdout(log):
            code = main.run(config_path=str(self.config), history_path=str(self.history),
                            price_state_path=str(self.root / "price_state.json"),
                            sender=sender or self.sent.append, sources=sources,
                            send_existing_on_first_run=existing)
        self.assertIn(code, (0, 1))
        return log.getvalue()

    def rss(self, rows):
        return "<rss><channel>" + "".join(
            f"<item><title>{title}</title><link>https://example.com/{i}</link>"
            f"<pubDate>{published}</pubDate></item>" for i, (title, published) in enumerate(rows)
        ) + "</channel></rss>"

    def article(self, key, published=None, title=None):
        return Article(title or f"[情報] {key}", f"https://example.com/{key}", "PTT",
                       published_time=published)

    def test_google_news_old_articles_are_not_sent_or_saved(self):
        xml = self.rss([("舊真航空", "Fri, 26 Feb 2016 04:00:00 GMT"),
                        ("舊虎航", "Sun, 24 Nov 2024 04:00:00 GMT"),
                        ("新優惠", "Wed, 23 Dec 2026 04:00:00 GMT")])
        log = self.run_bot(xml=xml)
        self.assertEqual(len(self.sent), 1)
        self.assertIn("過期 2", log)
        self.assertEqual(SentHistory(self.history).urls, ["https://example.com/2"])

    def test_age_and_future_boundaries(self):
        earliest = self.now - timedelta(days=7)
        latest = self.now + timedelta(days=1)
        tick = timedelta(microseconds=1)
        rows = [self.article("old", earliest - tick), self.article("edge", earliest),
                self.article("inside", earliest + tick), self.article("future-edge", latest),
                self.article("future-out", latest + tick)]
        log = self.run_bot(articles=rows)
        self.assertEqual(SentHistory(self.history).urls, [a.url for a in rows[1:4]])
        self.assertIn("過期 1，日期異常（未來） 1", log)

    def test_rss_atom_and_naive_time_normalization(self):
        xml = '<feed xmlns="http://www.w3.org/2005/Atom"><entry><title>促銷</title>' \
              '<link href="https://example.com/a"/><updated>2026-12-24T00:00:00Z</updated>' \
              '<published>2026-12-22T20:00:00-08:00</published></entry></feed>'
        entry = parse_feed_xml(xml, "來源")[0]
        self.assertEqual(entry.published_time, self.now)
        self.assertEqual(entry.published_time.tzinfo, TAIPEI)
        self.assertEqual(parse_article_time("Wed, 23 Dec 2026 04:00:00 GMT"), self.now)
        self.assertEqual(parse_article_time("2026-12-23T12:00:00"), self.now)

    def test_missing_and_invalid_dates_are_retained(self):
        log = self.run_bot(xml=self.rss([("沒日期", ""), ("格式錯", "invalid")]))
        self.assertEqual(len(self.sent), 2)
        self.assertIn("日期無法解析（保留） 2", log)

    def test_ptt_old_list_date_and_old_filename(self):
        timestamp = int(datetime(2024, 12, 23, 12, tzinfo=TAIPEI).timestamp())
        def item(key, day):
            return (f'<div class="r-ent"><div class="title"><a href="/bbs/Test/{key}">'
                    f'[情報] {key}</a></div><div class="date">{day}</div></div>')
        html = item("old.html", "12/01") + item(f"M.{timestamp}.A.123.html", "12/23") + item("new.html", "12/22")
        rows, _ = parse_ptt_html(html, board="Test", today=self.now.date())
        self.assertEqual(rows[1].published_time.year, 2024)
        self.assertIn("過期 2", self.run_bot(articles=rows))
        self.assertEqual(SentHistory(self.history).urls, [rows[2].url])

    def test_first_baseline_and_new_source_exclude_expired(self):
        xml = self.rss([("舊", "2016-02-26T04:00:00Z"), ("新", "2026-12-23T04:00:00Z")])
        for second in (False, True):
            with self.subTest(new_source=second):
                if second:
                    self.feed["url"] += "-new"
                    self.set_config()
                self.run_bot(xml=xml, existing=False)
        state = SentHistory(self.history)
        self.assertEqual(len(state.baselined_sources), 2)
        self.assertTrue(all(urls == {"https://example.com/1"} for urls in state.baseline_urls.values()))
        self.assertEqual(state.urls, [])
        self.assertEqual(self.sent, [])

    def test_same_round_title_normalization_does_not_change_url_history(self):
        rows = [self.article("one", title="［情報］ ＳＡＬＥ　五月"),
                self.article("two", title="[情報] sale 五 月")]
        # 全形分類標籤不在原有過濾規則內；此處模擬 RSS 無需熱門門檻。
        for row in rows:
            row.require_info_or_hot = False
        self.assertIn("重複標題 1", self.run_bot(articles=rows))
        self.assertEqual(len(self.sent), 1)
        self.assertEqual(SentHistory(self.history).urls, [rows[0].url])
        # 跨輪：標題指紋（A7）預設 3 天內擋下同標題的另一個網址，不再補推
        self.assertIn("跨輪 1", self.run_bot(articles=rows))
        self.assertEqual(SentHistory(self.history).urls, [rows[0].url])
        self.assertEqual(len(self.sent), 1)

    def test_title_dedupe_days_zero_keeps_url_only_history(self):
        self.set_config(title_dedupe_days=0)
        rows = [self.article("one", title="[情報] 同標題"), self.article("two", title="[情報] 同標題")]
        self.run_bot(articles=rows)
        self.run_bot(articles=rows)
        # 關閉跨輪標題去重後，行為回到只看網址的舊機制
        self.assertEqual(SentHistory(self.history).urls, [row.url for row in rows])

    def test_failed_duplicate_falls_back_to_other_url(self):
        rows = [self.article("one", title="[情報] 同標題"), self.article("two", title="[情報] 同標題")]
        def sender(message):
            if "/one" in message:
                raise OSError("測試失敗")
            self.sent.append(message)
        self.run_bot(articles=rows, sender=sender)
        self.assertEqual(SentHistory(self.history).urls, [rows[1].url])

    def test_feed_override_and_validation(self):
        self.feed["max_article_age_days"] = 1
        self.set_config()
        self.assertIn("過期 1", self.run_bot(xml=self.rss([("二天前", "2026-12-21T04:00:00Z")])))
        self.assertEqual(self.sent, [])
        self.feed["max_article_age_days"] = True
        self.set_config()
        self.assertIn("rss_feeds[0].max_article_age_days", self.run_bot())
