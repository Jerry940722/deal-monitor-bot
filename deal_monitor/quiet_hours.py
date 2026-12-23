"""安靜時段判斷（台北時間）；支援跨午夜，例如 22:00–07:00。"""

from __future__ import annotations

import re
from datetime import datetime
from typing import Any

_HHMM = re.compile(r"([01][0-9]|2[0-3]):([0-5][0-9])")


def parse_hhmm(text: str) -> int | None:
    """\"HH:MM\" → 當天第幾分鐘；格式錯誤回傳 None。"""
    match = _HHMM.fullmatch(text.strip()) if isinstance(text, str) else None
    return int(match[1]) * 60 + int(match[2]) if match else None


def in_quiet_hours(now: datetime, quiet: dict[str, Any]) -> bool:
    """開始時間含、結束時間不含；開始等於結束視為關閉（避免整天靜音）。"""
    if not quiet.get("enabled"):
        return False
    start, end = parse_hhmm(quiet.get("start", "")), parse_hhmm(quiet.get("end", ""))
    if start is None or end is None or start == end:
        return False
    minute = now.hour * 60 + now.minute
    return start <= minute < end if start < end else (minute >= start or minute < end)
