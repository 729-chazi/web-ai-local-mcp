#requires -Version 5.1
# web-ai-local-mcp - Windows launcher (PowerShell)
# Usage: right-click "Run with PowerShell" or double-click start.bat

$ErrorActionPreference = 'Stop'

try {
    [Console]::OutputEncoding = [System.Text.UTF8Encoding]::new($false)
} catch { }

$ScriptDir = Split-Path -Parent $MyInvocation.MyCommand.Path
Set-Location -LiteralPath $ScriptDir

$EnvFile = Join-Path $ScriptDir '.env'
$McpLog = Join-Path $ScriptDir 'mcp-server.log'
$McpErrLog = Join-Path $ScriptDir 'mcp-server.err.log'
$CfLog = Join-Path $ScriptDir 'cloudflared.log'
$CfErrLog = Join-Path $ScriptDir 'cloudflared.err.log'
$ActivityLog = Join-Path $ScriptDir 'activity.log'
$ServerScript = Join-Path $ScriptDir 'server.py'
$RequirementsFile = Join-Path $ScriptDir 'requirements.txt'
$VenvDir = Join-Path $ScriptDir '.venv'
$VenvPython = Join-Path $VenvDir 'Scripts\python.exe'

$McpProc = $null
$CfProc = $null
$script:Partial = $false

function Write-Err($msg) {
    Write-Host $msg -ForegroundColor Red
}

function Pause-Exit($code) {
    Read-Host '按回車鍵關閉此視窗...' | Out-Null
    exit $code
}

function Stop-Tree($procId) {
    if (-not $procId) { return }
    try { & taskkill /F /T /PID $procId *> $null } catch { }
}

function Invoke-Cleanup {
    if ($script:Partial) { return }
    $script:Partial = $true
    if ($CfProc -or $McpProc) {
        Write-Host ''
        Write-Host '正在安全關閉本地連線...'
        if ($CfProc) { Stop-Tree $CfProc.Id }
        if ($McpProc) { Stop-Tree $McpProc.Id }
        Write-Host '已斷開連線，可以安全關閉視窗。'
    }
}

try {
    Clear-Host
    Write-Host '=================================================='
    Write-Host '   web-ai-local-mcp - 網頁 AI 本地開發橋梁 (Windows)'
    Write-Host '=================================================='
    Write-Host ''

    # 1. 載入 .env（安全解析 KEY=VALUE，不執行任意程式碼）
    if (Test-Path -LiteralPath $EnvFile) {
        Get-Content -LiteralPath $EnvFile -Encoding UTF8 | ForEach-Object {
            $line = $_.Trim()
            if ([string]::IsNullOrWhiteSpace($line) -or $line.StartsWith('#')) { return }
            $idx = $line.IndexOf('=')
            if ($idx -lt 1) { return }
            $key = $line.Substring(0, $idx).Trim()
            $val = $line.Substring($idx + 1).Trim()
            if ($val.Length -ge 2) {
                $first = $val.Substring(0, 1)
                $last = $val.Substring($val.Length - 1, 1)
                if (($first -eq '"' -and $last -eq '"') -or ($first -eq "'" -and $last -eq "'")) {
                    $val = $val.Substring(1, $val.Length - 2)
                }
            }
            Set-Item -Path ("Env:" + $key) -Value $val
        }
    }

    $Workspace = $env:LOCAL_MCP_WORKSPACE
    if (-not $Workspace) { $Workspace = $env:GEMINI_MCP_WORKSPACE }
    if (-not $Workspace) { $Workspace = $env:USERPROFILE }
    if ($Workspace -like '~*') { $Workspace = $env:USERPROFILE + $Workspace.Substring(1) }
    $Workspace = [Environment]::ExpandEnvironmentVariables($Workspace)

    $Port = 8765
    if ($env:MCP_PORT) {
        $parsed = 0
        if (-not [int]::TryParse($env:MCP_PORT, [ref]$parsed)) { $parsed = 0 }
        $Port = $parsed
    }
    if ($Port -lt 1 -or $Port -gt 65535) {
        Write-Err "❌ 無效埠號：$($env:MCP_PORT)（請在 .env 中設定 1-65535 之間的整數）"
        Pause-Exit 1
    }

    # 2. 檢查工作目錄
    if (-not (Test-Path -LiteralPath $Workspace -PathType Container)) {
        Write-Err '❌ 未偵測到專案目錄（如使用外接硬碟，請先插上硬碟後重試）：'
        Write-Err "   $Workspace"
        Write-Host ''
        Write-Host '💡 可在 .env 中設定 LOCAL_MCP_WORKSPACE=C:\你的\專案路徑'
        Pause-Exit 1
    }
    Write-Host "✅ 已偵測到工作目錄：$Workspace"

    # 3. 自動建立虛擬環境並安裝依賴（首次執行）
    if (-not (Test-Path -LiteralPath $VenvPython)) {
        Write-Host '📦 首次執行，正在建立 Python 虛擬環境並安裝依賴...'
        $pyCmd = Get-Command python -ErrorAction SilentlyContinue
        if (-not $pyCmd) { $pyCmd = Get-Command py -ErrorAction SilentlyContinue }
        if (-not $pyCmd) {
            Write-Err '❌ 未找到 Python，請先安裝 Python 3.10+ 並確保已加入 PATH。'
            Pause-Exit 1
        }
        if ($pyCmd.Name -eq 'py') {
            & py -3 -m venv $VenvDir
        } else {
            & python -m venv $VenvDir
        }
        if ($LASTEXITCODE -ne 0 -or -not (Test-Path -LiteralPath $VenvPython)) {
            Write-Err '❌ 建立虛擬環境失敗，請確認已安裝 Python 3.10+。'
            Pause-Exit 1
        }
        & $VenvPython -m pip install -r $RequirementsFile
        if ($LASTEXITCODE -ne 0) {
            Write-Err '❌ 安裝依賴失敗，請檢查網路連線。'
            Pause-Exit 1
        }
    }

    # 4. 檢查 cloudflared
    $Cloudflared = (Get-Command cloudflared -ErrorAction SilentlyContinue).Source
    if (-not $Cloudflared) {
        $candidates = @(
            (Join-Path $env:ProgramFiles 'cloudflared\cloudflared.exe'),
            (Join-Path ${env:ProgramFiles(x86)} 'cloudflared\cloudflared.exe'),
            (Join-Path $env:LOCALAPPDATA 'cloudflared\cloudflared.exe'),
            (Join-Path $env:LOCALAPPDATA 'Microsoft\WinGet\Links\cloudflared.exe')
        )
        foreach ($candidate in $candidates) {
            if ($candidate -and (Test-Path -LiteralPath $candidate)) { $Cloudflared = $candidate; break }
        }
    }
    if (-not $Cloudflared) {
        Write-Err '❌ 未找到 cloudflared。請先安裝：'
        Write-Host '   winget install --id Cloudflare.cloudflared'
        Write-Host '   或從 https://developers.cloudflare.com/cloudflare-one/connections/connect-networks/downloads/ 下載'
        Pause-Exit 1
    }

    # 5. 清理同埠舊例項
    $existing = Get-NetTCPConnection -LocalPort $Port -State Listen -ErrorAction SilentlyContinue
    foreach ($conn in $existing) {
        $oldPid = $conn.OwningProcess
        $oldProc = Get-CimInstance Win32_Process -Filter "ProcessId=$oldPid" -ErrorAction SilentlyContinue
        $cmdline = if ($oldProc) { $oldProc.CommandLine } else { '' }
        if ($cmdline -match 'server\.py') {
            Write-Host "ℹ️  偵測到舊的本地 MCP 服務 (PID $oldPid)，正在重啟..."
            Stop-Tree $oldPid
            Start-Sleep -Milliseconds 600
        } else {
            Write-Err "❌ 本地埠 $Port 已被其他程式佔用（PID: $oldPid - $cmdline）。"
            Pause-Exit 1
        }
    }

    # 6. 獲取或生成 32 位隨機金鑰
    $env:LOCAL_MCP_WORKSPACE = $Workspace
    $Secret = (& $VenvPython $ServerScript --print-secret | Select-Object -First 1)
    if (-not $Secret) {
        Write-Err '❌ 生成或讀取 32 位隨機金鑰失敗。'
        Pause-Exit 1
    }
    $Secret = $Secret.Trim()

    # 7. 啟動本地 MCP 服務
    Write-Host "🚀 正在啟動本地 MCP 服務 (127.0.0.1:$Port)..."
    Remove-Item -LiteralPath $McpLog, $McpErrLog -ErrorAction SilentlyContinue
    $extraArgs = @()
    if ($env:MCP_REQUIRE_CHANGE_SUMMARY -in @('1', 'true', 'yes', 'on')) { $extraArgs += '--require-change-summary' }
    if ($env:MCP_ALLOW_GUI_SUDO -in @('1', 'true', 'yes', 'on')) { $extraArgs += '--allow-gui-sudo' }
    $serverArgs = @('"' + $ServerScript + '"', '--host', '127.0.0.1', '--port', "$Port") + $extraArgs
    $McpProc = Start-Process -FilePath $VenvPython -ArgumentList $serverArgs -PassThru -NoNewWindow `
        -RedirectStandardOutput $McpLog -RedirectStandardError $McpErrLog

    $ready = $false
    for ($i = 0; $i -lt 40; $i++) {
        if ($McpProc.HasExited) { break }
        try {
            $resp = Invoke-RestMethod -Uri "http://127.0.0.1:$Port/health" -TimeoutSec 2 -ErrorAction Stop
            if ($resp.status -eq 'ok') { $ready = $true; break }
        } catch { }
        Start-Sleep -Milliseconds 300
    }
    if (-not $ready) {
        Write-Err '❌ 本地 MCP 服務啟動失敗，日誌如下：'
        if (Test-Path -LiteralPath $McpErrLog) { Get-Content -LiteralPath $McpErrLog -Tail 20 }
        if (Test-Path -LiteralPath $McpLog) { Get-Content -LiteralPath $McpLog -Tail 20 }
        Invoke-Cleanup
        Pause-Exit 1
    }
    Write-Host '✅ 本地 MCP 服務已就緒'

    # 8. 啟動 Cloudflare 臨時安全隧道（強制 HTTP/2）
    Write-Host '🌐 正在連線 Cloudflare 臨時安全隧道（HTTP/2 模式），請稍等幾秒...'
    Remove-Item -LiteralPath $CfLog, $CfErrLog -ErrorAction SilentlyContinue
    $cfArgs = @('tunnel', '--no-autoupdate', '--protocol', 'http2', '--url', "http://127.0.0.1:$Port")
    $CfProc = Start-Process -FilePath $Cloudflared -ArgumentList $cfArgs -PassThru -NoNewWindow `
        -RedirectStandardOutput $CfLog -RedirectStandardError $CfErrLog

    $tunnelBase = $null
    for ($i = 0; $i -lt 60; $i++) {
        if ($CfProc.HasExited) { break }
        $text = ''
        foreach ($f in @($CfLog, $CfErrLog)) {
            if (Test-Path -LiteralPath $f) {
                try { $text += (Get-Content -LiteralPath $f -Raw -Encoding UTF8 -ErrorAction SilentlyContinue) } catch { }
            }
        }
        if ($text -and ($text -match 'https://[a-zA-Z0-9.-]+\.trycloudflare\.com')) {
            $tunnelBase = $Matches[0]
            break
        }
        Start-Sleep -Milliseconds 500
    }
    if (-not $tunnelBase) {
        Write-Err '❌ 未能獲取到 Cloudflare 隧道網址，請檢查網路或代理後重試。日誌如下：'
        foreach ($f in @($CfErrLog, $CfLog)) {
            if (Test-Path -LiteralPath $f) { Get-Content -LiteralPath $f -Tail 20 }
        }
        Invoke-Cleanup
        Pause-Exit 1
    }

    $FullMcpUrl = "$tunnelBase/mcp/$Secret"
    try { Set-Clipboard -Value $FullMcpUrl } catch { }

    Write-Host ''
    Write-Host '======================================================================'
    Write-Host '🎉 連線已成功啟動！請把下面這整行網址貼上到網頁 AI 的自訂 MCP：'
    Write-Host ''
    Write-Host "  $FullMcpUrl" -ForegroundColor Cyan
    Write-Host ''
    Write-Host '📋 （已自動複製到剪貼簿，建議等待 5～10 秒 DNS 生效後再貼上連線）'
    Write-Host ''
    Write-Host '👀 本機即時改動監控頁（僅限本機瀏覽器開啟，支援按專案篩選與紅綠 Diff）：'
    Write-Host "  http://127.0.0.1:$Port/activity" -ForegroundColor Cyan
    Write-Host ''
    Write-Host '💡 提示：'
    Write-Host '  1. Gemini 網頁版不支援直接修改已有 MCP 網址，重開隧道後需先刪除舊連線再重新新增。'
    Write-Host '  2. 連上後建議將關聯應用權限設為「始終允許」，避免每次操作反覆彈出視窗。'
    Write-Host '  3. 用完按 Control + C 或直接關閉此視窗即可安全斷開。'
    Write-Host '======================================================================'
    Write-Host ''
    Write-Host '📡 即時操作播報（網頁 AI 修改檔案或執行命令時會立刻顯示在下方）：'
    Write-Host ''

    # 從當前檔案末尾開始跟隨 activity.log
    $activityOffset = 0
    if (Test-Path -LiteralPath $ActivityLog) {
        $activityOffset = (Get-Item -LiteralPath $ActivityLog).Length
    }

    while ($true) {
        if ($McpProc.HasExited) {
            Write-Host ''
            Write-Host '⚠️  本地 MCP 服務已意外結束，日誌最後 15 行：'
            if (Test-Path -LiteralPath $McpErrLog) { Get-Content -LiteralPath $McpErrLog -Tail 15 }
            if (Test-Path -LiteralPath $McpLog) { Get-Content -LiteralPath $McpLog -Tail 15 }
            break
        }
        if ($CfProc.HasExited) {
            Write-Host ''
            Write-Host '⚠️  Cloudflare 隧道已結束。'
            break
        }

        if (Test-Path -LiteralPath $ActivityLog) {
            $file = Get-Item -LiteralPath $ActivityLog
            if ($file.Length -lt $activityOffset) { $activityOffset = 0 }
            if ($file.Length -gt $activityOffset) {
                try {
                    $fs = [System.IO.File]::Open($ActivityLog, [System.IO.FileMode]::Open, [System.IO.FileAccess]::Read, [System.IO.FileShare]::ReadWrite)
                    try {
                        $fs.Seek($activityOffset, [System.IO.SeekOrigin]::Begin) | Out-Null
                        $sr = New-Object System.IO.StreamReader($fs, [System.Text.Encoding]::UTF8)
                        $newText = $sr.ReadToEnd()
                        $activityOffset = $fs.Position
                        if ($newText) { Write-Host $newText -NoNewline }
                    } finally {
                        $fs.Close()
                    }
                } catch { }
            }
        }
        Start-Sleep -Seconds 2
    }
} finally {
    Invoke-Cleanup
}

Read-Host '按回車鍵關閉此視窗...' | Out-Null
