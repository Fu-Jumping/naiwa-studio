@echo off
setlocal
chcp 65001 >nul
set PYTHONUTF8=1
pushd "%~dp0" || (
  echo [错误] 无法切换到程序所在目录。
  pause
  exit /b 1
)
echo =========================================
echo   Naiwa Studio 本地创作工作台启动中...
echo =========================================

set "PY_CMD="
python -c "import sys; raise SystemExit(0 if sys.version_info >= (3, 12) else 1)" >nul 2>nul
if not errorlevel 1 set "PY_CMD=python"

if "%PY_CMD%"=="" (
  py -3 -c "import sys; raise SystemExit(0 if sys.version_info >= (3, 12) else 1)" >nul 2>nul
  if not errorlevel 1 set "PY_CMD=py -3"
)

if "%PY_CMD%"=="" (
  echo [提示] 未检测到 Python 3.12+，请先安装 Python 3.12 或更高版本后再启动。
  popd
  pause
  exit /b 1
)

%PY_CMD% -c "import PIL, requests" >nul 2>nul
if errorlevel 1 (
  echo [首次启动] 正在自动安装轻量依赖 Pillow 与 requests...
  %PY_CMD% -m pip install -r requirements.txt
  if errorlevel 1 (
    echo [错误] 依赖安装失败，请检查网络或手动执行 pip install -r requirements.txt
    popd
    pause
    exit /b 1
  )
)

if "%~1"=="--browser" (
  shift
  if "%NAIWA_PORT%"=="" (
    %PY_CMD% start.py --port 8765
  ) else (
    %PY_CMD% start.py --port "%NAIWA_PORT%"
  )
) else if "%~1"=="" (
  %PY_CMD% -c "import webview" >nul 2>nul
  if not errorlevel 1 (
    %PY_CMD% desktop.py
  ) else if "%NAIWA_PORT%"=="" (
    %PY_CMD% start.py --port 8765
  ) else (
    %PY_CMD% start.py --port "%NAIWA_PORT%"
  )
) else (
  %PY_CMD% start.py %*
)

popd
pause
