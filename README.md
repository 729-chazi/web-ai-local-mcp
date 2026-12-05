# web-ai-local-mcp

一個輕量、**零網域、零 OAuth 設定、隨用隨開**的本地 **Streamable HTTP MCP 橋梁**，讓支援遠端 MCP 的網頁版 AI（**Gemini 網頁版**、**ChatGPT 網頁版 Developer Mode** 等）直接讀寫你電腦上的本地 / 外接硬碟程式碼、載入本地 Skills 與 `AGENTS.md`/`GEMINI.md` 規範，並非同步執行本地開發命令。

> **為什麼做這個工具？**
> 許多開發者同時擁有多個 AI 額度池（例如本地 IDE/CLI 額度用完，但網頁版 AI 還有大量閒置額度）。與需要自購網域 + 設定 Cloudflare Access 零信任登入的重型方案不同，`web-ai-local-mcp` 主打 **10 秒啟動、零網域、關窗即斷**，讓非維運背景的開發者也能立刻把網頁版 AI 變成順手的本地開發搭檔。

## 平臺支援

- **Windows 10/11**：透過 **Windows PowerShell 5.1** 執行命令，啟動器為 `start.bat` / `start.ps1`。
- **macOS**：透過 `/bin/zsh` 執行命令，啟動器為 `start.sh`（保留原有能力，含 Xcode 工具鏈）。

命令執行會按平臺自動選擇 shell，安全護欄與監控頁在兩個平臺通用。

## 真實適用範圍

底層採用標準的 **MCP Streamable HTTP** 協定（路徑內嵌 32 位隨機金鑰），理論上適用於**所有支援填寫遠端 HTTPS MCP 網址且允許無 OAuth 直接連線的客戶端**：

| 客戶端 | 支援情況 | 說明 |
| :--- | :--- | :--- |
| **Gemini 網頁版** (`+ Custom`) | ✅ 已實測完整可用 | 支援多帳號切換、多會話並行 |
| **ChatGPT 網頁版** (Developer Mode) | ✅ 協定相容 | 支援 Streamable HTTP + `Authentication: None` |
| **其他遠端 Streamable HTTP MCP 客戶端** | ✅ 協定相容 | 只要支援標準 Streamable HTTP 端點即可連接 |
| **Google AI Studio 網頁版** | ❌ 暫不支援 | AI Studio 網頁端目前尚未開放自訂遠端 MCP 入口 |

## 核心特性

- **零網域一鍵啟動（強制 HTTP/2）**：內建 `cloudflared` 臨時加密隧道（預設強制 `--protocol http2`，避免代理環境下 QUIC 斷流導致 `530` 錯誤），10 秒生成帶 32 位隨機金鑰的 `https://...trycloudflare.com/mcp/<金鑰>`，用完關窗即斷。
- **跨盤與外接硬碟友好**：支援將預設工作區指向任意磁碟（Windows 如 `D:\Projects`，macOS 如 `/Volumes/MySSD/Projects`），啟動前自動偵測目錄是否存在。
- **非同步命令執行（多會話並行不互相卡住）**：`run_command` 基於 `asyncio` 非同步執行，單個會話跑長編譯時不會阻塞其他會話讀寫檔案；逾時自動清理整個子行程群組（Windows 使用 `taskkill /T`，macOS 使用行程群組訊號）。
- **按專案自動歸類 + 本機即時 Diff 監控頁**：
  - 自動從檔案路徑或命令工作目錄識別所屬專案/儲存庫名，分配獨立彩色標籤；
  - 終端視窗即時滾動播報 `[時間] [MyApp] ✏️ 修改檔案：...`；
  - 內建嚴格僅限本機存取的監控網頁 `http://127.0.0.1:8765/activity`（經公網隧道的存取直接 `403` 攔截），支援**按專案一鍵篩選**、**點選 `✎` 自訂標籤名**以及展開檢視**紅綠程式碼對比（Diff）**。
- **自動發現本地 Skills 與專案規範**：內建 `list_skills` / `read_skill`，自動掃描 `~/.gemini/antigravity/skills`、`~/.agents/skills` 以及專案內的 `GEMINI.md` / `AGENTS.md`。
- **可選項：強制 AI 在回覆末尾回報改動清單**（預設關閉）：可透過 `.env` 設定 `MCP_REQUIRE_CHANGE_SUMMARY=1` 或啟動引數 `--require-change-summary` 按需開啟。
- **多層安全護欄 (`safety.py`)**：按平臺攔截高危操作。
  - 通用：`sudo`/`su`、磁碟抹除/分割區、`rm` 遞迴刪除系統/家目錄/工作區根目錄、關機重啟、Fork 炸彈、下載指令碼管線執行等。
  - Windows 額外：`format`、`diskpart`、`bcdedit`/`bootrec`、`vssadmin delete`、`Clear-Disk`/`Format-Volume`、`cipher /w`、`reg delete`、刪除磁碟根目錄、`iwr/irm | iex`、對系統目錄 `takeown/icacls` 等。

## 快速開始（Windows）

### 1. 環境準備

- Python 3.10+（安裝時勾選 **Add Python to PATH**）
- [cloudflared](https://developers.cloudflare.com/cloudflare-one/connections/connect-networks/downloads/)

```powershell
winget install --id Cloudflare.cloudflared
```

### 2. 複製與設定

```powershell
git clone https://github.com/729-chazi/web-ai-local-mcp.git
cd web-ai-local-mcp
Copy-Item .env.example .env
```

編輯 `.env`，把工作區改成本機路徑（支援其他盤 / 外接硬碟）：

```env
LOCAL_MCP_WORKSPACE=C:\Users\you\Projects
MCP_PORT=8765
MCP_REQUIRE_CHANGE_SUMMARY=0
```

### 3. 一鍵啟動

- **推薦：雙擊 `start.bat`**（會自動以 `ExecutionPolicy Bypass` 呼叫 `start.ps1`）。
- 或在 PowerShell 中執行：
  ```powershell
  powershell -NoProfile -ExecutionPolicy Bypass -File .\start.ps1
  ```

首次執行會自動建立 `.venv` 並安裝依賴。啟動成功後，指令碼會自動把 `https://xxxx.trycloudflare.com/mcp/<32位金鑰>` 複製到剪貼簿，同時列印本機監控頁地址 `http://127.0.0.1:8765/activity`。

> **Windows 提示**：若顯示卡驅動 / 防毒軟體攔截 `python.exe` 或 `cloudflared.exe` 的網路存取，請在防火牆中放行，或臨時允許其出站連線。

### 4. 連接 Gemini 網頁版（含必看避坑指南）

1. 啟動指令碼列印出新網址後，**建議稍微等 5～10 秒**（等待 Cloudflare 臨時網域 DNS 生效）。
2. 開啟 `gemini.google.com` → 左側 **Customization（自訂）** → **Connected Services / 關聯應用** → 點選右上角 **`+ Custom`**。
3. 貼上剛才複製的 `https://...` 網址，點下一步並同意連線（認證方式留空/無認證即可，金鑰已在路徑中）。
4. **強烈建議：把工具權限改成「始終允許」**：連上後，點進剛剛新增的自訂 MCP 應用詳情頁，在 **「應用操作」** 下將 **`寫入/刪除`** 以及列表中各項工具（`List files`、`Read file`、`Edit file`、`Run command` 等）的權限統一切換為 **「始終允許」**。
5. 在瀏覽器新開標籤頁存取 **`http://127.0.0.1:8765/activity`**，即可即時監控多會話的檔案改動與紅綠 Diff。

## 快速開始（macOS）

```bash
brew install cloudflared
git clone https://github.com/729-chazi/web-ai-local-mcp.git
cd web-ai-local-mcp
cp .env.example .env
# 編輯 .env 設定 LOCAL_MCP_WORKSPACE=/Users/you/Projects
chmod +x start.sh
./start.sh
```

> 可把 `start.sh` 複製或軟鏈到桌面並改名為 `啟動本地MCP連線.command`，以後雙擊即可執行。

## ⚠️ 必看避坑與常見問題

### 1. 重啟終端換了新臨時網址後，怎麼在 Gemini 網頁版更新？
**Gemini 網頁版的自訂關聯應用目前不支援直接修改已有連線的 URL。** 每次重開隧道都會分配新的 `trycloudflare.com` 網址，此時必須：
1. 在 Gemini 網頁版的「關聯應用」中**先刪除舊的自訂連線**；
2. 再點選右上角 **`+ Custom`**，重新貼上新網址並把權限設為 **「始終允許」**。

### 2. 新增網址時提示「無法存取 MCP 伺服器。請檢查網址」怎麼辦？
- 先等 **5～10 秒**再點一次“下一步”（臨時網域剛建立時 DNS 解析可能略有延遲）；
- 把網址末尾的 `/mcp/<金鑰>` 換成 `/health` 在本機瀏覽器開啟測試：若看到 `{"status":"ok",...}` 說明隧道正常；
- 啟動器已預設強制 `--protocol http2`，可顯著減少代理環境下 QUIC 協定導致的 `530` 斷線；
- Windows 請確認防火牆已放行 `python.exe` 與 `cloudflared.exe`。

### 3. Windows 報「無法載入檔案 start.ps1，因為在此係統上禁止執行指令碼」？
請使用 `start.bat`（已帶 `-ExecutionPolicy Bypass`），或在 PowerShell 執行：
```powershell
powershell -NoProfile -ExecutionPolicy Bypass -File .\start.ps1
```

### 4. 命令列語法用什麼？
- **Windows**：命令透過 **PowerShell** 執行，請使用 PowerShell 語法（`Get-ChildItem`、`Remove-Item`、`New-Item` 等），路徑如 `C:\Projects\MyApp`。
- **macOS**：命令透過 `/bin/zsh` 執行，可使用 `xcodebuild`、`xcrun simctl` 等。

### 5. 同時開多個網頁 AI 會話會互相沖突嗎？
- **不會互相擠掉線**：`server.py` 支援多會話並行，且 `run_command` 為非同步非阻塞執行；監控頁 `/activity` 會按專案自動歸類並支援篩選。
- **使用建議**：可放心在不同會話裡並行處理**不同專案**，或一個唯讀分析、一個寫程式碼；但請避免兩個會話同時修改同一個程式碼檔案或同時跑同一個長編譯任務。

## 暴露的 MCP 工具一覽

| 工具名 | 用途 |
| :--- | :--- |
| `list_files` | 列出目錄與檔案（預設指向 `LOCAL_MCP_WORKSPACE`，支援跨盤） |
| `read_file` | 帶行號讀取文字檔案 |
| `search_files` | 跨檔案關鍵詞 / 正規表示式搜尋 |
| `write_file` | 新建或覆蓋文字檔案（自動記錄 Diff 與所屬會話） |
| `edit_file` | 精確片段替換（自動記錄 Diff、增刪行數與所屬會話） |
| `run_command` | 非同步執行本地命令（Windows: PowerShell；macOS: zsh），帶安全黑名單與逾時清理 |
| `start_background_command` | 啟動耗時較長的背景任務（如編譯 / 測試），立即回傳 `job_id`，避免隧道逾時 |
| `get_background_job` | 純唯讀等待並查詢背景任務狀態與最新日誌（替代 `for/sleep` 輪詢） |
| `list_skills` | 掃描並列出全域性/專案 Skills 與 `GEMINI.md` / `AGENTS.md` |
| `read_skill` | 按名稱或路徑讀取指定 `SKILL.md` 及附屬檔案 |

## 可選功能（預設均關閉）

1. **強制回覆列出改動清單**：在 `.env` 中設定 `MCP_REQUIRE_CHANGE_SUMMARY=1`（或啟動加 `--require-change-summary`）。
2. **原生彈出視窗授權管理員命令**：預設關閉。在 `.env` 中設定 `MCP_ALLOW_GUI_SUDO=1`（或啟動加 `--allow-gui-sudo`）後暴露 `run_admin_command`：
   - **Windows**：先彈出確認框顯示完整命令，再走系統 **UAC** 提權，輸出透過臨時檔案回傳；
   - **macOS**：先彈出完整命令確認框，再由系統原生密碼/指紋框授權；
   - 密碼/憑據全程不經過 AI 也不寫入磁碟，抹盤/刪根目錄等紅線命令依然鎖死攔截。

## 安全提醒

- 本工具定位為**個人開發機隨用隨開**：幹完活請按 `Control + C` 或直接關閉視窗，隧道與本地服務會立刻結束。
- 請勿洩露 `.mcp_secret` 或正在執行的 `trycloudflare.com` 網址；如需更換金鑰：
  ```powershell
  # Windows
  .venv\Scripts\python.exe server.py --rotate-secret
  ```
  ```bash
  # macOS
  .venv/bin/python server.py --rotate-secret
  ```
- 建議專案始終使用 Git 版本控制，方便隨時審查或回滾。

## License

[MIT](./LICENSE)
