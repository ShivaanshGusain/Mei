<#
run_and_watch.ps1

Launches Mei (TUI or headless) normally in its own window, while this script
watches its run log (logs/run_<timestamp>.log, from Mei/core/run_logger.py)
in the background. If the log goes quiet for too long while the process is
still alive and py-spy is installed (this script never installs it), it
captures a py-spy dump of EVERY thread's stack into <log dir>/hang_dumps --
so a hang produces an actual stack trace on disk, without you needing to
notice in time and run py-spy yourself mid-freeze. Without py-spy, the
in-process stack dumps below are what a hang leaves.

Mei's run_logger.py also writes a periodic faulthandler stack dump of every
thread every ~20s into logs/run_<timestamp>_stacks.log, in-process -- that one
needs no external tool or admin rights at all, and is often the fastest way
to see exactly where a hang is. Mei does that only with MEI_STACK_DUMPS=1
(off by default since the dumper was writing when the TUI crashed natively,
2026-12-16); this script sets it for the Mei process it launches, not for
your shell.

Mei also always writes logs/run_<timestamp>_crash.log (faulthandler.enable,
in-process): the Python stack of the thread that crashed natively (access
violation, abort, ...). It is removed at exit when empty. On Windows it can
also catch an access violation that was handled and the run went on, so a
non-empty one is a lead, not proof of a crash. The summary below names it.

When MEI_LOG_DIR is set (not empty) in this shell, Mei writes its logs there
instead of logs/ (Mei/core/run_logger.py), so this script creates, watches
and summarises that folder instead, and puts its own hang dumps and Procmon
trace there too. A relative MEI_LOG_DIR is relative to the repo root, as for
Mei, which starts there.

It can also optionally drive Sysinternals Process Monitor for OS-level
"what process/file/registry activity happened" tracing, and ProcDump for a
full memory dump as a heavier fallback if py-spy's dumps aren't enough -- both
off by default (see $procmonPath / $procdumpPath below).

Usage (from the repo root, in a normal PowerShell prompt):
    .\run_and_watch.ps1                    # headless (default)
    .\run_and_watch.ps1 -Mode tui           # TUI
    .\run_and_watch.ps1 -StallSeconds 90    # widen the "is it hung" threshold

Notes:
  - Run as Administrator if py-spy fails to attach ("permission denied" is
    the usual symptom otherwise).
  - In headless mode, going quiet just because you haven't typed the next
    command yet will ALSO trigger a dump (it can't tell "waiting for you"
    apart from "actually stuck") -- that's expected, not a bug. Bump
    -StallSeconds up if that gets noisy for how you work.
  - Ctrl+C stops this watcher; Mei itself keeps running in its own window.
#>

param(
    [ValidateSet("headless", "tui")]
    [string]$Mode = "headless",
    [int]$StallSeconds = 60,
    [int]$PollSeconds = 5
)

$ErrorActionPreference = "Stop"
$root = $PSScriptRoot
Set-Location $root

# ---- 0. Sanity checks -------------------------------------------------------
$python = Join-Path $root ".venv\Scripts\python.exe"
if (-not (Test-Path $python)) {
    Write-Error "Could not find $python -- run this from the Mei repo root with .venv already set up."
    exit 1
}

# py-spy is optional and never installed from here (1a-g4: the install ran on
# every launch, since .venv\Scripts is not on PATH).
$havePySpy = [bool](Get-Command py-spy -ErrorAction SilentlyContinue)
if (-not $havePySpy) {
    Write-Host "py-spy not found -- hang dumps will rely on Mei's in-process stack dumps (MEI_STACK_DUMPS=1, run_<ts>_stacks.log). For py-spy dumps too, install it so that 'py-spy' runs in this shell (e.g. pipx install py-spy) and re-run." -ForegroundColor DarkYellow
}

# Mei's log folder: MEI_LOG_DIR when set (not empty), else logs (relative to
# Mei's working folder, which is this one); see run_logger.logs_dir().
$logDir = "logs"
if ($env:MEI_LOG_DIR) {
    $logDir = $env:MEI_LOG_DIR
    Write-Host "MEI_LOG_DIR is set: using $logDir instead of logs" -ForegroundColor Cyan
}
$hangDir = Join-Path $logDir "hang_dumps"
function Get-FullPath([string]$p) {
    if ([System.IO.Path]::IsPathRooted($p)) { return $p }
    return (Join-Path $root $p)
}

New-Item -ItemType Directory -Force -Path $logDir | Out-Null
# $hangDir is created only when a dump is about to be written there.

# ---- 1. Optional: Process Monitor for OS-level activity tracing -------------
# Download Sysinternals Suite and point this at Procmon64.exe to enable.
# Left disabled by default (path won't exist) rather than guessing your setup.
$procmonPath = "C:\Sysinternals\Procmon64.exe"
$procmonTrace = Join-Path $logDir ("procmon_{0}.pml" -f (Get-Date -Format "yyyyMMdd_HHmmss"))
$procmonProc = $null
if (Test-Path $procmonPath) {
    Write-Host "Starting Process Monitor -> $procmonTrace" -ForegroundColor Cyan
    $procmonProc = Start-Process -FilePath $procmonPath `
        -ArgumentList "/AcceptEula", "/Quiet", "/Minimized", "/BackingFile", (Get-FullPath $procmonTrace) `
        -PassThru
} else {
    Write-Host "Process Monitor not found at $procmonPath -- skipping OS-level tracing. (Download Sysinternals Suite and edit `$procmonPath in this script to enable.)" -ForegroundColor DarkYellow
}

# ---- 1b. Optional: ProcDump as a second stall-capture method alongside py-spy
# A full memory dump (-ma) is much heavier than a py-spy stack dump (can be
# multi-GB with local models loaded), so this stays off by default too -- only
# reach for it if py-spy's dumps aren't enough to explain a hang (e.g. it's
# stuck inside a native extension with no Python frame active).
$procdumpPath = "C:\Sysinternals\procdump.exe"
$useProcdump = Test-Path $procdumpPath
if (-not $useProcdump) {
    Write-Host "ProcDump not found at $procdumpPath -- no full memory dumps on stall. (Edit `$procdumpPath to enable them.)" -ForegroundColor DarkYellow
}

# ---- 2. Launch Mei in its own window ----------------------------------------
$startBefore = Get-Date
$appArgs = if ($Mode -eq "headless") { @("app.py", "--headless") } else { @("app.py") }

Write-Host "Launching Mei ($Mode) with periodic stack dumps (MEI_STACK_DUMPS=1)..." -ForegroundColor Cyan
# The child copies this environment when it starts; put the shell's own value
# back right after, so a later Mei started from this shell is not affected.
$prevStackDumps = $env:MEI_STACK_DUMPS
$env:MEI_STACK_DUMPS = "1"
try {
    $meiProc = Start-Process -FilePath $python -ArgumentList $appArgs -PassThru
} finally {
    if ($null -eq $prevStackDumps) {
        Remove-Item Env:MEI_STACK_DUMPS -ErrorAction SilentlyContinue
    } else {
        $env:MEI_STACK_DUMPS = $prevStackDumps
    }
}
Write-Host "Mei PID: $($meiProc.Id)"

# ---- 3. Find the run log this process just created --------------------------
# run_<ts>_stacks.log and run_<ts>_crash.log match run_*.log too: never watch those.
$sideLogs = '_(stacks|crash)\.log$'
$logFile = $null
for ($i = 0; $i -lt 20 -and -not $logFile; $i++) {
    Start-Sleep -Seconds 1
    $candidate = Get-ChildItem (Join-Path $logDir "run_*.log") -ErrorAction SilentlyContinue |
        Where-Object { $_.LastWriteTime -ge $startBefore -and $_.Name -notmatch $sideLogs } |
        Sort-Object LastWriteTime -Descending | Select-Object -First 1
    if ($candidate) { $logFile = $candidate.FullName }
}
if (-not $logFile) {
    Write-Warning "Could not find a $(Join-Path $logDir 'run_*.log') file yet -- the watchdog will keep looking as it polls."
}
Write-Host "Watching log: $logFile"
Write-Host "Stall threshold: ${StallSeconds}s (checked every ${PollSeconds}s). Ctrl+C stops watching; Mei keeps running."

# ---- 4. Watchdog loop --------------------------------------------------------
$dumpCount = 0
$procdumpTaken = $false
try {
    while (-not $meiProc.HasExited) {
        Start-Sleep -Seconds $PollSeconds

        if (-not $logFile) {
            $candidate = Get-ChildItem (Join-Path $logDir "run_*.log") -ErrorAction SilentlyContinue |
                Where-Object { $_.LastWriteTime -ge $startBefore -and $_.Name -notmatch $sideLogs } |
                Sort-Object LastWriteTime -Descending | Select-Object -First 1
            if ($candidate) { $logFile = $candidate.FullName }
            continue
        }

        $lastWrite = (Get-Item $logFile).LastWriteTime
        $quietFor = (Get-Date) - $lastWrite

        if ($quietFor.TotalSeconds -ge $StallSeconds) {
            if ($havePySpy) {
                $dumpCount++
                New-Item -ItemType Directory -Force -Path $hangDir | Out-Null
                $dumpPath = Join-Path $hangDir ("hang_{0}_{1}.log" -f (Get-Date -Format "yyyyMMdd_HHmmss"), $dumpCount)
                Write-Host "No output for $([int]$quietFor.TotalSeconds)s -- capturing py-spy dump #$dumpCount -> $dumpPath" -ForegroundColor Red
                try {
                    & py-spy dump --pid $meiProc.Id *> $dumpPath
                } catch {
                    Write-Warning "py-spy dump failed: $_. Try re-running this script as Administrator."
                }
            } else {
                Write-Host "No output for $([int]$quietFor.TotalSeconds)s -- no py-spy; see the in-process stack dumps (run_<ts>_stacks.log next to the run log)." -ForegroundColor Red
            }

            # Full memory dump only once per run, and only if ProcDump is
            # available -- heavy (can be multi-GB with local models loaded),
            # so this is a "py-spy wasn't enough" fallback, not the default.
            if ($useProcdump -and -not $procdumpTaken) {
                $procdumpTaken = $true
                New-Item -ItemType Directory -Force -Path $hangDir | Out-Null
                $dmpPath = Join-Path $hangDir ("mei-hang_{0}.dmp" -f (Get-Date -Format "yyyyMMdd_HHmmss"))
                Write-Host "Also capturing a full ProcDump memory dump -> $dmpPath (this can take a while and produce a large file)" -ForegroundColor Red
                try {
                    & $procdumpPath -ma $meiProc.Id (Get-FullPath $dmpPath)
                } catch {
                    Write-Warning "ProcDump failed: $_. Try re-running this script as Administrator."
                }
            }

            # Back off so a genuinely stuck process doesn't get spammed with
            # a dump every single poll interval.
            Start-Sleep -Seconds ([Math]::Max($StallSeconds, 30))
        }
    }
    Write-Host "Mei process exited (code $($meiProc.ExitCode))." -ForegroundColor Cyan
} finally {
    if ($procmonProc -and -not $procmonProc.HasExited) {
        Write-Host "Stopping Process Monitor..." -ForegroundColor Cyan
        Start-Process -FilePath $procmonPath -ArgumentList "/Terminate" -Wait
    }
    Write-Host ""
    Write-Host "=== Summary ===" -ForegroundColor Green
    Write-Host "Run log:          $logFile"
    $stacksGuess = if ($logFile) { [System.IO.Path]::ChangeExtension($logFile, $null).TrimEnd('.') + "_stacks.log" } else { $null }
    if ($stacksGuess -and (Test-Path $stacksGuess)) {
        Write-Host "Periodic stacks:  $stacksGuess  (faulthandler -- every thread's exact line, every ~20s)"
    } elseif ($logFile) {
        Write-Host "Periodic stacks:  none written (needs MEI_STACK_DUMPS=1 in Mei's environment)" -ForegroundColor DarkYellow
    }
    $crashGuess = if ($logFile) { [System.IO.Path]::ChangeExtension($logFile, $null).TrimEnd('.') + "_crash.log" } else { $null }
    if ($crashGuess -and (Test-Path $crashGuess) -and (Get-Item $crashGuess -ErrorAction SilentlyContinue).Length -gt 0) {
        Write-Host "Crash trace:      $crashGuess  (faulthandler -- the crashing thread's Python stack)" -ForegroundColor Red
    }
    Get-ChildItem (Join-Path $hangDir "hang_*.log") -ErrorAction SilentlyContinue | ForEach-Object {
        Write-Host "py-spy dump:      $($_.FullName)"
    }
    Get-ChildItem (Join-Path $hangDir "mei-hang_*.dmp") -ErrorAction SilentlyContinue | ForEach-Object {
        Write-Host "ProcDump memory:  $($_.FullName)"
    }
    if (Test-Path $procmonTrace) {
        Write-Host "Procmon trace:    $procmonTrace  (open with Process Monitor)"
    }
}
