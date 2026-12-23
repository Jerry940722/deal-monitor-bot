"""從標題或內文找「明確寫出」的截止日；不確定就回傳 None（不擋）。"""

from __future__ import annotations

import re
from datetime import date, timedelta

_END_MARK = r"(?:至|到|迄|~|～|－|—|–|-|截止|止|前|結束|期限)"
_MD = r"(?<![0-9])(?P<m>1[0-2]|0?[1-9])\s*[/月.]\s*(?P<d>3[01]|[12][0-9]|0?[1-9])(?![0-9])\s*日?"
_YMD = r"(?:(?P<y>20[0-9]{2})\s*[/年.-]\s*)?" + _MD
# 結尾標記在日期前：「至 12/31」「~12/31」「到2026/12/31」
_BEFORE = re.compile(r"(?:至|到|迄|~|～|－|—|–|-|截止日?[:：]?|期限[:：]?|結束日?[:：]?)\s*" + _YMD)
# 結尾標記在日期後：「12/31 止」「12月31日前」「12/31 截止」
_AFTER = re.compile(_YMD + r"\s*(?:止|前|截止|結束)")


def _resolve(match: re.Match, today: date) -> date | None:
    month, day = int(match["m"]), int(match["d"])
    try:
        if match["y"]:
            return date(int(match["y"]), month, day)
        candidate = date(today.year, month, day)
    except ValueError:
        return None
    # 沒寫年份時，只接受接近今天的日期；差太遠（可能跨年）視為不確定。
    if today - timedelta(days=180) <= candidate <= today + timedelta(days=270):
        return candidate
    return None


def extract_deadline(text: str, today: date) -> date | None:
    """回傳文字中最晚的明確截止日；沒有或不確定回傳 None。

    只認「至／到／~／止／前／截止」等明確結尾標記，單獨出現的日期（例如發文日）不算。
    多個截止日取最晚的，避免一篇文章含多檔活動時誤殺。
    """
    found: list[date] = []
    for pattern in (_BEFORE, _AFTER):
        for match in pattern.finditer(text or ""):
            resolved = _resolve(match, today)
            if resolved is not None:
                found.append(resolved)
    return max(found) if found else None
