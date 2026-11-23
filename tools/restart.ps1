# Рестарт на loop-а под task-а ClaudeUsageDisplay. Пусни от ELEVATED PowerShell.
#   tools\restart.ps1         -> убива нашия run.py и стартира task-а (след промяна в кода)
#   tools\restart.ps1 -Stop   -> убива го и disable-ва task-а (трайно спиране)
# Stop-ScheduledTask не стига: убива само conhost, cmd/python оцеляват, task-ът става
# Ready и 10-минутният trigger вдига втори процес срещу същия COM порт.
param([switch]$Stop)
$ErrorActionPreference = 'Stop'
# Без elevation CommandLine/ExecutablePath на elevated run.py (task-ът е Highest) идват
# null -> филтърът долу не хваща нищо, спират се 0 процеса, а скриптът пише "Стартиран".
$principal = [Security.Principal.WindowsPrincipal][Security.Principal.WindowsIdentity]::GetCurrent()
if (-not $principal.IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)) {
    throw "Пусни от elevated PowerShell (Run as administrator) - иначе run.py не се вижда и нищо не се рестартира."
}
$task = 'ClaudeUsageDisplay'
$venv = Join-Path (Split-Path $PSScriptRoot -Parent) '.venv\'

if ($Stop) { Disable-ScheduledTask -TaskName $task | Out-Null }

# venv-ският python.exe е launcher, който пуска базовия интерпретатор като дете -> убиваме
# и двата. Филтърът по пътя до .venv-а пази чужди python процеси с run.py в командния ред.
$launchers = @(Get-CimInstance Win32_Process -Filter "Name='python.exe'" |
    Where-Object { $_.ExecutablePath -like "$venv*" -and $_.CommandLine -match '\srun\.py(\s|$)' })
$victims = @($launchers | ForEach-Object { Get-CimInstance Win32_Process -Filter "ParentProcessId=$($_.ProcessId)" }) + $launchers
foreach ($p in $victims) { Stop-Process -Id $p.ProcessId -Force -ErrorAction SilentlyContinue }
Write-Host "Спрени процеси: $($victims.Count)"

if ($Stop) {
    Write-Host "Task-ът е disabled. Пусни го пак с: tools\restart.ps1"
    return
}

Enable-ScheduledTask -TaskName $task | Out-Null
# start.cmd довършва (ред [start] в лога), а докато task-ът е Running, IgnoreNew глътва старта
$deadline = (Get-Date).AddSeconds(30)
while ((Get-ScheduledTask -TaskName $task).State -eq 'Running') {
    if ((Get-Date) -gt $deadline) { throw "Task-ът е още Running след 30 s — нещо държи конзолата му." }
    Start-Sleep -Milliseconds 500
}
Start-ScheduledTask -TaskName $task
Write-Host "Стартиран. Лог: Get-Content work\run.log -Tail 15 -Wait -Encoding UTF8"
