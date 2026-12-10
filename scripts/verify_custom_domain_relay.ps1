# Verify KAMP-638 on Windows: custom-domain albums relay and index (KAMP-638).
#
# Runs the real daemon and the Electron relay against a throwaway copy of the
# state dir, then drives scripts\verify_custom_domain_relay.py. The dev daemon
# resolves its state dir from LOCALAPPDATA, so pointing that at a scratch folder
# keeps this run away from the real library.db (KAMP-737/788). The DB is
# copied with its -wal/-shm sidecars so the copy is current. The Bandcamp
# session is a DPAPI row tied to the Windows user, so it works from the copy.
# Downloads, if a sync starts any, land in scratch folders.
#
# Windows-only on purpose: macOS/Linux dev never uses the relay.
#
# Usage: powershell -File scripts\verify_custom_domain_relay.ps1 -Scratch <dir> [-Seconds 240]
# ASCII only: Windows PowerShell 5.1 reads .ps1 files in the system codepage.

param(
    [Parameter(Mandatory = $true)][string]$Scratch,
    [int]$Seconds = 240
)

$ErrorActionPreference = 'Stop'
$repo = Split-Path $PSScriptRoot -Parent
$python = Join-Path $repo '.venv\Scripts\python.exe'
$checker = Join-Path $repo 'scripts\verify_custom_domain_relay.py'
$realState = Join-Path $env:LOCALAPPDATA 'kamp'
$mpv = Join-Path $env:LOCALAPPDATA 'Programs\kamp\resources\mpv\mpv.exe'

function Test-Listening([int]$port) {
    $null -ne (Get-NetTCPConnection -LocalPort $port -State Listen -ErrorAction SilentlyContinue)
}

# Refuse to run next to a live Kamp: Electron would attach to the REAL daemon.
foreach ($port in 47483, 9222) {
    if (Test-Listening $port) { throw "port $port is in use - quit Kamp first" }
}
if (-not (Test-Path $mpv)) { throw "mpv not found at $mpv (set up the installed app first)" }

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
# at once as plain Node (KAMP-786). Collect names first: removing while
# enumerating env: fails partway in PowerShell 5.1.
$names = @(Get-ChildItem env: | Where-Object { $_.Name -like 'ELECTRON_*' -or $_.Name -like 'VSCODE_*' } |
    ForEach-Object { $_.Name })
foreach ($n in $names) { [Environment]::SetEnvironmentVariable($n, $null, 'Process') }

& $python -m kamp_daemon config set paths.watch_folder $watch
& $python -m kamp_daemon config set paths.library $library

& $python $checker prepare --state-dir $state
if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }

$stdout = Join-Path $Scratch 'daemon.stdout.log'
$stderr = Join-Path $Scratch 'daemon.stderr.log'
$daemon = Start-Process $python -ArgumentList '-m', 'kamp_daemon', '--log-level', 'DEBUG', 'daemon' `
    -WorkingDirectory $repo -WindowStyle Hidden -PassThru `
    -RedirectStandardOutput $stdout -RedirectStandardError $stderr
$electron = $null
$code = 1
try {
    $deadline = (Get-Date).AddSeconds(90)
    while (-not (Test-Listening 47483)) {
        if ($daemon.HasExited) { throw "daemon exited with code $($daemon.ExitCode)" }
        if ((Get-Date) -gt $deadline) { throw 'daemon did not start listening' }
        Start-Sleep -Milliseconds 500
    }
    Write-Output 'daemon up'

    # Electron's startServer() sees the port answering and reuses our daemon,
    # so Electron only supplies the relay.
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
    Start-Sleep -Seconds 20
    Write-Output 'electron up'

    & $python $checker check --state-dir $state --seconds $Seconds `
        --logs (Join-Path $state 'logs\daemon.log') $stderr `
        --out (Join-Path $Scratch 'report.json')
    $code = $LASTEXITCODE
}
finally {
    # The state is scratch, so a hard tree kill is fine (it also takes mpv).
    foreach ($p in $electron, $daemon) {
        if ($null -ne $p -and -not $p.HasExited) { & taskkill /T /F /PID $p.Id | Out-Null }
    }
}
exit $code
