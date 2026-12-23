# 全優惠即時監控機器人

每 15 分鐘自動檢查 PTT 多個優惠看板（和你自己加的 RSS 優惠來源），
有符合條件的新優惠就推播給你（Telegram / Discord / ntfy 可選、可同時用）。
部署在免費的 GitHub Actions 上，不用自己的伺服器、不用一直開著電腦。

## 它會推播什麼

- **PTT 優惠看板**（預設 6 個）：Lifeismoney 省錢板、creditcard 信用卡板、
  e-shopping 網購板、CVS 超商板、hypermall 量販板、MobilePay 行動支付板。
  每個看板都是標題含 `[情報]`，或推文數 **大於 20** 的熱門文章才推播；
  看板清單可在 `config.json` 的 `ptt_boards` 自由增減
  （例如加 `Starbucks` 星巴克板、`e-coupon` 優惠券板、`fastfood` 速食板）。
- **RSS 來源**（自己在 `config.json` 加）：新文章原則上都推播（部落格沒有推文數）。
- **黑名單**：標題含「地區限定 / 請益 / 討論」一律略過（優先權最高）。
- **VIP 重點**：標題含「foodpanda / 星巴克 / Bug價 / 免費 / 0元」，
  通知標題會加 🔥【重點優惠】，其他是 📢【新優惠】。
- 通知內容包含分類標籤、文章標題、來源平台、發布時間、推文數與原文連結。
- 已推播的文章記在 `sent_history.json`（最多保留最近 500 筆）。紀錄被淘汰、通知送出後未成功推回 GitHub，或端點回應不明時，仍可能重複推播。
- **第一次執行只建立基準、不推播舊文章**，避免一啟動被洗版；
  之後新增 RSS 來源時，該來源第一輪也只建立基準，下一輪起新文章才通知。

通知範例：

```text
🔥【重點優惠】
🏷️ 分類：[情報]
📌 標題：[情報] 星巴克買一送一
🌐 來源：PTT Lifeismoney 省錢板
🕒 發布時間：2026-12-19
👍 推文數：爆（100+）
🔗 查看原文
```

## 專案結構

```text
deal-monitor-bot/
├── main.py                        # 主程式（抓取 → 過濾 → 去重 → 推播）
├── config.json                    # 設定檔：關鍵字、RSS 清單、門檻（改這裡就好）
├── sent_history.json              # 已推播紀錄（機器人自動更新，不要手改）
├── requirements.txt               # 無第三方套件（只用 Python 標準函式庫）
├── deal_monitor/
│   ├── config.py                  # 讀取 config.json
│   ├── filters.py                 # 黑名單 / VIP / 熱門過濾規則
│   ├── history.py                 # 已推播紀錄與去重
│   ├── telegram.py                # 通知訊息格式（Telegram HTML / 純文字）
│   ├── notifiers.py               # 通知管道：Telegram / Discord / ntfy
│   ├── price_watch.py             # 商品價格監控（目標價 / 降價提醒）
│   ├── ai_summary.py              # 未來串 Gemini 摘要的預留位置
│   └── sources/
│       ├── ptt.py                 # PTT 網頁版來源（含 over18 Cookie）
│       └── rss.py                 # RSS / Atom 來源
├── tests/test_deal_monitor.py     # 單元測試
└── .github/workflows/
    └── deal-monitor.yml           # GitHub Actions 排程（每 15 分鐘）
```

需求：Python 3.10 以上。只用標準函式庫，不需要 `pip install` 任何東西。

---

## 部署教學（照著做，約 10 分鐘）

### 第 1 步：申請 Telegram Bot，拿到 BOT_TOKEN

1. 打開 Telegram，搜尋 **@BotFather**（官方帳號，有藍勾勾）。
2. 傳 `/newbot` 給它。
3. 它會問機器人顯示名稱（隨便取，例如 `全優惠監控`），再問使用者名稱
   （必須以 `bot` 結尾、且沒被用過，例如 `my_deal_monitor_bot`）。
4. 成功後它會給你一段 **token**，長得像 `123456789:AAE...`。
   這就是 `BOT_TOKEN`，先複製存好。**不要傳給任何人、不要貼進程式碼。**

### 第 2 步：拿到你的 CHAT_ID

1. 在 Telegram 搜尋你剛建立的 bot，點進去按 **Start**，
   再隨便傳一句話給它（例如「hi」）。這一步一定要做，
   不然 bot 沒辦法主動傳訊息給你。
2. 用瀏覽器打開下面這個網址（把 `<BOT_TOKEN>` 換成你的 token）：

   ```text
   https://api.telegram.org/bot<BOT_TOKEN>/getUpdates
   ```

3. 畫面會出現一串 JSON，找到 `"chat":{"id":123456789,...}`，
   那個數字就是 `CHAT_ID`。
   （這個網址含你的 token，看完就關掉，不要分享給別人。）
4. 如果想推播到群組：把 bot 加進群組、在群組裡傳一句話，
   再用同樣方法看 `getUpdates`，群組的 chat id 通常是負數（例如 `-1001234567890`）。

### 第 3 步：建立 GitHub 儲存庫並上傳檔案

1. 登入 GitHub，右上角 **+ → New repository**。
2. Repository name 隨便取（例如 `deal-monitor-bot`）。
3. **Public 還是 Private？**
   - **Public（公開）**：GitHub Actions 免費不限分鐘數，最適合每 15 分鐘跑一次。
     別人看得到你的程式碼和已推播紀錄，但 **Secrets（token）不會公開**，這是安全的。
   - **Private（私人）**：免費額度每月 2,000 分鐘。每 15 分鐘跑一次、
     每次約 1 分鐘，一個月約 2,880 分鐘，**可能會超過免費額度**。
     想用 Private 的話，建議把排程改成每 30 分鐘（見下方「調整設定」）。
4. 按 **Create repository**（不要勾選自動建立 README，避免上傳時衝突）。
5. 把這個專案的檔案上傳到儲存庫根目錄，兩種方式選一種：

   **方式 A：網頁上傳（不用裝 Git）**
   - 先把收到的 zip **解壓縮**。
   - 在儲存庫頁面點 **uploading an existing file**（或 Add file → Upload files）。
   - 把解壓縮後資料夾**裡面的所有檔案和資料夾**拖進去
     （是拖「內容」，不是拖 zip 本身，也不要多包一層資料夾）。
   - 注意 `.github` 是隱藏資料夾：如果拖曳時沒被帶進去，
     就另外用 **Add file → Create new file**，檔名輸入
     `.github/workflows/deal-monitor.yml`，再把該檔案內容貼上。
   - 上傳後確認儲存庫根目錄看得到 `main.py`、`config.json`、
     `sent_history.json` 和 `.github` 資料夾，再按 **Commit changes**。

   **方式 B：用 Git 指令（電腦有裝 Git 時）**

   ```bash
   cd deal-monitor-bot
   git init
   git add .
   git commit -m "全優惠即時監控機器人"
   git branch -M main
   git remote add origin https://github.com/<你的帳號>/<儲存庫名稱>.git
   git push -u origin main
   ```

### 第 4 步：設定 GitHub Secrets（放 BOT_TOKEN 和 CHAT_ID）

1. 進到你的儲存庫，點上方 **Settings**。
2. 左邊選 **Secrets and variables → Actions**。
3. 點 **New repository secret**，新增兩個：
   - Name 填 `BOT_TOKEN`，Secret 貼上第 1 步拿到的 token。
   - Name 填 `CHAT_ID`，Secret 貼上第 2 步拿到的數字。
4. 名稱要一字不差（全大寫、底線），貼的時候不要多空格或換行。

### 通知管道：不只 Telegram

Telegram 不是唯一選擇，三個管道可以只用一個、也可以同時用
（設了哪個 Secret 就啟用哪個，訊息會同時發到所有已啟用的管道）：

| 管道 | 要設的 Secret | 適合誰 |
| --- | --- | --- |
| Telegram | `BOT_TOKEN` + `CHAT_ID` | 免費無上限，設定照第 1、2 步 |
| Discord | `DISCORD_WEBHOOK_URL` | 本來就有在用 Discord 的人，設定最簡單 |
| ntfy | `NTFY_TOPIC` | 不想裝通訊軟體、只想手機跳推播通知的人 |

- **Discord 設定**：在你的 Discord 伺服器選一個頻道 →
  頻道設定（齒輪）→ 整合 → Webhook → 新增 Webhook → 複製 Webhook 網址，
  把網址存成 GitHub Secret `DISCORD_WEBHOOK_URL` 就好，不用建 bot。
- **ntfy 設定**：手機裝免費的 ntfy App（iOS / Android 都有），
  訂閱一個 topic（名字自己取，要像密碼一樣難猜，例如 `deal-x7k2p9qw`，
  因為知道 topic 的人都能收到訊息），
  再把同一個 topic 存成 GitHub Secret `NTFY_TOPIC`。
  之後優惠會直接跳手機推播，點通知就開原文。
- **LINE 為什麼沒有**：LINE Notify 已在 2025 年 3 月 31 日停止服務；
  替代的 LINE Messaging API 要建官方帳號、免費額度每月只有 200 則，
  設定也繁瑣，所以沒有內建。真的想用 LINE 再另外串。

### 第 5 步：開啟 Actions 寫入權限

機器人要把更新後的 `sent_history.json` commit 回儲存庫，需要寫入權限：

1. **Settings → Actions → General**。
2. 拉到最下面 **Workflow permissions**，選
   **Read and write permissions**，按 **Save**。
   （workflow 檔案裡也已宣告 `contents: write`，兩邊都設好最保險。）

### 第 6 步：手動跑第一次，確認設定正確

1. 點儲存庫上方的 **Actions** 分頁。
   如果看到提示要啟用 workflow，按 **I understand my workflows, enable them**。
2. 左邊選 **全優惠即時監控機器人**，右邊點 **Run workflow**。
3. 第一次先勾選 **「只發一則測試通知」**（`send_test_message`），按 Run。
   幾十秒後你設定的每個通知管道都應該會收到「✅【測試通知】」。
   沒收到就看下方疑難排解，先別往下。
4. 測試通知成功後，再 **Run workflow** 一次，這次什麼都不勾。
   這一輪是**建立基準**：把目前符合條件的文章記下來、不推播，
   所以不會收到舊文章通知；已符合目標價的商品仍可通知。
   跑完後儲存庫會多一個機器人自動 commit 的 `sent_history.json` 更新。
5. 之後每 15 分鐘會自動執行，有新優惠才會推播。完成！

> 小提醒：GitHub 排程是「盡力而為」，實際執行可能延遲幾分鐘，
> 偶爾也會跳過一輪。下一輪只能看到當時仍在 PTT 掃描頁數或 RSS feed 範圍內的文章；
> 去重紀錄不能補回已離開來源視窗的文章。

---

## 調整設定（config.json）

改完 `config.json` 後 commit，下一次執行就生效：

| 欄位 | 說明 |
| --- | --- |
| `ptt_boards` | 要監控的 PTT 看板清單，預設 6 個優惠看板（見上） |
| `ptt_pages` | 每個看板抓幾頁列表，預設 1（約 20 篇；文章量大可改 2） |
| `push_threshold` | 推文數大於這個數字算熱門，預設 20 |
| `info_tags` | 標題含這些標籤就推播，預設 `["[情報]"]` |
| `blacklist_keywords` | 黑名單關鍵字，命中一律略過 |
| `vip_keywords` | VIP 關鍵字，命中加 🔥【重點優惠】（英文不分大小寫） |
| `run_budget_seconds` | 單輪開始新工作的時間預算，預設 180 秒，可設 1–210 秒 |
| `fetch_budget_seconds` | 抓取階段預算，預設 120 秒，可設 1–209 秒；總預算較短時會自動縮短抓取時間以保留發送時間 |
| `max_notifications` | 單輪通知嘗試上限，範例設定檔為 20（未設時程式預設 50），含文章、價格及健康通知；同一則的內部重試不另計 |
| `history_limit` | 已推播紀錄保留筆數，預設 500 |
| `rss_feeds` | RSS 來源清單，格式見下 |
| `price_watches` | 商品價格監控清單，格式見下 |

### 新增 RSS 優惠來源

在 `config.json` 的 `rss_feeds` 加上 feed 網址。簡寫：

```json
"rss_feeds": [
  "https://example.com/feed.xml"
]
```

完整寫法（可自訂顯示名稱；`require_info_or_hot` 設 `true` 時，
該來源也要符合 `[情報]` 或推文門檻才推播，一般部落格保持 `false`）：

```json
"rss_feeds": [
  {
    "name": "某某優惠部落格",
    "url": "https://example.com/feed.xml",
    "require_info_or_hot": false
  }
]
```

新增來源後的第一輪只會建立基準、不推播它現有的舊文章，
下一輪起有新文章才通知（想立刻收到現有文章，見下方進階選項）。

### 商品價格監控（蝦皮 / momo / 酷澎）

可以盯商品價格：降到你設的目標價、或比上次便宜夠多，就推播通知。
在 `config.json` 的 `price_watches` 加項目：

```json
"price_watches": [
  {
    "name": "聲寶 IH 爐 KM-VB14Q（飛比最低價）",
    "url": "https://feebee.com.tw/s/KM-VB14Q/",
    "keyword": "KM-VB14Q",
    "target_price": 1100,
    "extract": "lowest"
  }
]
```

- `keyword`（必填）：商品型號關鍵字，例如 `KM-VB14Q`。`lowest` 只採用可辨識的同一報價區塊中、標題含型號的台幣報價，不會從全頁推薦商品取最低；無法配對時不寫商品價格狀態。`product` 使用商品頁資料，明示非台幣則略過；未標幣別的商品頁仍沿用台幣來源假設。
- `target_price`：降到這個價格以下就通知（同價格不重複吵，再降才再通知）。
  省略目標價時，改成「比上次降價達 1% 以上」通知
  （幅度可用 `min_drop_percent` 調整）。
- `extract`：`product`（預設）抓商品頁單一價格；
  `lowest` 抓比價頁的最低價。
- 價格紀錄存在 `price_state.json`，機器人會自動 commit 回儲存庫。

**平台實測（2026-12-19，從雲端機房 IP 抓，GitHub Actions 是類似環境）**：

| 平台 | 直接抓商品頁 | 建議做法 |
| --- | --- | --- |
| 酷澎 | ❌ 回 403 擋機房 IP | 用飛比價格搜尋頁 + `extract: "lowest"` |
| momo | ❌ 回 403 擋機房 IP | 同上 |
| 蝦皮 | ⚠️ 頁面是 JS 殼、價格走防爬 API，硬抓很脆弱 | 同上 |
| PChome | ✅ 抓得到 | 直接用商品頁網址 |
| 飛比價格 | ✅ 抓得到，彙整各通路價格 | 搜尋型號的頁面 + `extract: "lowest"` |

注意：比價頁的最低價可能是福利品、二手或不同規格，
收到通知先點進去確認規格和賣家再下單。
另外價格監控看的是「頁面標價」，不含運費、折價券和信用卡回饋。

### Facebook / Instagram / Google 可以加嗎？

- **Google：可以，而且不用寫程式。** 用 Google 快訊（Google Alerts）：
  登入後到 google.com/alerts 建快訊，關鍵字例如 `星巴克 買一送一`，
  顯示選項裡「傳送到」選 **RSS feed**，複製它的 RSS 網址，
  貼進 `config.json` 的 `rss_feeds` 就好。Google 搜尋到新網頁時，
  機器人就會推播給你。關鍵字下得越精準，雜訊越少。
  也可以用 Google News 搜尋 RSS（免帳號）：
  `https://news.google.com/rss/search?q=關鍵字&hl=zh-TW&gl=TW&ceid=TW:zh-Hant`
- **YouTube：可以。** 頻道有官方 RSS：
  `https://www.youtube.com/feeds/videos.xml?channel_id=頻道ID`，
  一樣貼進 `rss_feeds`。
- **Facebook / Instagram：不建議。** 官方 API 只能讀自己管理的粉專/帳號，
  還要申請審核；硬爬要登入、違反使用條款，帳號容易被鎖，
  在 GitHub Actions 上也幾乎一定被擋。想追某個粉專的優惠，
  通常 PTT 省錢板和 Google 快訊都追得到同樣的情報。


### 改執行頻率

編輯 `.github/workflows/deal-monitor.yml` 裡的 cron，例如每 30 分鐘：

```yaml
- cron: "*/30 * * * *"
```

注意：排程只在預設分支（通常是 `main`）上生效；
儲存庫如果連續 60 天完全沒活動，GitHub 可能會自動停用排程，
到 Actions 分頁重新啟用即可（機器人自己的 commit 也算活動，通常不會被停）。

### 進階：手動執行選項

Actions → Run workflow 時可以勾選：

- `send_test_message`：只發測試通知，驗證 Secrets。
- `dry_run`：只把訊息印在執行 log 裡，不發送、不更新紀錄。
- `send_existing_on_first_run`：跳過基準建立，直接推播目前符合條件的文章
  （第一次或新增來源時想立刻收到現有優惠才勾，會一次收到多則）。

---

## 本機測試（可選）

```bash
# 跑單元測試
python -m unittest discover -s tests -v

# dry-run：抓最新文章、印出將推播的訊息，不發送、不更新紀錄
# （沒設 BOT_TOKEN / CHAT_ID 時也會自動 dry-run，不會崩潰）
python main.py --dry-run

# 本機真的發送（macOS / Linux）
BOT_TOKEN="你的token" CHAT_ID="你的chat id" python main.py
```

Windows PowerShell：

```powershell
$env:BOT_TOKEN = "你的token"
$env:CHAT_ID = "你的chat id"
python main.py
```

---

## 疑難排解

**測試通知沒收到，Actions log 顯示 Telegram 發送失敗**
- `Unauthorized`：`BOT_TOKEN` 錯了或多了空格，重新複製貼上 Secrets。
- `chat not found`：`CHAT_ID` 錯了，或你還沒先傳訊息給 bot（第 2 步）。
- `bot was blocked by the user`：你封鎖了自己的 bot，到 Telegram 解封。

**Actions log 顯示 PTT 403**
PTT（Cloudflare）偶爾會擋掉 GitHub Actions 機器的 IP。
每輪排程會換一台機器，下一輪通常就恢復，不用做任何事；
程式也會跳過該來源、照常處理 RSS，不會崩潰。
如果連續很多輪都 403，把 log 截圖留著，再考慮改抓取方式。

**機器人 commit `sent_history.json` 失敗（permission denied）**
回第 5 步確認 Workflow permissions 是 **Read and write permissions**。

**排程沒在跑**
- 確認 workflow 檔案在預設分支的 `.github/workflows/` 底下。
- 到 Actions 分頁看排程是否被停用（60 天無活動會自動停用），重新啟用。
- 剛建立的排程有時要等一陣子才開始，屬正常現象。

**收到重複通知**
檢查 `sent_history.json` 有沒有被機器人成功 commit 回儲存庫（看 commit 紀錄）。
如果 commit 一直失敗，先修權限（上一條）。

**想重置、重新建立基準**
把 `sent_history.json` 改回初始內容並 commit，下一輪會重新建立基準、不洗版：

```json
{
  "initialized": false,
  "baselined_sources": [],
  "urls": []
}
```

---

## 未來擴充：AI 摘要（Gemini）

`deal_monitor/ai_summary.py` 裡預留了 `summarize_with_ai(text)` 空函式，
主程式已經會呼叫它、並在有摘要時把摘要加進通知訊息。
之後想串 Gemini，只要改那個函式（步驟寫在檔案註解裡），
並把 `GEMINI_API_KEY` 放 GitHub Secrets，不要寫死在程式碼。

## 安全提醒

- `BOT_TOKEN` 只放 GitHub Secrets，**不要**寫進程式碼、config 或聊天訊息。
- 如果 token 不小心外洩，到 @BotFather 用 `/revoke` 換一組新的，
  再更新 GitHub Secrets。
- Public 儲存庫也安全：Secrets 不會出現在程式碼或 log 裡。


## 執行結果、健康告警與狀態檔

- 單獨執行 `python main.py --test-message` 時，未設定通知管道或發送失敗回傳 `1`；成功送出回傳 `0`。`python main.py --dry-run --test-message` 只預覽，回傳 `0`，不改狀態。
- 正常監控回傳 `0` 表示成功，`1` 表示通知失敗、全部文章來源失敗或設定／狀態無法讀取，`2` 表示部分來源失敗、PTT 部分翻頁失敗或有工作因預算延後。Actions 將非零視為失敗，但仍會嘗試回寫狀態。逐來源摘要列出狀態、抓取數、送達數、待重試數；延後來源另外計數，尚未抓取的文章數無法得知。
- 同一來源連續失敗或降級滿三輪時，只透過 Discord 告警一次；恢復時再通知一次。尚未開始抓取的來源不增加失敗次數。沒有 Discord Webhook 或使用 dry-run 時不送健康通知；dry-run 也不保存健康狀態。RSS／價格來源以固定識別碼記錄，避免把來源 URL 印在健康摘要。
- 舊版 JSON 結構有效時會在下一次寫入時升級；未知版本或欄位損毀會停止，不會清空覆寫。最近送達歷史仍最多 500 筆，另保存來源視窗內已送達的 URL。離開完整視窗才淘汰；失敗、未達門檻或預算延後不算送達。
- 預算延後不是持久化待送清單：文章必須仍在下一輪可抓到的視窗內，才有機會補送。價格提醒未送達時不確認該次價格狀態。Actions 的監控指令另設 220 秒硬上限（必要時 5 秒後強制終止）保留回寫機會；硬中止時不保證有完整摘要或能順利回寫。
- 如果舊版已把錯誤低價寫進 `last_alerted_price`，更新前請備份並檢查該商品的既有狀態；結構驗證不能辨認一個格式合法但來源錯誤的舊價格。


### 抓取預算、重複來源與飛比報價

- 預設前 120 秒供抓取，整輪預算仍為 180 秒。抓取預算耗盡後，尚未開始的來源標為 `deferred`，不計入連續失敗；已取得的優惠、價格提醒及應發送的健康告警仍可使用剩餘時間。網路操作及 runner 中止仍可能影響總耗時，硬性上限不保證每個項目送達。
- `rss_feeds` 與 `price_watches` 各自檢查重複 URL。比對時忽略 host 大小寫、預設埠、路徑尾斜線及 fragment，保留路徑大小寫與 query；實際抓取仍使用原設定。重複時只顯示欄位路徑，不印網址。同一價格 URL 即使用不同型號，也不能填兩次。
- `lowest` 優先使用同區塊標題／價格；沒有結果，再依飛比的 `items_link` 標題屬性與其後 `price` 元素的台幣 `aria-label` 做配對。只比對指定型號；實頁結構改變時請先用 dry-run 核對。


## 避免過期文章與同輪重複標題

- 全域 `max_article_age_days` 預設 `7`；RSS 完整設定可用同名欄位覆寫，例如 `{"name":"機票特價","url":"https://example.com/feed","max_article_age_days":2}`。僅接受非負整數。早於截止時間的文章不推播、不加入基準或已推播紀錄；正好在邊界仍可通知。價格監控不套用此規則。
- 日期以台北時間比較；RSS／Atom 沒提供時區時採台北時間。PTT 若能從文章網址的時間戳與列表月日互相確認，就使用實際時間；否則以列表日期推估年份，並以當日台北零時判斷。未來一日內仍可通知，超過則略過。缺日期或無法解析者照原本規則處理，並列入摘要。
- 同一輪符合條件且標題在全半形、大小寫與空白正規化後相同，只在其中一則送達後略過其他候選。不把未發出的不同 URL 寫為已送達；跨輪仍依原本的 URL 歷史去重，因此不同網址可能在下一輪各自通知。執行摘要另外列出過期、日期異常、日期無法解析、重複標題的數量。
