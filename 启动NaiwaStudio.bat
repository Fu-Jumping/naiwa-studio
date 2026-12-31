@echo off
setlocal
set "CHCP_EXE="
if exist "%SystemRoot%\System32\chcp.com" set "CHCP_EXE=%SystemRoot%\System32\chcp.com"
if not defined CHCP_EXE where chcp >nul 2>nul && set "CHCP_EXE=chcp"
set "ORIG_CP="
if defined CHCP_EXE for /f "tokens=2 delims=:" %%I in ('"%CHCP_EXE%" 2^>nul') do set "ORIG_CP=%%I"
if defined ORIG_CP set "ORIG_CP=%ORIG_CP: =%"
if defined CHCP_EXE "%CHCP_EXE%" 65001 >nul 2>nul
set PYTHONUTF8=1

set "SCRIPT_DIR=%~dp0"
set "FORCE_BROWSER="
set "NO_PAUSE="
if defined NAIWA_NO_PAUSE set "NO_PAUSE=1"
set "FORWARD_ARGS="

:parse_args
if "%~1"=="" goto after_parse_args
if /I "%~1"=="--browser" (
  set "FORCE_BROWSER=1"
  shift /1
  goto parse_args
)
if /I "%~1"=="--no-pause" (
  set "NO_PAUSE=1"
  shift /1
  goto parse_args
)
if defined FORWARD_ARGS (
  set FORWARD_ARGS=%FORWARD_ARGS% %1
) else (
  set FORWARD_ARGS=%1
)
shift /1
goto parse_args

:after_parse_args
pushd "%SCRIPT_DIR%" || (
  echo [错误] 无法切换到程序所在目录。
  set "EXIT_CODE=1"
  goto finish_no_popd
)
echo =========================================
echo   Naiwa Studio 本地创作工作台启动中...
echo =========================================

set "PY_CMD="
set "PY_ARGS="
set "USING_VENV="
if exist ".venv\Scripts\python.exe" (
  ".venv\Scripts\python.exe" -c "import sys; raise SystemExit(0 if sys.version_info >= (3, 12) else 1)" >nul 2>nul && (
    set "PY_CMD=.venv\Scripts\python.exe"
    set "USING_VENV=1"
  )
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
  set "EXIT_CODE=1"
  goto finish
)

set "DEPS_OK="
"%PY_CMD%" %PY_ARGS% -c "import importlib.metadata as m, re, PIL, requests, socks, truststore, brotli, zstandard; reqs=[('Pillow',(10,0,0)),('requests',(2,31,0)),('PySocks',(1,7,1)),('truststore',(0,9,0)),('brotli',(1,1,0)),('zstandard',(0,22,0))]; ok=all(tuple(map(int,(re.findall(r'\d+',m.version(k))+['0','0'])[:3]))>=v for k,v in reqs); raise SystemExit(0 if ok else 1)" >nul 2>nul && set "DEPS_OK=1"
if defined DEPS_OK goto launch_app

if defined USING_VENV goto do_pip_install
echo [首次启动] 当前环境缺少运行依赖，正在创建独立虚拟环境 .venv 以避免修改系统全局 Python...
"%PY_CMD%" %PY_ARGS% -m venv ".venv" && (
  set "PY_CMD=.venv\Scripts\python.exe"
  set "PY_ARGS="
  set "USING_VENV=1"
)
if defined USING_VENV goto do_pip_install
echo [警告] 无法自动创建 .venv 虚拟环境。
if defined NAIWA_ALLOW_GLOBAL_PIP goto do_pip_install
set "CONFIRM_GLOBAL="
set /p "CONFIRM_GLOBAL=是否允许将依赖安装到系统全局 Python？(y/N): "
if /I not "%CONFIRM_GLOBAL%"=="y" (
  echo [已取消] 未修改系统全局 Python。请先手动创建 .venv 后再启动。
  set "EXIT_CODE=1"
  goto finish
)

:do_pip_install
echo [首次启动] 正在安装或升级核心运行依赖...
"%PY_CMD%" %PY_ARGS% -m pip install -r requirements.txt || (
  echo [错误] 依赖安装失败，请检查网络或手动执行 pip install -r requirements.txt
  set "EXIT_CODE=1"
  goto finish
)

:launch_app
set "EXIT_CODE=0"
if defined FORCE_BROWSER goto run_browser
goto run_default

:run_browser
"%PY_CMD%" %PY_ARGS% start.py %FORWARD_ARGS%
set "EXIT_CODE=%ERRORLEVEL%"
goto finish

:run_default
set "USE_DESKTOP="
"%PY_CMD%" %PY_ARGS% -c "import webview" >nul 2>nul && set "USE_DESKTOP=1"
if defined USE_DESKTOP (
  "%PY_CMD%" %PY_ARGS% desktop.py %FORWARD_ARGS%
) else (
  "%PY_CMD%" %PY_ARGS% start.py %FORWARD_ARGS%
)
set "EXIT_CODE=%ERRORLEVEL%"
goto finish

:finish
popd
:finish_no_popd
if not defined NO_PAUSE (
  if not "%EXIT_CODE%"=="0" pause
)
if defined CHCP_EXE if defined ORIG_CP "%CHCP_EXE%" %ORIG_CP% >nul 2>nul
exit /b %EXIT_CODE%
