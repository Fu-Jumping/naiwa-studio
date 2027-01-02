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

set "FORCE_BROWSER="
set "HAS_DEBUG="
set "PASS_ARGS="
set "_NAIWA_ARG0=%~0"
set "_NAIWA_SELF=%~f0"
setlocal EnableDelayedExpansion
set "_NAIWA_CMDLINE=!CMDCMDLINE!"
set "_NAIWA_ARGS_OK="
"%PY_CMD%" %PY_ARGS% -c "import os,re;q=chr(34);pc=chr(37);c=os.environ.get('_NAIWA_CMDLINE','');ks=[x for x in (os.environ.get('_NAIWA_ARG0',''),os.environ.get('_NAIWA_SELF','')) if x];m=re.match(r'\s*(?:'+q+'[^'+q+']*'+q+r'|\S+)(?:\s+/[abd-jl-zABD-JL-Z](?::\S+)?)*\s+/[cCkK]\s*(.*)$',c);sp=lambda s:re.findall(r'(?:'+q+'[^'+q+']*'+q+r'|\^.|[^&|'+q+r'^]|'+q+'[^'+q+r']*$|\^$)+',s);uc=lambda s:(lambda ps:(''.join(x[0] for x in ps),[x[1] for x in ps]+[len(s)]))([x for mm in re.finditer(q+'[^'+q+']*'+q+r'?|\^.|[^'+q+r'^]+|\^$',s) for gg in (mm.group(0),) for x in ([(gg[1],mm.start()+1)] if (gg[0]=='^' and len(gg)==2) else [(ch,mm.start()+k) for k,ch in enumerate(gg)])]);t1=r'(?:'+q+'[^'+q+']*'+q+r'|[^ \t,;='+q+r'()])+';t2=r'(?:'+q+'[^'+q+']*'+q+r'|[^ \t,;'+q+r'()])+';pr=re.compile(r'^(?:[ \t@(]+|call[ \t,;=]+|else[ \t,;=]+|if[ \t,;=]+(?:(?:/i|not)[ \t,;=]+)*(?:(?:exist|defined|errorlevel|cmdextversion)[ \t,;=]+'+t2+r'|'+t1+r'(?:[ \t]*==[ \t]*|[ \t,;=]+(?:equ|neq|lss|leq|gtr|geq)[ \t,;=]+)'+t1+r')[ \t,;=]+|for[ \t,;=]+(?:(?:'+q+'[^'+q+']*'+q+r'|[^ \t,;='+q+pc+r'()]+)[ \t,;=]+)*'+pc+pc+r'?[^ \t,;='+q+r'()]+[ \t,;=]+in[ \t,;=]*\((?:'+q+'[^'+q+']*'+q+r'|[^'+q+r')])*\)[ \t,;=]*do[ \t,;=]+|(?:'+q+'[^'+q+']*'+q+r'|[^'+q+r')])*\)[ \t,;=]*else[ \t,;=]+)*',re.I);cp=lambda t:re.match(r'(?:'+q+'[^'+q+']*'+q+r'|\^.|[^)'+q+r'^]|'+q+'[^'+q+r']*$|\^$)*',t).group(0);ext=lambda g:(lambda ns,ix:(lambda p:(lambda ip,s:next((cp(g[ix[p+len(cand)]:]) if ip else g[ix[p+len(cand)]:] for a in ks for cand in (q+a+q,a) if s.lower().startswith(cand.lower()) and (len(s)==len(cand) or s[len(cand)] in ' \t&|<>,;=)')),None))((lambda h:h.count('(')>h.count(')'))(re.sub(q+'[^'+q+']*'+q,'',ns[:p])),ns[p:]))(pr.match(ns).end()))(*uc(g));gt=lambda s:[t for g in sp(s) for t in (ext(g),) if t is not None];r=m.group(1) if m else '';i=r.rfind(q);u=(r[1:i]+r[i+1:]) if (m and r.startswith(q) and i>0) else None;ts=gt(r);ts=(gt(u) or ts) if (u is not None and (not ts or r.count(q)>2 or any(h in '&<>()@^|' for h in r[1:i]))) else ts;pat=r'(?:[ \t,;=]+(?:'+q+r'[A-Za-z0-9._-]+(?:=[A-Za-z0-9._-]+)?'+q+r'|[A-Za-z0-9._-]+(?:=[A-Za-z0-9._-]+)?))*[ \t,;=]*(?:[&|<>].*)?';ok=all(bool(re.fullmatch(pat,t)) for t in ts);raise SystemExit(0 if ok else 1)" >nul 2>nul && set "_NAIWA_ARGS_OK=1"
if not defined _NAIWA_ARGS_OK (
  echo [错误] 启动参数包含不支持的特殊字符，已拒绝执行。
  endlocal
  set "_NAIWA_ARG0="
  set "_NAIWA_SELF="
  set "EXIT_CODE=1"
  goto finish
)
endlocal
set "_NAIWA_ARG0="
set "_NAIWA_SELF="
:parse_args
if "%~1"=="" goto args_done
set "CUR_ARG=%~1"
setlocal EnableDelayedExpansion
set "CHK=!CUR_ARG!"
for %%C in (a b c d e f g h i j k l m n o p q r s t u v w x y z 0 1 2 3 4 5 6 7 8 9 - _ .) do (
  if defined CHK set "CHK=!CHK:%%C=!"
)
if defined CHK (
  set "OK_EQ="
  set "P1="
  set "P2="
  for /f "tokens=1,2 delims==" %%A in ("!CUR_ARG!") do (
    set "P1=%%A"
    set "P2=%%B"
  )
  if defined P1 if defined P2 if "!P1!=!P2!"=="!CUR_ARG!" (
    for %%C in (a b c d e f g h i j k l m n o p q r s t u v w x y z 0 1 2 3 4 5 6 7 8 9 - _ .) do (
      if defined P1 set "P1=!P1:%%C=!"
      if defined P2 set "P2=!P2:%%C=!"
    )
    if not defined P1 if not defined P2 set "OK_EQ=1"
  )
  if not defined OK_EQ (
    echo [错误] 启动参数包含不支持的特殊字符，已拒绝执行。
    endlocal
    set "EXIT_CODE=1"
    goto finish
  )
)
endlocal
if /I "%~1"=="--browser" goto arg_browser
if /I "%~1"=="--debug" set "HAS_DEBUG=1"
if defined PASS_ARGS (
  set "PASS_ARGS=%PASS_ARGS% %~1"
) else (
  set "PASS_ARGS=%~1"
)
goto next_arg
:arg_browser
set "FORCE_BROWSER=1"
:next_arg
shift
goto parse_args
:args_done

set "EXIT_CODE=0"
if defined FORCE_BROWSER if defined HAS_DEBUG (
  echo [错误] --debug 仅适用于桌面窗口模式，不能与 --browser 同时使用
  set "EXIT_CODE=1"
  goto finish
)
if defined FORCE_BROWSER goto run_browser
if defined HAS_DEBUG goto run_desktop
if not defined PASS_ARGS goto run_desktop
"%PY_CMD%" %PY_ARGS% start.py %PASS_ARGS%
set "EXIT_CODE=%ERRORLEVEL%"
goto finish

:run_browser
"%PY_CMD%" %PY_ARGS% start.py %PASS_ARGS%
set "EXIT_CODE=%ERRORLEVEL%"
goto finish

:run_desktop
set "USE_DESKTOP="
"%PY_CMD%" %PY_ARGS% -c "import webview; import importlib.metadata as m, re; v=tuple(map(int,(re.findall(r'\d+',m.version('pywebview'))+['0','0'])[:2])); raise SystemExit(0 if v>=(5,3) else 1)" >nul 2>nul && set "USE_DESKTOP=1"
if defined USE_DESKTOP (
  "%PY_CMD%" %PY_ARGS% desktop.py %PASS_ARGS%
) else if defined HAS_DEBUG (
  echo [提示] --debug 模式需要安装 pywebview^>=5.3，请先执行 pip install -r requirements-desktop.txt
  set "EXIT_CODE=1"
  goto finish
) else (
  "%PY_CMD%" %PY_ARGS% start.py %PASS_ARGS%
)
set "EXIT_CODE=%ERRORLEVEL%"
goto finish

:finish
popd
pause
exit /b %EXIT_CODE%
