"""全平台優惠資訊即時監控與通知機器人。

架構分工：
- deal_monitor.sources：各資料來源（PTT、RSS），之後新增來源就加在這裡。
- deal_monitor.filters：黑名單 / VIP / 熱門過濾規則。
- deal_monitor.history：已推播紀錄（去重，只保留最近 N 筆）。
- deal_monitor.telegram：Telegram 訊息格式與發送。
- deal_monitor.ai_summary：未來串接 Gemini 摘要的預留位置。
"""

__version__ = "1.0.0"
