<div align="center">

<img src="concile/logo.svg" width="76" height="76" alt="" />

# Concile

**獨立多模型 AI 群組協作聊天室與共識工作區**  
支援 **Google Antigravity**、**ChatGPT / Codex Desktop**、**Claude Desktop** 與 **Hermes Desktop / CLI**

[![版本](https://img.shields.io/badge/版本-1.7.0-1A73E8)](#)
[![授權: MIT](https://img.shields.io/badge/授權-MIT-blue.svg)](LICENSE)
[![Python](https://img.shields.io/badge/Python-3.9%2B%20純標準函式庫-3776AB)](#)
[![協定](https://img.shields.io/badge/MCP%20Apps-SEP--1865-00A86B)](#)
[![UI 封裝](https://img.shields.io/badge/UI%20單檔-518.9%20KiB%20CSP%20安全-orange)](docs/ARCHITECTURE.md#8-frontend-uisrc)
[![CI](https://github.com/SiaoZeng/concile/actions/workflows/ci.yml/badge.svg?branch=main)](https://github.com/SiaoZeng/concile/actions/workflows/ci.yml)

<p>
  <a href="README.md">English</a> ·
  <a href="README.de.md">Deutsch</a> ·
  <strong>🌐 繁體中文（台灣）</strong>
</p>

</div>

---

## 專案簡介

**Concile** 讓你能在同一個同步群組對話視窗中，同時操作 **Antigravity**、**ChatGPT / Codex**、**Claude Code**、**Pi Coding Agent**、**OpenCode (ACP)**、**Antigravity / Hermes ACP**、**Hermes Agent**、你自己的 **ACP Agent** 與 **OpenAI 相容 HTTP 端點**（本機或遠端），共同針對本機專案工作區協作與達成共識。

![霧面風格的群組對話範例，右側顯示活動面板](docs/images/room-matte.png)

**[在桌面版開啟 Concile](docs/desktop-entrypoints.md)**。支援的應用程式可從側邊欄或對話中的分頁開啟。使用 Claude Desktop 時，請 Claude 在對話旁開啟 Concile。直接開啟時若未指定專案，系統會從所有專案選取最近更新且未封存的聊天室。傳送前請確認頂端顯示的專案資料夾。

點選本機 `file://` 連結可查看完整路徑，再選擇**複製**或**開啟**。拖曳滑鼠即可選取文字。**開啟**會在執行 Concile 的 Mac 上，使用 Safari（HTML）、QuickTime Player（影片）、文字編輯（文字或 Markdown）或預覽程式（PDF 或圖片）開啟已儲存訊息中指向專案資料夾內的檔案。請只開啟你信任的 HTML 檔案。

### 如何選擇對話模式？

| 模式 | 送出訊息後會發生什麼事？ |
|---|---|
| **自動：至完成**（預設） | 代理無須標註 `@` 就能繼續處理自己的任務，也能請其他代理回覆。所有代理完成且交接完畢時，本次執行結束。若需要你做決定或進度停滯，系統可能暫停。 |
| **群組對話** | 已啟用的代理可平行或依序回答。訊息開頭的完整 `@名稱` 可指定收件者。代理在回覆開頭指定一位同伴時，該同伴會接續回答。即使選了 ∞，佇列清空後對話也會結束。 |
| **手動** | 選定的代理只回答一輪。 |

各項任務彼此獨立時，可在代理設定中選擇「平行」。選取的代理會從同一個問題開始。群組對話中，指定其他代理的請求會在本輪結束後交付，可能產生額外費用。若需要參考先前的回覆或編輯相同檔案，請選擇「依序執行」。共用資料夾中的平行編輯並未隔離。

**即時交接。** 在「自動：至完成」模式下，若至少兩位代理平行開始對話，代理可在回覆途中單獨寫一行 `[CONCILE_STATUS status=handoff to=@astra reason="檢查遷移程式"]`。請使用已啟用代理的確切名稱。閒置的代理可立即開始，忙碌的代理會在下一輪一起收到待處理的請求。供應商確認接收上下文後，聊天室會顯示送達通知。代理可能尚未回覆。額外呼叫可能產生費用，也會計入輪數上限。重複標記與立即回傳會被抑制；按「停止」可乾淨結束尚未送達的即時交接。

群組對話會依各聊天室收到訊息的順序排隊。當前這一輪結束後，下一則新訊息會優先於後續的自動交接。直接指定代理時，輸入區會顯示訊息是否會作為補充說明，交給等待中或執行中的代理。

可在模式旁選擇下次執行的輪數上限 ∞（新聊天室預設值）、3、6、12、30、60 或 120。群組對話也可選 1。聊天室會保留模式與上限，所有視窗共用這兩項設定。每次呼叫模型都可能產生費用。按「停止」即可結束接續回覆。

既有聊天室會保留原本的設定。送出前請檢查模式與存取權限。自動接續的回合也會使用各代理的權限。詳見[對話流程與接續方式](docs/GROUP-CHAT.md)。

自動執行暫停時，選擇**回覆**即可編輯草稿並確認收件人。按下**傳送**才會開始下一次執行。即使代理已完成自己的部分，仍可將問題轉交給其他代理。

### 功能

- 在語言選單旁選擇 **系統**、**淺色** 或 **深色**。系統會優先採用主機的外觀設定，否則依照作業系統設定。瀏覽器允許時會在本機儲存偏好設定。
- 在 **供應商 → 聊天室設定 → 聊天室風格** 選擇 **霧面**（預設）或 **金屬**。使用同一個 Concile 資料庫的用戶端會共用各聊天室的風格。淺色和深色模式可獨立設定。
- 在聊天與並排檢視之間切換時，草稿會保留。**活動** 顯示等待中的席位、已回報的上下文用量與已確認的權限。**供應商** 可管理席位、執行個體及聊天室設定。展開席位即可編輯。新增的席位預設停用，請先確認模型與權限再啟用。
- 使用 **@** 選取收件人。傳送按鈕會依照傳送方式更新。可在對話上方選擇模式與回合上限，並在各則回覆旁個別引導或停止該席位。
- **單層防遞迴與精簡 MCP 模式（Lean / Full MCPs）：** `concile` MCP 僅存在於宿主層（`CONCILE_CHILD_SEAT=1` 阻止子席次遞迴啟動 Concile 伺服器），聊天室預設啟用 `Lean MCPs`（可一鍵切換為 `Full MCPs`），並內建聊天室一鍵 Effort 切換與 `/compact` 上下文使用率徽章。
- **跨宿主即時同步：** 所有桌面宿主共用一份本機 SQLite WAL 資料庫（`~/.concile/concile.db`，首次啟動時自動建立全新空白資料庫），並透過單一擁有者、使用者私有的 Worker（`~/.concile/run/worker.sock`，權限 `0700`/`0600`）連線。
- **零外部 Python 執行期相依套件：** 後端完全以 **Python 3.9+ 標準函式庫** 運作，並內附預先編譯完成的單檔零連線 UI（`ui/dist/concile.html`，完全符合 `default-src 'none'` CSP）。
- **對話脈絡管理**支援長對話自動壓縮。Codex 預設採用[混合式壓縮](docs/compaction-strategies.md)。Concile 會在傳送待處理訊息前確認對話串狀態，並追蹤執行中的原生目標。
- 原聊天室的供應商設定會保留舊版的**工作封存紀錄**，僅供查閱，不會使對話暫停。外部程序完成後，已結束的對話不會自動重新開始。
- **模型上下文** — 可依執行個體與模型設定向 Codex 要求的視窗大小、Antigravity ACP 本機預算及[自動壓縮門檻](docs/compaction-strategies.md)。同時指定模型與視窗大小時，Concile 會在傳送前向目前的 Codex 伺服器確認模型 ID。上下文指標顯示供應商上次回報的視窗大小。
- 互動式 ACP 自動駕駛回合若五分鐘沒有進展就會顯示提示，十五分鐘後暫停。工具執行中或等待核准時不受此限制。設定 `CONCILE_IDLE_TIMEOUT=0` 可允許長時間沒有輸出。
- 若席位明確要求討論或將工作交給另一輪仍在執行的席位，自動駕駛會在支援時嘗試即時引導。等候 15 分鐘後，系統會提示延遲，或在輪數上限內讓提問的席位先獨立執行一個步驟。原本的回合會繼續執行。設定 `CONCILE_AUTOPILOT_DISCUSS_WAIT_S=0` 可停用這項期限。
- **內建即時多語系切換（`EN` / `DE` / `zh-TW`）：** 可在標頭列即時切換（`EN` / `繁中` / `DE`），或透過網址參數 `?lang=zh-TW`、Hermes 指令 `/concile lang zh-TW` 與環境變數 `CONCILE_LANG=zh-TW` 設定。

---

## 1.7.0 新功能

- **協作：** 代理程式可在輸出回覆的同時，將工作交接給其他代理程式。即時交接不再有工作階段上限，新聊天室預設不限輪數。你仍可隨時按「停止」結束執行。現有聊天室會保留已儲存的上限。
- **Worktree 存取權限：** 席位會保留你選擇的存取權限。Worktree 只會區隔檔案，並不是沙箱。[安全性](SECURITY.md)
- **更簡潔的聊天畫面：** 出現新訊息後，舊的進度提示會自動隱藏。請求、錯誤與提問仍會顯示。
- **團隊範本：** 可從聊天室選單匯出席位與設定，不含對話紀錄和本機路徑。

Antigravity 現在需要 CLI 1.5.28 以上版本。[所有變更](CHANGELOG.md#170--2027-01-03)

## 1.6.0 新功能

**霧面**採用酒紅與金色的純色設計。**金屬**加入光澤、金色漸層與幾何裝飾。[查看聊天室設定中的金屬風格](docs/images/room-metal.png)。切換桌面應用程式時，聊天室會保留原有風格。系統、淺色與深色模式則由各用戶端自行設定。

在**供應商**中檢視席位和存取權限。供應商原廠圖示可離線使用。側邊欄、應用程式與外掛程式共用相同的 Concile 標誌。[更新現有安裝](docs/INSTALLATION.md#updating-the-desktop-plugins)或[檢查 CLI 相容性](docs/PROVIDERS_AND_SLASH.md#cli-compatibility-checks)。

## 搜尋、匯出與其他工具

- **全文搜尋：** 按 `Ctrl+K`（macOS 為 `Cmd+K`）或 ⌕ 按鈕，即可搜尋目前聊天室或所有聊天室，並標示命中片段；子字串比對也能找到德文複合字內的單字與中文內容。
- **聊天室匯出與匯入：** 可從聊天室選單將對話匯出為 JSON 文件（分段傳輸，因此即使主機將工具結果限制在 1 MiB，也能匯出最大 8 MiB 的聊天室；機密資訊會遮蔽）；可從側邊欄（⇪）匯入為新的**隔離**聊天室：所有席次皆為 `read-only`、Autopilot 關閉、不綁定工作區（由你自行選擇）、使用 Lean MCP 設定檔。
- **通知與無障礙：** 回合結束或席次等待你回應時，會以應用程式內通知（Toast 與螢幕閱讀器）提示，並可透過標頭列的鈴鐺（🔔）啟用瀏覽器通知；提供地標區域、即時播報區域，以及可用鍵盤操作的選單、分頁與對話框。
- **費用儀表板與差異檢視器：** 標頭列的圖表按鈕會依席次與 Provider 實例顯示回覆數、Token 數與回報的費用；Worktree 補丁預覽可逐檔顯示差異（行內或並排），大型檔案必須先展開檢視才能 **Apply**。
- **Provider 實例：** 每種驅動程式可建立多個實例（例如兩個設定不同的 Pi 席次）、**自訂 ACP Agent**（自訂指令與參數），以及適用於 llama.cpp、MLX、Ollama、vLLM 或託管 `/v1` API 的 **OpenAI 相容 HTTP 驅動程式**（唯讀席次）。機密資訊僅以參照形式儲存（`env:NAME`、`keychain:SERVICE:ACCOUNT`）；可能注入程式碼的環境變數（例如 `LD_PRELOAD`、`DYLD_*`、`NODE_OPTIONS`、`GIT_CONFIG_*`）一律拒絕。
- **重試與用量上限：** 失敗的 Provider 回合會依實例的重試策略重試（`openai_http`：3 次並遵循 `Retry-After`；CLI 驅動程式：預設關閉）；Provider 回報用量上限時，Autopilot 會停止，並在已知時標示重置時間。
- **資料庫維護：** 版本化結構描述遷移（遷移前自動備份）、`--backup`、`--maintenance [--vacuum]`，以及選用的 `--maintenance --reredact-events`，可將目前的機密遮蔽規則套用到較舊的已儲存訊息。
- **版本標示：** 側邊欄會顯示目前執行的 Concile 版本。

完整變更： **[CHANGELOG.md](CHANGELOG.md)**。

---

## 快速安裝指南

本專案**不包含任何預設 SQLite 資料**，也**不需要安裝任何 Python 第三方套件**；UI 單檔（`ui/dist/concile.html`）已預先編譯完成，開箱即可安裝。

### 1. 下載專案並執行安裝腳本（支援重複更新）

```bash
git clone https://github.com/SiaoZeng/concile.git concile
cd concile
chmod +x scripts/install.sh

# 一次為四個支援的宿主平台安裝（Antigravity、Codex、Claude Desktop、Hermes）
./scripts/install.sh --all --no-build
```

若只需安裝特定宿主平台：

```bash
./scripts/install.sh --antigravity --no-build   # Google Antigravity Desktop
./scripts/install.sh --codex --no-build         # ChatGPT / Codex Desktop（同步更新 ~/.codex/config.toml）
./scripts/install.sh --claude --no-build        # Claude Desktop（SEP-1865 MCP App）
./scripts/install.sh --hermes --no-build        # Hermes Desktop & CLI（/concile 與 concile_open）
```

> **提示：** 只有在修改 `ui/src/` 原始碼並執行過 `npm --prefix ui install` 時，才需要省略 `--no-build` 重新編譯 UI。  
> 手動 MCP JSON 設定、自訂 `CONCILE_DATA_DIR`、安全升級／回滾流程與疑難排解，請參閱 **[docs/INSTALLATION.md](docs/INSTALLATION.md)**。

### 2. 選用：手動啟動 Worker 與本機認證 Web 介面

```bash
# 啟動核心 Worker 與本機迴路（127.0.0.1）認證 HTTP 橋接
/usr/bin/python3 concile_server.py --worker --http --host 127.0.0.1 --port 8787 --data-dir ~/.concile

# 檢查 Worker 執行狀態，或於升級前安全排空（Drain）
/usr/bin/python3 concile_server.py --status --data-dir ~/.concile
/usr/bin/python3 concile_server.py --drain --data-dir ~/.concile

# 經驗證的備份（Worker 執行中亦可）；維護作業需先停止 Worker
/usr/bin/python3 concile_server.py --backup --data-dir ~/.concile
/usr/bin/python3 concile_server.py --maintenance --reredact-events --data-dir ~/.concile
```

備份、還原、維護與重新遮蔽說明： [docs/INSTALLATION.md](docs/INSTALLATION.md#8-database-upgrades--backups)。

關於 `CONCILE_CODEX_MCP_ALLOWLIST`、`Lean / Full MCPs` 與各聊天室 `Parallel / Serial` 執行模式設定，請參閱 [docs/INSTALLATION.md](docs/INSTALLATION.md#5-runtime-tuning-lean-mcp-diet--parallel-mode)。

---

## 支援的 Provider 與權限控管

新聊天室預設使用 **`Turbo / Full-Access`**。既有聊天室會保留已儲存的設定。切換供應商時會保留原本的權限等級。如果政策不允許該模式，席位會維持封鎖，直到你另行選擇支援的模式。提高權限須分開操作。

- **Antigravity (`agy` CLI)：** Gemini 4 / Gemini Helium / Claude 模型、`read-only`（Stream-JSON 沙箱規則與 ACP 即時授權機制不同）、`turbo` 第一輪常駐 `stream-json` 預熱池、`--effort`、原生 `/goal` 啟動（無 stdio 核准橋接時 `workspace-edit` 維持封鎖）。
- **ChatGPT / Codex (`codex app-server`)：** GPT-5.x / 6.x、推理強度、完整原生 `/goal` 生命週期（配額達上限時乾淨轉為 `usage_limited` 並釋放租約）、`/compact`、`/review`、`/fork`、`/grill-me`、即時 `/steer`、附件傳送與 Lean / Full MCP 路由（`full-access`）。
- **Claude Code (`claude` CLI)：** [自動選擇或固定模型版本，並顯示每則回覆的模型 ID](docs/PROVIDERS_AND_SLASH.md#claude-code-models)、**經實測驗證之 `read-only`**（`--restricted --strict-mcp-config`）、**雙向核准橋接 `workspace-edit`**、`full-access`、原生 `/goal`、`--max-budget-usd`、`--fork-session`。
- **Pi Coding Agent (`pi --mode rpc`)：** **經實測驗證之 `read-only`**（`--tools read,grep,find,ls --no-mcp --no-extensions`）、持久化 RPC 串流、原生即時 `/steer`、LRU+TTL 預熱池。
- **OpenCode / Antigravity / Hermes ACP (`* acp`)：** ACP v1 能力閘控、動態指令探索與一次性 `session/request_permission` 權限核准。
- **Hermes Agent (`hermes` CLI)：** 選用設定檔與 `--reasoning` 整合（`full-access`）。
- **自訂 ACP Agent（`acp` 實例，flavor `generic`）：** 任何支援 Agent Client Protocol v1、以你自訂指令啟動的 Agent（`full-access`）。
- **OpenAI 相容 HTTP 端點（`openai_http`）：** 將本機或遠端 `/v1` chat-completions 伺服器作為席次，串流顯示回答與思考過程；設計上即為唯讀（不提供工具），未加密的 `http` 僅限本機迴路，除非明確允許。

完整 Provider 權限對照表、Provider 實例、重試策略與 Slash 指令總覽： **[docs/PROVIDERS_AND_SLASH.md](docs/PROVIDERS_AND_SLASH.md)**。

---

## 核心功能

- **完整 Slash 指令家族：**
  - 長期目標：`/goal`、`/goal status|pause|resume|budget|clear`
  - 工作階段與歷史：`/fork`、`/rewind [seq] [chat|files]`、`/clear`、`/compact`、`/btw`
  - 控制與自動化：`/steer`、`/schedule list|once|cron|pause|resume|delete`、`/review`、`/discuss`、`/stop`
  - 在 ACP 回合進行中，可用 `@antigravity /steer <提示>` 即時引導。該回合結束後，請用一般的 `@antigravity` 訊息開始下一回合。其他席位仍在執行也不會延長該回合。
  - 檢視與設定：`/plan`、`/grill-me`、`/boost`、`/diff`、`/context`、`/usage`、`/tasks`、`/add-dir`、`/worktree`、`/model`、`/effort`、`/mode`、`/skills`、`/agents`、`/mcp`、`/hooks`
  - 結構化工作流：`/teamwork`、`/swarm`、`/research`、`/brainstorm`、`/learn`、`/alien-science`
- **每席次獨立 Git Worktree 隔離：** 多個可寫入席次可在相同 `base_commit` 上各自於獨立 detached Git Worktree 平行開發，並透過 SHA-256 驗證的 `preview_patch` → `apply_patch` 防漂移合併與乾淨清理。
- 按下**停止**後，若已確認 Antigravity 回合結束，請選擇**從檢查點繼續**，再於同一聊天室傳送一般訊息。[復原步驟與待傳提示](docs/PROVIDERS_AND_SLASH.md#recovering-after-stop)。
- **雙向核准、跨聊天室復原與 Verifier 工作流：** 所有 `pending_interactions`（`approval`、`user_input`、`reconcile_confirm`、`rewind_confirm`、`handover_confirm`）皆綁定聊天室、席次與政策雜湊，共用工作區的跨聊天室 `workspace_recovery_interactions` 復原橫幅可直接就地處理，並具對稱式單席次／平行工作區鎖保護與逾時自動 Fail-Closed。
- **附件與持久化排程器：** 單檔上限 `10 MiB` 的訊息附件，以及具備日誌紀錄、預算與衝突檢查的單次／Cron 排程引擎。

---

## 效能閘門

| 指標項目（1.3.0 基準測試基線） | 數值 |
|---|---:|
| 單檔 UI 封裝大小（`ui/dist/concile.html`） | **`518.9 KiB`**（預算 `520 KiB`） |
| 雙席次平行回合開銷（Mock Provider） | **`4.0 ms`** / `25` 次寫入交易 |
| 四席次平行回合開銷（Mock Provider） | **`7.8 ms`** / `46` 次寫入交易 |
| Autopilot，2 席次 × 2 輪 | **`10.0 ms`** / `52` 次寫入交易 |
| `concile_app_state` 無變更輪詢 | **`278 B`** |
| 閒置喚醒次數 | **`0`** |

於 Apple M5 Max、Python 3.9 環境量測；`tests/test_concile_bench.py` 在退步超過 10% 時即判定失敗（時間以交錯 A/B 執行比較）。閘門與模組總覽： [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md#9-performance-and-architecture-gates)；v1.0.0 基準測試歷史： [docs/RELEASE_v1.0.0.md](docs/RELEASE_v1.0.0.md)。

---

## 測試與開發

```bash
# 驗證 Python 3.9+ 語法與位元組碼相容性
/usr/bin/python3 -m compileall -q concile concile_server.py

npm --prefix ui ci
ui/node_modules/.bin/playwright install chromium

# 執行完整回歸測試套件（CI 驗證 Python 3.9 via uv、3.12 與 3.13）
uv run --python 3.9 --no-project --with pytest pytest -W error::pytest.PytestUnhandledThreadExceptionWarning tests/ -q

# 修改 ui/src/* 後重新建置單檔 UI（型別檢查 + 建置 + 大小預算）
npm --prefix ui run check

# 發佈版本：單一來源（concile/__init__.py）；會更新所有副本，--check 可回報不一致
uv run --python 3.9 --no-project python scripts/bump_version.py --check
```

---

## 文件導覽

| 文件 | 說明 |
|---|---|
| **[docs/GROUP-CHAT.md](docs/GROUP-CHAT.md)** | 群組對話、輪數上限、自動執行暫停與接續方式 |
| **[docs/INSTALLATION.md](docs/INSTALLATION.md)** | 系統需求、安裝腳本參數、手動 MCP 設定、Lean MCP 調校、HTTP 認證、升級回滾與疑難排解 |
| **[docs/PROVIDERS_AND_SLASH.md](docs/PROVIDERS_AND_SLASH.md)** | Provider 驅動程式與實例（自訂 ACP Agent、OpenAI 相容 HTTP）、機密參照、重試策略、實測權限矩陣、完整 Slash 指令、Worktree 隔離與工作流說明 |
| **[docs/ARCHITECTURE.md](docs/ARCHITECTURE.md)** | 套件總覽、請求生命週期、Autopilot 協調器、停止語意、持久化與遷移、安全模型、效能閘門 |
| **[docs/RELEASE_v1.0.0.md](docs/RELEASE_v1.0.0.md)** | v1.0.0 完整發佈、效能基準與 3 輪 Gemini 4 Neon 複審報告 |
| **[CHANGELOG.md](CHANGELOG.md)** | 版本異動紀錄與發佈重點 |
| **[CONTRIBUTING.md](CONTRIBUTING.md)** | 開發準則、無環 DAG 規範、建置與 PR 檢查清單 |
| **[SECURITY.md](SECURITY.md)** | 安全模型、CSP、本機迴路認證、Worktree 防護與漏洞回報方式 |

---

## 授權條款

本專案採用 **[MIT 授權條款](LICENSE)** 釋出。
