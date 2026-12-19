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
from pathlib import Path


class SentHistory:
    def __init__(self, path: str | Path = "sent_history.json", limit: int = 500):
        self.path = Path(path)
        self.limit = min(500, max(1, int(limit)))
        self.initialized = False
        self.baselined_sources: set[str] = set()
        self.baseline_urls: dict[str, set[str]] = {}
        self.window_processed: dict[str, set[str]] = {}
        self.source_health: dict[str, dict] = {}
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
            "initialized": self.initialized,
            "baselined_sources": sorted(self.baselined_sources),
            "urls": self.urls[-self.limit :],
            "baseline_urls": {k: sorted(v) for k, v in self.baseline_urls.items() if v},
        }
        tmp_path = self.path.with_suffix(self.path.suffix + ".tmp")
        tmp_path.write_text(
            json.dumps(payload, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )
        tmp_path.replace(self.path)
