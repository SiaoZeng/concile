<div align="center">

# Concile v1.1.0

**獨立多模型 AI 群組協作聊天室與共識工作區**  
支援 **Google Antigravity**、**ChatGPT / Codex Desktop**、**Claude Desktop** 與 **Hermes Desktop / CLI**

[![版本](https://img.shields.io/badge/版本-1.1.0-1A73E8)](#)
[![授權: MIT](https://img.shields.io/badge/授權-MIT-blue.svg)](LICENSE)
[![Python](https://img.shields.io/badge/Python-3.9%2B%20純標準函式庫-3776AB)](#)
[![協定](https://img.shields.io/badge/MCP%20Apps-SEP--1865-00A86B)](#)
[![UI 封裝](https://img.shields.io/badge/UI%20單檔-399.0%20KiB%20CSP%20安全-orange)](docs/RELEASE_v1.0.0.md)
[![測試](https://img.shields.io/badge/測試-388%20項通過-brightgreen)](#測試與開發)

<p>
  <a href="README.md">English</a> ·
  <a href="README.de.md">Deutsch</a> ·
  <strong>🌐 繁體中文（台灣）</strong>
</p>

</div>

---

## 專案簡介

**Concile** 讓你能在同一個同步群組對話視窗中，同時操作 **Antigravity**、**ChatGPT / Codex**、**Claude Code**、**Pi Coding Agent**、**OpenCode (ACP)**、**Antigravity / Hermes ACP** 與 **Hermes Agent**，共同針對本機專案工作區協作與達成共識。

- **真正的平行多席次（Parallel Multi-Seat）共識協作：** 發送一次訊息或 Slash 指令，所有已啟用的席次**預設平行執行**（各聊天室可按需切換為 `Serial` 序列模式），共享完整上下文，支援 `@seat` 指定模型與 `/discuss` 同儕討論回合及分歧偵測。
- **單層防遞迴與精簡 MCP 模式（Lean / Full MCPs）：** `concile` MCP 僅存在於宿主層（`CONCILE_CHILD_SEAT=1` 阻止子席次遞迴啟動 Concile 伺服器），聊天室預設啟用 `Lean MCPs`（可一鍵切換為 `Full MCPs`），並內建聊天室一鍵 Effort 切換與 `/compact` 上下文使用率徽章。
- **跨宿主即時同步：** 所有桌面宿主共用一份本機 SQLite WAL 資料庫（`~/.concile/concile.db`，首次啟動時自動建立全新空白資料庫），並透過單一擁有者、使用者私有的 Worker（`~/.concile/run/worker.sock`，權限 `0700`/`0600`）連線。
- **零外部 Python 執行期相依套件：** 後端完全以 **Python 3.9+ 標準函式庫** 運作，並內附預先編譯完成的單檔零連線 UI（`ui/dist/concile.html`，`399.0 KiB`，完全符合 `default-src 'none'` CSP）。
- **Concile Autopilot 與原生 Auto-Compact：** 提供可選的自主共識／收斂迴圈（`concile/autopilot.py`）與長對話自動壓縮機制。
- **內建即時多語系切換（`EN` / `DE` / `zh-TW`）：** 可在標頭列即時切換（`🌐 EN` / `🌐 繁中` / `🌐 DE`），或透過網址參數 `?lang=zh-TW`、Hermes 指令 `/concile lang zh-TW` 與環境變數 `CONCILE_LANG=zh-TW` 設定。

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
```

關於 `CONCILE_CODEX_MCP_ALLOWLIST`、`Lean / Full MCPs` 與各聊天室 `Parallel / Serial` 執行模式設定，請參閱 [docs/INSTALLATION.md](docs/INSTALLATION.md#5-runtime-tuning-lean-mcp-diet--parallel-mode)。

---

## 支援的 Provider 與權限控管

Concile 採用 **Fail-Closed（預設封閉）** 權限模型：全新建立的聊天室預設即為開箱可用的 **`Turbo / Full-Access`**（既有聊天室保留原有設定）；切換至 `read-only` 或 `workspace-edit` 時，無法強制保證工具邊界的 Provider 將主動封鎖啟動，並提供**一鍵切換按鈕**與**切換 Provider 自動修正**。

- **Antigravity (`agy` CLI)：** Gemini 4 / Claude 模型、**經實測驗證之 `read-only`**（`--sandbox --settings` 拒絕規則）、`turbo` 第一輪常駐 `stream-json` 預熱池、`--effort`、原生 `/goal` 啟動（無 stdio 核准橋接時 `workspace-edit` 維持封鎖）。
- **ChatGPT / Codex (`codex app-server`)：** GPT-5.x / 6.x、推理強度、完整原生 `/goal` 生命週期（配額達上限時乾淨轉為 `usage_limited` 並釋放租約）、`/compact`、`/review`、`/fork`、`/grill-me`、即時 `/steer`、附件傳送與 Lean / Full MCP 路由（`full-access`）。
- **Claude Code (`claude` CLI)：** Opus / Sonnet / Haiku、**經實測驗證之 `read-only`**（`--restricted --strict-mcp-config`）、**雙向核准橋接 `workspace-edit`**、`full-access`、原生 `/goal`、`--max-budget-usd`、`--fork-session`。
- **Pi Coding Agent (`pi --mode rpc`)：** **經實測驗證之 `read-only`**（`--tools read,grep,find,ls --no-mcp --no-extensions`）、持久化 RPC 串流、原生即時 `/steer`、LRU+TTL 預熱池。
- **OpenCode / Antigravity / Hermes ACP (`* acp`)：** ACP v1 能力閘控、動態指令探索與一次性 `session/request_permission` 權限核准。
- **Hermes Agent (`hermes` CLI)：** 選用設定檔與 `--reasoning` 整合（`full-access`）。

完整 8 種 Provider 權限對照表與 Slash 指令總覽： **[docs/PROVIDERS_AND_SLASH.md](docs/PROVIDERS_AND_SLASH.md)**。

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

## v1.0.1 效能與模組化實測數據

| 指標項目 | 優化前 | Concile v1.0.1 實測 | 改善幅度 |
|---|---:|---:|---:|
| 單檔 UI 封裝大小（`ui/dist/concile.html`） | `759.1 KiB` | **`399.0 KiB`** | **-47.4%** |
| UI npm 相依套件數 | `103` 個套件 | **`6` 個套件**（`0` 漏洞） | **-97 個套件** |
| 雙席次平行回合開銷（Mock 穩態） | `65.4 ms` / `63` 交易 | **`1.73 ms`** / **`17` 寫入交易** | **-97.4% 開銷** |
| `concile_app_state` 增量輪詢 | `25.4 KiB` | **`3.7 KiB`**（`1.25 ms`） | **-85.4%** |
| `concile_app_state` 無變更快速路徑 | 完整快照 | **`302 B`**（`0.93 ms`） | **-99.9%** |
| `concile_app_catalog` 精簡模式（預熱） | `230.2 KiB` | **`149.4 KiB`**（`11.34 ms`） | **-35.1%** |
| SQLite 熱路徑查詢 `TEMP B-TREE` | 4 張資料表 | **`0`**（5 組複合索引） | **100% 索引覆蓋** |
| 模組架構 | 巨石檔案（`4.6k–5.3k LOC`） | **19 UI + 42 Python 無環模組** | **0 循環匯入** |

完整效能報告與獨立唯讀複審結果： **[docs/RELEASE_v1.0.0.md](docs/RELEASE_v1.0.0.md)**。

---

## 測試與開發

```bash
# 驗證 Python 3.9+ 語法與位元組碼相容性
/usr/bin/python3 -m compileall -q concile concile_server.py

# 執行完整回歸測試套件（388 項測試 — CI 驗證 Python 3.9 via uv、3.12 與 3.13）
uv run --python 3.9 --no-project --with pytest pytest -W error::pytest.PytestUnhandledThreadExceptionWarning tests/ -q

# 修改 ui/src/* 後重新建置單檔 UI
npm --prefix ui install
npm --prefix ui run build
```

---

## 文件導覽

| 文件 | 說明 |
|---|---|
| **[docs/INSTALLATION.md](docs/INSTALLATION.md)** | 系統需求、安裝腳本參數、手動 MCP 設定、Lean MCP 調校、HTTP 認證、升級回滾與疑難排解 |
| **[docs/PROVIDERS_AND_SLASH.md](docs/PROVIDERS_AND_SLASH.md)** | 8 種 Provider 傳輸協定、實測權限矩陣、完整 Slash 指令、Worktree 隔離與工作流說明 |
| **[docs/ARCHITECTURE.md](docs/ARCHITECTURE.md)** | 系統架構圖、UDS v2 Worker、SQLite WAL 設計、19 個 UI 模組與 42 個 Python 模組 DAG |
| **[docs/RELEASE_v1.0.0.md](docs/RELEASE_v1.0.0.md)** | v1.0.0 完整發佈、效能基準與 3 輪 Gemini 4 Neon 複審報告 |
| **[CHANGELOG.md](CHANGELOG.md)** | 版本異動紀錄與發佈重點 |
| **[CONTRIBUTING.md](CONTRIBUTING.md)** | 開發準則、無環 DAG 規範、建置與 PR 檢查清單 |
| **[SECURITY.md](SECURITY.md)** | 安全模型、CSP、本機迴路認證、Worktree 防護與漏洞回報方式 |

---

## 授權條款

本專案採用 **[MIT 授權條款](LICENSE)** 釋出。
