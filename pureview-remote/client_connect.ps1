# PureView Remote — Zero-Dependency Windows Controller (No Python, No Admin, No App Install)
param(
    [switch]$NoBrowser,
    [int]$LocalPort = 0
)

$ErrorActionPreference = "Stop"
[Console]::OutputEncoding = [System.Text.Encoding]::UTF8

$Root = $PSScriptRoot
$ConfigPath = Join-Path $Root "config.json"
$CoreExe = Join-Path $Root "bin\easytier\easytier-core.exe"
$CliExe = Join-Path $Root "bin\easytier\easytier-cli.exe"

if (-not (Test-Path $ConfigPath)) {
    Write-Host "[错误] 未找到 config.json！请先在家里电脑运行一次「1-被控端-启动家里电脑.bat」或「3-一键打包发送给其他电脑.bat」。" -ForegroundColor Red
    exit 1
}
if (-not (Test-Path $CoreExe)) {
    Write-Host "[错误] 未找到 bin\easytier\easytier-core.exe！请确保整个便携包已完整解压。" -ForegroundColor Red
    exit 1
}

$cfg = Get-Content -Path $ConfigPath -Raw -Encoding UTF8 | ConvertFrom-Json
$et = $cfg.easytier
if (-not $et -or -not $et.network_name -or -not $et.network_secret) {
    Write-Host "[错误] config.json 中缺少 EasyTier 组网配置。" -ForegroundColor Red
    exit 1
}

$remotePort = if ($cfg.port) { [int]$cfg.port } else { 8443 }
$useTls = if ($null -ne $cfg.use_tls) { [bool]$cfg.use_tls } else { $true }
$scheme = if ($useTls) { "https" } else { "http" }
$noTun = if ($null -ne $et.no_tun) { [bool]$et.no_tun } else { $true }
$targetIp = if ($noTun -and $et.service_ip) { [string]$et.service_ip } elseif ($et.ipv4) { [string]$et.ipv4 } else { "10.126.127.1" }
$pairToken = [string]$cfg.pair_token
$spkiPin = [string]$cfg.cert_spki_pin

function Find-FreeTcpPort([int]$startPort) {
    for ($p = $startPort; $p -lt ($startPort + 50); $p++) {
        try {
            $listener = [System.Net.Sockets.TcpListener]::new([System.Net.IPAddress]::Loopback, $p)
            $listener.Start()
            $listener.Stop()
            return $p
        } catch {
            continue
        }
    }
    return $startPort
}

$fwdPort = if ($LocalPort -gt 0) { $LocalPort } else { Find-FreeTcpPort 18443 }
$rpcPort = Find-FreeTcpPort 15890

# Build EasyTier zero-admin client arguments
$etArgs = @(
    "-d",
    "--no-tun",
    "--use-smoltcp",
    "--no-listener",
    "--network-name", [string]$et.network_name,
    "--network-secret", [string]$et.network_secret,
    "--rpc-portal", "127.0.0.1:$rpcPort",
    "--hostname", ("PV-Client-" + $env:COMPUTERNAME),
    "--port-forward", "tcp://127.0.0.1:${fwdPort}/${targetIp}:${remotePort}"
)

if ($et.peers) {
    foreach ($peer in $et.peers) {
        if ($peer) {
            $etArgs += "--peers"
            $etArgs += [string]$peer
        }
    }
}
if ($et.enable_kcp -ne $false) { $etArgs += "--enable-kcp-proxy" }
if ($et.latency_first -ne $false) { $etArgs += "--latency-first" }
$etArgs += "--multi-thread"

function Test-RemoteHealth([string]$url) {
    try {
        # Allow self-signed cert when probing local EasyTier encrypted tunnel health endpoint
        [System.Net.ServicePointManager]::SecurityProtocol = [System.Net.SecurityProtocolType]::Tls12
        $req = [System.Net.HttpWebRequest]::Create($url)
        $req.Proxy = $null
        $req.Timeout = 1800
        $req.ServerCertificateValidationCallback = { $true }
        $resp = $req.GetResponse()
        $code = [int]$resp.StatusCode
        $resp.Close()
        return ($code -eq 200)
    } catch {
        return $false
    }
}

function Find-ChromiumBrowser {
    $candidates = @(
        "$env:ProgramFiles(x86)\Microsoft\Edge\Application\msedge.exe",
        "$env:ProgramFiles\Microsoft\Edge\Application\msedge.exe",
        "$env:ProgramFiles\Google\Chrome\Application\chrome.exe",
        "$env:ProgramFiles(x86)\Google\Chrome\Application\chrome.exe",
        "$env:LOCALAPPDATA\Google\Chrome\Application\chrome.exe"
    )
    foreach ($c in $candidates) {
        if ($c -and (Test-Path $c)) { return $c }
    }
    return $null
}

function Open-RemoteWindow([string]$targetUrl, [string]$pin) {
    $browser = Find-ChromiumBrowser
    if ($browser) {
        $profileDir = Join-Path $env:LOCALAPPDATA "PureViewRemoteClient"
        $bArgs = @(
            "--app=$targetUrl",
            "--user-data-dir=$profileDir",
            "--window-size=1600,960",
            "--no-first-run",
            "--no-default-browser-check"
        )
        if ($pin) {
            $bArgs += "--ignore-certificate-errors-spki-list=$pin"
        }
        Start-Process -FilePath $browser -ArgumentList $bArgs | Out-Null
        return $true
    } else {
        Start-Process $targetUrl | Out-Null
        return $false
    }
}

function Show-PeerStatus {
    if (-not (Test-Path $CliExe)) { return }
    try {
        $raw = & $CliExe -p "127.0.0.1:$rpcPort" -o json peer 2>$null
        if ($raw) {
            $peers = $raw | ConvertFrom-Json
            foreach ($p in $peers) {
                if ($p.ipv4 -and $p.hostname -like "PureView*") {
                    $mode = if ($p.cost -eq "p2p") { "P2P 点对点直连" } else { "加密中继 ($($p.cost))" }
                    $lat = if ($p.lat_ms) { "$($p.lat_ms) ms" } else { "-" }
                    Write-Host "  链路状态 : $mode · 延迟 $lat · 协议 $($p.tunnel_proto)" -ForegroundColor Cyan
                }
            }
        }
    } catch {}
}

Write-Host ""
Write-Host "====================================================================" -ForegroundColor Cyan
Write-Host "   PureView Remote · 控制端（免安装 / 免管理员 / EasyTier P2P 直连）" -ForegroundColor Cyan
Write-Host "====================================================================" -ForegroundColor Cyan
Write-Host "  目标网络 : $($et.network_name)"
Write-Host "  远程地址 : ${targetIp}:${remotePort}  ->  本地安全隧道 127.0.0.1:${fwdPort}"
Write-Host "--------------------------------------------------------------------"

$etProc = $null
$etOutLog = Join-Path $env:TEMP "pureview-client-easytier.out.log"
$etErrLog = Join-Path $env:TEMP "pureview-client-easytier.err.log"
try {
    $etProc = Start-Process -FilePath $CoreExe `
        -ArgumentList $etArgs `
        -WorkingDirectory (Split-Path $CoreExe -Parent) `
        -WindowStyle Hidden `
        -RedirectStandardOutput $etOutLog `
        -RedirectStandardError $etErrLog `
        -PassThru

    Write-Host "  正在通过 EasyTier 建立加密 P2P 隧道并等待家里电脑响应..." -ForegroundColor Yellow

    $healthUrl = "${scheme}://127.0.0.1:${fwdPort}/api/health"
    $connectUrl = if ($pairToken) { "${scheme}://127.0.0.1:${fwdPort}/?pair=${pairToken}" } else { "${scheme}://127.0.0.1:${fwdPort}/" }

    $connected = $false
    $attempts = 0
    while (-not $connected) {
        if ($etProc.HasExited) {
            $errOut = if (Test-Path $etErrLog) { (Get-Content $etErrLog -Raw -ErrorAction SilentlyContinue) } else { "" }
            $stdOut = if (Test-Path $etOutLog) { (Get-Content $etOutLog -Tail 8 -ErrorAction SilentlyContinue) -join "`n" } else { "" }
            Write-Host "[错误] EasyTier 隧道进程意外退出 (code=$($etProc.ExitCode)):`n$errOut`n$stdOut" -ForegroundColor Red
            exit 1
        }
        $attempts++
        if (Test-RemoteHealth $healthUrl) {
            $connected = $true
            break
        }
        if ($attempts -eq 15) {
            Write-Host "  [提示] 暂未检测到家里电脑上线，请确认家里已运行「1-被控端-启动家里电脑.bat」，仍在持续等待..." -ForegroundColor DarkYellow
        }
        Start-Sleep -Milliseconds 1000
    }

    Write-Host ""
    Write-Host "  [成功] 已连通家里电脑！" -ForegroundColor Green
    Show-PeerStatus
    Write-Host "  本地直连 : ${scheme}://127.0.0.1:${fwdPort}/"
    Write-Host "  连接码   : $($cfg.pin) （已自动携带免密凭证，无需手动输入）"
    Write-Host "--------------------------------------------------------------------"

    if (-not $NoBrowser) {
        $usedApp = Open-RemoteWindow $connectUrl $spkiPin
        if ($usedApp) {
            Write-Host "  已为你弹出独立 2K 原画远控窗口！" -ForegroundColor Green
        } else {
            Write-Host "  已在默认浏览器打开远控页面！" -ForegroundColor Green
        }
    }

    Write-Host ""
    Write-Host "  使用期间请保持本窗口最小化运行；" -ForegroundColor Gray
    Write-Host "  按 [R] 重新打开远控窗口  |  按 [S] 查看实时 P2P 延迟  |  按 [Q] 或直接关闭窗口断开连接" -ForegroundColor Gray
    Write-Host ""

    while (-not $etProc.HasExited) {
        if ([Console]::KeyAvailable) {
            $k = [Console]::ReadKey($true)
            if ($k.Key -eq "Q") {
                break
            } elseif ($k.Key -eq "R") {
                Open-RemoteWindow $connectUrl $spkiPin | Out-Null
                Write-Host "  已重新打开远控窗口。" -ForegroundColor Cyan
            } elseif ($k.Key -eq "S") {
                Show-PeerStatus
            }
        }
        Start-Sleep -Milliseconds 250
    }
} finally {
    if ($etProc -and -not $etProc.HasExited) {
        Write-Host "`n正在断开 EasyTier 隧道并清理后台进程..." -ForegroundColor Yellow
        try { $etProc.Kill() } catch {}
        try { $etProc.WaitForExit(2000) } catch {}
    }
    Write-Host "已安全断开连接。" -ForegroundColor Green
}
