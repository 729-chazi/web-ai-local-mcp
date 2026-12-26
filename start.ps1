# One-click Windows launcher for web-ai-local-mcp
# Double-click start.bat or run: powershell -ExecutionPolicy Bypass -File .\start.ps1

param(
    [switch]$Force
)

$ErrorActionPreference = "Stop"
[Console]::OutputEncoding = [System.Text.Encoding]::UTF8
$OutputEncoding = [System.Text.Encoding]::UTF8
$ScriptDir = Split-Path -Parent $MyInvocation.MyCommand.Path
Set-Location $ScriptDir

function Load-DotEnv([string]$EnvPath) {
    if (-not (Test-Path -LiteralPath $EnvPath -PathType Leaf)) { return }
    foreach ($rawLine in Get-Content -LiteralPath $EnvPath -Encoding UTF8) {
        $line = $rawLine.Trim()
        if (-not $line -or $line.StartsWith("#")) { continue }
        if ($line.StartsWith("export ")) { $line = $line.Substring(7).Trim() }
        $idx = $line.IndexOf("=")
        if ($idx -le 0) { continue }
        $key = $line.Substring(0, $idx).Trim()
        $val = $line.Substring($idx + 1).Trim()
        if ($key -notmatch '^[A-Za-z_][A-Za-z0-9_]*$') { continue }
        if ($val.Length -ge 2 -and (($val.StartsWith('"') -and $val.EndsWith('"')) -or ($val.StartsWith("'") -and $val.EndsWith("'")))) {
            $val = $val.Substring(1, $val.Length - 2)
        } else {
            $val = ($val -split '\s+#', 2)[0].Trim()
        }
        if (-not [Environment]::GetEnvironmentVariable($key, "Process")) {
            [Environment]::SetEnvironmentVariable($key, $val, "Process")
        }
    }
}

function Test-LocalHealth([string]$Url) {
    $resp = $null
    try {
        $req = [System.Net.HttpWebRequest]::Create($Url)
        $req.Proxy = $null
        $req.Timeout = 2000
        $resp = $req.GetResponse()
        $code = [int]$resp.StatusCode
        return ($code -eq 200)
    } catch {
        return $false
    } finally {
        if ($resp) {
            try { $resp.Close() } catch {}
        }
    }
}

function Stop-ProcessTree([int]$ProcessId) {
    $tk = Get-Command "taskkill.exe" -ErrorAction SilentlyContinue
    if ($tk) {
        try {
            & $tk.Source /F /T /PID $ProcessId 2>$null | Out-Null
            return
        } catch {}
    }
    try { Stop-Process -Id $ProcessId -Force -ErrorAction SilentlyContinue } catch {}
}

Load-DotEnv (Join-Path $ScriptDir ".env")

$Port = if ($env:MCP_PORT) { $env:MCP_PORT.Trim() } else { "8765" }
if ($Port -notmatch '^\d+$' -or [int]$Port -lt 1 -or [int]$Port -gt 65535) {
    Write-Host "[ERROR] Invalid MCP_PORT value: '$Port' (must be 1..65535)" -ForegroundColor Red
    Read-Host "Press Enter to exit"
    exit 1
}

$TunnelProvider = if ($env:MCP_TUNNEL_PROVIDER) { $env:MCP_TUNNEL_PROVIDER.Trim().ToLowerInvariant() } else { "cloudflare" }
if (-not $TunnelProvider) { $TunnelProvider = "cloudflare" }
if ($TunnelProvider -notin @("cloudflare", "tailscale")) {
    Write-Host "[ERROR] Invalid MCP_TUNNEL_PROVIDER: '$TunnelProvider' (expected 'cloudflare' or 'tailscale')" -ForegroundColor Red
    Read-Host "Press Enter to exit"
    exit 1
}

$Workspace = if ($env:LOCAL_MCP_WORKSPACE) { $env:LOCAL_MCP_WORKSPACE } elseif ($env:GEMINI_MCP_WORKSPACE) { $env:GEMINI_MCP_WORKSPACE } else { $ScriptDir }
$env:LOCAL_MCP_WORKSPACE = $Workspace
$env:NO_PROXY = if ($env:NO_PROXY) { "127.0.0.1,localhost,$($env:NO_PROXY)" } else { "127.0.0.1,localhost" }
$env:no_proxy = $env:NO_PROXY

Write-Host "==================================================" -ForegroundColor Cyan
Write-Host "   web-ai-local-mcp (Windows Launcher)" -ForegroundColor Cyan
Write-Host "==================================================" -ForegroundColor Cyan
Write-Host ""

if (-not (Test-Path -LiteralPath $Workspace -PathType Container)) {
    Write-Host "[ERROR] Workspace directory not found: $Workspace" -ForegroundColor Red
    Read-Host "Press Enter to exit"
    exit 1
}
Write-Host "[OK] Workspace: $Workspace" -ForegroundColor Green

# 1. Check Python 3.10+
$SysPython = $null
foreach ($cand in @("python", "py")) {
    $cmd = Get-Command $cand -ErrorAction SilentlyContinue
    if ($cmd) {
        $verArgs = if ($cand -eq "py") { @("-3", "-c", "import sys; print(sys.version_info >= (3, 10))") } else { @("-c", "import sys; print(sys.version_info >= (3, 10))") }
        try {
            $ok = (& $cmd.Source @verArgs 2>$null | Out-String).Trim()
            if ($ok -eq "True") {
                $SysPython = $cand
                break
            }
        } catch {}
    }
}
if (-not $SysPython) {
    Write-Host "[ERROR] Python 3.10+ is required. Install from https://www.python.org/ or: winget install Python.Python.3.12" -ForegroundColor Red
    Read-Host "Press Enter to exit"
    exit 1
}

$VenvDir = Join-Path $ScriptDir ".venv"
$PythonBin = Join-Path $VenvDir "Scripts\python.exe"
$ServerScript = Join-Path $ScriptDir "server.py"
$ReqFile = Join-Path $ScriptDir "requirements.txt"

if (-not (Test-Path -LiteralPath $PythonBin -PathType Leaf)) {
    Write-Host "[INFO] Creating Python virtual environment..." -ForegroundColor Yellow
    if ($SysPython -eq "py") { & py -3 -m venv $VenvDir } else { & python -m venv $VenvDir }
    if ($LASTEXITCODE -ne 0 -or -not (Test-Path -LiteralPath $PythonBin -PathType Leaf)) {
        Write-Host "[ERROR] Failed to create Python virtual environment." -ForegroundColor Red
        Read-Host "Press Enter to exit"
        exit 1
    }
}

$hasMcp = $false
try {
    & $PythonBin -c "import mcp" 2>$null
    if ($LASTEXITCODE -eq 0) { $hasMcp = $true }
} catch {}

if (-not $hasMcp) {
    Write-Host "[INFO] Installing dependencies from requirements.txt..." -ForegroundColor Yellow
    & $PythonBin -m pip install --upgrade pip
    & $PythonBin -m pip install -r $ReqFile
    if ($LASTEXITCODE -ne 0) {
        Write-Host "[ERROR] pip install failed. Check your network/proxy and retry." -ForegroundColor Red
        Read-Host "Press Enter to exit"
        exit 1
    }
}

# 2. Check tunnel CLI (cloudflared or tailscale)
$CloudflaredCmd = $null
$TailscaleExe = $null
if ($TunnelProvider -eq "tailscale") {
    $tsCmd = Get-Command "tailscale" -ErrorAction SilentlyContinue
    if ($tsCmd) {
        $TailscaleExe = $tsCmd.Source
    } elseif ($env:ProgramFiles -and (Test-Path -LiteralPath "$env:ProgramFiles\Tailscale\tailscale.exe" -PathType Leaf)) {
        $TailscaleExe = "$env:ProgramFiles\Tailscale\tailscale.exe"
    } elseif ($env:ProgramW6432 -and (Test-Path -LiteralPath "$env:ProgramW6432\Tailscale\tailscale.exe" -PathType Leaf)) {
        $TailscaleExe = "$env:ProgramW6432\Tailscale\tailscale.exe"
    }
    if (-not $TailscaleExe) {
        Write-Host "[ERROR] tailscale not found. Install from https://tailscale.com/download or: winget install Tailscale.Tailscale" -ForegroundColor Red
        Read-Host "Press Enter to exit"
        exit 1
    }
} else {
    $CloudflaredCmd = Get-Command "cloudflared" -ErrorAction SilentlyContinue
    if (-not $CloudflaredCmd) {
        Write-Host "[ERROR] cloudflared not found. Install via: winget install Cloudflare.cloudflared" -ForegroundColor Red
        Read-Host "Press Enter to exit"
        exit 1
    }
}

# 3. Get or create 32-char secret
$Secret = ((& $PythonBin $ServerScript --print-secret) | Out-String).Trim()
if (-not $Secret) {
    Write-Host "[ERROR] Failed to read or generate 32-char MCP secret." -ForegroundColor Red
    Read-Host "Press Enter to exit"
    exit 1
}

$McpLog = Join-Path $ScriptDir "mcp-server.log"
$McpErrLog = Join-Path $ScriptDir "mcp-server.err.log"
$CfLog = Join-Path $ScriptDir "cloudflared.log"
$CfErrLog = Join-Path $ScriptDir "cloudflared.err.log"
$TsLog = Join-Path $ScriptDir "tailscale-funnel.log"
$TsErrLog = Join-Path $ScriptDir "tailscale-funnel.err.log"
$ActivityLog = Join-Path $ScriptDir "activity.log"

$ForceRestart = $Force.IsPresent -or ($env:MCP_FORCE_RESTART -and $env:MCP_FORCE_RESTART.Trim().ToLowerInvariant() -in @("1", "true", "yes", "on"))
$LockFile = Join-Path $ScriptDir ".start.lock"
$LockStream = $null

function Acquire-LauncherLock {
    try {
        # Allow shared read so a -Force invocation can inspect the holder PID cleanly
        $script:LockStream = [System.IO.File]::Open(
            $LockFile,
            [System.IO.FileMode]::OpenOrCreate,
            [System.IO.FileAccess]::ReadWrite,
            [System.IO.FileShare]::Read
        )
        $script:LockStream.SetLength(0)
        $bytes = [System.Text.Encoding]::UTF8.GetBytes("$PID`n")
        $script:LockStream.Write($bytes, 0, $bytes.Length)
        $script:LockStream.Flush()
        return $true
    } catch [System.IO.IOException] {
        return $false
    }
}

function Read-LockHolderPid {
    try {
        $fs = [System.IO.File]::Open(
            $LockFile,
            [System.IO.FileMode]::Open,
            [System.IO.FileAccess]::Read,
            [System.IO.FileShare]::ReadWrite
        )
        try {
            $sr = New-Object System.IO.StreamReader($fs, [System.Text.Encoding]::UTF8)
            $raw = $sr.ReadToEnd().Trim()
            if ($raw -match '^\d+$') { return [int]$raw }
        } finally {
            $fs.Close()
        }
    } catch {}
    return $null
}

function Stop-ExistingPortListener([int]$ListenPort) {
    $stopped = $false
    try {
        $conns = Get-NetTCPConnection -LocalPort $ListenPort -State Listen -ErrorAction SilentlyContinue
        foreach ($c in $conns) {
            if ($c.OwningProcess -and $c.OwningProcess -ne $PID) {
                Stop-ProcessTree $c.OwningProcess
                $stopped = $true
            }
        }
    } catch {}
    if (-not $stopped) {
        try {
            $lines = & netstat.exe -ano -p TCP 2>$null
            foreach ($line in $lines) {
                if ($line -match "^\s*TCP\s+\S+:$ListenPort\s+\S+\s+LISTENING\s+(\d+)\s*$") {
                    $ownerPid = [int]$Matches[1]
                    if ($ownerPid -gt 0 -and $ownerPid -ne $PID) {
                        Stop-ProcessTree $ownerPid
                        $stopped = $true
                    }
                }
            }
        } catch {}
    }
    return $stopped
}

if (-not (Acquire-LauncherLock)) {
    if ($ForceRestart) {
        $holderPid = Read-LockHolderPid
        if ($holderPid -and $holderPid -ne $PID) {
            Write-Host "[INFO] Stopping existing launcher window (PID $holderPid) due to -Force..." -ForegroundColor Yellow
            Stop-ProcessTree $holderPid
        }
        $acquired = $false
        for ($i = 0; $i -lt 20; $i++) {
            Start-Sleep -Milliseconds 200
            if (Acquire-LauncherLock) {
                $acquired = $true
                break
            }
        }
        if (-not $acquired) {
            Write-Host "[ERROR] Existing launcher still holds .start.lock; close it manually and retry." -ForegroundColor Red
            Read-Host "Press Enter to exit"
            exit 1
        }
    } else {
        Write-Host "[INFO] Another web-ai-local-mcp launcher window is already running (port $Port)." -ForegroundColor Yellow
        Write-Host "       Switch back to the existing window instead of opening a second one." -ForegroundColor Yellow
        Write-Host "       Local monitor: http://127.0.0.1:$Port/activity" -ForegroundColor Cyan
        Write-Host "       Pass -Force (or set MCP_FORCE_RESTART=1) only if you intentionally want to replace it." -ForegroundColor Gray
        Read-Host "Press Enter to exit"
        exit 0
    }
}

if (Test-LocalHealth "http://127.0.0.1:$Port/health") {
    if ($ForceRestart) {
        Write-Host "[INFO] Stopping existing local MCP server on port $Port due to -Force..." -ForegroundColor Yellow
        Stop-ExistingPortListener ([int]$Port) | Out-Null
        for ($i = 0; $i -lt 20; $i++) {
            if (-not (Test-LocalHealth "http://127.0.0.1:$Port/health")) { break }
            Start-Sleep -Milliseconds 200
        }
    } else {
        Write-Host "[INFO] Local MCP server is already running on http://127.0.0.1:$Port ." -ForegroundColor Yellow
        Write-Host "       Duplicate launch cancelled to avoid interrupting active sessions or causing 502." -ForegroundColor Yellow
        Write-Host "       Local monitor: http://127.0.0.1:$Port/activity" -ForegroundColor Cyan
        Write-Host "       Pass -Force (or set MCP_FORCE_RESTART=1) only if you intentionally want to override." -ForegroundColor Gray
        if ($LockStream) {
            try { $LockStream.Close() } catch {}
            $LockStream = $null
        }
        try { Remove-Item -LiteralPath $LockFile -Force -ErrorAction SilentlyContinue } catch {}
        Read-Host "Press Enter to exit"
        exit 0
    }
}

$McpProc = $null
$CfProc = $null

try {
    Write-Host "[INFO] Starting local MCP server on http://127.0.0.1:$Port ..." -ForegroundColor Yellow
    # Quote script path explicitly for Windows PowerShell 5.1 compatibility when path contains spaces
    $McpArgs = "`"$ServerScript`" --host 127.0.0.1 --port $Port"
    $McpProc = Start-Process -FilePath $PythonBin `
        -ArgumentList $McpArgs `
        -RedirectStandardOutput $McpLog `
        -RedirectStandardError $McpErrLog `
        -NoNewWindow -PassThru

    $ready = $false
    for ($i = 0; $i -lt 40; $i++) {
        if ($McpProc.HasExited) { break }
        if (Test-LocalHealth "http://127.0.0.1:$Port/health") {
            $ready = $true
            break
        }
        Start-Sleep -Milliseconds 300
    }
    if (-not $ready) {
        if ($McpProc -and -not $McpProc.HasExited) { Stop-ProcessTree $McpProc.Id }
        $McpProc = $null
        Write-Host "[ERROR] Local MCP server failed to start. Check $McpErrLog" -ForegroundColor Red
        if (Test-Path $McpErrLog) { Get-Content $McpErrLog -Tail 20 }
        Read-Host "Press Enter to exit"
        exit 1
    }
    Write-Host "[OK] Local MCP server is ready." -ForegroundColor Green

    $TunnelBase = ""
    $IsPermanentTunnel = $false

    if ($TunnelProvider -eq "tailscale") {
        Write-Host "[INFO] Starting Tailscale Funnel (free permanent *.ts.net URL)..." -ForegroundColor Yellow
        $tsDns = ""
        try {
            $tsJson = (& $TailscaleExe status --json 2>$null | Out-String)
            $tsData = $tsJson | ConvertFrom-Json
            if ($tsData.BackendState -ne "Running") {
                throw "Tailscale BackendState is '$($tsData.BackendState)' (expected Running)"
            }
            $candDns = ([string]$tsData.Self.DNSName).TrimEnd('.').ToLowerInvariant()
            if ($candDns -notmatch '^[a-z0-9.-]+\.ts\.net$') {
                throw "Tailscale MagicDNS name unavailable ('$candDns')"
            }
            $tsDns = $candDns
        } catch {
            if ($McpProc -and -not $McpProc.HasExited) { Stop-ProcessTree $McpProc.Id }
            $McpProc = $null
            Write-Host "[ERROR] Tailscale is not ready: $($_.Exception.Message)" -ForegroundColor Red
            Write-Host "        Sign in to Tailscale and enable MagicDNS & HTTPS/Funnel in your Tailscale admin console." -ForegroundColor Yellow
            Read-Host "Press Enter to exit"
            exit 1
        }

        if (Test-Path $TsLog) { Remove-Item $TsLog -Force -ErrorAction SilentlyContinue }
        if (Test-Path $TsErrLog) { Remove-Item $TsErrLog -Force -ErrorAction SilentlyContinue }

        $TsArgs = "funnel --https=443 http://127.0.0.1:$Port"
        $CfProc = Start-Process -FilePath $TailscaleExe `
            -ArgumentList $TsArgs `
            -RedirectStandardOutput $TsLog `
            -RedirectStandardError $TsErrLog `
            -NoNewWindow -PassThru

        for ($i = 0; $i -lt 40; $i++) {
            if ($CfProc.HasExited) { break }
            foreach ($lf in @($TsLog, $TsErrLog)) {
                if (Test-Path -LiteralPath $lf) {
                    $content = Get-Content -LiteralPath $lf -Raw -ErrorAction SilentlyContinue
                    if ($content -and $content.Contains("Available on the internet")) {
                        $TunnelBase = "https://$tsDns"
                        $IsPermanentTunnel = $true
                        break
                    }
                }
            }
            if (-not $TunnelBase) {
                try {
                    $stJson = (& $TailscaleExe funnel status --json 2>$null | Out-String)
                    if ($stJson) {
                        $stData = $stJson | ConvertFrom-Json
                        $hostKey = "${tsDns}:443"
                        $allowFunnel = $stData.AllowFunnel.$hostKey -eq $true
                        $handlers = $stData.Web.$hostKey.Handlers
                        $expectedProxy = "http://127.0.0.1:$Port"
                        $matchedProxy = $false
                        if ($handlers) {
                            foreach ($prop in $handlers.PSObject.Properties) {
                                $proxyVal = ([string]$prop.Value.Proxy).TrimEnd('/')
                                if ($proxyVal -eq $expectedProxy) {
                                    $matchedProxy = $true
                                    break
                                }
                            }
                        }
                        if ($allowFunnel -and $matchedProxy) {
                            $TunnelBase = "https://$tsDns"
                            $IsPermanentTunnel = $true
                        }
                    }
                } catch {}
            }
            if ($TunnelBase) { break }
            Start-Sleep -Milliseconds 500
        }

        if (-not $TunnelBase) {
            if ($CfProc -and -not $CfProc.HasExited) { Stop-ProcessTree $CfProc.Id }
            if ($McpProc -and -not $McpProc.HasExited) { Stop-ProcessTree $McpProc.Id }
            $CfProc = $null
            $McpProc = $null
            Write-Host "[ERROR] Could not start Tailscale Funnel. Check logs below (if first time, open the Funnel enable link shown):" -ForegroundColor Red
            if (Test-Path $TsErrLog) { Get-Content $TsErrLog -Tail 20 }
            if (Test-Path $TsLog) { Get-Content $TsLog -Tail 20 }
            Read-Host "Press Enter to exit"
            exit 1
        }
    } else {
        Write-Host "[INFO] Starting Cloudflare HTTP/2 Quick Tunnel..." -ForegroundColor Yellow
        if (Test-Path $CfLog) { Remove-Item $CfLog -Force -ErrorAction SilentlyContinue }
        if (Test-Path $CfErrLog) { Remove-Item $CfErrLog -Force -ErrorAction SilentlyContinue }

        $CfArgs = "tunnel --no-autoupdate --protocol http2 --url http://127.0.0.1:$Port"
        $CfProc = Start-Process -FilePath $CloudflaredCmd.Source `
            -ArgumentList $CfArgs `
            -RedirectStandardOutput $CfLog `
            -RedirectStandardError $CfErrLog `
            -NoNewWindow -PassThru

        for ($i = 0; $i -lt 50; $i++) {
            if ($CfProc.HasExited) { break }
            foreach ($lf in @($CfErrLog, $CfLog)) {
                if (Test-Path $lf) {
                    $content = Get-Content -LiteralPath $lf -Raw -ErrorAction SilentlyContinue
                    if ($content -match 'https://[a-zA-Z0-9.-]+\.trycloudflare\.com') {
                        $TunnelBase = $Matches[0]
                        break
                    }
                }
            }
            if ($TunnelBase) { break }
            Start-Sleep -Milliseconds 500
        }

        if (-not $TunnelBase) {
            if ($CfProc -and -not $CfProc.HasExited) { Stop-ProcessTree $CfProc.Id }
            if ($McpProc -and -not $McpProc.HasExited) { Stop-ProcessTree $McpProc.Id }
            $CfProc = $null
            $McpProc = $null
            Write-Host "[ERROR] Could not obtain Cloudflare tunnel URL. Check network/proxy." -ForegroundColor Red
            if (Test-Path $CfErrLog) { Get-Content $CfErrLog -Tail 20 }
            Read-Host "Press Enter to exit"
            exit 1
        }
    }

    $FullUrl = "$TunnelBase/mcp/$Secret"
    try { Set-Clipboard -Value $FullUrl } catch {}

    Write-Host ""
    Write-Host "======================================================================" -ForegroundColor Green
    if ($IsPermanentTunnel) {
        Write-Host "  Tailscale Funnel permanent URL is live! Paste into Web AI Custom MCP:" -ForegroundColor Green
    } else {
        Write-Host "  Connected! Paste this URL into your Web AI Custom MCP settings:" -ForegroundColor Green
    }
    Write-Host "  $FullUrl" -ForegroundColor White
    if ($IsPermanentTunnel) {
        Write-Host "  (Copied to clipboard; permanent *.ts.net URL stays fixed across restarts)" -ForegroundColor Gray
    } else {
        Write-Host "  (Copied to clipboard automatically)" -ForegroundColor Gray
    }
    Write-Host ""
    Write-Host "  Localhost Live Diff Monitor (127.0.0.1 only):" -ForegroundColor Cyan
    Write-Host "  http://127.0.0.1:$Port/activity" -ForegroundColor White
    Write-Host ""
    if ($IsPermanentTunnel) {
        Write-Host "  Keep this window open while using Web AI. Press Ctrl+C to disconnect (if force-closed, run 'tailscale funnel --https=443 off')." -ForegroundColor Yellow
    } else {
        Write-Host "  Keep this window open while using Web AI. Press Ctrl+C or close to disconnect." -ForegroundColor Yellow
    }
    Write-Host "======================================================================" -ForegroundColor Green
    Write-Host ""

    if (-not (Test-Path $ActivityLog)) { New-Item -Path $ActivityLog -ItemType File -Force | Out-Null }
    $lastPos = (Get-Item $ActivityLog).Length
    while (-not $McpProc.HasExited -and -not $CfProc.HasExited) {
        Start-Sleep -Milliseconds 600
        try {
            $fi = Get-Item $ActivityLog -ErrorAction SilentlyContinue
            if ($fi -and $fi.Length -lt $lastPos) { $lastPos = 0 }
            if ($fi -and $fi.Length -gt $lastPos) {
                $fs = [System.IO.File]::Open($ActivityLog, [System.IO.FileMode]::Open, [System.IO.FileAccess]::Read, [System.IO.FileShare]::ReadWrite)
                try {
                    $fs.Seek($lastPos, [System.IO.SeekOrigin]::Begin) | Out-Null
                    $sr = New-Object System.IO.StreamReader($fs, [System.Text.Encoding]::UTF8)
                    $chunk = $sr.ReadToEnd()
                    $lastPos = $fs.Position
                    if ($chunk) { Write-Host -NoNewline $chunk }
                } finally {
                    $fs.Close()
                }
            }
        } catch {}
    }
}
finally {
    if ($CfProc -or $McpProc) {
        Write-Host ""
        Write-Host "[INFO] Shutting down tunnel and local MCP server..." -ForegroundColor Yellow
        if ($CfProc -and -not $CfProc.HasExited) { Stop-ProcessTree $CfProc.Id }
        if ($McpProc -and -not $McpProc.HasExited) { Stop-ProcessTree $McpProc.Id }
        Write-Host "[OK] Disconnected safely." -ForegroundColor Green
    }
    if ($LockStream) {
        try { $LockStream.Close() } catch {}
        $LockStream = $null
    }
    if (Test-Path -LiteralPath $LockFile) {
        Remove-Item -LiteralPath $LockFile -Force -ErrorAction SilentlyContinue
    }
}
