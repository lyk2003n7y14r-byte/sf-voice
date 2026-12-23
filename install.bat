@echo off
chcp 65001 >nul
setlocal
cd /d "%~dp0"
echo 正在安装依赖（使用清华镜像加速）...
python -m pip install -r requirements.txt -i https://pypi.tuna.tsinghua.edu.cn/simple
if errorlevel 1 (
    echo 依赖安装失败，请检查 Python / 网络后重试。
    pause
    exit /b 1
)
if not exist "%~dp0config.json" (
    if not exist "%~dp0config.example.json" (
        echo 未找到 config.example.json，无法自动生成 config.json。
        pause
        exit /b 1
    )
    copy /y "%~dp0config.example.json" "%~dp0config.json" >nul
    if errorlevel 1 (
        echo 生成 config.json 失败，请检查目录写入权限。
        pause
        exit /b 1
    )
    echo 已生成 config.json，正在用记事本打开，请填入你的硅基流动 API Key 并保存。
    start "" notepad "%~dp0config.json"
) else (
    python -c "import json, sys; cfg = json.load(open(sys.argv[1], encoding='utf-8')); sys.exit(0 if (cfg.get('api_key') or '').strip() else 2)" "%~dp0config.json" 2>nul
    if errorlevel 2 (
        echo 检测到 config.json 中的 api_key 为空，正在用记事本打开，请填写并保存。
        start "" notepad "%~dp0config.json"
    ) else if errorlevel 1 (
        echo config.json 格式有误或无法读取，正在用记事本打开供你检查修复。
        start "" notepad "%~dp0config.json"
    ) else (
        echo 已检测到现有 config.json（已配置 api_key），跳过覆盖。
    )
)
echo 完成！双击 start.vbs 即可无黑框启动。
pause
