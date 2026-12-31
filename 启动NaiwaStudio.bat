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
set "PY_ARGS="
if exist ".venv\Scripts\python.exe" (
  ".venv\Scripts\python.exe" -c "import sys; raise SystemExit(0 if sys.version_info >= (3, 12) else 1)" >nul 2>nul && set "PY_CMD=.venv\Scripts\python.exe"
)

if not defined PY_CMD (
  python -c "import sys; raise SystemExit(0 if sys.version_info >= (3, 12) else 1)" >nul 2>nul && set "PY_CMD=python"
)

if not defined PY_CMD (
  py -3 -c "import sys; raise SystemExit(0 if sys.version_info >= (3, 12) else 1)" >nul 2>nul && (
    set "PY_CMD=py"
    set "PY_ARGS=-3"
  )
)

if not defined PY_CMD (
  py -3.12 -c "import sys; raise SystemExit(0 if sys.version_info >= (3, 12) else 1)" >nul 2>nul && (
    set "PY_CMD=py"
    set "PY_ARGS=-3.12"
  )
)

if not defined PY_CMD (
  echo [提示] 未检测到 Python 3.12+，请先安装 Python 3.12 或更高版本后再启动。
  popd
  pause
  exit /b 1
)

set "DEPS_OK="
"%PY_CMD%" %PY_ARGS% -c "import importlib.metadata as m, re, PIL, requests, socks, truststore, brotli, zstandard; reqs=[('Pillow',(10,0,0)),('requests',(2,31,0)),('PySocks',(1,7,1)),('truststore',(0,9,0)),('brotli',(1,1,0)),('zstandard',(0,22,0))]; ok=all(tuple(map(int,(re.findall(r'\d+',m.version(k))+['0','0'])[:3]))>=v for k,v in reqs); raise SystemExit(0 if ok else 1)" >nul 2>nul && set "DEPS_OK=1"
if not defined DEPS_OK (
  echo [首次启动] 正在自动安装或升级核心运行依赖...
  "%PY_CMD%" %PY_ARGS% -m pip install -r requirements.txt || (
    echo [错误] 依赖安装失败，请检查网络或手动执行 pip install -r requirements.txt
    popd
    pause
    exit /b 1
  )
)

set "EXIT_CODE=0"
if /I "%~1"=="--browser" goto run_browser
if "%~1"=="" goto run_default
"%PY_CMD%" %PY_ARGS% start.py %*
set "EXIT_CODE=%ERRORLEVEL%"
goto finish

:run_browser
shift
"%PY_CMD%" %PY_ARGS% start.py %1 %2 %3 %4 %5 %6 %7 %8 %9
set "EXIT_CODE=%ERRORLEVEL%"
goto finish

:run_default
set "USE_DESKTOP="
"%PY_CMD%" %PY_ARGS% -c "import webview" >nul 2>nul && set "USE_DESKTOP=1"
if defined USE_DESKTOP (
  "%PY_CMD%" %PY_ARGS% desktop.py
) else (
  "%PY_CMD%" %PY_ARGS% start.py
)
set "EXIT_CODE=%ERRORLEVEL%"
goto finish

:finish
popd
pause
exit /b %EXIT_CODE%
