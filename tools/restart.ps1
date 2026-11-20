# Рестарт на refresh loop-а с един клик (desktop shortcut-ът сочи тук).
# Убива текущия run.py (venv launcher + child-а му), пуска пак task-а
# ClaudeUsageDisplay и показва какво е станало — вкл. ако акаунтът е грешен,
# защото това рестарт НЕ го оправя (иска /login в CLI-я).
$ErrorActionPreference = 'Continue'
$repo = Split-Path $PSScriptRoot -Parent
$log = Join-Path $repo 'work\run.log'
$task = 'ClaudeUsageDisplay'

Write-Host '[restart] спирам loop-а...' -ForegroundColor Cyan
try { Stop-ScheduledTask -TaskName $task -ErrorAction Stop } catch {}

# venv python.exe е launcher, който пуска базовия python като child —
# убиваме и двата, само за run.py от ТОВА repo (не пипаме чужди python-и)
$venvPy = Join-Path $repo '.venv\Scripts\python.exe'
$procs = Get-CimInstance Win32_Process -Filter "Name like 'python%'"
$roots = $procs | Where-Object { $_.ExecutablePath -eq $venvPy -and $_.CommandLine -match 'run\.py' }
$kill = @($roots) + @($procs | Where-Object { $roots.ProcessId -contains $_.ParentProcessId })
foreach ($p in $kill) {
    try { Stop-Process -Id $p.ProcessId -Force -ErrorAction Stop; Write-Host "  убит PID $($p.ProcessId)" } catch {}
}
Start-Sleep -Seconds 2

$logStart = if (Test-Path $log) { (Get-Item $log).Length } else { 0 }
Write-Host '[restart] пускам наново...' -ForegroundColor Cyan
if (Get-ScheduledTask -TaskName $task -ErrorAction SilentlyContinue) {
    Start-ScheduledTask -TaskName $task
} else {
    # няма autostart task — пускаме start.cmd скрит
    Start-Process -FilePath (Join-Path $PSScriptRoot 'start.cmd') -WindowStyle Hidden
}

# изчакваме първия тик и показваме новите редове от лога
Write-Host '[restart] чакам първия кадър (до 40s)...' -ForegroundColor Cyan
$deadline = (Get-Date).AddSeconds(40)
$fresh = ''
while ((Get-Date) -lt $deadline) {
    Start-Sleep -Seconds 2
    if (-not (Test-Path $log)) { continue }
    $fs = [IO.File]::Open($log, 'Open', 'Read', 'ReadWrite')
    try {
        [void]$fs.Seek($logStart, 'Begin')
        $fresh = (New-Object IO.StreamReader($fs, [Text.Encoding]::UTF8)).ReadToEnd()
    } finally { $fs.Dispose() }
    if ($fresh -match '\[run\] \w+: (5h|screensaver)') { break }
}

Write-Host ''
if ($fresh) { $fresh.TrimEnd() -split "`r?`n" | Select-Object -Last 12 | ForEach-Object { Write-Host "  $_" } }
else { Write-Host '  (няма нови редове в run.log)' -ForegroundColor Yellow }
Write-Host ''

if ($fresh -match 'ВНИМАНИЕ: token-ът е на ([^\s,]+)') {
    Write-Host "[!] Екранът показва акаунта $($matches[1]) — не този, с който работиш." -ForegroundColor Red
    Write-Host '    Рестартът не помага за това: пусни `claude`, после /login с правилния акаунт.' -ForegroundColor Red
} elseif ($fresh -match '\[run\] \w+: (5h|screensaver)') {
    Write-Host '[restart] OK — дисплеят е обновен.' -ForegroundColor Green
} else {
    Write-Host '[restart] Не видях кадър за 40s — виж work\run.log.' -ForegroundColor Yellow
}
Write-Host ''
Read-Host 'Enter за затваряне'
