# Слага "Restart Claude Usage" на десктопа (+ hotkey Ctrl+Alt+U) -> tools\restart.ps1.
# Idempotent — пуска се пак без проблем, просто презаписва shortcut-а.
$restart = Join-Path $PSScriptRoot 'restart.ps1'
$desktop = [Environment]::GetFolderPath('Desktop')
$lnk = Join-Path $desktop 'Restart Claude Usage.lnk'

$sh = New-Object -ComObject WScript.Shell
$s = $sh.CreateShortcut($lnk)
$s.TargetPath = "$env:SystemRoot\System32\WindowsPowerShell\v1.0\powershell.exe"
$s.Arguments = "-NoProfile -ExecutionPolicy Bypass -File `"$restart`""
$s.WorkingDirectory = Split-Path $PSScriptRoot -Parent
$s.IconLocation = "$env:SystemRoot\System32\shell32.dll,238"
$s.Hotkey = 'CTRL+ALT+U'
$s.Description = 'Рестартира Claude usage дисплея'
$s.Save()
Write-Host "shortcut: $lnk (hotkey Ctrl+Alt+U)"
