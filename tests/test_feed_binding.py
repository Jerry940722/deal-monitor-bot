"""閉包晚綁定 bug 的回歸測試，以及生活優惠 feed 與關鍵字設定的測試。"""

import unittest
from pathlib import Path
from urllib.parse import parse_qs, unquote, urlsplit

import main
from deal_monitor.article_age import TAIPEI
from deal_monitor.config import DEFAULT_CONFIG, load_config, normalize_rss_feeds, validate_config
from deal_monitor.filters import evaluate
from deal_monitor.models import Article
from test_improvements import BotCase

ROOT = Path(__file__).resolve().parents[1]
RECENT = "Wed, 23 Dec 2026 06:00:00 GMT"
URL_ANOMALY = ("https://news.google.com/rss/search?q=%E5%87%BA%E6%B8%85%20OR%20%E7%A0%B4%E7%9B%A4%20OR%20%E6%AE%BA%E5%88%B0%E9%AA%A8"
               "%E6%8A%98%20OR%20%E7%8B%82%E6%AE%BA%20OR%20%E6%B8%85%E5%80%89%20OR%200.3%E6%8A%98%20OR%20%E6%95%B4%E9%9D%A2%E7%89%86"
               "&hl=zh-TW&gl=TW&ceid=TW:zh-Hant")
URL_BRANDS = ("https://news.google.com/rss/search?q=GAP%20OR%20UNIQLO%20OR%20%E7%84%A1%E5%8D%B0%E8%89%AF%E5%93%81%20OR%20ZARA%20OR%20H%26M"
              "&hl=zh-TW&gl=TW&ceid=TW:zh-Hant")


def feed_url(marker):
    return f"https://news.google.com/rss/search?q={marker}&hl=zh-TW&gl=TW&ceid=TW:zh-Hant"


def rss_xml(marker, titles):
    items = "".join(f"<item><title>{t}</title><link>https://news.example/{marker}/{i}</link><pubDate>{RECENT}</pubDate></item>"
                    for i, t in enumerate(titles))
    return f"<rss><channel>{items}</channel></rss>"


class FeedBindingTests(BotCase):
    TITLES = ["北海道機票特價 8000元起", "仁川機票特價 8000元起", "札幌機票特價 8000元起",
              "廉航機票特價 999元起", "Trip.com優惠碼2026｜12月獨家5%折扣"]

    def config(self):
        return dict(DEFAULT_CONFIG, ptt_boards=[], rss_feeds=[
            {"name": "A札幌", "url": feed_url("a"), "noise_filter": True, "route_keywords": ["札幌"], "route_synonyms": ["北海道"]},
            {"name": "B仁川", "url": feed_url("b"), "noise_filter": True, "route_keywords": [], "route_synonyms": ["仁川"]},
            {"name": "C廉航", "url": feed_url("c"), "noise_filter": True, "route_keywords": ["廉航"]},
        ])

    def fetch(self, url, **kwargs):
        marker = parse_qs(urlsplit(url).query)["q"][0]
        return rss_xml(marker, self.TITLES)

    def articles_by_feed(self):
        sources = dict(main.build_sources(self.config(), fetch=self.fetch))
        feeds = normalize_rss_feeds(self.config()["rss_feeds"])
        from hashlib import sha256
        return {f["name"]: sources["RSS:" + sha256(f["url"].encode()).hexdigest()]() for f in feeds}

    def test_each_feed_keeps_its_own_synonyms_and_context(self):
        by_feed = self.articles_by_feed()
        expected = {"A札幌": ("北海道",), "B仁川": ("仁川",), "C廉航": ()}
        for name, synonyms in expected.items():
            for article in by_feed[name]:
                self.assertEqual(article.route_synonyms, synonyms, name)
                self.assertEqual(bool(article.synonym_context), bool(synonyms), name)

    def test_feeds_do_not_interfere_in_filtering(self):
        by_feed = self.articles_by_feed()

        def passed(name):
            return sorted(a.title for a in by_feed[name] if evaluate(a, DEFAULT_CONFIG).notify)
        self.assertEqual(passed("A札幌"), ["北海道機票特價 8000元起", "札幌機票特價 8000元起"])
        self.assertEqual(passed("B仁川"), ["仁川機票特價 8000元起"])  # 沒有路線詞的垃圾與別 feed 的同義詞都不通過
        self.assertEqual(passed("C廉航"), ["廉航機票特價 999元起"])
        junk = next(a for a in by_feed["B仁川"] if a.title.startswith("Trip.com"))
        self.assertEqual(evaluate(junk, DEFAULT_CONFIG).blocked, "RSS 無路線詞")

    def test_end_to_end_run_sends_only_matching_items_per_feed(self):
        sources = main.build_sources(self.config(), fetch=self.fetch)
        code, log = self.run_bot(sources=sources)
        self.assertEqual(code, 0)
        text = "\n".join(self.sent)
        self.assertEqual(len(self.sent), 4)  # A：北海道、札幌；B：仁川；C：廉航
        for title in ("北海道機票特價", "札幌機票特價", "仁川機票特價", "廉航機票特價"):
            self.assertIn(title, text)
        self.assertNotIn("Trip.com", text)
        self.assertIn("RSS 無路線詞", log)

    def test_real_config_feeds_bind_their_own_synonyms(self):
        """回歸測試：用實際的 config.json，每個 feed 的 Article 都要帶自己的同義詞（修正前全部是空的）。"""
        config = load_config(ROOT / "config.json")
        from hashlib import sha256
        sources = dict(main.build_sources(config, fetch=lambda url, **kw: rss_xml("x", ["測試標題"])))
        checked = 0
        for feed in normalize_rss_feeds(config["rss_feeds"]):
            articles = sources["RSS:" + sha256(feed["url"].encode()).hexdigest()]()
            self.assertTrue(articles)
            for article in articles:
                self.assertEqual(article.route_synonyms, tuple(feed.get("route_synonyms", ())), feed["name"])
                self.assertEqual(article.route_keywords, tuple(feed.get("route_keywords", ())), feed["name"])
            checked += 1
        self.assertEqual(checked, 7)


class DeployedLifeDealConfigTests(unittest.TestCase):
    config = load_config(ROOT / "config.json")
    feeds = {f["name"]: f for f in config["rss_feeds"]}

    def article(self, title, feed_name=None, **kwargs):
        route = tuple(self.feeds[feed_name]["route_keywords"]) if feed_name else ()
        return Article(title, "https://n.example/" + str(abs(hash(title))), "RSS" if feed_name else "PTT",
                       require_info_or_hot=not feed_name, route_keywords=route, **kwargs)

    def test_keyword_and_limit_values_are_exactly_as_requested(self):
        self.assertEqual(self.config["blacklist_keywords"],
                         ["地區限定", "請益", "討論", "已結束", "Re:", "持股", "法人", "股票", "台股", "庫存股", "法拍"])
        self.assertEqual(self.config["watch_keywords"], ["札幌", "首爾", "虎航", "樂桃", "真航空", "酷航", "GAP", "UNIQLO", "出清", "破盤"])
        self.assertEqual((self.config["daily_notification_limit"], self.config["digest_max_items"]), (6, 30))
        for region in ("高雄", "台南", "嘉義", "台中", "屏東"):  # 地區黑名單先不加
            self.assertNotIn(region, self.config["blacklist_keywords"])
        self.assertEqual(self.config["quiet_hours"], {"enabled": True, "start": "00:00", "end": "07:00"})
        validate_config(self.config)

    def test_new_feeds_have_requested_fields_and_old_feeds_are_kept(self):
        anomaly, brands = self.feeds["生活優惠｜價格異常"], self.feeds["生活優惠｜服飾品牌"]
        self.assertEqual((anomaly["url"], anomaly["when"], anomaly["max_article_age_days"], anomaly["noise_filter"],
                          anomaly["require_info_or_hot"]), (URL_ANOMALY, "1d", 2, False, False))
        self.assertEqual(anomaly["route_keywords"], ["出清", "破盤", "骨折", "狂殺", "殺瘋", "殺到", "清倉", "整面牆", "0.3折", "1折", "2折", "3折"])
        self.assertEqual((brands["url"], brands["when"], brands["max_article_age_days"], brands["noise_filter"],
                          brands["require_info_or_hot"]), (URL_BRANDS, "2d", 2, False, False))
        self.assertEqual(brands["route_keywords"], ["出清", "特賣", "下殺", "破盤", "殺到", "折起", "週年慶"])
        for name in ("機票促銷｜札幌", "機票促銷｜首爾", "機票促銷｜北海道", "機票促銷｜仁川", "機票促銷｜廉航"):
            self.assertIn(name, self.feeds)
        urls = [f["url"] for f in self.config["rss_feeds"]]
        self.assertEqual(len(urls), len(set(urls)))

    def test_feed_urls_decode_to_the_intended_queries_and_when_is_added(self):
        query = parse_qs(urlsplit(URL_ANOMALY).query)["q"][0]
        self.assertEqual(query, "出清 OR 破盤 OR 殺到骨折 OR 狂殺 OR 清倉 OR 0.3折 OR 整面牆")
        self.assertEqual(parse_qs(urlsplit(URL_BRANDS).query)["q"][0], "GAP OR UNIQLO OR 無印良品 OR ZARA OR H&M")
        for name, suffix in (("生活優惠｜價格異常", "when:1d"), ("生活優惠｜服飾品牌", "when:2d")):
            feed = self.feeds[name]
            request = main.add_when_operator(feed["url"], feed["when"])
            self.assertTrue(unquote(parse_qs(urlsplit(request).query)["q"][0]).endswith(suffix))
            self.assertEqual(parse_qs(urlsplit(request).query)["ceid"], ["TW:zh-Hant"])

    def test_gap_headlines_pass_and_finance_or_unrelated_titles_do_not(self):
        gap_titles = ["GAP冬裝殺瘋了！4000元外套只要97元 他狂掃9件千元有找", "狂殺0.3折！GAP 3999元外套只賣97元 網驚：買9件不到900塊",
                      "GAP殺瘋了！3999元外套「出清價97元」 掃9件不到900元", "寒流來襲！「3大服飾品牌」破盤價 一票瘋搶"]
        for title in gap_titles:
            with self.subTest(title=title):
                decision = evaluate(self.article(title, "生活優惠｜價格異常"), self.config)
                self.assertTrue(decision.notify)
                self.assertEqual(decision.tier, "urgent")
        for title, rule in (("台積電法人出清持股", "黑名單"), ("某股票出清庫存股", "黑名單"), ("全聯PARTY 買1送1", "RSS 無路線詞")):
            with self.subTest(title=title):
                self.assertEqual(evaluate(self.article(title, "生活優惠｜價格異常"), self.config).blocked, rule)
        self.assertTrue(evaluate(self.article("UNIQLO歲末特賣開跑", "生活優惠｜服飾品牌"), self.config).notify)
        self.assertEqual(evaluate(self.article("UNIQLO新品聯名登場", "生活優惠｜服飾品牌"), self.config).blocked, "RSS 無路線詞")

    def test_ptt_rules_with_new_keywords(self):
        reply = Article("Re: [情報] LINE+3", "https://p/1", "PTT", push_count=2)
        self.assertEqual(evaluate(reply, self.config).blocked, "黑名單")
        info = evaluate(Article("[情報] GAP 南港出清 97元", "https://p/2", "PTT", push_count=0), self.config)
        self.assertEqual((info.notify, info.tier), (True, "urgent"))
        review = evaluate(Article("[心得] UNIQLO 外套開箱", "https://p/3", "PTT", push_count=0), self.config)
        self.assertEqual((review.notify, review.tier), (True, "urgent"))  # 關注關鍵字放寬推文門檻
        self.assertTrue(evaluate(Article("[情報] 高雄 優特塔可 週2限定", "https://p/4", "PTT", push_count=0), self.config).notify)
        plain = evaluate(Article("[情報] LINE 逛逛領券", "https://p/5", "PTT", push_count=0), self.config)
        self.assertEqual((plain.notify, plain.tier), (True, "normal"))


if __name__ == "__main__":
    unittest.main()
