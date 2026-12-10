# Measure the download-size backfill on Windows against a throwaway state dir (KAMP-637).
#
# The dev daemon resolves its state dir from LOCALAPPDATA, so pointing that at a
# scratch folder keeps this run away from the real library.db (KAMP-737/788).
# The DB is copied with its -wal/-shm sidecars so the copy is current. The
# Bandcamp session is a DPAPI row tied to the Windows user, so it works from
# the copy. Downloads land in scratch folders, not the real library.
#
# We start the daemon ourselves at DEBUG; Electron's startServer() sees the port
# answering and reuses it, so Electron only supplies the Bandcamp relay.
#
# Usage: powershell -File scripts\measure_size_backfill.ps1 -Scratch <dir> [-Items 6] [-Seconds 180]
# ASCII only: Windows PowerShell 5.1 reads .ps1 files in the system codepage.

param(
    [Parameter(Mandatory = $true)][string]$Scratch,
    [int]$Items = 6,
    [int]$Seconds = 180,
    # Extra wait after Electron is up before queueing, so the queue can be driven
    # either into the startup burst (0) or after it has settled.
    [int]$SettleSeconds = 0
)

$ErrorActionPreference = 'Stop'
$repo = Split-Path $PSScriptRoot -Parent
$python = Join-Path $repo '.venv\Scripts\python.exe'
$realState = Join-Path $env:LOCALAPPDATA 'kamp'
$mpv = Join-Path $env:LOCALAPPDATA 'Programs\kamp\resources\mpv\mpv.exe'

function Test-Listening([int]$port) {
    $null -ne (Get-NetTCPConnection -LocalPort $port -State Listen -ErrorAction SilentlyContinue)
}

# Refuse to run next to a live Kamp: Electron would attach to the REAL daemon.
foreach ($port in 47483, 9222) {
    if (Test-Listening $port) { throw "port $port is in use - quit Kamp first" }
}
if (-not (Test-Path $mpv)) { throw "mpv not found at $mpv" }

if (Test-Path $Scratch) { Remove-Item -Recurse -Force $Scratch }
$local = Join-Path $Scratch 'LocalAppData'
$state = Join-Path $local 'kamp'
$watch = Join-Path $Scratch 'watch'
$library = Join-Path $Scratch 'library'
New-Item -ItemType Directory -Force $state, $watch, $library | Out-Null
Copy-Item (Join-Path $realState 'library.db*') $state

# Child processes inherit this environment.
$env:LOCALAPPDATA = $local
$env:KAMP_MPV_BIN = $mpv
# A VS Code terminal exports ELECTRON_RUN_AS_NODE, which makes Electron exit
# at once as plain Node (KAMP-786).
$names = @(Get-ChildItem env: | Where-Object { $_.Name -like 'ELECTRON_*' -or $_.Name -like 'VSCODE_*' } |
    ForEach-Object { $_.Name })
foreach ($n in $names) { [Environment]::SetEnvironmentVariable($n, $null, 'Process') }

& $python -m kamp_daemon config set paths.watch_folder $watch
& $python -m kamp_daemon config set paths.library $library

$daemon = Start-Process $python -ArgumentList '-m', 'kamp_daemon', '--log-level', 'DEBUG', 'daemon' `
    -WorkingDirectory $repo -WindowStyle Hidden -PassThru `
    -RedirectStandardOutput (Join-Path $Scratch 'daemon.stdout.log') `
    -RedirectStandardError (Join-Path $Scratch 'daemon.stderr.log')
$electron = $null
try {
    $deadline = (Get-Date).AddSeconds(90)
    while (-not (Test-Listening 47483)) {
        if ($daemon.HasExited) { throw "daemon exited with code $($daemon.ExitCode)" }
        if ((Get-Date) -gt $deadline) { throw 'daemon did not start listening' }
        Start-Sleep -Milliseconds 500
    }
    Write-Output 'daemon up'

    $ev = Join-Path $repo 'kamp_ui\node_modules\.bin\electron-vite.cmd'
    $electron = Start-Process $ev -ArgumentList 'preview', '--', '--remote-debugging-port=9222' `
        -WorkingDirectory (Join-Path $repo 'kamp_ui') -WindowStyle Hidden -PassThru `
        -RedirectStandardOutput (Join-Path $Scratch 'electron.stdout.log') `
        -RedirectStandardError (Join-Path $Scratch 'electron.stderr.log')
    $deadline = (Get-Date).AddSeconds(180)
    while (-not (Test-Listening 9222)) {
        if ((Get-Date) -gt $deadline) { throw 'electron did not come up' }
        Start-Sleep -Seconds 1
    }
    # Give main time to open the daemon WebSocket the relay rides on.
    Start-Sleep -Seconds (20 + $SettleSeconds)
    Write-Output 'electron up'

    & $python (Join-Path $repo 'scripts\measure_size_backfill.py') `
        --state-dir $state --items $Items --seconds $Seconds `
        --out (Join-Path $Scratch 'timeline.json')
}
finally {
    # The state is scratch, so a hard tree kill is fine (it also takes mpv).
    foreach ($p in $electron, $daemon) {
        if ($null -ne $p -and -not $p.HasExited) { & taskkill /T /F /PID $p.Id | Out-Null }
    }
}
