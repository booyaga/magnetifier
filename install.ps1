<#
magnetifier installer for Windows: a venv, your rules.toml, a check, and
optionally the installed Transmission set up for magnetifier.

    powershell -ExecutionPolicy Bypass -File install.ps1 [-Transmission] [-PeerPort <n>] [-WithZmq] [-Python <python.exe>]

-Transmission  finds the installed Transmission (transmission-qt.exe from the
               official Windows build, which has no daemon) and writes
               transmission\config\settings.json (RPC on 127.0.0.1:9091, no
               password, downloads into transmission\downloads, a fixed peer
               port, IPv6 bound to ::) and transmission\start-transmission.cmd,
               which starts it minimized with that configuration. Points
               rules.toml's staging_dir at that download folder when it is
               empty. Nothing is downloaded; if Transmission is not installed,
               it says where to get it. This Transmission is separate from one
               you may already use (its own configuration and port).
-PeerPort      the peer port for that Transmission (default 51424, so that it
               does not collide with a Transmission of your own on 51413).
-WithZmq       installs pyzmq into the venv (only for a magnetico zmq:// feed).
-Python        a specific python.exe (3.11 or newer); otherwise py -3, then python.

Safe to run again: it only creates what is missing.
#>
param([switch]$Transmission, [switch]$WithZmq, [string]$Python = "", [int]$PeerPort = 51424)
$ErrorActionPreference = "Stop"
Set-Location $PSScriptRoot

function Get-PythonVersion([string[]]$cmd) {
    try {
        $v = & $cmd[0] @($cmd[1..($cmd.Length)]) -c "import sys; print('%d.%d' % sys.version_info[:2]); sys.exit(0 if sys.version_info >= (3, 11) else 3)" 2>$null
        if ($LASTEXITCODE -eq 0) { return "$v" }
    } catch {}
    return $null
}

# -- python ---------------------------------------------------------------
$candidates = @()
if ($Python) { $candidates += ,@($Python) }
$candidates += ,@("py", "-3")
$candidates += ,@("python")
$candidates += ,@("python3")
$py = $null
foreach ($c in $candidates) {
    $ver = Get-PythonVersion $c
    if ($ver) { $py = $c; break }
}
if (-not $py) {
    Write-Host "Python 3.11 or newer was not found. Install it from python.org (tick 'py launcher') or pass -Python <python.exe>." -ForegroundColor Red
    exit 1
}
Write-Host "python $ver ($($py -join ' '))"

$venvPy = Join-Path $PSScriptRoot ".venv\Scripts\python.exe"
if (-not (Test-Path $venvPy)) {
    Write-Host "creating .venv"
    & $py[0] @($py[1..($py.Length)]) -m venv .venv
    if (-not (Test-Path $venvPy)) { Write-Host "venv creation failed" -ForegroundColor Red; exit 1 }
}
if ($WithZmq) {
    Write-Host "installing pyzmq"
    & $venvPy -m pip install -q -r requirements.txt
}

# -- settings file --------------------------------------------------------
if (-not (Test-Path "rules.toml")) {
    Copy-Item "rules.example.toml" "rules.toml"
    Write-Host "rules.toml created from rules.example.toml"
}

# -- tools on this machine --------------------------------------------------
foreach ($t in "7z", "7zz", "7za", "unrar", "transmission-daemon") {
    $c = Get-Command $t -ErrorAction SilentlyContinue
    if ($c) { Write-Host ("found   {0,-20} {1}" -f $t, $c.Source) } else { Write-Host ("missing {0}" -f $t) }
}

# -- transmission ------------------------------------------------------------
if ($Transmission) {
    $qt = $null
    $cmd = Get-Command transmission-qt -ErrorAction SilentlyContinue
    $places = @()
    if ($cmd) { $places += $cmd.Source }
    $places += "$env:ProgramFiles\Transmission\transmission-qt.exe"
    $places += "${env:ProgramFiles(x86)}\Transmission\transmission-qt.exe"
    $places += "$env:LOCALAPPDATA\Programs\Transmission\transmission-qt.exe"
    foreach ($p in $places) { if ($p -and (Test-Path $p)) { $qt = $p; break } }
    if (-not $qt) {
        Write-Host "Transmission is not installed. Get the official Windows build from https://transmissionbt.com/download (or: winget install Transmission.Transmission) and run this again." -ForegroundColor Yellow
    } else {
        $trDir = Join-Path $PSScriptRoot "transmission"
        $cfgDir = Join-Path $trDir "config"
        $dlDir = Join-Path $trDir "downloads"
        New-Item -ItemType Directory -Force $cfgDir, $dlDir | Out-Null
        $settings = Join-Path $cfgDir "settings.json"
        if (-not (Test-Path $settings)) {
            $s = [ordered]@{
                "rpc-enabled" = $true; "rpc-bind-address" = "127.0.0.1"; "rpc-port" = 9091
                "rpc-authentication-required" = $false
                "rpc-whitelist-enabled" = $true; "rpc-whitelist" = "127.0.0.1"; "rpc-host-whitelist-enabled" = $false
                "download-dir" = $dlDir; "incomplete-dir-enabled" = $false; "rename-partial-files" = $true
                "start-added-torrents" = $true; "trash-original-torrent-files" = $false; "watch-dir-enabled" = $false
                "dht-enabled" = $true; "pex-enabled" = $true; "utp-enabled" = $true; "lpd-enabled" = $false
                # A fixed port: with "peer-port-random-on-start" the 4.1 GUI ended up with its DHT/uTP socket
                # on another port than the peer port, and found no peers through the DHT at all.
                "peer-port" = $PeerPort; "peer-port-random-on-start" = $false; "port-forwarding-enabled" = $false
                # Written out on purpose: left unset, Transmission 4.1 binds trackers and web seeds to the
                # computer's global IPv6 address, and where that address is advertised but does not reach
                # the internet, every tracker with an AAAA record and every web seed stalls.
                "bind-address-ipv6" = "::"
                # magnetifier is the queue (max_active): Transmission's own would hold the sixth download back.
                "download-queue-enabled" = $false; "seed-queue-enabled" = $false
                "ratio-limit-enabled" = $false; "idle-seeding-limit-enabled" = $false; "encryption" = 1
                "user-has-given-informed-consent" = $true    # skips the GUI's first-run notice
            }
            [IO.File]::WriteAllText($settings, ($s | ConvertTo-Json), [Text.UTF8Encoding]::new($false))
            Write-Host "wrote $settings"
        }
        $starter = Join-Path $trDir "start-transmission.cmd"
        $lines = @(
            "@echo off",
            "rem Starts Transmission minimized with magnetifier's own configuration (RPC on 127.0.0.1:9091, downloads in transmission\downloads).",
            "start `"Transmission`" /min `"$qt`" --config-dir `"%~dp0config`" --minimized"
        )
        [IO.File]::WriteAllText($starter, ($lines -join "`r`n") + "`r`n", [Text.ASCIIEncoding]::new())
        Write-Host "wrote $starter  (transmission-qt: $qt)"
        $code = "import config`nc = config.load_config('rules.toml')`nif not c.transmission['staging_dir']:`n    c.transmission['staging_dir'] = r'''$dlDir'''`n    config.save_config(c)`n    print('rules.toml: staging_dir set to', c.transmission['staging_dir'])"
        & $venvPy -c $code
    }
}

# -- check ----------------------------------------------------------------
Write-Host ""
& $venvPy magnetifier.py check
Write-Host ""
Write-Host "next:"
if ($Transmission) {
    Write-Host "  transmission\start-transmission.cmd          (Transmission with RPC for magnetifier)"
    Write-Host "  When Windows asks whether Transmission may accept connections, allowing it lets peers reach you;"
    Write-Host "  downloading works either way. Close it with its window; magnetifier never closes it."
}
Write-Host "  .venv\Scripts\python.exe magnetifier.py run --dry-run    (crawl and log, send nothing)"
Write-Host "  .venv\Scripts\python.exe magnetifier.py run              (for real; the page is on http://127.0.0.1:5190/)"
