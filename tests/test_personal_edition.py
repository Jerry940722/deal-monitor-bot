"""個人版強化（P1–P8）的離線測試：每項功能至少一組，PTT 內文／列表用真實頁面結構 fixture。"""

import contextlib
import io
import json
import os
import re
import unittest
from datetime import date, datetime, timedelta
from pathlib import Path
from unittest.mock import patch

import main
from deal_monitor import notifiers
from deal_monitor.activity import ActivityLog, read_recent, summarize_week
from deal_monitor.article_age import TAIPEI
from deal_monitor.config import (
    DEFAULT_CONFIG, load_config, load_last_good_config, save_last_good_config, validate_config,
)
from deal_monitor.deadline import extract_deadline
from deal_monitor.history import SentHistory
from deal_monitor.models import Article
from deal_monitor.notifiers import Channel, build_channels
from deal_monitor.quiet_hours import in_quiet_hours
from deal_monitor.sources.ptt import make_excerpt, parse_post_body, parse_ptt_html
from test_improvements import CVS, BotCase, ptt_url

ROOT = Path(__file__).resolve().parents[1]
FIXTURES = ROOT / "tests" / "fixtures"
WORKFLOWS = ROOT / ".github" / "workflows"


def at(day, hour, minute=0):
    return datetime(2026, 12, day, hour, minute, tzinfo=TAIPEI)


def text_channel(name, sink, fail=False):
    def send_text(text):
        if fail:
            raise OSError("boom")
        sink.append((name, text))
    return Channel(name=name, send_article=lambda a, s: None, send_test=lambda: None, send_text=send_text)


# ------------------------------------------------------------------ P1 CI
class WorkflowTests(unittest.TestCase):
    def test_pr_tests_run_on_push_and_check_real_config(self):
        text = (WORKFLOWS / "pr-tests.yml").read_text(encoding="utf-8")
        for needle in ("pull_request:", "push:", "branches: [main]", "contents: read",
                       "load_config('config.json')", "unittest discover -s tests", "'3.10'", "'3.11'",
                       "persist-credentials: false"):
            self.assertIn(needle, text)
        self.assertNotIn("secrets.", text)
        self.assertNotIn("pull_request_target", text)
        # 設定檢查要在單元測試之前，壞設定才會先看到清楚的錯誤
        self.assertLess(text.index("load_config('config.json')"), text.index("unittest discover"))

    def test_real_config_json_passes_validation_and_has_new_defaults(self):
        config = load_config(ROOT / "config.json")
        validate_config(config)
        self.assertEqual(config["daily_notification_limit"], 6)  # 部署設定；程式內建預設仍是 150
        self.assertEqual(config["quiet_hours"], {"enabled": True, "start": "00:00", "end": "07:00"})
        self.assertEqual((config["weekly_summary_enabled"], config["weekly_summary_weekday"],
                          config["weekly_summary_hour"], config["activity_retention_days"]), (True, 0, 9, 14))
        self.assertEqual(config["price_watches"], [])

    def test_a_broken_config_would_fail_the_ci_check(self):
        bad = dict(DEFAULT_CONFIG, price_watches=[{"url": "https://example.com/p", "keyword": "X", "target_price": "x"}])
        with self.assertRaisesRegex(ValueError, r"price_watches\[0\]\.target_price"):
            validate_config(bad)

    def test_main_workflow_commits_new_state_files_and_keeps_rules(self):
        text = (WORKFLOWS / "deal-monitor.yml").read_text(encoding="utf-8")
        for needle in ("last_good_config.json", "git add -A -- activity", 'cron: "7,22,37,52 * * * *"', "exit code 2"):
            self.assertIn(needle, text)
        self.assertNotIn("--force", text)


# ------------------------------------------------------------------ P3 健康告警送所有管道
class HealthAlertChannelTests(BotCase):
    def fail(self):
        raise OSError()

    def run_failing(self, rounds, channels, **kwargs):
        codes = []
        for _ in range(rounds):
            codes.append(self.run_bot(sources=[("壞", self.fail), ("好", lambda: [])], channels=channels, **kwargs)[0])
        return codes

    def test_alert_and_recovery_go_to_discord_and_every_other_channel(self):
        sink = []
        channels = [text_channel("Telegram", sink), text_channel("ntfy", sink)]
        with patch.object(main, "send_discord_message") as discord:
            self.run_failing(4, channels, discord_webhook_url="https://d/x")
            self.assertEqual(discord.call_count, 1)  # 第 3 輪告警一次，之後不重複
            self.assertEqual(sorted(n for n, _ in sink), ["Telegram", "ntfy"])
            self.assertTrue(all("連續失敗" in t for _, t in sink))
            self.assertEqual(self.run_bot(sources=[("壞", lambda: []), ("好", lambda: [])],
                                          channels=channels, discord_webhook_url="https://d/x")[0], 0)
            self.assertEqual(discord.call_count, 2)
            self.assertIn("已恢復", discord.call_args.args[1])
        self.assertEqual(len(sink), 4)

    def test_works_without_discord_when_other_channels_exist(self):
        sink = []
        self.run_failing(3, [text_channel("ntfy", sink)])
        self.assertEqual(len(sink), 1)

    def test_one_channel_failing_still_counts_as_delivered(self):
        sink = []
        channels = [text_channel("Telegram", sink, fail=True), text_channel("ntfy", sink)]
        self.run_failing(5, channels)
        self.assertEqual([n for n, _ in sink], ["ntfy"])  # 已標記 alerted，不每輪重送

    def test_all_failing_retries_next_round_and_reports_error(self):
        sink = []
        channels = [text_channel("Telegram", sink, fail=True)]
        codes = self.run_failing(4, channels)
        self.assertEqual(codes[2:], [1, 1])
        self.assertFalse(SentHistory(self.hist).source_health[next(iter(SentHistory(self.hist).source_health))]["alerted"])

    def test_no_targets_is_silent_and_never_crashes(self):
        channels = [Channel(name="x", send_article=lambda a, s: None, send_test=lambda: None)]
        codes = self.run_failing(4, channels)
        self.assertEqual(set(codes), {2})

    def test_build_channels_provide_send_text_for_every_channel(self):
        calls = []
        with patch.object(notifiers, "send_telegram_message", side_effect=lambda *a, **k: calls.append(("tg", a[2]))), \
                patch.object(notifiers, "_post_json", side_effect=lambda url, payload, timeout=20: calls.append(("post", url, payload))):
            channels = build_channels(DEFAULT_CONFIG, bot_token="t", chat_id="1",
                                      discord_webhook_url="https://d/x", ntfy_topic="topic")
            for channel in channels:
                channel.send_text("標題行 <b>\n第二行")
        self.assertEqual(calls[0], ("tg", "標題行 &lt;b&gt;\n第二行"))
        discord = next(c for c in calls if c[0] == "post" and c[1] == "https://d/x")
        self.assertEqual(discord[2]["allowed_mentions"], {"parse": []})
        ntfy = next(c for c in calls if c[0] == "post" and "ntfy" in c[1])
        self.assertEqual(ntfy[2]["title"], "標題行 <b>")


# ------------------------------------------------------------------ P4 通知體驗
class NotificationExperienceTests(BotCase):
    def test_embed_content_carries_title_for_lock_screen(self):
        long = "全家咖啡買一送一" * 30
        article = Article(f"[情報] {long}", "https://x/1", "s", topic="超商", tier="urgent")
        content = notifiers.build_discord_embed_payload(article, DEFAULT_CONFIG)["content"]
        self.assertTrue(content.startswith("🔥【重點優惠】 超商 [情報]"))
        self.assertTrue(content.endswith("…"))
        self.assertLessEqual(notifiers._u16_width(content.split("超商 ", 1)[1]), 80)
        short = notifiers.build_discord_embed_payload(Article("[情報] 短標題", "https://x/2", "s"), DEFAULT_CONFIG)["content"]
        self.assertTrue(short.endswith("[情報] 短標題"))
        self.assertEqual(notifiers.build_discord_embed_payload(article, DEFAULT_CONFIG)["allowed_mentions"], {"parse": []})

    def test_in_quiet_hours_rules(self):
        quiet = {"enabled": True, "start": "00:00", "end": "07:00"}
        for hour, minute, expected in ((0, 0, True), (6, 59, True), (7, 0, False), (23, 59, False), (12, 0, False)):
            self.assertEqual(in_quiet_hours(at(23, hour, minute), quiet), expected, (hour, minute))
        overnight = {"enabled": True, "start": "22:00", "end": "07:00"}
        for hour, minute, expected in ((23, 30, True), (6, 59, True), (7, 0, False), (21, 59, False), (22, 0, True)):
            self.assertEqual(in_quiet_hours(at(23, hour, minute), overnight), expected, (hour, minute))
        self.assertFalse(in_quiet_hours(at(23, 3), dict(quiet, enabled=False)))
        self.assertFalse(in_quiet_hours(at(23, 3), dict(quiet, end="00:00")))  # 起訖相同 = 不靜音

    def test_quiet_hours_only_let_urgent_through_and_rest_go_to_digest(self):
        self.set_now(at(23, 2))
        normal, vip = self.art("n", "[情報] 一般優惠", push=5), self.art("v", "[情報] 星巴克買一送一", push=5)
        watch = self.art("w", "[心得] 札幌機票特價", push=1)
        code, log = self.run_bot([normal, vip, watch])
        self.assertEqual(code, 0)
        self.assertEqual(len(self.sent), 2)
        self.assertTrue(any("星巴克" in m for m in self.sent) and any("札幌" in m for m in self.sent))
        state = SentHistory(self.hist)
        self.assertEqual([i["title"] for i in state.digest_pending], ["[情報] 一般優惠"])
        self.assertEqual(state.digest_pending[0]["why"], "安靜時段")
        self.assertNotIn(normal.url, state.urls)
        self.assertIn("延後到每日彙總：安靜時段 1", log)
        # 安靜時段結束後不會又被當新文章單獨推一次
        self.set_now(at(23, 8))
        self.run_bot([normal, vip, watch])
        self.assertEqual(len(self.sent), 2)
        # 21 點之後彙總會包含它
        self.set_now(at(23, 21, 30))
        self.run_bot([normal, vip, watch])
        self.assertEqual(len(self.sent), 3)
        self.assertIn("一般優惠", self.sent[-1])
        self.assertEqual(SentHistory(self.hist).digest_pending, [])

    def test_price_alert_is_urgent_and_passes_quiet_hours(self):
        self.set_now(at(23, 3))
        self.set_config(price_watches=[{"url": "https://example.com/p", "keyword": "X", "target_price": 1100}])
        with patch.object(main, "fetch_text", return_value="<div>售價 1,000 元</div>"):
            code, _ = self.run_bot(sources=[])
        self.assertEqual((code, len(self.sent)), (0, 1))
        self.assertIn("價格提醒", self.sent[0])

    def test_quiet_hours_can_be_disabled_or_partially_overridden(self):
        self.set_now(at(23, 2))
        self.set_config(quiet_hours={"enabled": False})
        self.run_bot([self.art("n", "[情報] 一般優惠", push=5)])
        self.assertEqual(len(self.sent), 1)
        merged = load_config(self.cfg)["quiet_hours"]
        self.assertEqual(merged, {"enabled": False, "start": "00:00", "end": "07:00"})

    def test_quiet_hours_validation(self):
        for bad in ({"enabled": "yes"}, {"start": "7:00"}, {"end": "24:00"}, {"start": 7}):
            with self.subTest(bad=bad):
                self.set_config(quiet_hours=bad)
                with self.assertRaisesRegex(ValueError, "quiet_hours"):
                    load_config(self.cfg)

    def test_no_deferral_when_digest_is_disabled(self):
        self.set_now(at(23, 2))
        self.set_config(daily_digest_enabled=False)
        self.run_bot([self.art("n", "[情報] 一般優惠", push=5)])
        self.assertEqual(len(self.sent), 1)  # 沒有彙總就不能延後，否則通知會消失

    def test_daily_limit_defers_non_urgent_only_and_resets_next_day(self):
        self.set_config(daily_notification_limit=2, quiet_hours={"enabled": False})
        rows = [self.art(f"n{i}", f"[情報] 一般{i}", push=5) for i in range(4)]
        urgent = self.art("u", "[情報] 星巴克買一送一", push=5)
        _, log = self.run_bot(rows + [urgent])
        self.assertEqual(len(self.sent), 3)  # 2 則一般 + 1 則即時
        self.assertIn("已達每日上限 2", log)
        state = SentHistory(self.hist)
        self.assertEqual(state.daily_counts, {"2026-12-23": 3})
        self.assertEqual(len(state.digest_pending), 2)
        self.run_bot(rows + [urgent])
        self.assertEqual(len(self.sent), 3)  # 同一天不補推
        self.set_now(at(24, 10))
        self.run_bot([self.art("n9", "[情報] 隔天一般", push=5)])
        self.assertEqual(len(self.sent), 4)  # 新的一天重新計數
        self.assertEqual(SentHistory(self.hist).daily_counts["2026-12-24"], 1)

    def test_daily_limit_zero_disables_cap(self):
        self.set_config(daily_notification_limit=0, quiet_hours={"enabled": False})
        self.run_bot([self.art(f"n{i}", f"[情報] 一般{i}", push=5) for i in range(30)])
        self.assertEqual(len(self.sent), 30)

    def test_default_limit_is_loose_enough_for_normal_volume(self):
        self.set_config(quiet_hours={"enabled": False})
        self.run_bot([self.art(f"n{i}", f"[情報] 一般{i}", push=5) for i in range(20)])
        self.assertEqual(len(self.sent), 20)
        self.assertEqual(DEFAULT_CONFIG["daily_notification_limit"], 150)

    def test_digest_is_not_sent_inside_quiet_hours(self):
        self.run_bot([self.art("near", "[心得] 差一點", push=12)])
        self.set_config(quiet_hours={"enabled": True, "start": "20:00", "end": "23:00"})
        self.set_now(at(23, 21, 30))
        self.run_bot([self.art("near", "[心得] 差一點", push=12)])
        self.assertEqual(self.sent, [])
        self.set_now(at(23, 23, 30))
        self.run_bot([self.art("near", "[心得] 差一點", push=12)])
        self.assertEqual(len(self.sent), 1)


# ------------------------------------------------------------------ P5 活動紀錄與每週摘要
class ActivityLogTests(BotCase):
    def setUp(self):
        super().setUp()
        self.activity_dir = self.root / "activity"

    def run_logged(self, rows, **kwargs):
        return self.run_bot(rows, activity_dir=str(self.activity_dir), **kwargs)

    def today_records(self):
        path = self.activity_dir / "2026-12-23.jsonl"
        return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]

    def test_records_sent_blocked_near_miss_deferred_and_skipped_with_fields(self):
        self.set_config(quiet_hours={"enabled": False}, daily_notification_limit=1)
        rows = [self.art("s", "[情報] 星巴克買一送一", push=5), self.art("d", "[情報] 一般優惠", push=5),
                self.art("b", "[情報] 討論串", push=5), self.art("n", "[心得] 差一點", push=12),
                self.art("x", "[心得] 很少", push=1)]
        self.run_logged(rows)
        records = self.today_records()
        by_type = {}
        for record in records:
            by_type.setdefault(record["type"], []).append(record)
        self.assertEqual(sorted(by_type), ["blocked", "deferred", "near_miss", "sent"])
        sent = by_type["sent"][0]
        for field in ("t", "type", "title", "source", "url", "tier", "reasons"):
            self.assertIn(field, sent)
        self.assertIn("VIP 關鍵字：星巴克", sent["reasons"][0] if sent["reasons"] else "")
        self.assertEqual(by_type["near_miss"][0]["push"], 12)
        self.assertEqual(by_type["deferred"][0]["rule"], "已達每日上限")
        self.assertEqual({r["rule"] for r in by_type["blocked"]}, {"黑名單", "未達門檻"})
        self.assertTrue(datetime.fromisoformat(sent["t"]).utcoffset() is not None)

    def test_same_blocked_url_is_logged_once_per_day_across_runs(self):
        rows = [self.art("b", "[心得] 很少", push=1), self.art("n", "[心得] 差一點", push=12)]
        for _ in range(5):
            self.run_logged(rows)
        records = self.today_records()
        self.assertEqual(sorted(r["type"] for r in records), ["blocked", "near_miss"])

    def test_flush_happens_once_per_run(self):
        calls = []
        original = ActivityLog.flush
        with patch.object(ActivityLog, "flush", autospec=True, side_effect=lambda self: calls.append(1) or original(self)):
            self.run_logged([self.art(f"n{i}", f"[心得] 很少{i}", push=1) for i in range(200)])
        self.assertEqual(len(calls), 1)
        self.assertEqual(len(self.today_records()), 200)

    def test_retention_removes_only_expired_files(self):
        self.activity_dir.mkdir()
        for name in ("2026-12-08.jsonl", "2026-12-09.jsonl", "2026-12-10.jsonl", "notes.txt"):
            (self.activity_dir / name).write_text("{}\n", encoding="utf-8")
        self.run_logged([self.art("b", "[心得] 很少", push=1)])
        left = sorted(p.name for p in self.activity_dir.iterdir())
        self.assertEqual(left, ["2026-12-09.jsonl", "2026-12-10.jsonl", "2026-12-23.jsonl", "notes.txt"])
        self.set_config(activity_retention_days=3)
        self.run_logged([self.art("b2", "[心得] 很少二", push=1)])
        self.assertEqual(sorted(p.name for p in self.activity_dir.iterdir()), ["2026-12-23.jsonl", "notes.txt"])

    def test_write_failure_never_affects_notifications_or_exit_code(self):
        blocker = self.root / "blocker"
        blocker.write_text("我是檔案，不是目錄")
        code, log = self.run_bot([self.art("a", "[情報] 一般優惠", push=5)], activity_dir=str(blocker / "activity"))
        self.assertEqual((code, len(self.sent)), (0, 1))
        self.assertIn("活動紀錄寫入失敗", log)
        self.assertEqual(SentHistory(self.hist).urls, [ptt_url("a")])

    def test_disabled_without_directory_and_in_dry_run(self):
        self.run_bot([self.art("a", "[情報] 一般優惠", push=5)])
        self.run_logged([self.art("b", "[情報] 另一則", push=5)], dry_run=True)
        self.assertFalse(self.activity_dir.exists())

    def test_corrupt_lines_are_ignored_when_reading(self):
        self.activity_dir.mkdir()
        (self.activity_dir / "2026-12-23.jsonl").write_text(
            '{"type":"sent","title":"a","url":"u"}\nnot-json\n[1]\n{"type":"blocked","title":"b","url":"v"}\n', encoding="utf-8")
        self.assertEqual([r["type"] for r in read_recent(self.activity_dir, self.now, 7)], ["sent", "blocked"])
        self.assertEqual(read_recent(None, self.now), [])

    def test_summarize_week_content_and_size(self):
        records = [{"type": "sent", "tier": "urgent", "title": "a", "url": "1"}, {"type": "sent", "tier": "normal", "title": "b", "url": "2"},
                   {"type": "blocked", "rule": "未達門檻", "title": "c", "url": "3"}, {"type": "blocked", "rule": "黑名單", "title": "d", "url": "4"},
                   {"type": "deferred", "rule": "安靜時段", "title": "e", "url": "5"}]
        records += [{"type": "near_miss", "push": 10 + i, "title": f"近失{i}" + "字" * 100, "url": f"n{i}"} for i in range(8)]
        text = summarize_week(records, self.now)
        for needle in ("每週摘要", "推播 2 則（即時 1、其他 1）", "被擋 2 篇", "延後到彙總 1", "近失 8 篇", "推 17｜近失7"):
            self.assertIn(needle, text)
        self.assertNotIn("近失2", text)  # 只列推文數最高的前 5 篇
        self.assertLess(len(text), 1500)
        self.assertIn("沒有任何紀錄", summarize_week([], self.now))


class WeeklySummaryTests(BotCase):
    now = at(28, 10)  # 2026-12-28 是星期一

    def setUp(self):
        super().setUp()
        self.activity_dir = self.root / "activity"
        self.activity_dir.mkdir()
        for day, kind in ((22, "sent"), (23, "blocked"), (26, "near_miss")):
            (self.activity_dir / f"2026-12-{day}.jsonl").write_text(json.dumps(
                {"type": kind, "title": f"{kind}標題", "url": f"u{day}", "push": 14, "rule": "未達門檻", "tier": "normal"},
                ensure_ascii=False) + "\n", encoding="utf-8")

    def run_weekly(self, **kwargs):
        return self.run_bot([], activity_dir=str(self.activity_dir), **kwargs)

    def weekly_messages(self):
        return [m for m in self.sent if "每週摘要" in m]

    def test_sent_once_per_iso_week_on_configured_day(self):
        self.run_weekly()
        self.assertEqual(len(self.weekly_messages()), 1)
        self.assertIn("推播 1 則", self.weekly_messages()[0])
        self.assertIn("近失 1 篇", self.weekly_messages()[0])
        self.assertEqual(SentHistory(self.hist).last_weekly, "2026-W53")
        self.set_now(at(28, 15))
        self.run_weekly()
        self.assertEqual(len(self.weekly_messages()), 1)
        self.set_now(at(29, 10))  # 週二
        self.run_weekly()
        self.assertEqual(len(self.weekly_messages()), 1)

    def test_not_sent_before_hour_or_when_disabled_or_without_activity_dir(self):
        self.set_now(at(28, 8, 59))
        self.run_weekly()
        self.set_now(at(28, 10))
        self.set_config(weekly_summary_enabled=False)
        self.run_weekly()
        self.set_config()
        self.run_bot([])  # 沒有 activity_dir
        self.assertEqual(self.weekly_messages(), [])

    def test_failed_delivery_retries_next_round(self):
        broken = [text_channel("x", [], fail=True)]
        code, _ = self.run_weekly(channels=broken)
        self.assertEqual(code, 1)
        self.assertEqual(SentHistory(self.hist).last_weekly, "")
        self.run_weekly()
        self.assertEqual(len(self.weekly_messages()), 1)

    def test_no_records_skips_without_retrying_every_round(self):
        for path in self.activity_dir.iterdir():
            path.unlink()
        self.run_weekly()
        self.assertEqual(self.weekly_messages(), [])
        self.assertEqual(SentHistory(self.hist).last_weekly, "2026-W53")

    def test_cli_maps_state_dir_to_activity_and_last_good(self):
        captured = {}
        with patch.dict(os.environ, {"STATE_DIR": str(self.root / "st")}, clear=True), \
                patch.object(main, "run", side_effect=lambda **kw: captured.update(kw) or 0):
            main.main(["--config", str(self.cfg)])
        self.assertEqual(Path(captured["activity_dir"]), self.root / "st" / "activity")
        self.assertEqual(Path(captured["last_good_config_path"]), self.root / "st" / "last_good_config.json")
        with patch.dict(os.environ, {}, clear=True), patch.object(main, "run", side_effect=lambda **kw: captured.update(kw) or 0):
            main.main(["--config", str(self.cfg)])
        self.assertIsNone(captured["activity_dir"])
        self.assertIsNone(captured["last_good_config_path"])


# ------------------------------------------------------------------ P6 設定檔壞掉不停擺
class ConfigFallbackTests(BotCase):
    def setUp(self):
        super().setUp()
        self.last_good = self.root / "state" / "last_good_config.json"

    def run_cfg(self, rows=(), **kwargs):
        return self.run_bot(rows, last_good_config_path=str(self.last_good), **kwargs)

    def break_config(self, **extra):
        self.set_config(price_watches=[{"url": "https://example.com/secret", "keyword": "X", "target_price": "bad"}], **extra)

    def test_valid_config_is_saved_and_not_rewritten_when_unchanged(self):
        self.set_config(info_tags=["[特價]"])
        self.run_cfg()
        saved = json.loads(self.last_good.read_text(encoding="utf-8"))
        self.assertEqual(saved["info_tags"], ["[特價]"])
        before = self.last_good.read_bytes()
        with patch.object(Path, "replace") as replace:
            save_last_good_config(self.last_good, load_config(self.cfg))
            replace.assert_not_called()
        self.assertEqual(self.last_good.read_bytes(), before)

    def test_broken_config_uses_last_good_alerts_once_and_recovers(self):
        self.set_config(info_tags=["[特價]"])
        self.run_cfg()
        self.break_config(info_tags=["[特價]"])
        article = self.art("a", "[特價] 只有上一份設定認得的標籤", push=1)
        code, log = self.run_cfg([article])
        self.assertEqual(code, 1)  # 仍跑完整輪，但退出碼 1 讓 Actions 亮紅燈
        offers = [m for m in self.sent if "只有上一份設定" in m]
        alerts = [m for m in self.sent if "設定檔錯誤" in m]
        self.assertEqual((len(offers), len(alerts)), (1, 1))
        self.assertIn("price_watches[0].target_price", alerts[0])
        self.assertIn("沿用上一份有效設定", alerts[0])
        for text in [log] + self.sent:
            self.assertNotIn("secret", text)
        self.assertEqual(SentHistory(self.hist).config_alert, "price_watches[0].target_price")
        self.run_cfg([article])
        self.assertEqual(len([m for m in self.sent if "設定檔錯誤" in m]), 1)  # 同一個錯誤不重複告警
        self.set_config(info_tags=["[特價]"])
        self.assertEqual(self.run_cfg([article])[0], 0)
        self.assertEqual(len([m for m in self.sent if "已恢復正常" in m]), 1)
        self.assertEqual(SentHistory(self.hist).config_alert, "")
        self.run_cfg([article])
        self.assertEqual(len([m for m in self.sent if "已恢復正常" in m]), 1)

    def test_a_different_error_alerts_again(self):
        self.break_config()
        self.run_cfg()
        self.cfg.write_text("{")
        self.run_cfg()
        alerts = [m for m in self.sent if "設定檔錯誤" in m]
        self.assertEqual(len(alerts), 2)
        self.assertIn("不是合法 JSON", alerts[1])

    def test_first_run_with_broken_config_uses_builtin_defaults_and_alerts(self):
        self.break_config()
        article = self.art("a", "[情報] 預設規則也認得的優惠", push=1)
        code, log = self.run_cfg([article])
        self.assertEqual(code, 1)
        self.assertTrue(any("預設規則也認得" in m for m in self.sent))
        alert = next(m for m in self.sent if "設定檔錯誤" in m)
        self.assertIn("內建預設", alert)
        self.assertIn("內建預設", log)
        self.assertFalse(self.last_good.exists())  # 壞設定絕不存成「上一份有效設定」

    def test_works_without_last_good_path_and_in_dry_run(self):
        self.break_config()
        self.assertEqual(self.run_bot([self.art("a", "[情報] 優惠", push=1)])[0], 1)
        self.assertTrue(any("設定檔錯誤" in m for m in self.sent))
        sent_before = len(self.sent)
        self.assertEqual(self.run_cfg([self.art("b", "[情報] 優惠二", push=1)], dry_run=True)[0], 1)
        self.assertEqual(len(self.sent), sent_before)
        self.assertFalse(self.last_good.exists())

    def test_load_last_good_rejects_garbage_and_obsolete_values(self):
        self.assertIsNone(load_last_good_config(None))
        self.assertIsNone(load_last_good_config(self.root / "missing.json"))
        self.last_good.parent.mkdir(parents=True, exist_ok=True)
        for content in ("{", "[]", json.dumps({"ptt_pages": 99999999, "push_threshold": "x"})):
            self.last_good.write_text(content)
            self.assertIsNone(load_last_good_config(self.last_good), content)
        self.last_good.write_text(json.dumps({"info_tags": ["[特價]"]}))
        self.assertEqual(load_last_good_config(self.last_good)["info_tags"], ["[特價]"])

    def test_missing_config_file_is_not_an_error(self):
        self.cfg.unlink()
        code, _ = self.run_cfg([self.art("a", "[情報] 優惠", push=1)])
        self.assertEqual(code, 0)
        self.assertFalse(any("設定檔錯誤" in m for m in self.sent))


# ------------------------------------------------------------------ P7 內文成功率與真實頁面 fixture
class BodyFetchStatsTests(BotCase):
    page = (FIXTURES / "ptt_post_cvs.html").read_text(encoding="utf-8")

    def rows(self, count):
        return [self.art(f"p{i}", f"[情報] 文章{i}", push=5) for i in range(count)]

    def test_success_rate_is_logged(self):
        calls = []

        def detail(url, **kwargs):
            calls.append(url)
            if len(calls) == 2:
                raise OSError()
            return self.page
        _, log = self.run_bot(self.rows(3), fetch_detail=detail)
        self.assertIn("PTT 內文抓取：嘗試 3，成功 2（66%），失敗 1", log)
        self.assertNotIn("成功率偏低", log)
        self.assertEqual(len(self.sent), 3)  # 內文失敗不擋通知

    def test_low_success_rate_warns(self):
        def detail(url, **kwargs):
            raise OSError()
        _, log = self.run_bot(self.rows(3), fetch_detail=detail)
        self.assertIn("成功 0（0%）", log)
        self.assertIn("成功率偏低", log)
        self.assertEqual(len(self.sent), 3)

    def test_unparseable_page_counts_as_failure(self):
        _, log = self.run_bot(self.rows(1), fetch_detail=lambda url, **kw: "<html>被擋了</html>")
        self.assertIn("嘗試 1，成功 0", log)

    def test_no_attempt_message_and_step_summary(self):
        summary = self.root / "summary.md"
        with patch.dict(os.environ, {"GITHUB_STEP_SUMMARY": str(summary)}):
            _, log = self.run_bot([], fetch_detail=lambda url, **kw: self.page)
        self.assertIn("本輪沒有需要抓取的文章", log)
        self.assertIn("PTT 內文抓取", summary.read_text(encoding="utf-8"))


class PttRealStructureFixtureTests(BotCase):
    list_html = (FIXTURES / "ptt_list_cvs.html").read_text(encoding="utf-8")
    post_html = (FIXTURES / "ptt_post_cvs.html").read_text(encoding="utf-8")

    def test_list_page_structure(self):
        articles, prev = parse_ptt_html(self.list_html, board="CVS", today=date(2026, 12, 23))
        self.assertEqual(prev, "https://www.ptt.cc/bbs/CVS/index1234.html")  # 實頁的上頁連結文字是「‹ 上頁」
        self.assertEqual([a.title for a in articles], [
            "[情報] 全家 咖啡買一送一 即日起至12/31", "[心得] 小七新品開箱", "[閒聊] 今天好冷", "[公告] 看板使用規則"])
        self.assertEqual([a.push_count for a in articles], [100, 25, -1, 0])  # 爆、25、X1、空白
        self.assertEqual(articles[0].published_time, datetime(2026, 12, 23, 10, 0, tzinfo=TAIPEI))
        self.assertEqual(articles[2].published_time, datetime(2026, 12, 22, 21, 30, tzinfo=TAIPEI))
        self.assertEqual(articles[1].published_at, "2026-08-05")  # 列表日期前有空白；網址時間與月日不符就不採用
        self.assertEqual(articles[3].category, "[公告]")
        self.assertTrue(all(a.url.startswith("https://www.ptt.cc/bbs/CVS/M.") for a in articles))
        self.assertTrue(all(a.require_info_or_hot for a in articles))

    def test_post_body_extraction_skips_meta_push_signature_and_embeds(self):
        body = parse_post_body(self.post_html)
        self.assertEqual(body.splitlines()[0], "活動內容：全家 Let's Café 中杯拿鐵買一送一")
        for hidden in ("someone", "感謝分享", "user1", "發信站", "文章網址", "imgur", "--"):
            self.assertNotIn(hidden, body)
        excerpt = make_excerpt(body)
        self.assertIn("活動期間：即日起至 12/31 止", excerpt)
        self.assertNotIn("family.example", excerpt)  # 純網址行不放進摘要
        # 推文裡的「至 12/01」不能被當成截止日
        self.assertEqual(extract_deadline(body, date(2026, 12, 23)), date(2026, 12, 31))

    def test_pipeline_with_real_structure_pages(self):
        articles, _ = parse_ptt_html(self.list_html, board="CVS", today=date(2026, 12, 23))
        for article in articles:
            article.source = CVS
        code, log = self.run_bot(articles[:1], fetch_detail=lambda url, **kw: self.post_html)
        self.assertEqual(code, 0)
        self.assertEqual(len(self.sent), 1)
        self.assertIn("⏳ 期限：2026-12-31", self.sent[0])
        self.assertIn("活動內容：全家", self.sent[0])
        self.assertIn("成功 1（100%）", log)

    def test_expired_by_post_body(self):
        expired = self.post_html.replace("至 12/31 止", "至 12/20 止")
        articles, _ = parse_ptt_html(self.list_html.replace("即日起至12/31", ""), board="CVS", today=date(2026, 12, 23))
        code, log = self.run_bot(articles[:1], fetch_detail=lambda url, **kw: expired)
        self.assertEqual(self.sent, [])
        self.assertIn("截止日已過 1", log)


# ------------------------------------------------------------------ P8／P2 文件與選配壓縮
class StateMaintenanceTests(unittest.TestCase):
    squash = (WORKFLOWS / "state-squash.yml").read_text(encoding="utf-8")
    readme = (ROOT / "README.md").read_text(encoding="utf-8")

    def test_squash_is_opt_in_confirmed_backed_up_and_lease_protected(self):
        text = self.squash
        self.assertIn("vars.STATE_SQUASH_ENABLED == 'true'", text)
        self.assertIn("inputs.confirm == 'SQUASH'", text)
        self.assertIn("ref: state", text)
        self.assertIn("group: deal-monitor", text)
        self.assertIn("cancel-in-progress: false", text)
        self.assertRegex(text, r'cron: "\d+ \d+ 1 \* \*"')  # 每月一次
        backup = text.index('git push origin "HEAD:refs/heads/$backup"')
        squash = text.index("--force-with-lease")
        self.assertLess(backup, squash)  # 一定先備份才改寫
        self.assertIn("set -euo pipefail", text)
        self.assertNotIn("git push --force ", text)
        self.assertNotIn("push -f", text)
        self.assertNotIn("secrets.", text)

    def test_main_workflow_never_rewrites_history(self):
        text = (WORKFLOWS / "deal-monitor.yml").read_text(encoding="utf-8")
        for needle in ("--force", "--amend", "reset --hard", "state-squash"):
            self.assertNotIn(needle, text)

    def test_readme_documents_restore_squash_and_scheduling(self):
        for needle in ("狀態還原", "last_good_config.json", "state-backup-", "STATE_SQUASH_ENABLED",
                       "cron-job.org", "90 天", "Actions", "HEARTBEAT_URL", "quiet_hours",
                       "daily_notification_limit", "每週摘要", "activity/", "SQUASH"):
            self.assertIn(needle, self.readme)
        schedule = self.readme[self.readme.index("## 排程"):]
        self.assertIn("只貼在 cron-job.org", schedule)
        self.assertIn("不要貼", schedule)

    def test_history_new_fields_are_backward_compatible_and_validated(self):
        import tempfile
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "h.json"
            path.write_text(json.dumps({"version": 1, "initialized": True, "urls": ["u"], "baselined_sources": [],
                                        "baseline_urls": {}, "window_processed": {}, "source_health": {}}))
            state = SentHistory(path)
            self.assertEqual((state.daily_counts, state.last_weekly, state.config_alert), ({}, "", ""))
            state.daily_counts["2026-12-23"] = 3
            state.last_weekly, state.config_alert = "2026-W52", "x"
            state.save()
            again = SentHistory(path)
            self.assertEqual((again.daily_counts, again.last_weekly, again.config_alert),
                             ({"2026-12-23": 3}, "2026-W52", "x"))
            data = json.loads(path.read_text())
            for field, bad in (("daily_counts", {"d": -1}), ("last_weekly", 5), ("config_alert", [])):
                broken = dict(data, **{field: bad})
                path.write_text(json.dumps(broken))
                with self.assertRaisesRegex(ValueError, field):
                    SentHistory(path)
                self.assertEqual(json.loads(path.read_text()), broken)  # 壞檔不被覆寫

    def test_prune_drops_old_daily_counts(self):
        import tempfile
        with tempfile.TemporaryDirectory() as tmp:
            state = SentHistory(Path(tmp) / "h.json")
            state.daily_counts = {"2026-12-18": 1, "2026-12-20": 2, "2026-12-23": 3}
            state.prune(at(23, 10), 3)
            self.assertEqual(state.daily_counts, {"2026-12-20": 2, "2026-12-23": 3})


if __name__ == "__main__":
    unittest.main()
