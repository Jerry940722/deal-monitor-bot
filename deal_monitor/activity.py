"""每日活動紀錄（JSONL）與每週摘要。

紀錄放在 state 分支的 activity/YYYY-MM-DD.jsonl，用來回答「這週推了什麼、擋了什麼、漏了什麼」。
設計原則：
- 整輪只在最後寫一次檔（單次 append），不拖慢執行；
- 寫入失敗只印警告，絕不影響推播與退出碼；
- 擋下／近失／延後同一網址一天只記一次，避免檔案每輪膨脹；
- 超過保留天數的檔案自動刪除。
"""

from __future__ import annotations

import json
from collections import Counter
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any

from .models import Article


class ActivityLog:
    def __init__(self, directory: str | Path | None, now: datetime, retention_days: int = 14):
        self.directory = Path(directory) if directory else None
        self.now = now
        self.retention_days = retention_days
        self.records: list[dict[str, Any]] = []

    def add(self, kind: str, article: Article, **extra: Any) -> None:
        """記一筆事件；沒有指定目錄時什麼都不做。"""
        if self.directory is None:
            return
        record = {
            "t": self.now.isoformat(timespec="seconds"),
            "type": kind,
            "title": article.title,
            "source": article.source,
            "url": article.url,
            "tier": article.tier,
            "push": article.push_count,
        }
        record.update({k: v for k, v in extra.items() if v not in (None, "", [])})
        self.records.append(record)

    def flush(self) -> bool:
        """把本輪紀錄一次寫入當天檔案並清理過期檔；失敗回傳 False，不丟例外。"""
        if self.directory is None:
            return True
        try:
            self.directory.mkdir(parents=True, exist_ok=True)
            path = self.directory / f"{self.now.date().isoformat()}.jsonl"
            seen: set[tuple[str, str]] = set()
            if path.exists():
                for line in path.read_text(encoding="utf-8").splitlines():
                    try:
                        old = json.loads(line)
                        seen.add((old.get("type", ""), old.get("url", "")))
                    except ValueError:
                        continue
            fresh = []
            for record in self.records:
                key = (record["type"], record["url"])
                if record["type"] != "sent":  # 推播每次都記；其餘一天一網址一筆
                    if key in seen:
                        continue
                    seen.add(key)
                fresh.append(record)
            if fresh:
                with path.open("a", encoding="utf-8") as handle:
                    handle.write("".join(json.dumps(r, ensure_ascii=False) + "\n" for r in fresh))
            self._cleanup()
            return True
        except Exception as exc:  # noqa: BLE001 - 紀錄壞了不能影響主流程
            print(f"⚠️ 活動紀錄寫入失敗：{type(exc).__name__}（不影響通知）")
            return False

    def _cleanup(self) -> None:
        cutoff = self.now.date() - timedelta(days=self.retention_days)
        for path in self.directory.glob("*.jsonl"):
            try:
                if date.fromisoformat(path.stem) < cutoff:
                    path.unlink()
            except (ValueError, OSError):
                continue


def read_recent(directory: str | Path | None, now: datetime, days: int = 7) -> list[dict[str, Any]]:
    """讀最近 days 天（含今天）的紀錄；壞行與讀不到的檔案略過。"""
    if not directory:
        return []
    records: list[dict[str, Any]] = []
    first = now.date() - timedelta(days=days - 1)
    for path in sorted(Path(directory).glob("*.jsonl")):
        try:
            if date.fromisoformat(path.stem) < first:
                continue
            lines = path.read_text(encoding="utf-8").splitlines()
        except (ValueError, OSError):
            continue
        for line in lines:
            try:
                item = json.loads(line)
            except ValueError:
                continue
            if isinstance(item, dict) and isinstance(item.get("type"), str):
                records.append(item)
    return records


def _short(text: str, limit: int = 48) -> str:
    text = " ".join(str(text).split())
    return text if len(text) <= limit else text[: limit - 1] + "…"


def summarize_week(records: list[dict[str, Any]], now: datetime) -> str:
    """每週摘要（純文字，遠小於 Discord 2000 字上限）。"""
    sent = [r for r in records if r["type"] == "sent"]
    blocked = [r for r in records if r["type"] == "blocked"]
    near = [r for r in records if r["type"] == "near_miss"]
    deferred = [r for r in records if r["type"] == "deferred"]
    skipped = [r for r in records if r["type"] == "skipped"]
    start = (now.date() - timedelta(days=6)).strftime("%m/%d")
    lines = [f"📊【每週摘要】{start}–{now.date().strftime('%m/%d')}"]
    urgent = sum(1 for r in sent if r.get("tier") == "urgent")
    lines.append(f"✅ 推播 {len(sent)} 則（即時 {urgent}、其他 {len(sent) - urgent}）")
    if deferred:
        reasons = Counter(r.get("rule", "") for r in deferred).most_common(2)
        lines.append(f"⏳ 延後到彙總 {len(deferred)} 則（" + "、".join(f"{k} {v}" for k, v in reasons) + "）")
    rules = Counter(r.get("rule", "") for r in blocked).most_common(3)
    lines.append(f"🚫 被擋 {len(blocked)} 篇" + ("：" + "、".join(f"{k} {v}" for k, v in rules) if rules else ""))
    if skipped:
        reasons = Counter(r.get("rule", "") for r in skipped).most_common(2)
        lines.append(f"⏭️ 略過 {len(skipped)} 篇（" + "、".join(f"{k} {v}" for k, v in reasons) + "）")
    lines.append(f"🔍 近失 {len(near)} 篇" + ("，推文數最高的前 5 篇：" if near else ""))
    for record in sorted(near, key=lambda r: r.get("push") or 0, reverse=True)[:5]:
        lines.append(f"  • 推 {record.get('push')}｜{_short(record['title'])}")
    if not records:
        lines.append("（本週沒有任何紀錄）")
    return "\n".join(lines)
