@echo off
chcp 65001 >nul
powershell -NoProfile -Command "$script = [IO.Path]::GetFullPath((Join-Path '%~dp0' 'sf_voice.py')); $procs = Get-CimInstance Win32_Process | Where-Object { $_.ProcessId -ne $PID -and $_.Name -match '^pythonw?\.exe$' -and $_.CommandLine -and $_.CommandLine.IndexOf($script, [StringComparison]::OrdinalIgnoreCase) -ge 0 }; if ($procs) { $procs | ForEach-Object { Stop-Process -Id $_.ProcessId -Force }; Write-Host ('已停止 ' + @($procs).Count + ' 个 sf-voice 进程。') } else { Write-Host '未发现当前目录的 sf-voice 进程。' }"
