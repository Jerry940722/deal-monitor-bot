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
├── sent_history.json              # 舊位置的已推播紀錄（改用 state 分支後只作遷移來源，見下方）
├── requirements.txt               # 無第三方套件（只用 Python 標準函式庫）
├── deal_monitor/
│   ├── config.py                  # 讀取 config.json
│   ├── filters.py                 # 黑名單 / VIP / 熱門 / 關注關鍵字過濾與分級
│   ├── classify.py                # 主題分類（超商、信用卡、行動支付、網購、機票）
│   ├── deadline.py                # 標題／內文的明確截止日解析
│   ├── article_age.py             # 文章時效、標題指紋
│   ├── history.py                 # 已推播紀錄與去重
│   ├── telegram.py                # 通知訊息格式（Telegram HTML / 純文字）
│   ├── notifiers.py               # 通知管道：Telegram / Discord / ntfy
│   ├── price_watch.py             # 商品價格監控（目標價 / 降價提醒）
│   ├── ai_summary.py              # 未來串 Gemini 摘要的預留位置
│   └── sources/
│       ├── ptt.py                 # PTT 網頁版來源（含 over18 Cookie）
│       └── rss.py                 # RSS / Atom 來源
├── tests/                         # 單元測試（python -m unittest discover -s tests）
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
| `ptt_pages_by_board` | 逐板設定抓取頁數（1–5），例如 `{"Lifeismoney": 2}`；沒列到的看板用 `ptt_pages`。先看 log 的「第一頁最舊文章年齡」再決定，預設 `{}` |
| `hot_tag_denylist` | 靠推文數升為熱門時要排除的標籤，預設 `["[閒聊]","[問題]","[請益]","[討論]"]`（含 `[情報]` 或關注關鍵字不受影響） |
| `watch_keywords` | 關注關鍵字，命中就放寬推文門檻並升為即時通知，預設 札幌、首爾、虎航、樂桃、真航空、酷航 |
| `media_blacklist` | Google News 媒體黑名單（比對 `<source>` 名稱，子字串、不分大小寫），預設空；請自行填入想擋的媒體 |
| `rss_promo_keywords` | 有開 `noise_filter` 的 RSS 標題需含其中任一詞 |
| `urgent_push_threshold` | `[情報]`／熱門文推文數達此值升為即時通知，預設 50 |
| `max_article_age_days` | 文章最大年齡（天），預設 7；每個 RSS feed 可用同名欄位覆寫 |
| `title_dedupe_days` | 同標題（去 `[標籤]`、Fw:/Re:、全半形）幾天內只推一次，預設 3；0 = 只用網址去重 |
| `fetch_post_body` | 通過篩選後抓 PTT 內文：取摘要並解析明確截止日，預設 `true` |
| `daily_digest_enabled`／`digest_hour`／`digest_min_push`／`digest_max_items` | 每日彙總：預設開、21 點（台北）、推文 10 起算「近失」、最多列 15 篇 |
| `topic_keywords` | 主題分類關鍵字（`{"超商": [...]}`），預設空 = 使用內建 |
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


## 進階功能與設定（A1、A3–A13）

### 篩選與分級

- **熱門標籤排除**：`[閒聊]`、`[問題]`、`[請益]`、`[討論]` 即使推文很多也不推；`[情報]` 或命中關注關鍵字不受影響。黑名單仍優先於一切。
- **關注關鍵字**：標題命中 `watch_keywords`（但不在被排除標籤內、也沒命中黑名單）就通知，並升為即時（urgent）。
- **推播理由與主題**：每則通知會寫出「為何推給你」（`[情報]`／推文數／VIP／關注關鍵字）、主題與明確截止日，PTT 文章附內文前幾行。
- **Discord embed**：標題可點擊，保留 `🔗 原文` 欄位與 `allowed_mentions` 防護；embed 送出失敗（例如 HTTP 400）自動改送純文字（2000 字限制內保留連結）。webhook 本身被拒（401／403／404）或被限流（429）時不重試純文字。
- **分級**：即時（VIP、關注關鍵字、`urgent_push_threshold` 以上、價格達標）、一般、彙總。沒設第二個 webhook 時全部走原頻道。

### Google News 降噪（RSS 選項）

每個 `rss_feeds` 物件可加：`"when": "7d"`（只改實際請求網址，自動補 `when:7d`；這是非官方文件的參數，**年齡過濾仍然保留**）、`"noise_filter": true`（標題需含促銷詞，詞表為 `rss_promo_keywords` 或該 feed 的 `promo_keywords`）、`"route_keywords": ["札幌"]`（標題需含任一路線詞）。標題尾端的「 - 媒體名」會移除，改記錄為來源媒體；同一事件不同媒體的轉載因此能被標題去重擋下。內建的三個機票 feed 已設好；路線詞如果太嚴格漏掉好文，請自行調整。

### 每日彙總與標題去重

- 推文數落在 `digest_min_push`～`push_threshold` 的 PTT 文章不即時推，存進狀態檔的待彙總清單；每天 `digest_hour` 之後的第一輪送出一則彙總（最多 `digest_max_items` 篇）。清單 24 小時過期；送出失敗下一輪重試；之後變熱門的文章會照常即時推播並自彙總移除。彙總不寫入「已推播」歷史。
- 同標題跨輪去重由狀態檔的標題指紋負責；**這是刻意的行為變更**：同標題但不同網址的文章，在 `title_dedupe_days` 內不再補推。

### 內文期限

只在標題或內文**明確寫出**截止日（至／到／~／止／前／截止＋日期）且日期早於今天時才略過；沒寫年份的日期只接受與今天相差合理的範圍，其餘一律保留推播。同一篇有多個截止日時取最晚者。內文抓不到也照常推播。

### 價格監控新增行為

- `exclude_keywords`（每個監控項，選填）：`lowest` 模式排除含這些字的報價，預設 `["福利品","二手","整新"]`，設 `[]` 代表不排除。
- 價格回到目標價以上時，會重置「上次通知價」，之後再降回同價仍會再通知。
- 範例設定檔的 `price_watches` 維持空清單，請自己加要盯的商品。

### 兩個選配 Secret（都不設也能正常運作）

| Secret | 作用 | 沒設定時 |
| --- | --- | --- |
| `DISCORD_WEBHOOK_URL_URGENT` | 即時（urgent）通知改送這個 webhook，可放在會推手機通知的頻道 | 全部走 `DISCORD_WEBHOOK_URL` |
| `HEARTBEAT_URL` | 每輪正常結束（退出碼 0 或 2）後 GET 一次，供免費 heartbeat 服務偵測機器人是否停擺 | 略過 |

新增位置：Settings → Secrets and variables → Actions → New repository secret。heartbeat 服務請自行挑選並確認免費額度；dry-run 與失敗的輪次不會通報。

### 狀態檔搬到 `state` 分支（第一次切換）

1. 用新的 `.github/workflows/deal-monitor.yml` 覆蓋舊檔（手動貼上），並合併新版程式到 `main`。
2. 在 Actions 手動 **Run workflow** 一次，什麼都不勾。第一次執行時遠端還沒有 `state` 分支：workflow 會建立它，程式從 `main` 根目錄的舊 `sent_history.json`／`price_state.json` 完整遷移，不會洗版、也不會重推已推播的文章。
3. 確認 log 出現：`state 分支尚未建立，本輪會建立它並遷移舊狀態檔。`、`♻️ 狀態檔從舊位置遷移到新位置`、`狀態檔已推送到 state 分支。`，並在 repo 的分支清單看到 `state`。
4. 之後 `main` 根目錄的舊狀態檔不再更新，保留即可（它是退回舊版的備份）；確認穩定後再自行決定要不要刪。

退回舊版：把 `deal-monitor.yml` 與 `main.py` 等程式還原成上一版，舊版會繼續讀 `main` 根目錄的狀態檔。注意那份檔案停在切換前的內容，退回後可能把切換期間已推播的文章重推一次（數量有限、且受 7 天年齡過濾限制）；`state` 分支內的最新狀態可手動複製回根目錄後再退回，避免重推。

### 本次未在真實 Actions 驗證的部分

`state` 分支的 `git worktree`、孤兒分支建立與推送重試，只做過靜態檢查與離線單元測試，沒有在真實 GitHub Actions 跑過。第一次執行請照上面的 log 對照確認。


---

# 個人版強化（P1–P8）

這一段說明長期自用的維運功能。沒設定的選配功能一律自動略過，行為與沒有它時相同。

## 排程（GitHub Actions + cron-job.org）

GitHub 自己的 `schedule` 是「盡力而為」，可能延遲甚至漏跑。本專案同時用外部排程服務 cron-job.org 每 15 分鐘觸發一次 workflow：

1. 在 GitHub 建立一個 **fine-grained personal access token**：Repository access 只選**這個 repo**；Repository permissions 只開 **Actions（Read and write）**，其他全部不給。有效期設 90 天。（權限名稱以 GitHub 設定頁面實際顯示為準。）
2. 在 cron-job.org 新增 cronjob：
   - URL：`https://api.github.com/repos/<帳號>/<repo>/actions/workflows/deal-monitor.yml/dispatches`
   - 方法：POST；每 15 分鐘一次，與 workflow 的 `7,22,37,52` 錯開整點即可
   - Headers：`Authorization: Bearer <token>`、`Accept: application/vnd.github+json`、`X-GitHub-Api-Version: 2022-11-28`
   - Body：`{"ref":"main"}`
   - 成功時 GitHub 回應 HTTP 204。
3. **token 只貼在 cron-job.org 的 Header 欄位**。不要貼到 repo、GitHub Secrets、`config.json`、Issue 或任何聊天視窗。
4. **90 天到期前要換新 token**：到期後觸發會靜默失敗（機器人只剩 GitHub 自己不穩定的排程）。建議在行事曆設 80 天的提醒；換 token 時只需要更新 cron-job.org 的 Header。
5. 兩種觸發同時存在沒有問題：workflow 有 `concurrency`，同時只跑一個；重複觸發的結果也有 URL 與標題去重。
6. 想知道排程停擺：到 Secrets 設定選配的 `HEARTBEAT_URL`（任何免費 heartbeat 服務提供的 ping 網址；免費額度請自行確認）。每輪正常結束（退出碼 0 或 2）才會 GET 一次，dry-run 與失敗不會 ping；沒設定就略過。

## 設定檔錯誤時不會停擺（P6）

`config.json` 寫錯（欄位型別錯、重複 URL、JSON 語法錯）時，機器人**照常跑完整輪**：

- 沿用上一份有效設定（存在 state 分支的 `last_good_config.json`，每次設定正確時自動更新）；
- 第一次執行就壞掉、還沒有上一份有效設定時，改用程式內建預設；
- 對所有已設定的通知管道告警一次（只寫欄位路徑，不印設定值）；同一個錯誤不重複告警，修好後再通知一次「已恢復」；
- 退出碼為 1，讓 Actions 亮紅燈提醒你修正（通知與推播不受影響）。
- 沒有設定 `STATE_DIR`（例如本機執行）時不存上一份有效設定，壞掉會直接用內建預設並告警。

另外 `pr-tests.yml` 現在在 `push` 到 `main` 與 PR 時都會先驗證實際的 `config.json`，再跑單元測試。

## 通知體驗（P4）

| 設定 | 說明 |
| --- | --- |
| `quiet_hours` | 安靜時段（台北時間），預設 `{"enabled": true, "start": "00:00", "end": "07:00"}`；可只寫 `{"enabled": false}` 關閉，也支援跨午夜（`22:00`–`07:00`）。時段內只放行**即時**通知（VIP、`watch_keywords`、價格達標，以及推文數達 `urgent_push_threshold` 的熱門文），其餘改進每日彙總；彙總本身也不會在安靜時段內送出 |
| `daily_notification_limit` | 每日通知上限，預設 150，0 = 關閉。超過後，非即時通知改進每日彙總；即時通知不受限。只計文章與價格提醒，不計健康告警、彙總與週報 |
| `daily_digest_enabled` | 兩項延後功能都靠每日彙總承接；彙總關閉時不會延後（否則通知會消失） |

- Discord 的 embed 訊息 `content` 會帶上標題前 80 字，手機通知列／鎖屏預覽不用點開就看得到是什麼。
- 延後到彙總的文章視為已處理，不會在安靜時段結束後又單獨推一次。

## 活動紀錄與每週摘要（P5）

設定了 `STATE_DIR`（workflow 已設定）才會啟用：

- 每輪結束時把事件**一次**追加到 state 分支的 `activity/YYYY-MM-DD.jsonl`：`sent`（推播）、`blocked`（被擋）、`near_miss`（近失）、`deferred`（延後到彙總）、`skipped`（重複標題、截止日已過）。每筆含時間、標題、來源、網址、分級與理由／規則。被擋、近失、延後、略過同一網址一天只記一筆。
- 保留 `activity_retention_days`（預設 14）天，更舊的檔案自動刪除；寫入失敗只在 log 顯示警告，不影響推播與退出碼。
- 每週摘要：預設週一（`weekly_summary_weekday`: 0）`weekly_summary_hour`（9）點後的第一輪，用所有已設定的管道送一則：本週推播則數、被擋規則統計、近失推文數最高的前 5 篇。同一週只送一次，送失敗下一輪重試。`weekly_summary_enabled: false` 可關閉。

## 內文抓取成功率（P7）

每輪 log 與 Actions 摘要會寫「PTT 內文抓取：嘗試 N，成功 M（X%）」。嘗試 3 次以上且成功率低於 50%，會多一行警告：PTT 頁面結構可能改版或被限流。通知不受影響，只是缺少摘要與期限判斷。單元測試用 `tests/fixtures/` 的離線頁面（依 PTT 網頁版已知結構撰寫）驗證列表與內文解析；PTT 改版時，更新 fixture 就能重現問題。

## 狀態還原（P8）

狀態檔放在 `state` 分支：`sent_history.json`（已推播紀錄）、`price_state.json`（價格狀態）、`last_good_config.json`（上一份有效設定）、`activity/`（活動紀錄）。

**狀態檔損壞**（log 出現「狀態錯誤：sent_history.json：…格式錯誤」，機器人會停止並保留原檔，不會覆寫）：

1. GitHub → 切到 `state` 分支 → 點該檔案 → **History**，找到最後一個正常的 commit。
2. 開啟那個 commit 的檔案內容，複製全部文字。
3. 回到 `state` 分支的同一個檔案 → 編輯（鉛筆）→ 貼上 → Commit。
4. 手動 Run workflow 一次確認恢復。

找不到好版本時：

- 刪除 `sent_history.json`：下一輪只重新建立基準、**不會洗版**（所有來源視為新來源，只記錄不推播）。
- 刪除 `price_state.json`：價格從頭記錄；已低於目標價的商品會立刻通知一次。
- `last_good_config.json`、`activity/` 都可以直接刪除，會自動重建。

**退回舊版**：把 `deal-monitor.yml` 與程式還原成上一版；舊版讀 `main` 根目錄的舊狀態檔，那份停在切換前。要避免重推，先把 `state` 分支最新的 `sent_history.json`、`price_state.json` 複製回 `main` 根目錄再退回。

### state 分支壓縮（選配，預設關閉）

`state` 分支每輪都有 commit，久了歷史會很長。`.github/workflows/state-squash.yml` 可以把它壓成單一 commit，**預設不會自動執行**：

- 排程（每月 1 日）只有在你建立 repo 變數 `STATE_SQUASH_ENABLED=true`（Settings → Secrets and variables → Actions → Variables）時才會執行；沒有這個變數就是關閉。
- 手動執行必須在 `confirm` 欄位輸入 `SQUASH`。
- 壓縮前一定先把目前的 `state` 備份成 `state-backup-日期` 分支；備份分支已存在就停止，不壓縮。覆蓋時使用 `--force-with-lease`，遠端剛好有新 commit 就失敗。
- 主監控 workflow 從不改寫歷史。要還原：把 `state` 分支重設為備份分支的內容（或直接用備份分支的檔案按上面的步驟複製回來）。
- 這個 workflow 沒有在真實 Actions 執行過，第一次請手動執行並對照 log。

## 本版新增的設定欄位

| 欄位 | 預設 | 說明 |
| --- | --- | --- |
| `quiet_hours` | 00:00–07:00 啟用 | 見上方通知體驗 |
| `daily_notification_limit` | 150 | 0 = 關閉 |
| `weekly_summary_enabled`／`weekly_summary_weekday`／`weekly_summary_hour` | true／0（週一）／9 | 每週摘要 |
| `activity_retention_days` | 14 | 活動紀錄保留天數（1–60） |

## 兩個選配 Secret 與一個選配變數

| 名稱 | 作用 | 沒設定時 |
| --- | --- | --- |
| `DISCORD_WEBHOOK_URL_URGENT`（Secret） | 即時通知改送第二個 webhook | 全部走原頻道 |
| `HEARTBEAT_URL`（Secret） | 每輪正常結束後 ping，供外部偵測停擺 | 略過 |
| `STATE_SQUASH_ENABLED`（Variable，值 `true`） | 開啟 state 分支每月壓縮 | 不壓縮 |


---

# 優惠連結、到期提醒與機票同義詞

## 優惠連結（`deal_links_enabled`，預設開）

PTT 文章通過篩選後，機器人會抓一次內文（`fetch_post_body` 開著才有效），把裡面真正的優惠連結放進通知：

- Discord embed 多一個「🎁 優惠連結」欄位（遮罩連結，顯示類型與網域），貼文連結「🔗 原文」照舊保留；純文字備援與 Telegram／ntfy 訊息也會列出，並維持最後一行是原文連結。
- 一篇最多 3 個，優先順序：活動／領券頁 > 商品頁 > 其他，同級依出現順序。商品頁認得 momo、蝦皮、酷澎、PChome 的網址格式。
- 會排除：圖片（imgur 等圖床、`.jpg`／`.png`…）、PTT 站內連結、簽名檔（第一條「--」之後）、引言行。縮網址（bit.ly、reurl.cc、ppt.cc…）保留，標示「（縮網址）」，因為看不出真正目的地。
- 內文沒有可用連結時整個欄位不出現；不會用搜尋連結或猜測的網址充數。RSS 來源維持原文連結，不抽內文。
- 摘要（📝）現在不再包含網址，連結一律在優惠連結欄位。
- 分類是用網址與前後文字判斷的規則，不保證每次正確；判斷不出來的歸「其他」。

## 到期提醒（`deadline_reminder_enabled`，預設開）

- 登記條件：已成功推播、屬於即時級（VIP、關注關鍵字、推文數達 `urgent_push_threshold`），而且標題或內文有**明確**截止日、截止前一天還在未來。解析不確定、或當天／隔天就截止的不登記。延後到彙總的一般文章不會登記。
- 提醒：截止前一天台北時間 `deadline_reminder_hour`（預設 8）點之後的第一輪，把當天到期的合併成**一則**文字（最多列 5 則，其餘下一輪補），含標題、原文連結與第一個優惠連結。前一天漏掉的話，截止當天補提醒一次。安靜時段內不送。
- 送出後才標記已提醒；送失敗下一輪重試。截止日過後自動清除。提醒訊息走一般通知管道（預設 webhook）。
- 目前**沒有**「我點開過」的條件，因為 Discord Webhook 看不到點擊；見下方回饋迴路評估。

## RSS 路線同義詞

feed 可加 `route_synonyms`（例如 `["北海道"]`）與選填的 `synonym_context`（預設用 `rss_synonym_context`：機票、航班、航空、航線、直飛、票價、來回、廉航…）：

- 標題含原本的 `route_keywords` → 照舊通過。
- 標題含同義詞，**而且**含任一情境詞 → 也通過，理由會寫「路線同義詞：北海道」。只有同義詞、沒有情境詞（旅遊新聞、飯店、天氣）仍然擋下。
- 促銷詞條件（`rss_promo_keywords` 或 feed 的 `promo_keywords`）完全不變。
- 範例設定：札幌 feed 加「北海道」、首爾 feed 加「仁川」，另外新增兩個 feed「機票促銷｜北海道」「機票促銷｜仁川」（查詢字串用一般的空白 AND，不用 OR 語法）。新 feed 第一次執行只會建立基準、不會洗版。想關掉就刪除這兩個 feed 或移除 `route_synonyms`。
- 同義詞命中的文章分級為一般（不是即時），`watch_keywords` 沒有改。

## 本版新增的設定欄位

| 欄位 | 預設 | 說明 |
| --- | --- | --- |
| `deal_links_enabled` | true | 抽優惠連結 |
| `deadline_reminder_enabled`／`deadline_reminder_hour` | true／8 | 到期提醒 |
| `rss_synonym_context` | 機票、航班、航空… | 同義詞要同時出現的情境詞 |
| feed 的 `route_synonyms`／`synonym_context` | 無 | 每個 RSS feed 的路線同義詞 |


---

# 生活優惠新聞 feed 與關鍵字調整（2026-12-26）

- **修正**：`build_sources` 裡各 RSS feed 的路線同義詞（`route_synonyms`／`synonym_context`）原本在迴圈中晚綁定，所有 feed 會共用最後一個 feed 的值，造成同義詞功能失效、只有同義詞的 feed（北海道、仁川）完全沒有路線過濾。現在每個 feed 各自綁定。
- **新增兩個 Google News feed**（`noise_filter: false`，只靠 `route_keywords` 過濾標題）：
  - 「生活優惠｜價格異常」：出清、破盤、殺到骨折、狂殺、清倉、0.3 折、整面牆（`when: 1d`、文章最多 2 天）。
  - 「生活優惠｜服飾品牌」：GAP、UNIQLO、無印良品、ZARA、H&M（`when: 2d`、文章最多 2 天）。
  - 同一事件不同媒體的標題不同，標題去重擋不住，爆款事件可能一次收到數則。
  - 這兩個網址我沒能在建置環境實測 Google 對中文 OR 的回傳品質；部署後請看 log 裡該來源的「抓到 N」，並在瀏覽器開網址確認有新聞回傳。
- **關鍵字**：`blacklist_keywords` 加入 `Re:`（回文）與財經詞（持股、法人、股票、台股、庫存股、法拍）；`watch_keywords` 加入 GAP、UNIQLO、出清、破盤（命中即升為即時、並繞過推文門檻）。
- **節流**：`daily_notification_limit` 改為 6（只限制非即時通知，多的進 21 點彙總），`digest_max_items` 改為 30。程式內建預設值不變（150／15）。
