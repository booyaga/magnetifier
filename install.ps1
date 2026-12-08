<#
magnetifier installer for Windows: a venv, your rules.toml, a check, and
optionally magnetifier's own Transmission.

    powershell -ExecutionPolicy Bypass -File install.ps1 [-Transmission] [-PeerPort <n>] [-WithZmq] [-Python <python.exe>]

-Transmission  puts magnetifier's own Transmission in place: the daemon of the
               official 4.1.4 release, from its MSI, unpacked into
               transmission\4.1.4 (nothing is installed in Windows; the file's
               hash is checked), and sets rules.toml to use it: own = true, the
               url on 127.0.0.1:9092 when it was the usual 9091, and the peer
               port. run starts and stops it. A Transmission you already have is
               left alone.
-PeerPort      the peer port of that Transmission (default 51424, so that it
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
foreach ($t in "7z", "7zz", "7za", "unrar") {
    $c = Get-Command $t -ErrorAction SilentlyContinue
    if ($c) { Write-Host ("found   {0,-20} {1}" -f $t, $c.Source) } else { Write-Host ("missing {0}" -f $t) }
}

# -- magnetifier's own transmission --------------------------------------------
if ($Transmission) {
    & $venvPy magnetifier.py transmission install
    if ($LASTEXITCODE -ne 0) { Write-Host "magnetifier's own Transmission was not put in place (see above)" -ForegroundColor Red; exit 1 }
    $code = "import config, own_transmission as o`nc = config.load_config('rules.toml')`nt = c.transmission`nchanged = []`nif not t['own']:`n    t['own'] = True; changed.append('own = true')`nif t['url'] == config.TRANSMISSION['url']:`n    t['url'] = o.EXAMPLE_URL; changed.append('url ' + o.EXAMPLE_URL)`nif t['peer_port'] != $PeerPort`:`n    t['peer_port'] = $PeerPort; changed.append('peer_port = $PeerPort')`nif changed:`n    config.save_config(c)`n    print('rules.toml: ' + ', '.join(changed))"
    & $venvPy -c $code
    if ($LASTEXITCODE -ne 0) { Write-Host "rules.toml was not changed (see above); set own = true under [transmission] yourself" -ForegroundColor Red; exit 1 }
    # 0.2.2 to 0.4.1 started the installed GUI with this; magnetifier now starts its own Transmission.
    $starter = Join-Path $PSScriptRoot "transmission\start-transmission.cmd"
    if (Test-Path $starter) {
        Remove-Item $starter
        Write-Host "removed transmission\start-transmission.cmd: run starts magnetifier's own Transmission now"
    }
}

# -- check ----------------------------------------------------------------
Write-Host ""
& $venvPy magnetifier.py check
Write-Host ""
Write-Host "next:"
Write-Host "  .venv\Scripts\python.exe magnetifier.py run              (crawl, store, download; the page is on http://127.0.0.1:5190/)"
Write-Host "  .venv\Scripts\python.exe magnetifier.py run --dry-run    (crawl and log only: nothing is downloaded)"
if ($Transmission) {
    Write-Host "  run starts magnetifier's own Transmission and stops it again. When Windows asks whether"
    Write-Host "  transmission-daemon may accept connections, allowing it lets peers reach you; downloading works either way."
}
