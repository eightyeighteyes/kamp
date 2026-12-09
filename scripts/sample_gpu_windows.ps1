<#
.SYNOPSIS
KAMP-778: sample GPU 3D-engine and CPU load while a Now Playing background runs,
then summarise the runs into a markdown table. The Windows counterpart of
summarize_powermetrics.py (KAMP-776).

.DESCRIPTION
One run per variant, 1 s samples:

    .\scripts\sample_gpu_windows.ps1 -Variant borealis -OutDir $env:TEMP\kamp-778
    .\scripts\sample_gpu_windows.ps1 -Summarize -OutDir $env:TEMP\kamp-778

Columns written per sample:
  total3d  Busiest 3D engine on Kamp's adapter, all processes. This is Task
           Manager's "3D" graph, and the figure comparable to the Mac's GPU busy.
  kamp3d   The 3D share of Kamp's own processes. Chromium renders in the
           --type=gpu-process child, not the renderer, so every Kamp pid counts.
  dwm3d    The desktop compositor's 3D share. It composites Kamp's window, so
           part of a background's cost lands here, not in kamp3d.
  kampCpu  CPU of all Kamp processes, as % of the whole machine (all logical
           cores), so it reads on the same scale as Task Manager's CPU column.

Counter paths are the English names, so this assumes English Windows. Kept
ASCII-only: Windows PowerShell 5.1 reads scripts as CP1252.
#>
[CmdletBinding()]
param(
    [string]$Variant,
    [int]$Seconds = 60,
    [string]$OutDir = (Join-Path $env:TEMP 'kamp-778'),
    [switch]$Summarize,
    # Packaged builds run as kamp.exe; `npm start` runs electron.exe.
    [string[]]$ProcessNames = @('kamp.exe', 'electron.exe')
)

$ErrorActionPreference = 'Stop'
$inv = [System.Globalization.CultureInfo]::InvariantCulture

function Get-KampProcesses {
    $names = ($ProcessNames | ForEach-Object { "Name='$_'" }) -join ' OR '
    $procs = @(Get-CimInstance Win32_Process -Filter $names)
    foreach ($p in $procs) {
        $role = 'browser'
        if ($p.CommandLine -match '--type=(\S+)') { $role = $Matches[1] }
        [pscustomobject]@{ Pid = [int]$p.ProcessId; Role = $role }
    }
}

function Get-DwmPids {
    @(Get-CimInstance Win32_Process -Filter "Name='dwm.exe'" | ForEach-Object { [int]$_.ProcessId })
}

function Read-Sample([int[]]$kampPids, [int[]]$dwmPids) {
    # One call per sample: Get-Counter takes two raw readings SampleInterval apart,
    # so this blocks ~1 s, and the wildcards re-expand every time, which picks up
    # processes (and GPU engine instances) that started since the last sample.
    $paths = @('\GPU Engine(*engtype_3D)\Utilization Percentage')
    foreach ($n in $ProcessNames) {
        $paths += ('\Process V2({0}*)\% Processor Time' -f [IO.Path]::GetFileNameWithoutExtension($n))
    }
    $set = Get-Counter -Counter $paths -SampleInterval 1 -MaxSamples 1 -ErrorAction SilentlyContinue
    if (-not $set) { return $null }

    $engines = @{}   # "luid|eng" -> summed utilisation over every process
    $kampByLuid = @{}
    $dwmByLuid = @{}
    $cpu = 0.0
    foreach ($s in $set.CounterSamples) {
        $name = $s.InstanceName
        if ($s.Path -like '*gpu engine*') {
            if ($name -notmatch '^pid_(\d+)_luid_(0x[0-9a-f]+_0x[0-9a-f]+)_phys_\d+_eng_(\d+)_') { continue }
            $procId = [int]$Matches[1]; $luid = $Matches[2]; $key = "$luid|$($Matches[3])"
            $engines[$key] = [double]$engines[$key] + $s.CookedValue
            if ($kampPids -contains $procId) { $kampByLuid[$luid] = [double]$kampByLuid[$luid] + $s.CookedValue }
            if ($dwmPids -contains $procId) { $dwmByLuid[$luid] = [double]$dwmByLuid[$luid] + $s.CookedValue }
        }
        elseif ($name -match ':(\d+)$' -and $kampPids -contains [int]$Matches[1]) {
            # Process V2 instances are "name:pid", stable across restarts of siblings.
            $cpu += $s.CookedValue
        }
    }

    # Kamp's adapter is the one its processes use most. On a hybrid laptop this keeps
    # the iGPU and dGPU from being mixed; with Kamp idle, fall back to the busiest.
    $luid = $null
    if ($kampByLuid.Count) {
        $luid = ($kampByLuid.GetEnumerator() | Sort-Object Value -Descending | Select-Object -First 1).Key
    }
    $total = 0.0
    foreach ($e in $engines.GetEnumerator()) {
        if ($luid -and -not $e.Key.StartsWith("$luid|")) { continue }
        if ($e.Value -gt $total) { $total = $e.Value }
    }
    [pscustomobject]@{
        total3d = [math]::Min(100.0, $total)
        kamp3d  = if ($luid) { [double]$kampByLuid[$luid] } else { 0.0 }
        dwm3d   = if ($luid) { [double]$dwmByLuid[$luid] } else { [double]($dwmByLuid.Values | Measure-Object -Sum).Sum }
        kampCpu = $cpu / [Environment]::ProcessorCount
    }
}

function Format-Num([double]$v) { $v.ToString('0.00', $inv) }

function Invoke-Run {
    if (-not $Variant) { throw 'Pass -Variant <name> (or -Summarize).' }
    New-Item -ItemType Directory -Force -Path $OutDir | Out-Null
    $out = Join-Path $OutDir "$Variant.csv"

    $procs = @(Get-KampProcesses)
    if (-not $procs) {
        Write-Warning "No $($ProcessNames -join '/') process found: kamp3d and kampCpu will read 0."
    }
    else {
        Write-Host 'Kamp processes:'
        $procs | Sort-Object Role | ForEach-Object { Write-Host ('  {0,-8} {1}' -f $_.Pid, $_.Role) }
        if (-not ($procs | Where-Object Role -eq 'gpu-process')) {
            Write-Warning 'No --type=gpu-process child: is hardware acceleration off (KAMP_DISABLE_GPU)?'
        }
    }
    $kampPids = @($procs | ForEach-Object { $_.Pid })
    $dwmPids = Get-DwmPids

    Write-Host "Sampling '$Variant' for $Seconds s -> $out"
    $rows = New-Object System.Collections.Generic.List[object]
    for ($i = 0; $i -lt $Seconds; $i++) {
        $s = Read-Sample $kampPids $dwmPids
        if (-not $s) { continue }
        $rows.Add([pscustomobject]@{
                t       = (Get-Date).ToString('HH:mm:ss', $inv)
                total3d = Format-Num $s.total3d
                kamp3d  = Format-Num $s.kamp3d
                dwm3d   = Format-Num $s.dwm3d
                kampCpu = Format-Num $s.kampCpu
            })
        Write-Progress -Activity $Variant -Status ("total3d {0}%  kamp3d {1}%" -f $rows[-1].total3d, $rows[-1].kamp3d) -PercentComplete (100 * ($i + 1) / $Seconds)
    }
    Write-Progress -Activity $Variant -Completed
    $rows | Export-Csv -NoTypeInformation -Path $out
    Write-Host "Wrote $($rows.Count) samples."
}

function Get-Stat([double[]]$vals) {
    $n = $vals.Count
    if (-not $n) { return '-' }
    $mean = ($vals | Measure-Object -Average).Average
    $sd = 0.0
    if ($n -gt 1) {
        $ss = 0.0
        foreach ($v in $vals) { $ss += ($v - $mean) * ($v - $mean) }
        $sd = [math]::Sqrt($ss / ($n - 1))
    }
    '{0} +/- {1}' -f (Format-Num $mean), (Format-Num $sd)
}

function Invoke-Summarize {
    # Run order, not name order, so the table reads as the session did.
    $files = @(Get-ChildItem -Path $OutDir -Filter '*.csv' | Sort-Object LastWriteTime)
    if (-not $files) { Write-Host "no .csv files in $OutDir"; return }
    $cols = @('total3d', 'kamp3d', 'dwm3d', 'kampCpu')
    Write-Host ('| variant | n | ' + ($cols -join ' | ') + ' |')
    Write-Host ('|---|---|' + ('---|' * $cols.Count))
    foreach ($f in $files) {
        $rows = @(Import-Csv $f.FullName)
        $cells = foreach ($c in $cols) {
            Get-Stat ([double[]]@($rows | ForEach-Object { [double]::Parse($_.$c, $inv) }))
        }
        Write-Host ('| {0} | {1} | {2} |' -f $f.BaseName, $rows.Count, ($cells -join ' | '))
    }
}

if ($Summarize) { Invoke-Summarize } else { Invoke-Run }
