# Changelog

All notable changes to `web-ai-local-mcp` are documented in this file.

## [v1.3.1] - 2026-12-05

### Security & Bug Fixes (from independent code review)
- **修復 `start.sh` 在 macOS 預設 Bash 3.2 下的當機問題**：修復 `set -u` 開啟時預設空陣列 `EXTRA_ARGS=()` 觸發 `unbound variable` 錯誤的問題；新增安全 `.env` 逐行解析、`curl --noproxy '*'` 本機健康檢查、`umask 077` 私有日誌權限，以及同時監控本地 MCP 與 Cloudflare 隧道雙行程結束。
- **加固 `/activity` 本機存取與防 XSS/CSRF**：
  - `is_local_only_request()` 改為嚴格精確匹配主機名（`127.0.0.1` / `localhost` / `[::1]`），攔截 `localhost.example.com` 類字首繞過；
  - `/activity/rename` 強制校驗 `application/json` 與同源頭（`Origin` / `Sec-Fetch-Site`），防止跨站 CSRF；
  - 移除前端內聯 `onclick` 字串拼接，改用 DOM `textContent` + `addEventListener` 並補全 `"`/`'` 轉義，徹底消除儲存型 XSS；同時新增渲染簽名比對，避免輪詢每 2 秒打斷選中複製。
- **修復 macOS 大小寫不敏感路徑繞過與 `safety.py` 邊界**：`is_protected_write_path()` 在 macOS 下改為大小寫不敏感匹配；`DEFAULT_WORKSPACE` 統一 `.resolve()`；補全 `/private/etc`、`/private/var` 保護，修復 `env KEY=VAL rm -rf` 與 `dd of=/dev/null` 誤殺。
- **加固金鑰與日誌安全**：`.mcp_secret` 改為 `os.open(..., 0o600)` 原子建立；啟動日誌中的 32 位金鑰自動脫敏，不再明文寫入磁碟到 `mcp-server.log`。
- **最佳化背景任務與管理員彈出視窗可靠性**：
  - 超過 800 字元的管理員命令直接拒絕（不再截斷預覽，確保所見即所執）；確認彈出視窗自動置頂並支援 `giving up after 115` 自動收起；逾時後正確 `wait()` 回收子行程；
  - 背景任務 `asyncio.Task` 持有強引用，啟動後父行程立即關閉 `log_fp`，行程結束時 `atexit` 自動清理未結束子行程與臨時日誌；`get_background_job` 與啟動日誌載入改為檔案末尾 `seek` 讀取，避免大日誌 OOM。
- **修復 `list_skills` 統計順序、UTF-16 `.strings` 誤判與 Frontmatter 縮排解析**。

## [v1.3.0] - 2026-12-05

### Added
- **背景長任務管理 (`start_background_command` & `get_background_job`)**：支援將耗時較長的 `xcodebuild` / `swift test` 等命令放入背景執行並立即回傳 `job_id`，透過純唯讀的 `get_background_job` 等待進度並讀取最新日誌尾部，避免隧道逾時和 `for/sleep` 輪詢觸發的風險控管彈出視窗。
- **可選的 macOS 原生彈出視窗授權 `sudo` (`MCP_ALLOW_GUI_SUDO=1`)**：預設關閉；開啟後暴露 `run_admin_command`，先在 Mac 桌面彈出完整命令確認框，再由 macOS 系統原生密碼/指紋框完成授權，密碼全程不經過 AI 也不寫入磁碟，且毀滅性紅線命令依然鎖死攔截。
- **標準 MCP `ToolAnnotations`**：為 5 個唯讀工具標明 `readOnlyHint: true, destructiveHint: false`，減少網頁 AI 誤將唯讀操作歸入「寫入/刪除」及多餘的權限彈出視窗。
- **本機即時改動監控頁 (`/activity`)**：
  - 嚴格限制僅本機 `127.0.0.1` 存取（經過 Cloudflare 隧道直接 `403` 攔截）；
  - 自動按所屬專案/儲存庫名歸類（支援 Git 根目錄與 worktree），解決無狀態 MCP 客戶端會話分裂問題，並支援點選 `✎` 自訂標籤名；
  - 預設展示全部操作（含讀取/搜尋/Skills），支援一鍵切換「只看檔案改動 & 命令」並展開檢視紅綠程式碼 Diff。
- **可選的回覆改動清單開關 (`MCP_REQUIRE_CHANGE_SUMMARY=1`)**：預設關閉，按需開啟。

### Changed
- 專案正式更名為 `web-ai-local-mcp`，支援通用環境變數 `LOCAL_MCP_WORKSPACE`（相容舊變數 `GEMINI_MCP_WORKSPACE`）。
- `start.sh` 預設強制使用 `cloudflared --protocol http2`，避免代理環境下 QUIC 斷流導致 `530` 錯誤。
- 完善 `README.md` 實戰避坑指南（包括 Gemini 網頁版更新臨時網址需先刪後加、連上後將工具權限改為「始終允許」等）。

## [v1.0.0] - 2026-12-05

### Added
- 首個開源版本：基於 Streamable HTTP + `cloudflared` 零網域臨時隧道 + 32 位隨機路徑金鑰的本地 MCP 橋梁。
- 支援跨盤/外接硬碟檔案讀寫、正規表示式搜尋、非同步 `run_command` 命令執行、Antigravity Skills / `AGENTS.md` 自動發現與破壞性命令安全護欄。
