@echo off
chcp 65001 >nul
powershell -NoProfile -Command "Get-CimInstance Win32_Process | Where-Object { $_.CommandLine -like '*sf_voice.py*' } | ForEach-Object { Stop-Process -Id $_.ProcessId -Force }"
echo 已停止硅基语音听写。
