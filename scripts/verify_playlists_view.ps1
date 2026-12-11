# Verify Playlists as a top-level view (KAMP-795) against the real app.
#
# Starts a daemon on a scratch state dir (LOCALAPPDATA pointed at a copy of
# library.db with its -wal/-shm sidecars, KAMP-737/788) and Electron on a
# scratch userData (--user-data-dir), so neither the real library nor the real
# renderer localStorage is touched: the driver rewrites the saved panel layout.
# The run aborts unless Electron demonstrably wrote into the scratch userData.
#
# Usage:
#   powershell -File scripts\verify_playlists_view.ps1 -Scratch <dir>
#   powershell -File scripts\verify_playlists_view.ps1 -Scratch <dir> -Control -DaemonRoot <tree>
# -Control is the positive control: it starts only the daemon, from -DaemonRoot
# (e.g. a `git worktree` of a build before KAMP-795), and expects
# POST /api/v1/ui/active-view {"view":"playlists"} to be rejected with 422.
# ASCII only: Windows PowerShell 5.1 reads .ps1 files in the system codepage.

param(
    [Parameter(Mandatory = $true)][string]$Scratch,
    [switch]$Control,
    [string]$DaemonRoot = ''
)

$ErrorActionPreference = 'Stop'
$repo = Split-Path $PSScriptRoot -Parent
if ($DaemonRoot -eq '') { $DaemonRoot = $repo }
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
$userData = Join-Path $Scratch 'userData'
New-Item -ItemType Directory -Force $state, $userData | Out-Null
Copy-Item (Join-Path $realState 'library.db*') $state

$env:LOCALAPPDATA = $local
$env:KAMP_MPV_BIN = $mpv
# A VS Code terminal exports ELECTRON_RUN_AS_NODE (KAMP-786).
$names = @(Get-ChildItem env: | Where-Object { $_.Name -like 'ELECTRON_*' -or $_.Name -like 'VSCODE_*' } |
    ForEach-Object { $_.Name })
foreach ($n in $names) { [Environment]::SetEnvironmentVariable($n, $null, 'Process') }

# -m runs the package from the working directory, so -DaemonRoot picks the tree.
$daemon = Start-Process $python -ArgumentList '-m', 'kamp_daemon', 'daemon' `
    -WorkingDirectory $DaemonRoot -WindowStyle Hidden -PassThru `
    -RedirectStandardOutput (Join-Path $Scratch 'daemon.stdout.log') `
    -RedirectStandardError (Join-Path $Scratch 'daemon.stderr.log')
$electron = $null
$code = 1
try {
    $deadline = (Get-Date).AddSeconds(90)
    while (-not (Test-Listening 47483)) {
        if ($daemon.HasExited) { throw "daemon exited with code $($daemon.ExitCode)" }
        if ((Get-Date) -gt $deadline) { throw 'daemon did not start listening' }
        Start-Sleep -Milliseconds 500
    }
    Write-Output "daemon up (from $DaemonRoot)"
    $token = (Get-Content (Join-Path $state '.token') -Raw).Trim()

    if ($Control) {
        try {
            Invoke-RestMethod -Method Post -Uri 'http://127.0.0.1:47483/api/v1/ui/active-view' `
                -Headers @{ 'X-Kamp-Token' = $token } -ContentType 'application/json' `
                -Body '{"view":"playlists"}' | Out-Null
            Write-Output 'CONTROL FAIL  the old daemon accepted view=playlists'
        }
        catch {
            $status = [int]$_.Exception.Response.StatusCode
            if ($status -eq 422) { Write-Output 'CONTROL PASS  the old daemon rejects view=playlists (422)'; $code = 0 }
            else { Write-Output "CONTROL FAIL  unexpected status $status" }
        }
        return
    }

    $ev = Join-Path $repo 'kamp_ui\node_modules\.bin\electron-vite.cmd'
    $electron = Start-Process $ev -ArgumentList 'preview', '--', '--remote-debugging-port=9222', "--user-data-dir=$userData" `
        -WorkingDirectory (Join-Path $repo 'kamp_ui') -WindowStyle Hidden -PassThru `
        -RedirectStandardOutput (Join-Path $Scratch 'electron.stdout.log') `
        -RedirectStandardError (Join-Path $Scratch 'electron.stderr.log')
    $deadline = (Get-Date).AddSeconds(240)
    while (-not (Test-Listening 9222)) {
        if ((Get-Date) -gt $deadline) { throw 'electron did not come up' }
        Start-Sleep -Seconds 1
    }
    # Guard the user's real localStorage: proceed only once Chromium has
    # created its storage under the scratch userData.
    $deadline = (Get-Date).AddSeconds(60)
    while (-not (Test-Path (Join-Path $userData 'Local Storage'))) {
        if ((Get-Date) -gt $deadline) { throw "Electron ignored --user-data-dir; refusing to touch the real localStorage" }
        Start-Sleep -Seconds 1
    }
    Write-Output 'electron up on scratch userData'

    & node (Join-Path $repo 'scripts\drive_playlists_view.mjs') --state-dir $state
    $code = $LASTEXITCODE
}
finally {
    foreach ($p in $electron, $daemon) {
        if ($null -ne $p -and -not $p.HasExited) { & taskkill /T /F /PID $p.Id | Out-Null }
    }
}
exit $code
