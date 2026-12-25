"""A1、A3–A13（含選配 A2）的離線回歸測試：每項功能至少一組。"""

import contextlib
import io
import json
import os
import tempfile
import unittest
from datetime import date, datetime, timedelta
from hashlib import sha256
from pathlib import Path
from urllib.parse import parse_qs, urlsplit
from unittest.mock import patch

import main
from deal_monitor import notifiers
from deal_monitor.article_age import TAIPEI, title_fingerprint
from deal_monitor.classify import classify_topic
from deal_monitor.config import DEFAULT_CONFIG, load_config, validate_config
from deal_monitor.deadline import extract_deadline
from deal_monitor.filters import evaluate
from deal_monitor.history import SentHistory
from deal_monitor.models import Article
from deal_monitor.notifiers import DeliveryError, build_channels, send_discord_article
from deal_monitor.price_watch import PriceState, check_price_watches, extract_price
from deal_monitor.sources import ptt, rss
from deal_monitor.telegram import format_plain_message

ROOT = Path(__file__).resolve().parents[1]
GOOGLE_URL = ("https://news.google.com/rss/search?q=%E5%8F%B0%E5%8C%97%20%E6%A9%9F%E7%A5%A8"
              "&hl=zh-TW&gl=TW&ceid=TW:zh-Hant")
CVS = "PTT CVS 超商板"


def ptt_url(key):
    return f"https://www.ptt.cc/bbs/CVS/M.{key}.A.000.html"


class BotCase(unittest.TestCase):
    """共用：固定「現在」為 2026-12-23 16:00（台北）、暫存目錄、注入式來源與通知。"""

    now = datetime(2026, 12, 23, 16, tzinfo=TAIPEI)

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        clock = patch.object(main, "datetime")
        self.mock_dt = clock.start()
        self.addCleanup(clock.stop)
        self.set_now(self.now)
        self.cfg = self.root / "config.json"
        self.hist = self.root / "sent_history.json"
        self.prices = self.root / "price_state.json"
        self.sent = []
        self.set_config()

    def set_now(self, value):
        self.mock_dt.now.return_value = value

    def set_config(self, **overrides):
        self.cfg.write_text(json.dumps({"ptt_boards": [], **overrides}))

    def art(self, key, title=None, push=None, source=CVS, hours_ago=1, **kwargs):
        when = self.mock_dt.now.return_value - timedelta(hours=hours_ago)
        return Article(title or f"[情報] 商品{key}", kwargs.pop("url", ptt_url(key)), source,
                       push_count=push, published_time=when, **kwargs)

    def run_bot(self, articles=(), sources=None, **kwargs):
        if sources is None:
            sources = [("板", lambda: list(articles))]
        kwargs.setdefault("sender", self.sent.append)
        kwargs.setdefault("send_existing_on_first_run", True)
        kwargs.setdefault("history_path", str(self.hist))
        kwargs.setdefault("price_state_path", str(self.prices))
        log = io.StringIO()
        with contextlib.redirect_stdout(log):
            code = main.run(config_path=str(self.cfg), sources=sources, **kwargs)
        return code, log.getvalue()


# ---------------------------------------------------------------- A1 狀態分支
class StateBranchTests(BotCase):
    def make_legacy(self, urls):
        legacy = self.root / "legacy" / "sent_history.json"
        legacy.parent.mkdir()
        state = SentHistory(legacy)
        for url in urls:
            state.add(url)
        state.mark_initialized()
        state.mark_source_baselined(CVS)
        state.save()
        return legacy

    def test_legacy_history_is_migrated_without_resending(self):
        old = [self.art(f"old{i}") for i in range(3)]
        legacy = self.make_legacy([a.url for a in old])
        before = legacy.read_bytes()
        new_path = self.root / "state" / "sent_history.json"
        fresh = self.art("fresh")
        code, log = self.run_bot(old + [fresh], history_path=str(new_path),
                                 legacy_history_path=str(legacy))
        self.assertEqual(code, 0)
        self.assertEqual(len(self.sent), 1)
        self.assertIn("遷移", log)
        self.assertEqual(SentHistory(new_path).urls, [a.url for a in old] + [fresh.url])
        self.assertEqual(legacy.read_bytes(), before)  # 舊檔完全不動，隨時可退回
        # 舊檔刪除後，新位置獨立運作，不會重推
        legacy.unlink()
        self.run_bot(old + [fresh], history_path=str(new_path), legacy_history_path=str(legacy))
        self.assertEqual(len(self.sent), 1)

    def test_new_location_wins_when_both_exist(self):
        legacy = self.make_legacy([ptt_url("a")])
        new_path = self.root / "state" / "sent_history.json"
        state = SentHistory(new_path)
        state.add(ptt_url("b"))
        state.mark_initialized()
        state.save()
        self.run_bot([self.art("a")], history_path=str(new_path), legacy_history_path=str(legacy))
        self.assertEqual(len(self.sent), 1)  # 新位置不認識 a，所以視為新文

    def test_dry_run_migration_writes_nothing(self):
        legacy = self.make_legacy([ptt_url("a")])
        new_path = self.root / "state" / "sent_history.json"
        self.run_bot([self.art("a")], history_path=str(new_path),
                     legacy_history_path=str(legacy), dry_run=True)
        self.assertFalse(new_path.exists())

    def test_cli_maps_state_dir_and_optional_env(self):
        captured = {}
        env = {"STATE_DIR": str(self.root / "st"), "DISCORD_WEBHOOK_URL_URGENT": " https://u ",
               "HEARTBEAT_URL": "https://hb"}
        with patch.dict(os.environ, env, clear=True), \
                patch.object(main, "run", side_effect=lambda **kw: captured.update(kw) or 0):
            self.assertEqual(main.main(["--config", str(self.cfg)]), 0)
        self.assertEqual(Path(captured["history_path"]), self.root / "st" / "sent_history.json")
        self.assertEqual(Path(captured["price_state_path"]), self.root / "st" / "price_state.json")
        self.assertEqual(captured["legacy_history_path"], "sent_history.json")
        self.assertEqual(captured["legacy_price_state_path"], "price_state.json")
        self.assertEqual(captured["discord_urgent_webhook_url"], "https://u")
        self.assertEqual(captured["heartbeat_url"], "https://hb")
        # 沒設任何選配環境變數：行為與舊版相同（目前目錄、不遷移、沒有選配功能）
        with patch.dict(os.environ, {}, clear=True), \
                patch.object(main, "run", side_effect=lambda **kw: captured.update(kw) or 0):
            main.main(["--config", str(self.cfg)])
        self.assertEqual(captured["history_path"], "sent_history.json")
        self.assertIsNone(captured["legacy_history_path"])
        self.assertEqual(captured["heartbeat_url"], "")
        self.assertEqual(captured["discord_urgent_webhook_url"], "")

    def test_history_is_backward_compatible_and_validated(self):
        old_format = {"version": 1, "initialized": True, "urls": ["https://x/1"],
                      "baselined_sources": ["s"], "baseline_urls": {}, "window_processed": {},
                      "source_health": {}}
        self.hist.write_text(json.dumps(old_format))
        state = SentHistory(self.hist)
        self.assertEqual(state.urls, ["https://x/1"])
        self.assertEqual((state.digest_pending, state.title_fingerprints, state.last_digest_date),
                         ([], {}, ""))
        broken = dict(old_format, digest_pending=[{"url": "u"}])
        self.hist.write_text(json.dumps(broken))
        with self.assertRaisesRegex(ValueError, "digest_pending"):
            SentHistory(self.hist)
        self.assertEqual(json.loads(self.hist.read_text()), broken)  # 壞檔不被覆寫

    def test_workflow_uses_state_branch_safely(self):
        text = (ROOT / ".github/workflows/deal-monitor.yml").read_text()
        for needle in ('cron: "7,22,37,52 * * * *"', "git worktree add", "git ls-remote --exit-code",
                       'STATE_DIR="$RUNNER_TEMP/state"', "refs/heads/state", "exit code 2",
                       "DISCORD_WEBHOOK_URL_URGENT", "HEARTBEAT_URL", "git rebase --abort"):
            self.assertIn(needle, text)
        self.assertNotIn("--force", text)
        self.assertNotIn("push -f", text)
        self.assertIn('[ "$rc" -eq 2 ]', text)  # 只有「確定沒有 state 分支」才建立新分支


# ---------------------------------------------------------------- A3／A13 觀測
class ObservabilityTests(BotCase):
    @staticmethod
    def entry(ts, title, day):
        return (f'<div class="r-ent"><div class="nrec"><span>5</span></div>'
                f'<div class="title"><a href="/bbs/Test/M.{ts}.A.001.html">{title}</a></div>'
                f'<div class="meta"><div class="author">a</div><div class="date">{day}</div></div></div>')

    def test_first_page_oldest_ignores_pinned_announcement(self):
        t1 = datetime(2026, 12, 23, 8, tzinfo=TAIPEI)
        t2 = datetime(2026, 12, 23, 12, tzinfo=TAIPEI)
        old = datetime(2020, 5, 1, 9, tzinfo=TAIPEI)
        html = (self.entry(int(t2.timestamp()), "[情報] B", "12/23")
                + self.entry(int(t1.timestamp()), "[情報] A", "12/23")
                + self.entry(int(old.timestamp()), "[公告] 板規", "05/01"))
        result = ptt.fetch_ptt_articles(board="Test", pages=1, fetch=lambda url, **kw: html)
        self.assertEqual(result.first_page_oldest, t1)
        self.assertEqual(result.first_page_count, 3)

    def test_log_reports_first_page_age(self):
        result = ptt.PttResult([self.art("x")])
        result.first_page_oldest = self.now - timedelta(hours=3)
        result.first_page_count = 20
        _, log = self.run_bot(sources=[("板", lambda: result)])
        self.assertIn("第一頁 20 篇，最舊 3.0 小時前", log)

    def test_pages_are_configurable_per_board_and_default_stays_one(self):
        self.assertEqual(DEFAULT_CONFIG["ptt_pages"], 1)
        self.assertEqual(DEFAULT_CONFIG["ptt_pages_by_board"], {})
        config = dict(DEFAULT_CONFIG, ptt_boards=["Lifeismoney", "CVS"], ptt_pages_by_board={"CVS": 2})
        seen = {}
        with patch.object(main, "fetch_ptt_articles",
                          side_effect=lambda board, pages, fetch: seen.setdefault(board, pages)):
            for _, fetch_source in main.build_sources(config):
                fetch_source()
        self.assertEqual(seen, {"Lifeismoney": 1, "CVS": 2})
        for bad in ({"CVS": 6}, {"CVS": 0}, {"CVS": True}):
            with self.assertRaisesRegex(ValueError, "ptt_pages_by_board.CVS"):
                validate_config(dict(DEFAULT_CONFIG, ptt_pages_by_board=bad))
        with self.assertRaises(ValueError):
            validate_config(dict(DEFAULT_CONFIG, ptt_pages_by_board={"bad board!": 1}))

    def test_log_counts_blocked_rules_and_lists_near_misses(self):
        rows = [self.art("bl", "[情報] 討論串"), self.art("chat", "[閒聊] 好冷", push=99),
                self.art("near", "[心得] 差一點", push=14), self.art("low", "[心得] 很少", push=2)]
        code, log = self.run_bot(rows)
        self.assertEqual(code, 0)
        self.assertIn("規則擋下：", log)
        for rule in ("黑名單 1", "熱門標籤排除 1", "未達門檻 2"):
            self.assertIn(rule, log)
        self.assertIn("近失", log)
        self.assertIn("推 14｜[心得] 差一點", log)
        self.assertNotIn("推 2｜", log)

    def test_step_summary_written_only_when_env_present(self):
        summary = self.root / "summary.md"
        with patch.dict(os.environ, {"GITHUB_STEP_SUMMARY": str(summary)}):
            self.run_bot([self.art("a")])
        self.assertIn("全優惠監控執行摘要", summary.read_text())
        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop("GITHUB_STEP_SUMMARY", None)
            self.run_bot([self.art("b")])  # 沒設定時不報錯


# ---------------------------------------------------------------- A4／A5 篩選
class FilterRuleTests(unittest.TestCase):
    def make(self, title, push=None, source=CVS, **kwargs):
        return Article(title, "https://example.com/" + str(abs(hash(title))), source,
                       push_count=push, **kwargs)

    def test_defaults_match_requested_lists(self):
        self.assertEqual(DEFAULT_CONFIG["hot_tag_denylist"], ["[閒聊]", "[問題]", "[請益]", "[討論]"])
        self.assertEqual(DEFAULT_CONFIG["watch_keywords"], ["札幌", "首爾", "虎航", "樂桃", "真航空", "酷航"])

    def test_hot_chat_and_question_tags_are_excluded(self):
        for title in ("[閒聊] 超商好冷", "[問題] 哪裡買", "［閒聊］ 全形括號"):
            with self.subTest(title=title):
                decision = evaluate(self.make(title, 99), DEFAULT_CONFIG)
                self.assertFalse(decision.notify)
                self.assertEqual(decision.blocked, "熱門標籤排除")
        for title in ("[請益] 怎麼辦", "[討論] 大家覺得"):
            self.assertFalse(evaluate(self.make(title, 99), DEFAULT_CONFIG).notify)

    def test_other_hot_tags_still_pass_with_reason(self):
        decision = evaluate(self.make("[心得] 這家店便宜", 25), DEFAULT_CONFIG)
        self.assertTrue(decision.notify)
        self.assertIn("推文 25 > 20", decision.reasons)
        self.assertTrue(evaluate(self.make("[閒聊] 超商", 99), dict(DEFAULT_CONFIG, hot_tag_denylist=[])).notify)

    def test_watch_keyword_relaxes_threshold_but_not_blacklist_or_denied_tags(self):
        decision = evaluate(self.make("[心得] 札幌機票特價", 3), DEFAULT_CONFIG)
        self.assertTrue(decision.notify)
        self.assertEqual(decision.tier, "urgent")
        self.assertIn("關注關鍵字：札幌", decision.reasons)
        self.assertFalse(evaluate(self.make("[問題] 札幌機票哪裡買", 3), DEFAULT_CONFIG).notify)
        self.assertEqual(evaluate(self.make("[情報] 札幌 地區限定", 3), DEFAULT_CONFIG).blocked, "黑名單")
        for word in DEFAULT_CONFIG["watch_keywords"]:
            self.assertTrue(evaluate(self.make(f"[心得] {word} 特價", 0), DEFAULT_CONFIG).notify, word)

    def test_tiers_and_near_miss(self):
        self.assertEqual(evaluate(self.make("[情報] 一般", 5), DEFAULT_CONFIG).tier, "normal")
        self.assertEqual(evaluate(self.make("[情報] 爆", 100), DEFAULT_CONFIG).tier, "urgent")
        self.assertEqual(evaluate(self.make("[情報] 星巴克", 5), DEFAULT_CONFIG).tier, "urgent")
        near = evaluate(self.make("[心得] 差一點", 12), DEFAULT_CONFIG)
        self.assertEqual((near.notify, near.near_miss, near.blocked), (False, True, "未達門檻"))
        self.assertFalse(evaluate(self.make("[心得] 太少", 9), DEFAULT_CONFIG).near_miss)
        self.assertFalse(evaluate(self.make("[閒聊] 閒聊", 15), DEFAULT_CONFIG).near_miss)

    def test_topic_classification(self):
        for title, source, topic in (("全家 咖啡買一送一", "x", "超商"), ("LINE Pay 回饋", "x", "行動支付"),
                                     ("[情報] 台北飛札幌機票", "x", "機票"), ("[情報] 某某", "PTT creditcard 信用卡板", "信用卡"),
                                     ("[情報] 沒有線索", "別的來源", "")):
            self.assertEqual(classify_topic(self.make(title, source=source), DEFAULT_CONFIG), topic, title)


# ---------------------------------------------------------------- A6 RSS 降噪
class RssNoiseTests(BotCase):
    def test_when_operator_is_added_idempotently_and_only_for_google_news(self):
        url = main.add_when_operator(GOOGLE_URL, "7d")
        query = parse_qs(urlsplit(url).query)
        self.assertEqual(query["q"], ["台北 機票 when:7d"])
        self.assertEqual(query["hl"], ["zh-TW"])
        self.assertEqual(query["ceid"], ["TW:zh-Hant"])
        self.assertEqual(main.add_when_operator(url, "7d"), url)
        self.assertEqual(main.add_when_operator("https://example.com/feed?q=a", "7d"), "https://example.com/feed?q=a")
        self.assertEqual(main.add_when_operator(GOOGLE_URL, None), GOOGLE_URL)
        self.assertEqual(main.add_when_operator("https://news.google.com/rss/topics/x", "7d"),
                         "https://news.google.com/rss/topics/x")

    def test_request_gets_when_but_source_identity_is_unchanged(self):
        config = dict(DEFAULT_CONFIG, ptt_boards=[], rss_feeds=[
            {"name": "札幌", "url": GOOGLE_URL, "when": "7d", "require_info_or_hot": False}])
        urls = []
        (name, fetch_source), = main.build_sources(config, fetch=lambda url, **kw: urls.append(url) or "<rss/>")
        fetch_source()  # 只關心實際請求的網址
        self.assertIn("when%3A7d", urls[0])
        self.assertEqual(name, "RSS:" + sha256(GOOGLE_URL.encode()).hexdigest())

    def test_age_filter_is_still_applied_to_google_news(self):
        old = "Fri, 26 Feb 2016 04:00:00 GMT"
        xml = (f"<rss><channel><item><title>札幌機票促銷 - 甲</title><link>https://g/1</link>"
               f"<pubDate>{old}</pubDate></item></channel></rss>")
        articles = rss.parse_feed_xml(xml, "札幌", base_url=GOOGLE_URL)
        _, log = self.run_bot(articles)
        self.assertEqual(self.sent, [])
        self.assertIn("過期 1", log)

    def test_publisher_suffix_is_removed(self):
        xml = ('<rss><channel><item><title>札幌機票促銷 - 自由時報</title><link>https://g/1</link>'
               '<source url="https://x">自由時報</source></item>'
               '<item><title>首爾機票特價 - 某報</title><link>https://g/2</link></item></channel></rss>')
        by_google = {a.url: a for a in rss.parse_feed_xml(xml, "f", base_url=GOOGLE_URL)}
        self.assertEqual((by_google["https://g/1"].title, by_google["https://g/1"].publisher), ("札幌機票促銷", "自由時報"))
        self.assertEqual(by_google["https://g/2"].title, "首爾機票特價")
        other = {a.url: a for a in rss.parse_feed_xml(xml, "f", base_url="https://blog.example.com/feed")}
        self.assertEqual(other["https://g/2"].title, "首爾機票特價 - 某報")  # 非 Google News 不亂拆

    def test_same_story_from_two_media_is_sent_once(self):
        recent = "Wed, 23 Dec 2026 06:00:00 GMT"
        items = "".join(
            f"<item><title>札幌機票促銷 - {media}</title><link>https://g/{i}</link><pubDate>{recent}</pubDate>"
            f"<source url=\"https://m{i}\">{media}</source></item>" for i, media in enumerate(("甲媒體", "乙媒體")))
        articles = rss.parse_feed_xml(f"<rss><channel>{items}</channel></rss>", "札幌", base_url=GOOGLE_URL)
        _, log = self.run_bot(articles)
        self.assertEqual(len(self.sent), 1)
        self.assertIn("重複標題 1", log)

    def test_media_blacklist_default_is_empty_and_configurable(self):
        self.assertEqual(DEFAULT_CONFIG["media_blacklist"], [])
        article = Article("札幌機票促銷", "https://g/1", "札幌", publisher="甲媒體", require_info_or_hot=False)
        self.assertTrue(evaluate(article, DEFAULT_CONFIG).notify)
        decision = evaluate(article, dict(DEFAULT_CONFIG, media_blacklist=["甲媒"]))
        self.assertEqual((decision.notify, decision.blocked), (False, "媒體黑名單"))

    def test_route_and_promo_keywords(self):
        def make(title):
            return Article(title, "https://g/" + title, "札幌", require_info_or_hot=False,
                           route_keywords=("札幌",), promo_keywords=("促銷", "特價"))
        self.assertTrue(evaluate(make("札幌機票促銷"), DEFAULT_CONFIG).notify)
        self.assertEqual(evaluate(make("北海道機票促銷"), DEFAULT_CONFIG).blocked, "RSS 無路線詞")
        self.assertEqual(evaluate(make("札幌機場塞車"), DEFAULT_CONFIG).blocked, "RSS 無促銷詞")

    def test_feed_options_are_validated_and_forwarded(self):
        base = dict(DEFAULT_CONFIG, rss_feeds=[{"url": GOOGLE_URL, "when": "7days"}])
        with self.assertRaisesRegex(ValueError, r"rss_feeds\[0\]\.when"):
            validate_config(base)
        with self.assertRaisesRegex(ValueError, r"rss_feeds\[0\]\.noise_filter"):
            validate_config(dict(DEFAULT_CONFIG, rss_feeds=[{"url": GOOGLE_URL, "noise_filter": "yes"}]))
        config = dict(DEFAULT_CONFIG, ptt_boards=[], rss_feeds=[
            {"url": GOOGLE_URL, "noise_filter": True, "route_keywords": ["札幌"], "when": "3d"}])
        feeds = main.normalize_rss_feeds(config["rss_feeds"])
        self.assertEqual((feeds[0]["when"], feeds[0]["route_keywords"]), ("3d", ["札幌"]))


# ---------------------------------------------------------------- A7 跨輪標題去重
class TitleDedupeTests(BotCase):
    def test_fingerprint_ignores_tags_prefixes_width_and_case(self):
        same = ["[情報] Fw: ＳＡＬＥ　五月", "Re: [心得] sale 五 月", "［情報］ sale五月"]
        self.assertEqual(len({title_fingerprint(t) for t in same}), 1)
        self.assertNotEqual(title_fingerprint("[情報] 全家買一送一"), title_fingerprint("[情報] 全聯買一送一"))

    def test_same_title_other_url_is_blocked_in_later_round(self):
        one, two = self.art("one", "[情報] 全家 買一送一"), self.art("two", "[情報] Fw: 全家　買一送一")
        self.run_bot([one])
        code, log = self.run_bot([one, two])
        self.assertEqual(len(self.sent), 1)
        self.assertIn("跨輪 1", log)
        self.assertEqual(SentHistory(self.hist).urls, [one.url])

    def test_same_title_is_allowed_again_after_window(self):
        self.run_bot([self.art("one", "[情報] 全家 買一送一")])
        later = self.now + timedelta(days=4)
        self.set_now(later)
        self.run_bot([self.art("two", "[情報] 全家 買一送一")])
        self.assertEqual(len(self.sent), 2)

    def test_failed_delivery_does_not_remember_title(self):
        def failing(_):
            raise OSError()
        self.assertEqual(self.run_bot([self.art("one", "[情報] 同標題")], sender=failing)[0], 1)
        self.run_bot([self.art("two", "[情報] 同標題")])
        self.assertEqual(len(self.sent), 1)

    def test_prune_removes_expired_fingerprints(self):
        state = SentHistory(self.hist)
        state.remember_title("old", self.now - timedelta(days=4))
        state.remember_title("fresh", self.now - timedelta(days=1))
        state.prune(self.now, 3)
        self.assertEqual(set(state.title_fingerprints), {"fresh"})


# ---------------------------------------------------------------- A8 embed
class EmbedTests(unittest.TestCase):
    def sample(self, **kwargs):
        defaults = dict(title="[情報] 全家買一送一", url="https://www.ptt.cc/bbs/CVS/M.1.A.000.html",
                        source=CVS, push_count=30, topic="超商", tier="urgent",
                        reasons=["標題含 [情報]", "VIP 關鍵字：買一送一"], published_at="2026-12-23")
        defaults.update(kwargs)
        return Article(**defaults)

    def test_embed_keeps_link_reasons_and_mention_guard(self):
        payload = notifiers.build_discord_embed_payload(self.sample(), DEFAULT_CONFIG, "摘要內容")
        embed = payload["embeds"][0]
        self.assertEqual(payload["allowed_mentions"], {"parse": []})
        self.assertEqual(embed["url"], "https://www.ptt.cc/bbs/CVS/M.1.A.000.html")
        fields = {f["name"]: f["value"] for f in embed["fields"]}
        self.assertEqual(fields["🔗 原文"], embed["url"])
        self.assertIn("VIP 關鍵字", fields["🎯 推播理由"])
        self.assertEqual(embed["description"], "摘要內容")
        self.assertTrue(payload["content"].startswith("🔥"))

    def test_embed_limits_with_huge_text(self):
        payload = notifiers.build_discord_embed_payload(
            self.sample(title="字🎁" * 600, reasons=["理由" * 900]), DEFAULT_CONFIG, "摘" * 5000)
        embed = payload["embeds"][0]
        self.assertLessEqual(notifiers._u16_width(embed["title"]), 256)
        self.assertLessEqual(notifiers._u16_width(embed["description"]), 600)
        self.assertTrue(all(notifiers._u16_width(f["value"]) <= 1024 for f in embed["fields"]))
        total = sum(notifiers._u16_width(str(embed.get(k, ""))) for k in ("title", "description"))
        total += sum(notifiers._u16_width(f["name"] + f["value"]) for f in embed["fields"])
        self.assertLessEqual(total, 6000)

    def test_price_alert_embed(self):
        article = Article("商品 現在 NT$1,099", "https://feebee.com.tw/s/X/", "飛比價格", tier="urgent",
                          price_info={"price": 1099, "target_price": 1100, "previous_price": 1207})
        payload = notifiers.build_discord_embed_payload(article, DEFAULT_CONFIG)
        names = [f["name"] for f in payload["embeds"][0]["fields"]]
        self.assertIn("🏷️ 現價", names)
        self.assertTrue(payload["content"].startswith("💰"))

    def test_embed_failure_falls_back_to_plain_text_with_link(self):
        calls = []

        def fake(url, payload, timeout=20):
            calls.append(payload)
            if len(calls) == 1:
                error = DeliveryError("HTTP 400")
                error.status = 400
                raise error
        article = self.sample(title="標題" * 2000)
        with patch.object(notifiers, "_post_json", side_effect=fake):
            send_discord_article("https://discord.example/hook", article, DEFAULT_CONFIG, "")
        self.assertEqual(len(calls), 2)
        self.assertIn("embeds", calls[0])
        fallback = calls[1]
        self.assertNotIn("embeds", fallback)
        self.assertEqual(fallback["allowed_mentions"], {"parse": []})
        self.assertLessEqual(notifiers._u16_width(fallback["content"]), 2000)
        self.assertTrue(fallback["content"].endswith("🔗 原文：" + article.url))
        self.assertIn("🎯 推播理由", fallback["content"])

    def test_no_fallback_when_webhook_is_rejected(self):
        error = DeliveryError("HTTP 403")
        error.status = 403
        with patch.object(notifiers, "_post_json", side_effect=error) as post:
            with self.assertRaises(DeliveryError):
                send_discord_article("https://discord.example/hook", self.sample(), DEFAULT_CONFIG)
        self.assertEqual(post.call_count, 1)

    def test_embed_build_error_still_sends_plain_text(self):
        with patch.object(notifiers, "build_discord_embed_payload", side_effect=ValueError()), \
                patch.object(notifiers, "_post_json") as post:
            send_discord_article("https://discord.example/hook", self.sample(), DEFAULT_CONFIG)
        self.assertIn("content", post.call_args.args[1])
        self.assertNotIn("embeds", post.call_args.args[1])

    def test_plain_format_shows_reason_topic_deadline_and_link_last(self):
        article = self.sample(deadline=date(2026, 12, 31), excerpt="內文摘要")
        lines = format_plain_message(article, DEFAULT_CONFIG).splitlines()
        text = "\n".join(lines)
        for needle in ("🧭 主題：超商", "⏳ 期限：2026-12-31", "🎯 推播理由：", "📝 摘要：內文摘要"):
            self.assertIn(needle, text)
        self.assertTrue(lines[-1].startswith("🔗 原文："))


# ---------------------------------------------------------------- A9 分級與每日彙總
class TierDigestTests(BotCase):
    def test_urgent_webhook_is_optional_routing(self):
        urgent = Article("[情報] 札幌機票", "https://x/1", "s", tier="urgent")
        normal = Article("[情報] 一般", "https://x/2", "s", tier="normal")
        for urgent_url, expected in (("https://d/urgent", "https://d/urgent"), ("", "https://d/default")):
            urls = []
            with patch.object(notifiers, "_post_json", side_effect=lambda url, payload, timeout=20: urls.append(url)):
                channel = build_channels(DEFAULT_CONFIG, discord_webhook_url="https://d/default",
                                         discord_urgent_webhook_url=urgent_url)[0]
                channel.send_article(urgent, "")
                channel.send_article(normal, "")
            self.assertEqual(urls, [expected, "https://d/default"])

    def test_near_miss_is_queued_then_sent_once_after_digest_hour(self):
        near = self.art("near", "[心得] 差一點", push=12)
        code, log = self.run_bot([near])
        self.assertEqual((code, self.sent), (0, []))
        self.assertIn("新增待彙總 1", log)
        self.assertEqual(len(SentHistory(self.hist).digest_pending), 1)
        self.set_now(self.now.replace(hour=20, minute=59))
        self.run_bot([near])
        self.assertEqual(self.sent, [])  # 還沒到 21:00
        self.set_now(self.now.replace(hour=21, minute=30))
        self.run_bot([near])
        self.assertEqual(len(self.sent), 1)
        self.assertIn("每日彙總", self.sent[0])
        self.assertIn(near.url, self.sent[0])
        state = SentHistory(self.hist)
        self.assertEqual((state.digest_pending, state.last_digest_date), ([], "2026-12-23"))
        self.run_bot([near])
        self.assertEqual(len(self.sent), 1)  # 同一天不重送，也不會重新進彙總
        self.assertEqual(state.urls, [])  # 彙總不寫入「已推播」歷史

    def test_pending_expires_after_24_hours(self):
        self.run_bot([self.art("near", "[心得] 差一點", push=12)])
        self.set_now(self.now + timedelta(days=1, hours=5, minutes=30))  # 隔天 21:30，距加入 29.5 小時
        self.run_bot([])
        self.assertEqual(self.sent, [])
        state = SentHistory(self.hist)
        self.assertEqual((state.digest_pending, state.last_digest_date), ([], "2026-12-24"))

    def test_failed_digest_is_kept_and_retried(self):
        near = self.art("near", "[心得] 差一點", push=12)
        self.run_bot([near])
        self.set_now(self.now.replace(hour=21, minute=30))

        def picky(text):
            if "每日彙總" in text:
                raise OSError()
            self.sent.append(text)
        code, _ = self.run_bot([near], sender=picky)
        self.assertEqual(code, 1)
        state = SentHistory(self.hist)
        self.assertEqual((len(state.digest_pending), state.last_digest_date), (1, ""))
        self.assertEqual(self.run_bot([near])[0], 0)
        self.assertEqual(len(self.sent), 1)

    def test_digest_respects_limit_and_can_be_disabled(self):
        self.set_config(digest_max_items=2)
        rows = [self.art(f"n{i}", f"[心得] 近失{i}", push=10 + i) for i in range(4)]
        self.run_bot(rows)
        self.set_now(self.now.replace(hour=21, minute=30))
        _, log = self.run_bot(rows)
        text = self.sent[0]
        self.assertIn("近失3", text)
        self.assertIn("近失2", text)
        self.assertNotIn("近失0", text)
        self.assertIn("另有 2 篇未列出", log)

    def test_disabled_digest_queues_nothing(self):
        self.set_config(daily_digest_enabled=False)
        self.run_bot([self.art("near", "[心得] 差一點", push=12)])
        self.assertEqual(SentHistory(self.hist).digest_pending, [])

    def test_near_miss_that_becomes_hot_is_sent_normally_and_unqueued(self):
        self.run_bot([self.art("a", "[心得] 會變熱", push=12)])
        self.assertEqual(len(SentHistory(self.hist).digest_pending), 1)
        self.run_bot([self.art("a", "[心得] 會變熱", push=25)])
        self.assertEqual(len(self.sent), 1)
        self.assertEqual(SentHistory(self.hist).digest_pending, [])

    def test_digest_message_for_discord_with_plain_fallback(self):
        items = [{"title": "近失一", "url": "https://x/1", "topic": "超商", "push": 12}]
        calls = []

        def fake(url, payload, timeout=20):
            calls.append(payload)
            if len(calls) == 1:
                error = DeliveryError("HTTP 400")
                error.status = 400
                raise error
        with patch.object(notifiers, "_post_json", side_effect=fake):
            notifiers.send_discord_digest("https://d/default", items)
        self.assertIn("https://x/1", calls[0]["embeds"][0]["description"])
        self.assertIn("https://x/1", calls[1]["content"])
        self.assertEqual(calls[1]["allowed_mentions"], {"parse": []})


# ---------------------------------------------------------------- A10 期限解析
class DeadlineTests(BotCase):
    today = date(2026, 12, 23)

    def test_extract_deadline_only_for_explicit_end_markers(self):
        cases = [("即日起至12/31", date(2026, 12, 31)), ("活動 12/1~12/20", date(2026, 12, 20)),
                 ("至 2026/12/31", date(2026, 12, 31)), ("2026年12月31日止", date(2026, 12, 31)),
                 ("12/31前", date(2026, 12, 31)), ("12/1-12/15 及 12/20-12/31", date(2026, 12, 31)),
                 ("12/20 開賣", None), ("12/20 發文", None), ("至 12/32", None),
                 ("至 3/1", None), ("至 1/5", None), ("沒有日期", None)]
        for text, expected in cases:
            with self.subTest(text=text):
                self.assertEqual(extract_deadline(text, self.today), expected)

    def test_post_body_parser_skips_meta_pushes_and_footer(self):
        html = ('<div id="main-content" class="bbs-screen bbs-content">'
                '<div class="article-metaline"><span class="article-meta-tag">作者</span>'
                '<span class="article-meta-value">someone</span></div>\n活動內容：全家買一送一\n'
                '活動至 12/31 止\n<span class="f2">※ 發信站: 批踢踢實業坊(ptt.cc)</span>\n'
                '<div class="push"><span class="f1 hl push-tag">推 </span>推文內容至 12/01</div></div>')
        body = ptt.parse_post_body(html)
        self.assertIn("活動至 12/31 止", body)
        for hidden in ("someone", "推文內容", "發信站"):
            self.assertNotIn(hidden, body)
        self.assertEqual(ptt.make_excerpt("https://a.example\n" + "字" * 400, 50)[-1], "…")

    def page(self, body):
        return f'<div id="main-content">{body}<span class="f2">※ 發信站: x</span></div>'

    def test_expired_by_title_is_skipped_and_marked_processed(self):
        article = self.art("e1", "[情報] 超商優惠 即日起至12/20")
        code, log = self.run_bot([article], fetch_detail=lambda url, **kw: self.page("無日期"))
        self.assertEqual((code, self.sent), (0, []))
        self.assertIn("截止日已過 1", log)
        state = SentHistory(self.hist)
        self.assertNotIn(article.url, state.urls)  # 沒有送達，不寫入已推播
        self.assertIn(article.url, state.window_processed[CVS])
        _, again = self.run_bot([article], fetch_detail=lambda url, **kw: self.page("無日期"))
        self.assertIn("截止日已過 0", again)

    def test_expired_by_body_is_skipped_but_future_and_unclear_are_sent(self):
        self.run_bot([self.art("b1", "[情報] 內文過期")], fetch_detail=lambda url, **kw: self.page("活動至 12/10 止"))
        self.assertEqual(self.sent, [])
        self.run_bot([self.art("b2", "[情報] 內文未過期")], fetch_detail=lambda url, **kw: self.page("活動至 12/31 止"))
        self.assertEqual(len(self.sent), 1)
        self.assertIn("⏳ 期限：2026-12-31", self.sent[0])
        self.run_bot([self.art("b3", "[情報] 日期不明確")], fetch_detail=lambda url, **kw: self.page("12/20 開賣"))
        self.assertEqual(len(self.sent), 2)

    def test_excerpt_shown_and_body_failures_never_block(self):
        self.run_bot([self.art("c1", "[情報] 有摘要")], fetch_detail=lambda url, **kw: self.page("好用的優惠說明"))
        self.assertIn("好用的優惠說明", self.sent[0])

        def boom(url, **kw):
            raise OSError()
        self.run_bot([self.art("c2", "[情報] 抓不到內文")], fetch_detail=boom)
        self.assertEqual(len(self.sent), 2)

    def test_body_fetch_can_be_disabled_and_skips_non_ptt(self):
        calls = []
        spy = lambda url, **kw: calls.append(url) or ""
        self.set_config(fetch_post_body=False)
        self.run_bot([self.art("d1")], fetch_detail=spy)
        self.set_config()
        self.run_bot([Article("[情報] 部落格文", "https://blog.example.com/p", "rss", require_info_or_hot=False,
                              published_time=self.now - timedelta(hours=1))], fetch_detail=spy)
        self.assertEqual(calls, [])


# ---------------------------------------------------------------- A11／A12 價格監控
class PriceImprovementTests(unittest.TestCase):
    def watch(self, **extra):
        return [{"name": "商品", "url": "https://example.com/p", "keyword": "X", "target_price": 1100, **extra}]

    def run_prices(self, prices, **extra):
        with tempfile.TemporaryDirectory() as tmp:
            state = PriceState(Path(tmp) / "p.json")
            seq = iter(prices)
            fetch = lambda url, **kw: f"<div>售價 {next(seq):,} 元</div>"
            counts = []
            with contextlib.redirect_stdout(io.StringIO()):
                for _ in prices:
                    counts.append(len(check_price_watches(self.watch(**extra), state, fetch=fetch)))
            return counts, state.data["https://example.com/p"]

    def test_alert_again_after_price_rises_above_target_and_drops_back(self):
        counts, last = self.run_prices([1099, 1099, 1500, 1099])
        self.assertEqual(counts, [1, 0, 0, 1])
        counts, last = self.run_prices([1099, 1500])
        self.assertIsNone(last["last_alerted_price"])  # 回到目標價以上就重置

    def test_alert_article_is_urgent_tier(self):
        with tempfile.TemporaryDirectory() as tmp, contextlib.redirect_stdout(io.StringIO()):
            alerts = check_price_watches(self.watch(), PriceState(Path(tmp) / "p.json"),
                                         fetch=lambda url, **kw: "<div>售價 1,000 元</div>")
        self.assertEqual(alerts[0].tier, "urgent")

    FEEBEE = ('<a class="items_link" href="/rd/a" title="SAMPO 整新 KM-VB14Q"></a>'
              '<span class="price xlarge" aria-label="NT$900">900</span>'
              '<a class="items_link" href="/rd/b" title="SAMPO KM-VB14Q 全新"></a>'
              '<span class="price xlarge" aria-label="NT$1,107">1,107</span>')

    def test_refurbished_and_second_hand_are_excluded_by_default(self):
        self.assertEqual(extract_price(self.FEEBEE, "lowest", "KM-VB14Q"), 1107)
        self.assertEqual(extract_price(self.FEEBEE, "lowest", "KM-VB14Q", exclude_keywords=()), 900)
        self.assertEqual(extract_price(self.FEEBEE, "lowest", "KM-VB14Q", exclude_keywords=("全新",)), 900)
        generic = "<div>KM-VB14Q 福利品 NT$800</div><div>KM-VB14Q NT$1,200</div>"
        self.assertEqual(extract_price(generic, "lowest", "KM-VB14Q"), 1200)
        self.assertEqual(extract_price(generic, "lowest", "KM-VB14Q", exclude_keywords=()), 800)

    def test_watch_uses_default_exclusions_and_allows_override(self):
        for extra, expected in (({}, 1107), ({"exclude_keywords": []}, 900)):
            with tempfile.TemporaryDirectory() as tmp, contextlib.redirect_stdout(io.StringIO()):
                state = PriceState(Path(tmp) / "p.json")
                check_price_watches(self.watch(extract="lowest", keyword="KM-VB14Q", **extra), state,
                                    fetch=lambda url, **kw: self.FEEBEE)
                self.assertEqual(state.data["https://example.com/p"]["last_price"], expected)

    def test_price_watch_config_validation_and_empty_default(self):
        item = {"url": "https://example.com/p", "keyword": "X", "exclude_keywords": "福利品"}
        with self.assertRaisesRegex(ValueError, r"price_watches\[0\]\.exclude_keywords"):
            validate_config(dict(DEFAULT_CONFIG, price_watches=[item]))
        validate_config(dict(DEFAULT_CONFIG, price_watches=[dict(item, exclude_keywords=["二手"])]))
        self.assertEqual(DEFAULT_CONFIG["price_watches"], [])
        self.assertEqual(load_config(ROOT / "config.json")["price_watches"], [])


# ---------------------------------------------------------------- A2 選配 heartbeat
class HeartbeatTests(BotCase):
    def test_ping_only_after_successful_real_run(self):
        with patch.object(main, "fetch_text") as ping:
            self.assertEqual(self.run_bot([self.art("a")], heartbeat_url="https://hb.example/ping")[0], 0)
            self.assertEqual(ping.call_count, 1)
            self.run_bot([self.art("b")], dry_run=True, heartbeat_url="https://hb.example/ping")
            self.assertEqual(ping.call_count, 1)  # dry-run 不通報
            self.run_bot([self.art("c")], heartbeat_url="")
            self.assertEqual(ping.call_count, 1)  # 沒設定：完全略過

            def failing(_):
                raise OSError()
            self.assertEqual(self.run_bot([self.art("d")], sender=failing, heartbeat_url="https://hb.example/ping")[0], 1)
            self.assertEqual(ping.call_count, 1)  # 失敗不通報

    def test_heartbeat_errors_do_not_change_result(self):
        with patch.object(main, "fetch_text", side_effect=OSError()):
            code, log = self.run_bot([self.art("a")], heartbeat_url="https://hb.example/ping")
        self.assertEqual(code, 0)
        self.assertIn("heartbeat 失敗", log)
        self.assertNotIn("hb.example", log)


# ---------------------------------------------------------------- 部署設定檔
class DeployedConfigTests(unittest.TestCase):
    def test_config_json_matches_requested_defaults(self):
        config = load_config(ROOT / "config.json")
        self.assertEqual(config["ptt_pages"], 1)
        self.assertEqual(config["ptt_pages_by_board"], {})
        self.assertEqual(config["max_notifications"], 20)
        # 加入 GAP、UNIQLO、出清、破盤（見 test_feed_binding.DeployedLifeDealConfigTests）
        self.assertEqual(config["watch_keywords"], ["札幌", "首爾", "虎航", "樂桃", "真航空", "酷航", "GAP", "UNIQLO", "出清", "破盤"])
        self.assertEqual(config["media_blacklist"], [])
        self.assertEqual(config["price_watches"], [])
        # 5 個機票 feed 維持 7d＋促銷詞過濾；2 個生活優惠 feed 另有自己的設定
        flights = [f for f in config["rss_feeds"] if f["name"].startswith("機票促銷")]
        self.assertEqual(len(flights), 5)
        self.assertTrue(all(f.get("when") == "7d" and f.get("noise_filter") for f in flights))
        # 6 個 PTT 看板 + 7 個 RSS（5 個機票 + 2 個生活優惠）
        self.assertEqual(len(main.build_sources(config)), 13)


if __name__ == "__main__":
    unittest.main()
