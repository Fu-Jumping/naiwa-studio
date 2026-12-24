@echo off
chcp 65001 >nul
cd /d "%~dp0"
echo =========================================
echo   Naiwa Studio 本地创作工作台启动中...
echo =========================================
where python >nul 2>nul
if errorlevel 1 (
  echo [提示] 未检测到 Python，请先安装 Python 3.12+ 后再启动。
  pause
  exit /b 1
)
python -c "import PIL, requests" >nul 2>nul
if errorlevel 1 (
  echo [首次启动] 正在自动安装轻量依赖 Pillow 与 requests...
  python -m pip install -r requirements.txt
)
python start.py --port 8765
pause
