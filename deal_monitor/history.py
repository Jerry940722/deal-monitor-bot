"""已推播紀錄（sent_history.json）：去重 + 只保留最近 N 筆。

檔案格式：
{
  "initialized": true,
  "baselined_sources": ["PTT Lifeismoney 省錢板"],
  "urls": ["https://...", "https://..."]   // 由舊到新
}

baselined_sources 記錄哪些來源已建立基準：之後新增 RSS 來源時，
該來源第一輪只建立基準、不推播舊文章，下一輪起新文章才通知。

initialized 用來分辨「第一次執行」：第一次執行時只把目前符合條件的
舊文章記成基準、不推播，避免一啟動就被舊文章洗版（見 main.py）。
也相容舊格式（純 URL 陣列）。
"""

from __future__ import annotations

import json
from datetime import date, datetime, timedelta
from pathlib import Path


def _is_iso_date(text: str) -> bool:
    try:
        date.fromisoformat(text)
    except ValueError:
        return False
    return True


class SentHistory:
    def __init__(self, path: str | Path = "sent_history.json", limit: int = 500):
        self.path = Path(path)
        self.limit = min(500, max(1, int(limit)))
        self.initialized = False
        self.baselined_sources: set[str] = set()
        self.baseline_urls: dict[str, set[str]] = {}
        self.window_processed: dict[str, set[str]] = {}
        self.source_health: dict[str, dict] = {}
        # 以下為較新的欄位；舊狀態檔沒有時一律當空值，不影響已推播紀錄。
        self.title_fingerprints: dict[str, str] = {}  # 標題指紋 → 送達時間（ISO）
        self.digest_pending: list[dict] = []  # 待彙總文章（24 小時過期）
        self.digest_seen: dict[str, str] = {}  # 已進過彙總的網址 → 時間，避免隔天重複進
        self.last_digest_date: str = ""
        self.daily_counts: dict[str, int] = {}  # 日期 → 當天已推播則數（每日上限用）
        self.last_weekly: str = ""  # 最近一次送出每週摘要的 ISO 週（例如 2026-W52）
        self.config_alert: str = ""  # 目前已告警過的設定錯誤原因；空字串 = 設定正常
        self.reminders: list[dict] = []  # 待到期提醒的即時級優惠（截止日前一天提醒一次）
        self.urls: list[str] = []
        self._url_set: set[str] = set()
        self._load()

    def _load(self) -> None:
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return
        except (OSError, ValueError):
            raise ValueError("sent_history.json：無法讀取") from None

        def require(ok, field):
            if not ok:
                raise ValueError(f"sent_history.json：{field} 格式錯誤")

        def strings(value):
            return isinstance(value, list) and all(isinstance(s, str) and s for s in value)

        if isinstance(data, list):
            data = {"initialized": bool(data), "urls": data}
        require(isinstance(data, dict), "根物件")
        version = data.get("version", 0)
        require(type(version) is int and version in (0, 1), "version")
        require(type(data.get("initialized")) is bool, "initialized")
        require(strings(data.get("urls")), "urls")
        self.initialized = data["initialized"]
        sources = data.get("baselined_sources", [] if version == 0 else None)
        require(strings(sources), "baselined_sources")
        self.baselined_sources = set(sources)
        for field in ("baseline_urls", "window_processed"):
            raw = data.get(field, {} if version == 0 else None)
            require(isinstance(raw, dict) and all(k and strings(v) for k, v in raw.items()), field)
            setattr(self, field, {k: set(v) for k, v in raw.items()})
        health = data.get("source_health", {} if version == 0 else None)
        require(isinstance(health, dict), "source_health")
        for value in health.values():
            require(isinstance(value, dict) and type(value.get("failures")) is int
                    and value["failures"] >= 0 and type(value.get("alerted")) is bool,
                    "source_health")
        self.source_health = health
        fps = data.get("title_fingerprints", {})
        require(isinstance(fps, dict) and all(isinstance(k, str) and isinstance(v, str)
                                              for k, v in fps.items()), "title_fingerprints")
        self.title_fingerprints = fps
        pending = data.get("digest_pending", [])
        require(isinstance(pending, list) and all(
            isinstance(i, dict) and all(isinstance(i.get(k), str) and i[k] for k in ("url", "title", "added_at"))
            and isinstance(i.get("source", ""), str) and isinstance(i.get("topic", ""), str)
            and (i.get("push") is None or type(i.get("push")) is int)
            for i in pending), "digest_pending")
        self.digest_pending = pending
        seen = data.get("digest_seen", {})
        require(isinstance(seen, dict) and all(isinstance(k, str) and isinstance(v, str)
                                               for k, v in seen.items()), "digest_seen")
        self.digest_seen = seen
        last = data.get("last_digest_date", "")
        require(isinstance(last, str), "last_digest_date")
        self.last_digest_date = last
        counts = data.get("daily_counts", {})
        require(isinstance(counts, dict) and all(isinstance(k, str) and type(v) is int and v >= 0
                                                 for k, v in counts.items()), "daily_counts")
        self.daily_counts = counts
        for field in ("last_weekly", "config_alert"):
            value = data.get(field, "")
            require(isinstance(value, str), field)
            setattr(self, field, value)
        reminders = data.get("reminders", [])
        require(isinstance(reminders, list) and len(reminders) <= 200 and all(
            isinstance(r, dict) and all(isinstance(r.get(k), str) and r[k] for k in ("url", "title", "deadline"))
            and isinstance(r.get("reminded", False), bool) and isinstance(r.get("link", ""), str)
            and _is_iso_date(r["deadline"]) for r in reminders), "reminders")
        self.reminders = reminders
        self.urls = list(dict.fromkeys(data["urls"]))[-self.limit:]
        self._url_set = set(self.urls)

    def __contains__(self, url: str) -> bool:
        return url in self._url_set

    def add(self, url: str) -> bool:
        """加入一筆已推播紀錄；已存在回傳 False。超過上限自動丟最舊的。"""
        if not url or url in self._url_set:
            return False
        self.urls.append(url)
        self._url_set.add(url)
        if len(self.urls) > self.limit:
            removed = self.urls[: len(self.urls) - self.limit]
            self.urls = self.urls[-self.limit :]
            self._url_set.difference_update(removed)
        return True

    def mark_initialized(self) -> None:
        self.initialized = True

    def mark_source_baselined(self, source: str) -> None:
        if source:
            self.baselined_sources.add(source)

    def save(self) -> None:
        """寫回檔案（先寫暫存檔再改名，避免寫一半中斷把檔案弄壞）。"""
        payload = {
            "version": 1,
            "window_processed": {k: sorted(v) for k, v in self.window_processed.items() if v},
            "source_health": self.source_health,
            "title_fingerprints": self.title_fingerprints,
            "digest_pending": self.digest_pending,
            "digest_seen": self.digest_seen,
            "last_digest_date": self.last_digest_date,
            "daily_counts": self.daily_counts,
            "last_weekly": self.last_weekly,
            "config_alert": self.config_alert,
            "reminders": self.reminders,
            "initialized": self.initialized,
            "baselined_sources": sorted(self.baselined_sources),
            "urls": self.urls[-self.limit :],
            "baseline_urls": {k: sorted(v) for k, v in self.baseline_urls.items() if v},
        }
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp_path = self.path.with_suffix(self.path.suffix + ".tmp")
        tmp_path.write_text(
            json.dumps(payload, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )
        tmp_path.replace(self.path)


    # ---- 跨輪標題去重與每日彙總（時間皆為 ISO 字串，含時區）----
    def prune(self, now: datetime, title_days: int) -> None:
        """清掉過期的標題指紋、彙總待辦與彙總紀錄，避免狀態檔無限成長。"""
        def alive(text: str, hours: float) -> bool:
            try:
                return now - datetime.fromisoformat(text) <= timedelta(hours=hours)
            except ValueError:
                return False

        self.title_fingerprints = {k: v for k, v in self.title_fingerprints.items()
                                   if alive(v, title_days * 24)}
        if len(self.title_fingerprints) > 2000:
            newest = sorted(self.title_fingerprints.items(), key=lambda kv: kv[1])[-2000:]
            self.title_fingerprints = dict(newest)
        self.digest_pending = [i for i in self.digest_pending if alive(i["added_at"], 24)][-100:]
        cutoff = (now - timedelta(days=3)).date().isoformat()
        self.daily_counts = {k: v for k, v in self.daily_counts.items() if k >= cutoff}
        today = now.date().isoformat()
        self.reminders = [r for r in self.reminders if r["deadline"] >= today][-50:]  # 截止日已過就不用再提醒
        self.digest_seen = {k: v for k, v in self.digest_seen.items() if alive(v, 48)}
        if len(self.digest_seen) > 300:
            self.digest_seen = dict(sorted(self.digest_seen.items(), key=lambda kv: kv[1])[-300:])

    def add_reminder(self, url: str, title: str, deadline: str, link: str = "") -> None:
        """登記一則到期提醒；同網址不重複登記。"""
        if all(r["url"] != url for r in self.reminders):
            self.reminders.append({"url": url, "title": title, "deadline": deadline, "link": link, "reminded": False})

    def title_recent(self, fingerprint: str) -> bool:
        return fingerprint in self.title_fingerprints

    def remember_title(self, fingerprint: str, now: datetime) -> None:
        if fingerprint:
            self.title_fingerprints[fingerprint] = now.isoformat()
