@echo off
chcp 65001 >nul
setlocal
cd /d "%~dp0"
echo 正在安装依赖（使用清华镜像加速）...
python -m pip install -r requirements.txt -i https://pypi.tuna.tsinghua.edu.cn/simple
if not exist "config.json" (
    copy "config.example.json" "config.json" >nul
    echo 已生成 config.json，请填入你的硅基流动 API Key。
    notepad "config.json"
)
echo 完成！双击 start.vbs 即可无黑框启动。
pause
