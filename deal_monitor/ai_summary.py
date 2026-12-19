"""AI 摘要預留位置（未來串接 Gemini 用）。

目前 summarize_with_ai() 一律回傳空字串，通知訊息不會出現摘要欄位。
之後想串 Gemini 時，只需要改這個函式，不用動其他程式：

1. 在 GitHub Secrets 新增 GEMINI_API_KEY（不要寫死在程式碼裡）。
2. 在 workflow 的 env 加上 GEMINI_API_KEY: ${{ secrets.GEMINI_API_KEY }}。
3. 在這裡用 os.environ["GEMINI_API_KEY"] 呼叫 Gemini API，
   把 text 摘要成 1~2 句繁體中文後回傳。
4. 記得包 try-except：AI 摘要失敗時回傳空字串，
   讓通知照常發送，不要因為摘要掛掉就漏掉優惠。
"""

from __future__ import annotations


def summarize_with_ai(text: str) -> str:
    """把文章內容摘要成短句；尚未串接 AI 時回傳空字串。"""
    # TODO: 未來在這裡串接 Gemini API（見上方說明）。
    return ""
