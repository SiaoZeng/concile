<div align="center">

# Concile

**獨立多模型 AI 群組協作聊天室與共識工作區**  
支援 **Google Antigravity**、**ChatGPT / Codex Desktop**、**Claude Desktop** 與 **Hermes Desktop / CLI**

[![版本](https://img.shields.io/badge/版本-1.4.2-1A73E8)](#)
[![授權: MIT](https://img.shields.io/badge/授權-MIT-blue.svg)](LICENSE)
[![Python](https://img.shields.io/badge/Python-3.9%2B%20純標準函式庫-3776AB)](#)
[![協定](https://img.shields.io/badge/MCP%20Apps-SEP--1865-00A86B)](#)
[![UI 封裝](https://img.shields.io/badge/UI%20單檔-475.6%20KiB%20CSP%20安全-orange)](docs/ARCHITECTURE.md#8-frontend-uisrc--26-acyclic-typescript-modules)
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

### 如何選擇對話模式？

| 模式 | 送出訊息後會發生什麼事？ |
|---|---|
| **群組對話**（預設） | 已啟用的代理依序回答。訊息開頭的完整 `@名稱` 可指定收件者。代理在回覆開頭指定一位同伴時，該同伴會接續回答。即使選了 ∞，佇列清空後對話也會結束。 |
| **手動** | 選定的代理只回答一輪。 |
| **自動：至完成** | 系統會依進度要求接續回覆。即使選了 ∞，遇到待決事項、未完成的工作或進度停滯時仍可能暫停。 |

可在模式旁選擇下次執行的輪數上限 ∞（新聊天室預設值）、3、6、12、30、60 或 120。群組對話也可選 1。聊天室會保留模式與上限，所有視窗共用這兩項設定。每次呼叫模型都可能產生費用。按「停止」即可結束接續回覆。

有待辦事項時，工作清單會出現在頁首。清單空白時，可從供應商設定開啟。開啟清單或外部工作完成都不會自動開始下一輪。詳見[群組對話與接續方式](docs/GROUP-CHAT.md)。

### 功能

- **單層防遞迴與精簡 MCP 模式（Lean / Full MCPs）：** `concile` MCP 僅存在於宿主層（`CONCILE_CHILD_SEAT=1` 阻止子席次遞迴啟動 Concile 伺服器），聊天室預設啟用 `Lean MCPs`（可一鍵切換為 `Full MCPs`），並內建聊天室一鍵 Effort 切換與 `/compact` 上下文使用率徽章。
- **跨宿主即時同步：** 所有桌面宿主共用一份本機 SQLite WAL 資料庫（`~/.concile/concile.db`，首次啟動時自動建立全新空白資料庫），並透過單一擁有者、使用者私有的 Worker（`~/.concile/run/worker.sock`，權限 `0700`/`0600`）連線。
- **零外部 Python 執行期相依套件：** 後端完全以 **Python 3.9+ 標準函式庫** 運作，並內附預先編譯完成的單檔零連線 UI（`ui/dist/concile.html`，`510.8 KiB`，完全符合 `default-src 'none'` CSP）。
- **對話脈絡管理**支援長對話自動壓縮。Codex 預設採用[混合式壓縮](docs/compaction-strategies.md)。Concile 會在傳送待處理訊息前確認對話串狀態，並追蹤執行中的原生目標。
- 自動駕駛等候工作完成時，可開啟**工作清單**查看聊天室中的工作、請求和待決事項。開啟清單不會呼叫模型。到期時間只用於提醒。請先確認兩筆紀錄屬於同一次外部執行，再連結重複的追蹤紀錄。
- 清單會依特定服務的參照或相同的主機與路徑標示可能重複的工作。狀態未變時，可用「新增佐證」更新上次紀錄。工作未設定期限或已到期時，可確認由符合唯讀限制的席位檢查一次。
- 席位可提交技術佐證，工作由你驗收。「僅驗收」只儲存結果，不會呼叫模型。暫停的聊天只剩最後一項待驗收工作時，選擇「驗收並繼續」即可在確認前查看參與席位和模型費用提醒。
- 「繼續團隊工作」會在確認後由原本的參與者重新啟動自動執行，繼續可獨立進行的步驟。外部工作可以繼續，待驗收的項目仍需人工確認。
- 驗收時會保留原始查核證據。經確認的收件者會收到遮蔽機密後的完整工作紀錄。開始前請核對實際權限、可能費用及回合上限。已送達的草稿會連同收件編號移至歷程。
- 「詢問進度」會請負責的席位回報一輪。確認前請先查看目前的聊天室權限和可能費用。自動執行仍會暫停。指定收件人的結果也能送到已完成工作的席位，單純確認收件就會結束該次往返。
- **模型上下文** — 可依執行個體與模型設定向 Codex 要求的視窗大小、Antigravity ACP 本機預算及[自動壓縮門檻](docs/compaction-strategies.md)。上下文指標顯示供應商上次回報的視窗大小。
- 互動式 ACP 自動駕駛回合若五分鐘沒有進展就會顯示提示，十五分鐘後暫停。工具執行中或等待核准時不受此限制。設定 `CONCILE_IDLE_TIMEOUT=0` 可允許長時間沒有輸出。
- 若席位明確要求討論或將工作交給另一輪仍在執行的席位，自動駕駛會在支援時嘗試即時引導。等候 15 分鐘後，系統會提示延遲，或在輪數上限內讓提問的席位先獨立執行一個步驟。原本的回合會繼續執行。設定 `CONCILE_AUTOPILOT_DISCUSS_WAIT_S=0` 可停用這項期限。
- **內建即時多語系切換（`EN` / `DE` / `zh-TW`）：** 可在標頭列即時切換（`🌐 EN` / `🌐 繁中` / `🌐 DE`），或透過網址參數 `?lang=zh-TW`、Hermes 指令 `/concile lang zh-TW` 與環境變數 `CONCILE_LANG=zh-TW` 設定。

---

**開發中** · 切換聊天室時，系統會保留草稿與已選取的附件，直到關閉介面。若最後一次交接因用量限制而暫停，可稍後繼續。 [更新紀錄](CHANGELOG.md#unreleased)

## 1.3.0 新功能

- **全文搜尋：** 按 `Ctrl+K`（macOS 為 `Cmd+K`）或 ⌕ 按鈕，即可搜尋目前聊天室或所有聊天室，並標示命中片段；子字串比對也能找到德文複合字內的單字與中文內容。
- **聊天室匯出與匯入：** 可從聊天室選單將對話匯出為 JSON 文件（分段傳輸，因此即使主機將工具結果限制在 1 MiB，也能匯出最大 8 MiB 的聊天室；機密資訊會遮蔽）；可從側邊欄（⇪）匯入為新的**隔離**聊天室：所有席次皆為 `read-only`、Autopilot 關閉、不綁定工作區（由你自行選擇）、使用 Lean MCP 設定檔。
- **通知與無障礙：** 回合結束或席次等待你回應時，會以應用程式內通知（Toast 與螢幕閱讀器）提示，並可透過標頭列的鈴鐺（🔔）啟用瀏覽器通知；提供地標區域、即時播報區域，以及可用鍵盤操作的選單、分頁與對話框。
- **費用儀表板與差異檢視器：** 標頭列的 ¤ 按鈕會依席次與 Provider 實例顯示回覆數、Token 數與回報的費用；Worktree 補丁預覽可逐檔顯示差異（行內或並排），大型檔案必須先展開檢視才能 **Apply**。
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

- **Antigravity (`agy` CLI)：** Gemini 4 / Claude 模型、`read-only`（Stream-JSON 沙箱規則與 ACP 即時授權機制不同）、`turbo` 第一輪常駐 `stream-json` 預熱池、`--effort`、原生 `/goal` 啟動（無 stdio 核准橋接時 `workspace-edit` 維持封鎖）。
- **ChatGPT / Codex (`codex app-server`)：** GPT-5.x / 6.x、推理強度、完整原生 `/goal` 生命週期（配額達上限時乾淨轉為 `usage_limited` 並釋放租約）、`/compact`、`/review`、`/fork`、`/grill-me`、即時 `/steer`、附件傳送與 Lean / Full MCP 路由（`full-access`）。
- **Claude Code (`claude` CLI)：** Opus / Sonnet / Haiku、**經實測驗證之 `read-only`**（`--restricted --strict-mcp-config`）、**雙向核准橋接 `workspace-edit`**、`full-access`、原生 `/goal`、`--max-budget-usd`、`--fork-session`。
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
  - 檢視與設定：`/plan`、`/grill-me`、`/boost`、`/diff`、`/context`、`/usage`、`/tasks`、`/add-dir`、`/worktree`、`/model`、`/effort`、`/mode`、`/skills`、`/agents`、`/mcp`、`/hooks`
  - 結構化工作流：`/teamwork`、`/swarm`、`/research`、`/brainstorm`、`/learn`、`/alien-science`
- **每席次獨立 Git Worktree 隔離：** 多個可寫入席次可在相同 `base_commit` 上各自於獨立 detached Git Worktree 平行開發，並透過 SHA-256 驗證的 `preview_patch` → `apply_patch` 防漂移合併與乾淨清理。
- **雙向核准、跨聊天室復原與 Verifier 工作流：** 所有 `pending_interactions`（`approval`、`user_input`、`reconcile_confirm`、`rewind_confirm`、`handover_confirm`）皆綁定聊天室、席次與政策雜湊，共用工作區的跨聊天室 `workspace_recovery_interactions` 復原橫幅可直接就地處理，並具對稱式單席次／平行工作區鎖保護與逾時自動 Fail-Closed。
- **附件與持久化排程器：** 單檔上限 `10 MiB` 的訊息附件，以及具備日誌紀錄、預算與衝突檢查的單次／Cron 排程引擎。

---

## 效能閘門

| 指標項目（1.3.0 基準測試基線） | 數值 |
|---|---:|
| 單檔 UI 封裝大小（`ui/dist/concile.html`） | **`475.6 KiB`**（預算 `512 KiB`） |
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
