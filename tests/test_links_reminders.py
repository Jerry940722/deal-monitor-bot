"""優惠連結、到期提醒、RSS 路線同義詞的離線測試。"""

import contextlib
import io
import json
import unittest
from datetime import date, datetime
from pathlib import Path
from unittest.mock import patch

import main
from deal_monitor import notifiers
from deal_monitor.article_age import TAIPEI
from deal_monitor.config import DEFAULT_CONFIG, load_config, validate_config
from deal_monitor.filters import evaluate
from deal_monitor.history import SentHistory
from deal_monitor.links import DealLink, extract_deal_links, format_links_markdown, format_links_plain
from deal_monitor.models import Article
from deal_monitor.notifiers import DeliveryError, send_discord_article
from deal_monitor.sources import rss
from deal_monitor.sources.ptt import parse_post_body, parse_post_links_text
from deal_monitor.telegram import format_message, format_plain_message
from test_improvements import BotCase

ROOT = Path(__file__).resolve().parents[1]
GOOGLE_NEWS = "https://news.google.com/rss/search?q=x&hl=zh-TW&gl=TW&ceid=TW:zh-Hant"


def at(day, hour, minute=0, month=12, year=2026):
    return datetime(year, month, day, hour, minute, tzinfo=TAIPEI)


def page(body):
    return f'<div id="main-content">{body}<span class="f2">※ 發信站: x</span></div>'


# ------------------------------------------------------------------ 優惠連結抽取
class ExtractLinkTests(unittest.TestCase):
    MIXED = "\n".join([
        "全家買一送一 活動頁 https://www.family.example/event/coupon?id=1。",
        "商品頁：https://www.momoshop.com.tw/goods/GoodsDetail.jsp?i_code=1234567",
        "心得 https://blog.example.com/post/1",
        "https://i.imgur.com/abc.jpg",
        "https://imgur.com/a/xyz",
        "https://www.ptt.cc/bbs/CVS/M.1.A.1.html",
        "縮網址 https://reurl.cc/abcd",
        "https://cdn.example.com/a/pic.PNG?x=1",
    ])

    def urls(self, text, **kwargs):
        return [link.url for link in extract_deal_links(text, **kwargs)]

    def test_priority_limit_and_exclusions_with_many_kinds(self):
        links = extract_deal_links(self.MIXED)
        self.assertEqual([(l.kind, l.url) for l in links], [
            ("activity", "https://www.family.example/event/coupon?id=1"),
            ("product", "https://www.momoshop.com.tw/goods/GoodsDetail.jsp?i_code=1234567"),
            ("other", "https://blog.example.com/post/1")])  # 圖片、PTT 站內被排除；第 4 個（縮網址）超過 3 個上限

    def test_same_kind_keeps_order_of_appearance(self):
        text = "https://a.example/x\nhttps://b.example/y\nhttps://c.example/z\nhttps://d.example/w"
        self.assertEqual(self.urls(text), ["https://a.example/x", "https://b.example/y", "https://c.example/z"])

    def test_only_images_or_nothing_gives_empty_list(self):
        images = "https://i.imgur.com/a.jpg\nhttps://imgur.com/gallery/x\nhttps://a.example/p.GIF\nhttps://a.example/p.webp?w=1"
        self.assertEqual(extract_deal_links(images), [])
        self.assertEqual(extract_deal_links("沒有任何連結，請自行搜尋「全家 買一送一」"), [])
        self.assertEqual(extract_deal_links(""), [])
        self.assertEqual(extract_deal_links(None), [])
        self.assertEqual(format_links_markdown([]), "")
        self.assertEqual(format_links_plain([]), [])

    def test_ptt_internal_links_are_excluded_but_ppt_cc_shortener_is_kept(self):
        text = "https://www.ptt.cc/bbs/CVS/M.1.A.1.html\nhttps://term.ptt.cc/\nhttps://ptt.cc/x\nhttps://ppt.cc/fAbC"
        links = extract_deal_links(text)
        self.assertEqual([(l.host, l.shortened) for l in links], [("ppt.cc", True)])

    def test_shortened_urls_are_kept_and_labelled(self):
        short = extract_deal_links("https://bit.ly/xyz")[0]
        self.assertEqual((short.kind, short.shortened, short.label), ("other", True, "其他（縮網址）"))
        coupon = extract_deal_links("領券請按這裡：https://reurl.cc/abcd")[0]
        self.assertEqual((coupon.kind, coupon.shortened, coupon.label), ("activity", True, "活動／領券（縮網址）"))
        self.assertEqual(extract_deal_links("https://shp.ee/abc")[0].shortened, True)
        self.assertFalse(extract_deal_links("https://blog.example.com/a")[0].shortened)

    def test_trailing_punctuation_and_brackets(self):
        cases = {
            "(https://a.example/event)": "https://a.example/event",
            "網址：https://a.example/x,": "https://a.example/x",
            "https://a.example/x.": "https://a.example/x",
            "https://en.wikipedia.org/wiki/Foo_(bar)": "https://en.wikipedia.org/wiki/Foo_(bar)",
            "（https://a.example/event）請見": "https://a.example/event",
            "<https://a.example/y>": "https://a.example/y",
        }
        for text, expected in cases.items():
            with self.subTest(text=text):
                self.assertEqual(self.urls(text), [expected])

    def test_duplicates_are_merged(self):
        self.assertEqual(self.urls("https://a.example/event/\nhttps://www.a.example/event\nhttps://a.example/event#top"),
                         ["https://a.example/event/"])

    def test_classification_details(self):
        kinds = {
            "https://shop.example.com/item/5?utm_campaign=sale": "product",  # 追蹤參數不能當活動
            "https://www.momoshop.com.tw/goods/GoodsDetail.jsp?i_code=1&utm_campaign=x": "product",
            "https://shopee.tw/some-product-i.123.456": "product",
            "https://www.coupang.com/vp/products/12345": "product",
            "https://24h.pchome.com.tw/prod/DAAA-1": "product",
            "https://x.example/%E6%B4%BB%E5%8B%95/2026": "activity",
            "https://shopee.tw/voucher/abc": "activity",
            "https://www.coupang.com/np/campaigns/82": "activity",
            "https://x.example/page.php?pid=9": "product",
            "https://x.example/about": "other",
        }
        for url, kind in kinds.items():
            with self.subTest(url=url):
                self.assertEqual(extract_deal_links(url)[0].kind, kind)

    def test_context_words_classify_unknown_urls(self):
        self.assertEqual(extract_deal_links("領券請至 https://x.example/a")[0].kind, "activity")
        self.assertEqual(extract_deal_links("購買連結 https://x.example/a")[0].kind, "product")
        self.assertEqual(extract_deal_links("https://x.example/a")[0].kind, "other")

    def test_invalid_and_oversized_urls_are_skipped(self):
        text = "ftp://a.example/x\njavascript:alert(1)\nhttp://localhost/x\nhttps://nodot/x\nhttps://a.example/" + "x" * 600
        self.assertEqual(extract_deal_links(text), [])

    def test_never_invents_links(self):
        for link in extract_deal_links(self.MIXED):
            self.assertIn(link.url, self.MIXED)
        self.assertNotIn("google.com/search", "".join(self.urls("全家買一送一")))

    def test_markdown_field_masks_url_and_respects_length(self):
        text = format_links_markdown([DealLink("https://a.example/Foo_(bar)", "other", "a.example")])
        self.assertIn("%28bar%29", text)
        self.assertTrue(text.startswith("🔗 [其他｜a.example]("))
        links = [DealLink(f"https://a{i}.example/event/" + "x" * 400, "activity", f"a{i}.example") for i in range(3)]
        field = format_links_markdown(links)
        self.assertLessEqual(len(field), 1024)
        self.assertEqual(len(field.splitlines()), 2)  # 放不下的整條捨棄，不截斷網址
        self.assertTrue(all(line.endswith(")") for line in field.splitlines()))
        short = format_links_markdown([DealLink("https://reurl.cc/a", "activity", "reurl.cc", True)])
        self.assertIn("活動／領券（縮網址）", short)


# ------------------------------------------------------------------ PTT 內文：簽名檔與引言
class PostLinksTextTests(unittest.TestCase):
    HTML = page(
        '<div class="article-metaline"><span class="article-meta-tag">作者</span>'
        '<span class="article-meta-value">someone</span></div>\n'
        "活動頁 https://a.example/event\n: https://quoted.example/old\n※ 引述《other》之銘言：\n"
        '<div class="richcontent"><blockquote><a href="//imgur.com/a/abc">圖</a></blockquote></div>\n'
        "商品 https://a.example/goods/1\n--\n我的簽名檔 https://sign.example/me\n")

    def test_signature_quotes_and_meta_are_excluded(self):
        text = parse_post_links_text(self.HTML)
        self.assertIn("https://a.example/event", text)
        self.assertIn("https://a.example/goods/1", text)
        for hidden in ("sign.example", "quoted.example", "someone", "imgur"):
            self.assertNotIn(hidden, text)
        self.assertEqual([l.kind for l in extract_deal_links(text)], ["activity", "product"])

    def test_parse_post_body_behaviour_is_unchanged(self):
        body = parse_post_body(self.HTML)
        self.assertIn("sign.example", body)  # 摘要與期限解析沿用原行為（含簽名檔）
        self.assertNotIn("--", body.splitlines())

    def test_excerpt_never_contains_urls(self):
        from deal_monitor.sources.ptt import make_excerpt
        excerpt = make_excerpt("領券 https://a.example/event 請見\nhttps://i.imgur.com/a.jpg\n第二行說明")
        self.assertEqual(excerpt, "領券 請見 第二行說明")

    def test_fixture_page_gives_the_event_link(self):
        html = (ROOT / "tests" / "fixtures" / "ptt_post_cvs.html").read_text(encoding="utf-8")
        links = extract_deal_links(parse_post_links_text(html))
        self.assertEqual([(l.kind, l.url) for l in links], [("activity", "https://www.family.example/event")])


# ------------------------------------------------------------------ 通知呈現
class LinkRenderingTests(unittest.TestCase):
    def article(self, links, **kwargs):
        return Article("[情報] 全家買一送一", "https://www.ptt.cc/bbs/CVS/M.1.A.1.html", "PTT CVS", deal_links=links, **kwargs)

    LINKS = [DealLink("https://www.family.example/event?a=1&b=2", "activity", "family.example"),
             DealLink("https://reurl.cc/abc", "other", "reurl.cc", True)]

    def fields(self, article):
        payload = notifiers.build_discord_embed_payload(article, DEFAULT_CONFIG)
        return [f["name"] for f in payload["embeds"][0]["fields"]], {f["name"]: f["value"] for f in payload["embeds"][0]["fields"]}

    def test_embed_has_links_field_before_original_link(self):
        names, values = self.fields(self.article(self.LINKS))
        self.assertLess(names.index("🎁 優惠連結"), names.index("🔗 原文"))
        self.assertEqual(values["🔗 原文"], "https://www.ptt.cc/bbs/CVS/M.1.A.1.html")
        self.assertIn("(https://www.family.example/event?a=1&b=2)", values["🎁 優惠連結"])
        self.assertIn("其他（縮網址）｜reurl.cc", values["🎁 優惠連結"])

    def test_embed_has_no_links_field_without_links_or_for_price_alerts(self):
        names, _ = self.fields(self.article([]))
        self.assertNotIn("🎁 優惠連結", names)
        price = Article("商品", "https://feebee.com.tw/s/X/", "飛比價格", deal_links=self.LINKS,
                        price_info={"price": 1099, "target_price": 1100})
        self.assertNotIn("🎁 優惠連結", self.fields(price)[0])

    def test_plain_fallback_keeps_links_and_ends_with_original_link(self):
        calls = []

        def fake(url, payload, timeout=20):
            calls.append(payload)
            if len(calls) == 1:
                error = DeliveryError("HTTP 400")
                error.status = 400
                raise error
        article = Article("標題" * 1500, "https://www.ptt.cc/bbs/CVS/M.1.A.1.html", "PTT CVS", deal_links=self.LINKS)
        with patch.object(notifiers, "_post_json", side_effect=fake):
            send_discord_article("https://discord.example/hook", article, DEFAULT_CONFIG)
        content = calls[1]["content"]
        self.assertIn("🎁 優惠連結：", content)
        self.assertIn("• 活動／領券：https://www.family.example/event?a=1&b=2", content)
        self.assertIn("• 其他（縮網址）：https://reurl.cc/abc", content)
        self.assertTrue(content.endswith("🔗 原文：" + article.url))
        self.assertLessEqual(notifiers._u16_width(content), 2000)

    def test_plain_and_telegram_formats(self):
        article = self.article(self.LINKS)
        lines = format_plain_message(article, DEFAULT_CONFIG).splitlines()
        self.assertTrue(lines[-1].startswith("🔗 原文："))
        self.assertEqual(lines[lines.index("🎁 優惠連結：") + 1], "• 活動／領券：https://www.family.example/event?a=1&b=2")
        html_text = format_message(article, DEFAULT_CONFIG)
        self.assertIn('<a href="https://www.family.example/event?a=1&amp;b=2">活動／領券｜family.example</a>', html_text)
        self.assertNotIn("優惠連結", format_message(self.article([]), DEFAULT_CONFIG))
        self.assertNotIn("優惠連結", format_plain_message(self.article([]), DEFAULT_CONFIG))


# ------------------------------------------------------------------ 流程整合
class LinkPipelineTests(BotCase):
    BODY = ("活動期間至 12/31 止\n領券請至 https://www.starbucks.example/promo/coupon。\n"
            "商品 https://www.momoshop.com.tw/goods/GoodsDetail.jsp?i_code=99\n圖 https://i.imgur.com/a.jpg\n"
            "--\n簽名 https://sign.example/me\n")

    def test_message_carries_deal_links_not_images_or_signature(self):
        self.run_bot([self.art("p1", "[情報] 星巴克買一送一")], fetch_detail=lambda url, **kw: page(self.BODY))
        text = self.sent[0]
        # 這個測試管道收到的是 Telegram 風格的 HTML 訊息
        self.assertIn('• <a href="https://www.starbucks.example/promo/coupon">活動／領券｜starbucks.example</a>', text)
        self.assertIn('• <a href="https://www.momoshop.com.tw/goods/GoodsDetail.jsp?i_code=99">商品｜momoshop.com.tw</a>', text)
        for hidden in ("imgur", "sign.example"):  # 圖片、簽名檔連結不會出現在優惠連結，也不會出現在摘要
            self.assertNotIn(hidden, text)
        self.assertTrue(text.splitlines()[-1].startswith('🔗 <a href="https://www.ptt.cc/'))

    def test_no_links_in_body_means_no_links_section(self):
        self.run_bot([self.art("p1", "[情報] 一般優惠")], fetch_detail=lambda url, **kw: page("只有文字 https://i.imgur.com/a.jpg"))
        self.assertNotIn("優惠連結", self.sent[0])

    def test_disabled_by_config_or_missing_body(self):
        self.set_config(deal_links_enabled=False)
        self.run_bot([self.art("p1", "[情報] 一般優惠")], fetch_detail=lambda url, **kw: page(self.BODY))
        self.assertNotIn("優惠連結", self.sent[0])

        def boom(url, **kw):
            raise OSError()
        self.set_config()
        self.run_bot([self.art("p2", "[情報] 內文抓不到")], fetch_detail=boom)
        self.assertEqual(len(self.sent), 2)  # 抓不到內文照常推播
        self.assertNotIn("優惠連結", self.sent[1])

    def test_rss_articles_keep_original_link_only(self):
        calls = []
        rss_article = Article("[情報] 部落格優惠", "https://blog.example.com/p", "RSS", require_info_or_hot=False,
                              published_time=self.now)
        self.run_bot([rss_article], fetch_detail=lambda url, **kw: calls.append(url) or page(self.BODY))
        self.assertEqual(calls, [])
        self.assertNotIn("優惠連結", self.sent[0])
        self.assertIn('<a href="https://blog.example.com/p">查看原文</a>', self.sent[0])

    def test_config_validation_for_new_switches(self):
        for key, bad in (("deal_links_enabled", "yes"), ("deadline_reminder_enabled", 1),
                         ("deadline_reminder_hour", 24), ("rss_synonym_context", "機票")):
            with self.subTest(key=key):
                with self.assertRaisesRegex(ValueError, key):
                    validate_config(dict(DEFAULT_CONFIG, **{key: bad}))


# ------------------------------------------------------------------ 到期提醒
class DeadlineReminderTests(BotCase):
    VIP = "[情報] 星巴克買一送一 即日起至12/31"

    def reminder_messages(self):
        return [m for m in self.sent if "優惠即將截止" in m]

    def test_only_urgent_with_clear_future_deadline_is_registered(self):
        rows = [self.art("urgent", self.VIP, push=5),
                self.art("normal", "[情報] 一般優惠 即日起至12/31", push=5),
                self.art("nodate", "[情報] 星巴克沒寫期限", push=5),
                self.art("tomorrow", "[情報] 星巴克明天到期 即日起至12/24", push=5),
                self.art("today", "[情報] 星巴克今天到期 即日起至12/23", push=5),
                self.art("unclear", "[情報] 星巴克 12/31 開賣", push=5)]
        self.run_bot(rows)
        reminders = SentHistory(self.hist).reminders
        self.assertEqual([r["url"] for r in reminders], [rows[0].url])
        self.assertEqual((reminders[0]["deadline"], reminders[0]["reminded"]), ("2026-12-31", False))

    def test_reminder_sent_once_the_day_before_after_configured_hour(self):
        self.run_bot([self.art("u", self.VIP, push=5)])
        sent_before = len(self.sent)
        for when in (at(29, 12), at(30, 7, 30), at(30, 7, 52)):  # 太早、或還沒到 8 點
            self.set_now(when)
            self.run_bot([])
        self.assertEqual(len(self.sent), sent_before)
        self.set_now(at(30, 8, 7))
        _, log = self.run_bot([])
        self.assertEqual(len(self.reminder_messages()), 1)
        text = self.reminder_messages()[0]
        for needle in ("明天截止（2026-12-31）", "星巴克買一送一", "🔗 https://www.ptt.cc/bbs/CVS/M.u.A.000.html"):
            self.assertIn(needle, text)
        self.assertIn("到期提醒已送出 1 則", log)
        for when in (at(30, 9), at(31, 9)):
            self.set_now(when)
            self.run_bot([])
        self.assertEqual(len(self.reminder_messages()), 1)  # 只提醒一次
        self.assertTrue(SentHistory(self.hist).reminders[0]["reminded"])

    def test_missed_day_before_is_sent_on_deadline_day_and_expired_are_pruned(self):
        self.run_bot([self.art("u", self.VIP, push=5)])
        self.set_now(at(31, 9))
        self.run_bot([])
        self.assertIn("今天截止", self.reminder_messages()[0])
        self.set_now(at(1, 10, month=1, year=2027))
        self.run_bot([])
        self.assertEqual(SentHistory(self.hist).reminders, [])
        self.assertEqual(len(self.reminder_messages()), 1)

    def test_reminder_includes_first_deal_link(self):
        body = "活動至 12/31 止\n領券 https://www.starbucks.example/promo/coupon\n"
        self.run_bot([self.art("u", "[情報] 星巴克買一送一", push=5)], fetch_detail=lambda url, **kw: page(body))
        self.set_now(at(30, 8, 7))
        self.run_bot([])
        self.assertIn("🎁 https://www.starbucks.example/promo/coupon", self.reminder_messages()[0])

    def test_many_due_items_are_combined_and_rest_follow_next_round(self):
        self.run_bot([self.art(f"u{i}", f"[情報] 星巴克第{i}檔 即日起至12/31", push=5) for i in range(7)])
        self.set_now(at(30, 8, 7))
        self.run_bot([])
        first = self.reminder_messages()
        self.assertEqual(len(first), 1)
        self.assertIn("7 則", first[0])
        self.assertIn("另有 2 則，下一輪補提醒", first[0])
        self.set_now(at(30, 8, 22))
        self.run_bot([])
        self.assertEqual(len(self.reminder_messages()), 2)
        self.assertIn("2 則", self.reminder_messages()[1])
        self.set_now(at(30, 8, 37))
        self.run_bot([])
        self.assertEqual(len(self.reminder_messages()), 2)

    def test_failed_delivery_keeps_reminder_and_retries(self):
        self.run_bot([self.art("u", self.VIP, push=5)])

        def picky(text):
            if "優惠即將截止" in text:
                raise OSError()
            self.sent.append(text)
        self.set_now(at(30, 8, 7))
        code, _ = self.run_bot([], sender=picky)
        self.assertEqual(code, 1)
        self.assertFalse(SentHistory(self.hist).reminders[0]["reminded"])
        self.set_now(at(30, 8, 22))
        self.assertEqual(self.run_bot([])[0], 0)
        self.assertEqual(len(self.reminder_messages()), 1)

    def test_disabled_dry_run_and_quiet_hours(self):
        self.set_config(deadline_reminder_enabled=False)
        self.run_bot([self.art("a", self.VIP, push=5)])
        self.assertEqual(SentHistory(self.hist).reminders, [])
        self.set_config()
        self.run_bot([self.art("b", "[情報] 星巴克乾跑 即日起至12/31", push=5)], dry_run=True)
        self.assertEqual(SentHistory(self.hist).reminders, [])
        self.run_bot([self.art("c", "[情報] 星巴克靜音 即日起至12/31", push=5)])
        self.set_config(quiet_hours={"enabled": True, "start": "07:00", "end": "10:00"})
        self.set_now(at(30, 8, 7))
        self.run_bot([])
        self.assertEqual(self.reminder_messages(), [])
        self.set_now(at(30, 10, 7))
        self.run_bot([])
        self.assertEqual(len(self.reminder_messages()), 1)

    def test_deferred_normal_items_never_get_reminders(self):
        self.set_now(at(23, 2))
        self.run_bot([self.art("n", "[情報] 一般優惠 即日起至12/31", push=5)])
        self.assertEqual(SentHistory(self.hist).reminders, [])


class ReminderStateTests(BotCase):
    def test_history_reminders_are_backward_compatible_and_validated(self):
        self.hist.write_text(json.dumps({"version": 1, "initialized": True, "urls": [], "baselined_sources": [],
                                         "baseline_urls": {}, "window_processed": {}, "source_health": {}}))
        state = SentHistory(self.hist)
        self.assertEqual(state.reminders, [])
        state.add_reminder("https://x/1", "標題", "2026-12-31", "https://x/link")
        state.add_reminder("https://x/1", "重複", "2026-12-31")
        state.save()
        again = SentHistory(self.hist)
        self.assertEqual(again.reminders, [{"url": "https://x/1", "title": "標題", "deadline": "2026-12-31",
                                            "link": "https://x/link", "reminded": False}])
        data = json.loads(self.hist.read_text())
        for bad in ([{"url": "u", "title": "t", "deadline": "12/31"}], [{"url": "u"}], "x",
                    [{"url": "u", "title": "t", "deadline": "2026-12-31", "reminded": "no"}]):
            broken = dict(data, reminders=bad)
            self.hist.write_text(json.dumps(broken))
            with self.assertRaisesRegex(ValueError, "reminders"):
                SentHistory(self.hist)
            self.assertEqual(json.loads(self.hist.read_text()), broken)  # 壞檔不被覆寫

    def test_prune_drops_past_deadlines(self):
        state = SentHistory(self.hist)
        state.reminders = [{"url": "a", "title": "t", "deadline": "2026-12-22", "link": "", "reminded": True},
                           {"url": "b", "title": "t", "deadline": "2026-12-23", "link": "", "reminded": False}]
        state.prune(at(23, 10), 3)
        self.assertEqual([r["url"] for r in state.reminders], ["b"])


# ------------------------------------------------------------------ RSS 路線同義詞
class RouteSynonymTests(BotCase):
    def feed_article(self, title, **kwargs):
        defaults = dict(route_keywords=("札幌",), route_synonyms=("北海道",),
                        synonym_context=tuple(DEFAULT_CONFIG["rss_synonym_context"]),
                        promo_keywords=tuple(DEFAULT_CONFIG["rss_promo_keywords"]))
        defaults.update(kwargs)
        return Article(title, "https://news.example/" + str(abs(hash(title))), "RSS", require_info_or_hot=False, **defaults)

    def test_synonym_needs_context_word_and_promo_word_still_applies(self):
        passed = ["札幌機票促銷 8,000元起", "北海道機票特價 8000元起", "樂桃 北海道 航班 限時優惠"]
        for title in passed:
            with self.subTest(title=title):
                self.assertTrue(evaluate(self.feed_article(title), DEFAULT_CONFIG).notify)
        blocked = {
            "北海道旅遊住宿優惠": "RSS 無路線詞",  # 只有同義詞、沒有機票類情境詞
            "北海道熊出沒 民眾避免登山": "RSS 無路線詞",
            "首爾機票特價": "RSS 無路線詞",
            "北海道機票攻略 如何訂最便宜": "RSS 無促銷詞",  # 促銷詞條件不變
        }
        for title, rule in blocked.items():
            with self.subTest(title=title):
                decision = evaluate(self.feed_article(title), DEFAULT_CONFIG)
                self.assertEqual((decision.notify, decision.blocked), (False, rule))

    def test_synonym_hit_is_explained_and_direct_hit_is_not_labelled(self):
        self.assertIn("路線同義詞：北海道", evaluate(self.feed_article("北海道機票特價"), DEFAULT_CONFIG).reasons)
        direct = evaluate(self.feed_article("札幌機票特價 北海道"), DEFAULT_CONFIG)
        self.assertNotIn("路線同義詞：北海道", direct.reasons)

    def test_behaviour_without_synonyms_is_unchanged(self):
        article = self.feed_article("北海道機票特價", route_synonyms=(), synonym_context=())
        self.assertEqual(evaluate(article, DEFAULT_CONFIG).blocked, "RSS 無路線詞")

    def test_synonym_only_feed_without_route_keywords(self):
        article = self.feed_article("仁川機票特價", route_keywords=(), route_synonyms=("仁川",))
        self.assertTrue(evaluate(article, DEFAULT_CONFIG).notify)
        self.assertEqual(evaluate(self.feed_article("仁川機場塞車", route_keywords=(), route_synonyms=("仁川",)),
                                  DEFAULT_CONFIG).blocked, "RSS 無路線詞")

    def test_synthetic_noise_sample_stays_small(self):
        """合成標題（不是實測資料）：確認同義詞只放行機票促銷，旅遊新聞與非促銷不會增加。"""
        titles = [
            "北海道機票特價 8000元起", "北海道自由行攻略 景點推薦", "北海道飯店優惠 雙人房特價", "北海道天氣 本週降雪",
            "北海道熊出沒 登山客注意", "札幌機票促銷", "北海道美食 必吃拉麵", "北海道航班增班 新千歲直飛",
            "北海道樂桃 限時優惠 來回票價", "北海道租車特價", "北海道旅展 免費入場", "北海道新幹線 開通",
        ]
        passed = [t for t in titles if evaluate(self.feed_article(t), DEFAULT_CONFIG).notify]
        self.assertEqual(passed, ["北海道機票特價 8000元起", "札幌機票促銷", "北海道樂桃 限時優惠 來回票價"])

    def test_end_to_end_from_feed_options_to_notifications(self):
        recent = "Wed, 23 Dec 2026 06:00:00 GMT"
        titles = ["北海道機票特價 8000元起 - 甲報", "北海道旅遊住宿優惠 - 乙報", "札幌機票促銷 - 丙報"]
        items = "".join(f"<item><title>{t}</title><link>https://news.example/{i}</link><pubDate>{recent}</pubDate></item>"
                        for i, t in enumerate(titles))
        xml = f"<rss><channel>{items}</channel></rss>"
        config = dict(DEFAULT_CONFIG, ptt_boards=[], rss_feeds=[{
            "name": "機票促銷｜札幌", "url": GOOGLE_NEWS, "noise_filter": True, "when": "7d",
            "route_keywords": ["札幌"], "route_synonyms": ["北海道"]}])
        (name, fetch_source), = main.build_sources(config, fetch=lambda url, **kw: xml)
        code, log = self.run_bot(sources=[(name, fetch_source)])
        self.assertEqual(code, 0)
        self.assertEqual(len(self.sent), 2)
        self.assertTrue(any("北海道機票特價" in m and "路線同義詞：北海道" in m for m in self.sent))
        self.assertIn("RSS 無路線詞 1", log)

    def test_feed_option_validation(self):
        for key in ("route_synonyms", "synonym_context"):
            with self.subTest(key=key):
                bad = dict(DEFAULT_CONFIG, rss_feeds=[{"url": GOOGLE_NEWS, key: "北海道"}])
                with self.assertRaisesRegex(ValueError, rf"rss_feeds\[0\]\.{key}"):
                    validate_config(bad)
        ok = dict(DEFAULT_CONFIG, rss_feeds=[{"url": GOOGLE_NEWS, "route_synonyms": ["北海道"], "synonym_context": ["機票"]}])
        validate_config(ok)

    def test_deployed_config_has_synonyms_and_unchanged_promo_words(self):
        config = load_config(ROOT / "config.json")
        feeds = {f["name"]: f for f in config["rss_feeds"]}
        self.assertEqual(feeds["機票促銷｜札幌"]["route_synonyms"], ["北海道"])
        self.assertEqual(feeds["機票促銷｜札幌"]["route_keywords"], ["札幌"])
        self.assertEqual(feeds["機票促銷｜首爾"]["route_synonyms"], ["仁川"])
        for name, synonym in (("機票促銷｜北海道", "北海道"), ("機票促銷｜仁川", "仁川")):
            self.assertEqual(feeds[name]["route_synonyms"], [synonym])
            self.assertEqual(feeds[name]["route_keywords"], [])
        self.assertEqual(len({f["url"] for f in config["rss_feeds"]}), len(config["rss_feeds"]))
        self.assertTrue(all(f["noise_filter"] and f["when"] == "7d" for f in config["rss_feeds"] if f["name"].startswith("機票促銷")))
        self.assertEqual(config["rss_promo_keywords"], ["促銷", "優惠", "特價", "折扣", "買一送一", "限時", "開賣", "元起", "0元", "免費", "早鳥", "快閃"])
        self.assertEqual(config["watch_keywords"], ["札幌", "首爾", "虎航", "樂桃", "真航空", "酷航", "GAP", "UNIQLO", "出清", "破盤"])


if __name__ == "__main__":
    unittest.main()
