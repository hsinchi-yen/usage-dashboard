# LLM 服務使用統計儀表板

這個儀表板統計 10.20.30.23 上三個服務每天和每週被使用的次數：Qwen3.8-27B（連接埠 8000）、TEA-ASR-1.1（8001）、Breeze-ASR-25（8002）。

它跑在這台機器（10.88.90.136 / 10.20.30.149），不跑在 LLM server 上。打開方式：

    http://10.88.90.136:8090/

畫面上的文字是英文。這份說明引用畫面文字時用英文原文。

## 它怎麼運作

```
10.20.30.23（不做任何更動）                      這台機器
  qwen38-prod*、qwen38-vllm*、
  tea-gateway*、                    SSH，唯讀，每 10 或 15 分鐘
  asr-gateway* 的容器紀錄    ◀────────────────  usage-dashboard-collector ──▶ 資料（SQLite）
                                                        └─▶ 網頁檔 ──▶ usage-dashboard-web ──▶ :8090
```

- 收集程式用 SSH 連到 LLM server，執行 `docker ps` 和 `docker logs`，讀取上次之後新增的紀錄。日間（台灣時間 08:00 到 20:00）每 10 分鐘讀一次，夜間每 15 分鐘讀一次。
- 每天另外有一次，它用一段固定的唯讀指令讀取硬體規格（`lscpu`、`lsblk`、`df`、`udevadm info`、`nvidia-smi --query-gpu`，以及 `/proc`、`/sys` 裡的幾個檔案）。這段指令不讀取任何序號。不想讓它在 LLM server 上執行這段查詢時，用 `HARDWARE=off bash deploy.sh` 部署。
- 每次讀取時，同一條 SSH 連線另外執行兩個唯讀查詢取得溫度：`nvidia-smi --query-gpu=index,temperature.gpu` 和 CPU 感測器的檔案（`/sys/class/hwmon/*/temp1_input`）。不想執行時，用 `TEMPS=off bash deploy.sh` 部署。
- 它不會對模型送出任何請求，也不會在 LLM server 上寫入或安裝任何東西。
- 每一筆請求在這台機器的資料庫裡存成一列。LLM server 的容器重建後舊紀錄會消失，但這裡已經存下的數字會留著。

## 數字怎麼算

| 服務 | 算一次完成的請求 | 未完成的分類 |
|---|---|---|
| Qwen3.8-27B（llama.cpp，容器 `qwen38-prod*`） | 紀錄裡出現一行 `prompt eval time`（一次完成的推論） | `send_error` 算伺服器錯誤 |
| Qwen3.8-27B（vLLM，容器 `qwen38-vllm*`） | 紀錄裡一筆 `POST /v1/chat/completions`、`/v1/completions`、`/v1/responses` 或 `/v1/messages`，回應是 2xx | 5xx 伺服器錯誤；401、403 未授權；其餘算其他 |
| TEA-ASR-1.1、Breeze-ASR-25 | 閘道紀錄裡一筆 `POST /v1/audio/transcriptions`，回應是 2xx | 5xx 伺服器錯誤；499 用戶端取消；401、403 未授權；其餘算其他 |

- 大數字和長條只算完成的請求。沒有完成的另外列在大數字下方和明細表的 "Not completed" 欄。
- 未完成的四類裡，只有伺服器錯誤（server error）是服務本身出錯，畫面上用黃色三角形標示。用戶端取消（client cancelled）、未授權（unauthorized）和其他（other，其餘的回應代碼，多半是請求本身有問題）不代表服務出錯，畫面上用灰色的圓形 i 標示。
- 一天以台灣時間 00:00 為界。一週從星期一開始。
- 其他路徑（例如 `/v1/models`）和健康檢查不算。
- Qwen 另外統計輸入和輸出的 token 數，在明細表裡。
- Qwen 用 llama.cpp 和用 vLLM 的請求算在同一張卡片，數字是兩種的合計。卡片標題下方自動顯示目前執行的是哪一種（例如 `port 8000 · vLLM`），不用手動切換。長條裡沒有斜線的部分是目前執行的引擎，斜線的部分是另一種引擎的次數（2026-11-22 14:05 起正式部署是 vLLM，所以斜線是 llama.cpp 時期的次數），滑鼠移上去可以看兩種各幾次。
- vLLM 的限制：
  - 串流回答中途被用戶端中斷，vLLM 的紀錄仍是 200，所以算完成。
  - vLLM 不記錄每個請求的 token 數。token 數是用它每 10 秒一行的平均速度（tokens/s × 10 秒）估算的，包含沒有完成的請求。
  - 兩種引擎的輸入 token 都不含快取命中的部分。
  - 2026-11-22 核對：儀表板的 vLLM 次數（122）和 server 紀錄裡的行數相同。
- 要加入另一種部署方式時，在 `app/usage.py` 的 `SERVICES` 裡替該服務加一個 `sources` 項目（容器名稱的規則、解析方式、引擎名稱）。

## 日常操作

所有指令都在這個資料夾裡執行。

| 要做的事 | 指令 |
|---|---|
| 啟動，或改了程式後更新（資料會保留） | `bash deploy.sh` |
| 看收集程式的狀況 | `docker logs --tail 20 usage-dashboard-collector` |
| 立刻再收集一次 | `docker exec usage-dashboard-collector python3 /app/usage.py --once` |
| 立刻重新讀取硬體規格（例如換了顯示卡或記憶體之後） | `docker exec usage-dashboard-collector python3 /app/usage.py --hardware` |
| 和 LLM server 上的紀錄逐筆核對 | `bash tools/regress_server.sh` |
| 停用（資料保留） | `bash remove.sh` |
| 完全移除（連資料和映像檔） | `bash remove.sh --purge` |

正常的收集紀錄長這樣：

    2026-11-19 20:45:38 pass ok: +3 events | qwen38-prod incr 41 lines | tea-gateway incr 2 lines | … | total 11102 events | 0.4s

啟動時，以及每次日間和夜間交替時，紀錄裡會多一行目前的間隔：

    2026-11-20 08:41:33 interval: next pass in 600 s (600 s from 08:00 to 20:00, 900 s in the other hours)

設定可以在執行 `deploy.sh` 時用環境變數改：

| 設定 | 預設 | 意思 |
|---|---|---|
| `PORT` | 8090 | 網頁的連接埠 |
| `BIND` | 0.0.0.0 | 網頁綁定的位址。0.0.0.0 表示區域網路裡的人都能打開 |
| `INTERVAL` | 600 | 日間兩次讀取之間的秒數 |
| `INTERVAL_NIGHT` | 900 | 夜間兩次讀取之間的秒數 |
| `DAY_HOURS` | `8-20` | 日間的時段，台灣時間，格式是「開始-結束」。`8-20` 表示 08:00 到 20:00 |
| `SSH_TARGET` | `llm@10.20.30.23` | 讀取紀錄的來源 |
| `SSH_KEY` | `~/.ssh/id_ed25519` | 登入來源用的金鑰 |
| `HARDWARE` | on | 設成 `off` 就不讀取硬體規格，畫面也不顯示硬體區塊 |
| `TEMPS` | on | 設成 `off` 就不讀取溫度，畫面也不顯示溫度區塊 |

### 更新間隔：日間 10 分鐘，夜間 15 分鐘

這是 2026-11-20 決定的設定，之前是固定 5 分鐘。例如要改成日間 5 分鐘、夜間 30 分鐘：`INTERVAL=300 INTERVAL_NIGHT=1800 bash deploy.sh`。兩個值設成一樣就是固定間隔。

日間定為 08:00 到 20:00，是因為到 2026-11-20 為止的 11,109 筆請求裡，77% 發生在這 12 個小時。

2026-11-19 量到的成本如下。

| 間隔 | 每天讀取次數 | 這台機器和 LLM server 之間每天的流量 |
|---|---|---|
| 60 秒 | 1,440 | 約 25.5 MB |
| 300 秒（之前的設定） | 288 | 約 5.1 MB，平均約 0.5 kbit/s |
| 600 秒 | 144 | 約 2.5 MB |
| **日間 600 秒、夜間 900 秒（目前的設定）** | **120** | **約 2.1 MB，平均約 0.2 kbit/s** |
| 900 秒 | 96 | 約 1.7 MB |
| 3,600 秒 | 24 | 約 0.4 MB |

- 每次讀取是一次約 0.4 秒的 SSH 連線，約 17.7 KB、約 60 個封包。這是驗收時兩次各自獨立量到的數字（17.5–17.8 KB），量測紀錄在 `acceptance/2026-11-19/obs/ops-b-round6/net-prod-collector.txt`。
- 沒有新請求的時候，一次讀取也是這個大小。所以這筆流量幾乎都是每次連線的固定成本。
- 紀錄本身的流量跟使用量有關，跟間隔無關。間隔拉長只省下每次連線的固定成本。
- 統計單位是天和週，所以 10 到 15 分鐘更新一次已經足夠。
- 也不建議拉得太長。LLM server 的容器如果在兩次讀取之間被重建，那段時間的紀錄會跟著消失，最多會少算一個間隔內的請求。以目前的設定，日間最多少算 10 分鐘，夜間最多少算 15 分鐘。間隔越長，"Last hour" 也越不即時。
- 畫面右上角會寫目前的間隔，例如 "Updates every 10 minutes (daytime)"，夜間是 "Updates every 15 minutes (night)"。頁面最下方寫著完整的規則。
- 交替的時間不會剛好在整點。收集程式在每次讀取之後才決定下一次要等多久，所以 20:00 之前的最後一次讀取之後還是等 10 分鐘，再下一次才開始等 15 分鐘。
- 開著的頁面在每次收集之後抓一次 `data.json`（約 6 KB），不會更頻繁。分頁在背景時不抓，回到前景時再補上。這段流量只到這台機器，不會到 LLM server。
- 過期警告和容器健康檢查的門檻都是「3 × 間隔 + 60 秒」，會跟著間隔一起變。以目前的設定，日間是 31 分鐘，夜間是 46 分鐘。

## 它占用什麼

- 容器：`usage-dashboard-collector`、`usage-dashboard-web`。
- 資料：Docker volume `usage-dashboard-data`（資料庫）和 `usage-dashboard-www`（網頁檔）。
- 連接埠：8090。
- 映像檔：`local/usage-dashboard:2.3`、`local/usage-dashboard-web:2.2`。2.0 版留著標籤 `pre-vllm-20261122`，2026-11-22 更新前的資料庫備份在 `run/usage.db.pre-vllm-20261122`。
- 資源上限：收集程式 0.5 顆 CPU、256 MB；網頁 0.25 顆 CPU、64 MB。
- 除了這個資料夾，它不會寫入這台機器的其他資料夾，也不會動到其他容器。`deploy.sh` 發現連接埠被占用時會停下來，不會搶。

備份資料庫：

    docker run --rm -v usage-dashboard-data:/data -v "$PWD":/out --entrypoint python3 local/usage-dashboard:2.3 \
      -c "import sqlite3; sqlite3.connect('/data/usage.db', timeout=30).backup(sqlite3.connect('/out/usage-backup.db'))"

收集程式在跑的時候也可以備份。請用上面的指令，不要直接複製 `usage.db`：最新的資料可能還在旁邊的 `usage.db-wal` 檔裡。

## 畫面上的警告

| 畫面顯示 | 意思 | 怎麼處理 |
|---|---|---|
| "Cannot get new data from 10.20.30.23" | 最近一次 SSH 讀取失敗。畫面上是上次成功時的數字，連線恢復後會自動補上。 | 看 `docker logs usage-dashboard-collector`，確認 LLM server 和網路正常。 |
| "This page has not been updated for N minutes. The collector may have stopped." | 收集程式日間超過 31 分鐘、夜間超過 46 分鐘沒有產生新的頁面。 | `docker ps` 看 `usage-dashboard-collector` 是否在跑，必要時 `bash deploy.sh`。 |
| 圖表上灰色的 "No records" 區塊 | 那段時間早於 LLM server 上現存的容器紀錄，查不到，不是 0 次。 | 不需要處理。 |

## 忙碌狀態區塊（Server load now）

2.2 版（2026-11-22）加的。卡片上方的一塊，只顯示 Qwen3.8-27B（:8000）。

| 狀態 | 條件（vLLM） |
| --- | --- |
| Idle | 沒有請求在處理，最近 10 秒也沒有回答過請求 |
| Active | 至少 1 個請求在處理，或最近 10 秒回答過請求 |
| Busy | 有請求在排隊，或占用的 context 記憶體達到 150K tokens |
| Offline | Qwen 的容器沒有在執行 |
| No current reading | 最近一次讀取太舊（超過 3 個間隔加 15 秒），多半是連不到 server |

- 來源是 vLLM 的 log。收集程式每 30 秒用 SSH 執行一次 `docker ps` 和 `docker logs --since 60s --tail 400 <Qwen 容器>`，只讀，不對模型送請求。結果寫到 `status.json`，網頁每 30 秒讀一次。
- vLLM 每 10 秒寫一行狀態（Running、Waiting、GPU KV cache usage）。兩行之間開始又結束的短請求看不到 Running，所以用那一行的 token 速度補判成 Active。
- 「使用中的 context」是 KV cache 使用比例乘上容量。容量是 vLLM 啟動時寫的 205,970 tokens。門檻是 150,000（和容量的 97% 兩者取小的），約等於容量的 72.8%。2026-11-22 16 時許依使用者指示從 200K 改成 150K。
- 畫面上的「Context memory」是 vLLM 為進行中的請求占住的記憶體，不是提示的長度。2026-11-22 的 10 分鐘測試量到：每個進行中的請求至少占約 15K tokens（3 個短請求 22.3%，8 個短請求 59.4%）。
- 同一次測試裡，當時的 200K 門檻沒有被觸發：4 個各 50,413 tokens 的請求同時送，vLLM 只同時處理 3 個，第 4 個排隊，占用最高 77.7%（約 160K）。所以實際上 Busy 都是由「有請求排隊」觸發。所以門檻改成 150K：3 個長提示把記憶體占到七成多時就顯示 Busy。
- 測試記錄和截圖：`docs/busy-test-20261122/`。
- 「Today by hour」是今天每小時 Active 和 Busy 的分鐘數，來自統計那一輪讀到的 log（日間每 10 分鐘更新）。每一行狀態算 10 秒。
- llama.cpp（`qwen38-prod`）時改看 slot：有 slot 在用是 Active，全部 slot 都在用是 Busy。這條路只有單元測試，沒有對實際的 llama.cpp 跑過。沒有每小時的圖。
- 狀態最多會慢約 40 秒：log 每 10 秒一行，加上 30 秒的讀取間隔。
- 每天多約 2,900 次 SSH 連線。要關掉：`STATUS_INTERVAL=0 bash deploy.sh`；改間隔：`STATUS_INTERVAL=60 bash deploy.sh`。
- 門檻可用收集程式的環境變數 `USAGE_BUSY_TOKENS` 改（`deploy.sh` 沒有傳這個變數，要改腳本）。

## 溫度區塊（LLM server temperature）

卡片下方的區塊顯示 GPU 0、GPU 1 和 CPU 的溫度。

- 每次讀取紀錄時讀一次（日間每 10 分鐘，夜間每 15 分鐘）。每一點是當下的讀數，兩次讀取之間的高峰看不到。
- 每一格顯示最近一次的讀數、最近 24 小時的最低和最高、最高出現的時間，以及 24 小時的折線。滑鼠移到折線上可以看每一點。
- 虛線是標示為偏高的門檻：GPU 85 °C，CPU 90 °C（`app/usage.py` 的 `TEMP_WARN`）。讀數到達門檻時，數字旁邊顯示 "High"。這是畫面上的標示，不會發通知。
- CPU 溫度來自 `k10temp` 感測器。有多個感測器時取最高的。
- 資料庫保留 8 天的讀數。
- 讀不到溫度時不影響請求統計，整個區塊不顯示。
- 用 `TEMPS=off bash deploy.sh` 部署時不執行溫度查詢，畫面上沒有這個區塊。

## 硬體規格區塊（LLM server hardware）

圖表下方的區塊列出 LLM server 的 GPU、VRAM、CPU、記憶體、儲存裝置和主機板。

- 資料每天從 LLM server 讀一次，存在這台機器的資料庫裡。區塊右上角寫著上次讀取的時間。
- 讀取失敗不影響請求的統計。畫面會繼續顯示上次讀到的內容，一小時後再試。收集紀錄裡會有一行 `hardware: read FAILED`。
- LLM server 沒有回報的項目不會顯示。完全讀不到時，整個區塊不顯示。
- VRAM 的種類（例如 GDDR6X）驅動程式不會回報，所以是依 GPU 型號查 `app/usage.py` 裡的 `VRAM_TYPE` 表，內容來自 NVIDIA 公布的規格。換了表裡沒有的 GPU 型號時，畫面只顯示容量，要顯示種類就在表裡加一行。
- GPU 的 "Core clock limit" 和 VRAM 的 "memory clock" 是驅動程式回報的上限值（`clocks.max`）。它們不是當下的運作速度，也不是 NVIDIA 標示的時脈。兩張卡的數值不同時，畫面會分別標出 GPU 0 和 GPU 1。
- VRAM 的資料傳輸率（例如 "21 Gbps per pin"）是把驅動程式回報的記憶體時脈乘以 2 算出來的。只有 GDDR6 和 GDDR6X 這樣算，其他種類只顯示時脈。
- Memory 的速度是目前實際運作的速度和模組標示的速度。
- Storage 的第二行是根檔案系統（`/`）的用量。檔案系統可用的容量比硬碟本身的容量小一點，這是正常的。
- 用 `HARDWARE=off bash deploy.sh` 部署時，收集程式在 LLM server 上只執行 `docker ps` 和 `docker logs`，畫面上沒有硬體區塊。要恢復就再執行一次 `bash deploy.sh`。
- 模擬環境顯示的是存檔的範例（`app/hw-sample.txt`），畫面上會標明 "Sample data for testing"。

## 安全

- SSH 金鑰只以唯讀方式掛進收集程式的容器，不會被複製到映像檔、資料庫、網頁或紀錄裡。
- 這個資料夾裡沒有任何密碼或 API 金鑰。
- 網頁只提供讀取（GET），沒有登入，也沒有可以修改資料的介面。同一個區域網路裡的人都能打開。
- 目前使用的金鑰可以用 `llm` 帳號登入 LLM server 執行任何指令。如果想收緊，可以在 LLM server 上另外放一把只能執行 `docker ps`、`docker logs` 和上面那段硬體查詢的專用金鑰。這需要改 LLM server 上的 `authorized_keys`，所以沒有自動做。
- 2026-11-20 的決定：網頁維持對區域網路開放、不用登入；硬體區塊維持開啟；SSH 金鑰維持現狀，等 LLM server 上的後續工作完成後再考慮專用金鑰。

## 測試

- 單元測試（不需要網路）：
  `docker run --rm --network none --read-only --tmpfs /tmp --entrypoint python3 local/usage-dashboard:2.3 /app/test_usage.py -v`
- 模擬環境：`bash sim/up.sh` 在這台機器啟動三個假服務，`bash deploy.sh --staging` 啟動一份只讀假服務的儀表板（`http://127.0.0.1:8091/`）。`python3 sim/loadgen.py` 送出模擬流量並記下每一筆，`python3 tools/reconcile.py` 核對儀表板的數字和送出的數量是否完全一致。測完用 `bash remove.sh --staging` 和 `bash sim/down.sh` 移除。
- 模擬環境的收集程式會掛載這台機器的 Docker socket，權限等同 root，只能在測試時短暫使用。正式的收集程式不掛載。
- 2026-11-19 的驗收紀錄在 `acceptance/2026-11-19/`。
- 2026-11-20 改成日夜不同間隔的紀錄在 `acceptance/2026-11-20-interval/`。

## 檔案

| 路徑 | 內容 |
|---|---|
| `app/usage.py` | 收集和統計 |
| `app/dashboard.html` | 網頁 |
| `app/test_usage.py` | 單元測試 |
| `app/hw-sample.txt` | 硬體查詢的一份真實回應（不含序號），給單元測試和模擬環境用 |
| `web/nginx.conf` | 網頁伺服器設定 |
| `deploy.sh`、`remove.sh` | 啟動和移除 |
| `sim/` | 模擬服務和流量產生器（只在測試時用） |
| `tools/` | 核對、截圖和測試用的工具 |


## 伺服器資源區塊（Server now，2.3 版，2026-11-23）

「Server now」區塊（在 Requests 下方，使用者 2026-11-23 指定）顯示 10.20.30.23 的 CPU、GPU、記憶體、SSD，和原本的引擎負載放在同一個區塊。

- **讀取方式**：掛在原本每 30 秒一次的輕量讀取上（同一條 SSH、同一次往返）。指令全部唯讀：`/proc/stat`、`/proc/meminfo`、`/proc/loadavg`、`/proc/diskstats`、`/proc/uptime`、`df /`、`nvidia-smi --query-gpu=…`、CPU 溫度感測檔。不對模型送任何請求。
- **CPU 與 SSD 忙碌程度**：是「上一次讀取到這一次」之間的平均（約 30 秒），第一次讀取沒有數字。
- **CPU threads**：每個邏輯 CPU 一格；50% 以上算「in use」，90% 以上用橘色。
- **GPU**：使用率是讀取當下的瞬間值；另外顯示 VRAM、溫度、功耗。
- **Memory**：總量減掉 Linux 回報的 available，檔案快取不算已用。
- **SSD**：根檔案系統的空間，加上磁碟忙碌時間比例與讀寫速度。
- **趨勢線**：1 小時（每 30 秒一點）或 24 小時（每 5 分鐘平均一點），按鈕切換，也可用 `?range=h24`。
- **儲存**：歷史放在資料 volume 裡獨立的 `resources.db`，保留 7 天；不動 `usage.db`。
- **關閉**：`RESOURCES=off bash deploy.sh`，頁面只剩引擎負載。
- **版面**：Requests（Daily/Weekly）→ Server now → 可收合的 Temperature history、Server hardware、Table、說明。
- 單元測試 38 個：`docker run --rm --network none --read-only --tmpfs /tmp --entrypoint python3 local/usage-dashboard:2.3 /app/test_usage.py -v`
- 修改前的備份：`*.bak-20261123-res`。

## 硬體區塊自動重讀（2026-11-23）

- 硬體資訊不是寫死的：由 `HW_SCRIPT` 從伺服器唯讀讀取，原本每天只讀一次。
- 現在 30 秒的即時讀取會記下伺服器的開機時間、記憶體總量、GPU 數、CPU 執行緒數和磁碟大小。任何一項和上次硬體讀取時不同（開機時間差超過 120 秒算重開機），統計迴圈立刻跑一次並重讀硬體，約 1 分鐘內頁面更新。
- 讀取失敗時維持上一次的內容，最多 1 小時後再試，不會每次都重試。
- `RESOURCES=off` 或關閉即時讀取時沒有這個偵測，只剩每天一次；手動重讀：`docker exec usage-dashboard-collector python3 /app/usage.py --hardware`。
- 備份：`app/*.bak-20261123-hwauto`。

## 2.4 版（2026-12-05）：依映像分辨引擎

2026-12-05 起 :8000 改跑 Qwen4 35B-A3B（llama.cpp），容器沿用 `qwen38-vllm-034` 這個名字，原本的 27B（vLLM）改名 `qwen38-vllm-034-27b` 停用保留。只看名字已經分不出引擎，所以 2.4 版：

- `docker ps` 多讀一欄映像名稱（一樣是唯讀），存在 `sources.image`。
- 名字是 `qwen38-vllm*` 或 `qwen4*`、映像含 `llama.cpp` 的容器，用 llama.cpp 的方式計數，引擎名稱是 `Qwen4 llama.cpp`；其他 `qwen38-vllm*` 仍是 `vLLM`，`qwen38-prod*` 仍是 `llama.cpp`。
- 某個容器之前用錯方式讀過（例如 2.3 版把 Qwen4 容器當 vLLM 讀），知道映像後會從頭重讀一次。每筆事件有自己的鍵，不會重複計數。
- 15:30–15:37 第一個 Qwen4 容器已刪除（重建時），那幾分鐘的請求沒有計入。
- 「今天各小時忙碌秒數」仍只有 vLLM 有；llama.cpp 的即時負載（Idle/Active/Busy、使用中名額）照常顯示。
- 退回 2.3：`~/usage-dashboard.bak-20261205-qwen4/` 是改之前的整個資料夾，裡面有 `usage-backup.db`；2.3 映像仍在。
- 單元測試 42 個：`docker run --rm --network none --read-only --tmpfs /tmp --entrypoint python3 local/usage-dashboard:2.4 /app/test_usage.py -v`
